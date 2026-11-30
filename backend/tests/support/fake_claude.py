"""Stand-in for the `claude` CLI. Usage: python fake_claude.py <mode> [claude args...]

Modes (the whole process): ok, question, limit, badmodel, crash, hang, wedge; and for control requests: initdie (exits
at `initialize`), noinit (never answers `initialize`), slowinit (answers it after 1 s), deaf (never answers `set_model` or `interrupt`). Echoes its args, the turn's prompt, its
working folder and its current settings back in each `result`, so tests can check what the adapter sent.

Revision 11 part B: like the real `claude -p --input-format stream-json --output-format stream-json --verbose`
(Claude Code 2.1.332, `sub-agents/runs/2026-11-29-rev11b-claude-kept-open/probe.md`), the process stays open: stdin is
one JSON line per message, `{"type": "user", "message": {"role": "user", "content": [blocks]}}`, each answered by a
turn that ends at its `result` line, and the process exits with code 0 once stdin is closed (after finishing the turn
it is running). `control_request` lines are answered at once, also during a turn, with the probe's shapes:
`initialize`, `interrupt`, `set_model`, `apply_flag_settings` (`effortLevel`, `permissions.additionalDirectories`;
other keys are accepted and ignored, as the real CLI does), `reload_plugins`, `set_permission_mode`, `get_settings`;
anything else is an `unsupported_request` error. `prompt` is the turn's text blocks joined, and `blocks` lists every
block's type (and an image's or document's media type and size).

Directives in a prompt change one turn only: `!crash` (exit 2 mid-turn, stderr "boom"), `!hang` (a running command
that only an interrupt ends), `!wedge` (a running command; the interrupt is answered but no `result` ever comes),
`!slow N` (the turn takes N seconds), `!bg N` (starts a background command of N seconds and ends the turn; when the
command finishes, the task notification and an unprompted turn follow, as the real CLI does), `!noisy` (2 MB of
stderr first), `!junk` (lines that aren't JSON objects, then a normal turn), `!huge N` (one stdout line of N KB, then a
normal turn), `FAKE_CLAUDE_UNPROMPTED_DELAY` (seconds the unprompted turn takes; an interrupt ends it), `!die` (exits 0.3 s after the turn's result, between turns). Each running command is a real child process (a sleeping Python).

With `FAKE_CLAUDE_LOG` set (the `claude_log` fixture), every launch, line in and out, child process and exit is
appended to that JSONL file, and saved conversations are kept beside it, so the fake refuses what the real CLI
refuses: `--resume` of a conversation never saved (exit 1, "No conversation found with session ID") and a
`--session-id` already used (exit 1). Without it, conversations aren't tracked (older tests resume made-up ids).
"""

import base64
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

mode, args = sys.argv[1], sys.argv[2:]
LOG = os.environ.get("FAKE_CLAUDE_LOG")
UNPROMPTED_DELAY = float(os.environ.get("FAKE_CLAUDE_UNPROMPTED_DELAY") or 0)  # seconds the unprompted turn takes
PID = os.getpid()
out_lock = threading.Lock()
log_lock = threading.Lock()


def log(kind: str, **fields) -> None:
    if not LOG:
        return
    with log_lock, open(LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps({"kind": kind, "pid": PID, "t": time.time(), **fields}) + "\n")


def emit(event: dict) -> None:
    with out_lock:
        sys.stdout.write(json.dumps(event) + "\n")
        sys.stdout.flush()
    log("send", msg=event)


def fail(message: str, code: int = 1) -> None:
    print(message, file=sys.stderr, flush=True)
    log("exit", code=code, error=message)
    sys.stderr.flush()
    os._exit(code)


def flag(name: str) -> str | None:
    return args[args.index(name) + 1] if name in args and args.index(name) + 1 < len(args) else None


def flags(name: str) -> list[str]:
    return [args[i + 1] for i, a in enumerate(args) if a == name and i + 1 < len(args)]


log("launch", argv=args, cwd=os.getcwd(), mode=mode)

# --- The launch, checked as the real CLI checks it ---------------------------------------------------------------
if flag("--input-format") != "stream-json":  # the hub always sends stream-json; a plain prompt means a missed path
    fail("fake claude: expected --input-format stream-json", 4)
if "-p" not in args and "--print" not in args:
    fail("fake claude: expected -p (headless)", 4)
if flag("--output-format") != "stream-json":
    fail("Error: --input-format=stream-json requires output-format=stream-json.")
if "--verbose" not in args:
    fail("Error: When using --print, --output-format=stream-json requires --verbose")
if "--session-id" in args and "--resume" in args:
    fail("Error: --session-id can only be used with --continue or --resume if --fork-session is also specified.")

persist = "--no-session-persistence" not in args
STORE = Path(LOG).with_name(Path(LOG).stem + "-sessions") if LOG else None
if flag("--session-id"):
    session_id = flag("--session-id")
    if STORE is not None and (STORE / session_id).exists():
        fail(f"Error: Session ID {session_id} is already in use.")
elif flag("--resume"):
    session_id = flag("--resume")
    if STORE is not None and not (STORE / session_id).exists():
        fail(f"No conversation found with session ID: {session_id}")
elif persist:
    session_id = str(uuid.uuid4())  # a new conversation with an id of its own
else:  # a one-off call that isn't saved (--no-session-persistence)
    session_id = "00000000-0000-4000-8000-000000000000"

MODELS = {"haiku": "claude-haiku-5-5", "sonnet": "claude-sonnet-5-5", "opus": "claude-opus-5-5"}


def resolve(model: str | None) -> str | None:
    if model is None:
        return None
    return MODELS.get(model, model)


def plugin_skills(dirs: list[str]) -> list[str]:
    names = []
    for folder in dirs:
        skills = Path(folder) / "skills"
        if skills.is_dir():
            names += sorted(p.name for p in skills.iterdir() if (p / "SKILL.md").is_file())
    return names


state = {
    "model": resolve(flag("--model")) or "fake",
    "effort": flag("--effort"),
    "additional_directories": flags("--add-dir"),
    "permission_mode": flag("--permission-mode") or "default",
    "plugin_dirs": flags("--plugin-dir"),
}
state["skills"] = plugin_skills(state["plugin_dirs"])

user_lines: "queue.Queue[dict | None]" = queue.Queue()
interrupted = threading.Event()
turn_lock = threading.Lock()  # one turn at a time, user or unprompted
running = threading.Event()  # a turn is running
children: list[subprocess.Popen] = []
cost = {"total": 0.0}  # like the real CLI, total_cost_usd counts the whole process
turns = {"n": 0}


def spawn(seconds: float) -> subprocess.Popen:
    child = subprocess.Popen([sys.executable, "-c", f"import time; time.sleep({seconds})"],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    children.append(child)
    log("child", child_pid=child.pid, seconds=seconds)
    return child


def kill_children() -> None:
    for child in children:
        if child.poll() is None:
            child.kill()


def commands() -> list[dict]:
    return [{"name": n, "description": "", "argumentHint": ""} for n in
            ["compact", "context", "usage", "code-review", "clear", "model", *state["skills"]]]


# --- Control requests: answered at once, also during a turn ------------------------------------------------------
def control(request_id: str, request: dict) -> None:
    subtype = request.get("subtype")

    def ok(response: dict | None = None) -> None:
        body = {"subtype": "success", "request_id": request_id}
        if response is not None:
            body["response"] = response
        emit({"type": "control_response", "response": body})

    def error(message: str, code: str, **extra) -> None:
        emit({"type": "control_response", "response": {"subtype": "error", "request_id": request_id,
                                                       "error": message, "error_code": code, **extra}})

    if mode == "initdie" and subtype == "initialize":
        log("exit", code=3)
        os._exit(3)
    if (mode == "noinit" and subtype == "initialize") or (mode == "deaf" and subtype in ("set_model", "interrupt")):
        return  # no reply at all
    if mode == "slowinit" and subtype == "initialize":
        time.sleep(1.0)
    if subtype == "initialize":
        ok({"commands": commands(), "models": [{"value": k, "displayName": k} for k in MODELS],
            "current_permission_mode": state["permission_mode"], "output_style": "default", "pid": PID})
    elif subtype == "interrupt":
        interrupted.set()
        ok({"still_queued": []})
    elif subtype == "set_model":
        model = request.get("model")
        full = resolve(model)
        if not isinstance(model, str) or not (model in MODELS or str(full).startswith("claude-")):
            error(f"Model '{model}' not found", "not_found", model=state["model"])
            return
        state["model"] = full
        emit({"type": "user", "message": {"role": "user", "content":
              f"<local-command-stdout>Set model to `{model} ({full})`</local-command-stdout>"},
              "session_id": session_id, "parent_tool_use_id": None, "isReplay": True})
        ok({"model": full})
    elif subtype == "apply_flag_settings":
        settings = request.get("settings") or {}
        if settings.get("effortLevel") == "max":
            state["effort"] = None  # 2.1.332 drops it: the effort falls back to the default (QA probe)
        elif "effortLevel" in settings:
            state["effort"] = settings["effortLevel"]
        directories = (settings.get("permissions") or {}).get("additionalDirectories")
        if isinstance(directories, list):
            state["additional_directories"] = [str(d) for d in directories]
        ok()  # the real CLI answers with no body, and ignores keys it doesn't know
    elif subtype == "reload_plugins":
        state["skills"] = plugin_skills(state["plugin_dirs"])
        ok({"commands": commands()})
    elif subtype == "set_permission_mode":
        state["permission_mode"] = request.get("mode") or state["permission_mode"]
        ok({"mode": state["permission_mode"]})
    elif subtype == "get_settings":
        ok({"effective": {"effortLevel": state["effort"], "model": state["model"],
                          "permissions": {"additionalDirectories": state["additional_directories"]}}})
    elif subtype == "set_cwd":
        error("path must be a non-empty string", "invalid_request")
    else:
        error(f"Unsupported control request subtype: {subtype}", "unsupported_request")


def read_stdin() -> None:
    for raw in sys.stdin.buffer:
        text = raw.decode("utf-8", "replace").strip()
        if not text:
            continue
        try:
            message = json.loads(text)
        except ValueError:
            fail(f"Error parsing streaming input line: {text[:200]}")
        log("recv", msg=message if message.get("type") != "user" else _logged_user(message))
        kind = message.get("type")
        if kind == "control_request":
            control(message.get("request_id"), message.get("request") or {})
        elif kind == "user":
            content = (message.get("message") or {}).get("content")
            if (message.get("message") or {}).get("role") != "user" or not isinstance(content, (list, str)):
                fail(f"Error: invalid user message: {text[:200]}")
            if running.is_set():
                log("overlap")  # the real CLI folds it into the running turn; the hub must never send one
            user_lines.put(message)
        elif kind == "control_response":
            pass
        else:
            fail(f"Error: unexpected input line type {kind!r}")
    log("stdin_closed")
    user_lines.put(None)


def _logged_user(message: dict) -> dict:
    """A user line without base64 data (images can be megabytes)."""
    content = message["message"].get("content")
    if isinstance(content, list):
        content = [{k: v for k, v in b.items() if k != "source"} | ({"source": {"media_type": b["source"].get(
            "media_type")}} if isinstance(b.get("source"), dict) else {}) for b in content]
    return {"type": "user", "message": {"role": message["message"].get("role"), "content": content}}


# --- Turns -------------------------------------------------------------------------------------------------------
def init_line() -> None:
    emit({"type": "system", "subtype": "init", "session_id": session_id, "model": state["model"],
          "permissionMode": state["permission_mode"], "cwd": os.getcwd(),
          "additional_directories": state["additional_directories"],
          "skills": ["fake-skill", *state["skills"]],
          "slash_commands": ["fake-skill", *state["skills"], "compact", "context", "usage", "code-review", "clear",
                             "model", "doctor", "__internal"],
          "terminal_slash_commands": ["doctor"], "mcp_servers": [{"name": "fake-mcp", "status": "connected"}],
          "tools": ["Read", "Skill", "Bash"]})


TURN_COST = 0.001
TURN_USAGE = {"input_tokens": 3, "cache_creation_input_tokens": 1000, "cache_read_input_tokens": 9000,
              "output_tokens": 20}


def result(text: str, subtype: str = "success", is_error: bool = False, **extra) -> None:
    cost["total"] += TURN_COST
    emit({"type": "result", "subtype": subtype, "is_error": is_error, "result": text, "num_turns": 1,
          "session_id": session_id, "total_cost_usd": round(cost["total"], 6), "usage": dict(TURN_USAGE),
          "model_usage_since_last_result": {state["model"]: {"costUSD": TURN_COST}}, **extra})


def echo_text(prompt: str, blocks: list[dict]) -> str:
    settings = {k: state[k] for k in ("model", "effort", "additional_directories", "permission_mode", "skills")}
    return json.dumps({"args": args, "prompt": prompt, "cwd": os.getcwd(), "blocks": blocks, "settings": settings,
                       "pid": PID, "turn": turns["n"]})


def tool_use(tool_id: str, command: str, background: bool = False) -> None:
    emit({"type": "assistant", "parent_tool_use_id": None, "session_id": session_id, "message": {"content": [
        {"type": "tool_use", "id": tool_id, "name": "Bash",
         "input": {"command": command, "run_in_background": background} if background else {"command": command}}]}})


def interrupted_end(tool_id: str, task_id: str) -> None:
    """What the real CLI prints when an interrupt stops a running command (probe check 2)."""
    emit({"type": "system", "subtype": "task_notification", "task_id": task_id, "tool_use_id": tool_id,
          "status": "stopped", "output_file": "", "summary": "fake command", "session_id": session_id})
    emit({"type": "user", "parent_tool_use_id": None, "session_id": session_id, "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": tool_id, "is_error": True,
         "content": "The user doesn't want to proceed with this tool use. The tool use was rejected."}]},
          "tool_use_result": "User rejected tool use"})
    emit({"type": "user", "parent_tool_use_id": None, "session_id": session_id, "message": {"role": "user", "content": [
        {"type": "text", "text": "[Request interrupted by user for tool use]"}]}})
    result("", subtype="error_during_execution", is_error=True, terminal_reason="aborted_tools",
           errors=["[ede_diagnostic] result_type=user last_content_type=n/a stop_reason=tool_use"])


def background_done(child: subprocess.Popen, tool_id: str, task_id: str) -> None:
    child.wait()
    if child.returncode != 0:  # killed with the process
        return
    emit({"type": "system", "subtype": "task_updated", "task_id": task_id, "patch": {"status": "completed"},
          "session_id": session_id})
    emit({"type": "system", "subtype": "task_notification", "task_id": task_id, "tool_use_id": tool_id,
          "status": "completed", "output_file": "", "session_id": session_id,
          "summary": f'Background command "fake {task_id}" completed (exit code 0)'})
    emit({"type": "system", "subtype": "background_tasks_changed", "tasks": [], "session_id": session_id})
    with turn_lock:  # the unprompted turn the real CLI starts on its own (probe: open item 1)
        running.set()
        try:
            interrupted.clear()
            init_line()
            if UNPROMPTED_DELAY and interrupted.wait(UNPROMPTED_DELAY):  # a long turn, ended by an interrupt
                result("", subtype="error_during_execution", is_error=True, origin={"kind": "task-notification"})
                return
            text = f"The background task {task_id} finished."
            emit({"type": "assistant", "parent_tool_use_id": None, "session_id": session_id,
                  "message": {"content": [{"type": "text", "text": text}]}})
            result(text, origin={"kind": "task-notification", "producer": "session-task", "runId": task_id})
        finally:
            running.clear()


DIRECTIVE = re.compile(r"!(crash|hang|wedge|slow|bg|noisy|junk|huge|die)\b(?:\s+(\d+(?:\.\d+)?))?")


def turn(message: dict) -> None:
    content = message["message"]["content"]
    content = [{"type": "text", "text": content}] if isinstance(content, str) else content
    prompt = "\n".join(b.get("text", "") for b in content if b.get("type") == "text")
    blocks = []
    for b in content:
        source = b.get("source") or {}
        blocks.append({"type": b["type"], "media_type": source.get("media_type"),
                       "bytes": len(base64.b64decode(source["data"])) if source.get("data") else None})
    turns["n"] += 1
    if persist and STORE is not None:
        STORE.mkdir(parents=True, exist_ok=True)
        (STORE / session_id).touch()
    interrupted.clear()
    found = DIRECTIVE.search(prompt)
    directive, number = (found[1], float(found[2] or 0)) if found else (None, 0.0)
    if directive is None and mode in ("crash", "hang", "wedge"):
        directive = mode

    if directive == "noisy":
        sys.stderr.write("x" * (2 * 1024 * 1024))
        sys.stderr.flush()
    init_line()
    if directive == "junk":
        with out_lock:
            sys.stdout.write("this is not json\n[1, 2]\n\n{broken\n")
            sys.stdout.flush()
    if directive == "huge":
        emit({"type": "assistant", "parent_tool_use_id": None, "message": {"content": [
            {"type": "text", "text": "y" * int(number * 1024)}]}})
    if directive == "die":  # the process goes away right after this turn's result, before the hub's next message
        threading.Timer(0.3, lambda: (kill_children(), log("exit", code=0), os._exit(0))).start()
    if directive == "crash":
        emit({"type": "assistant", "parent_tool_use_id": None, "message": {"content": [
            {"type": "text", "text": "Working on it"}]}})
        print("boom", file=sys.stderr, flush=True)
        kill_children()
        log("exit", code=2)
        os._exit(2)
    if directive in ("hang", "wedge"):
        tool_id, task_id = f"toolu_{uuid.uuid4().hex[:12]}", uuid.uuid4().hex[:9]
        tool_use(tool_id, "ping -n 600 127.0.0.1")
        emit({"type": "system", "subtype": "task_started", "task_id": task_id, "tool_use_id": tool_id,
              "description": "fake command", "is_backgrounded": False, "task_type": "local_bash",
              "session_id": session_id})
        child = spawn(600)
        interrupted.wait()
        if directive == "wedge":
            while True:  # answered the interrupt, but the turn never ends
                time.sleep(3600)
        child.kill()  # the real CLI kills the command itself (PING.EXE was gone)
        interrupted_end(tool_id, task_id)
        return
    if directive == "slow":
        if interrupted.wait(number):
            result("", subtype="error_during_execution", is_error=True)
            return
    if directive == "bg":
        tool_id, task_id = f"toolu_{uuid.uuid4().hex[:12]}", uuid.uuid4().hex[:9]
        tool_use(tool_id, f"ping -n {int(number) + 1} 127.0.0.1", background=True)
        child = spawn(number)
        emit({"type": "system", "subtype": "background_tasks_changed", "session_id": session_id,
              "tasks": [{"task_id": task_id, "task_type": "local_bash", "description": "fake"}]})
        emit({"type": "system", "subtype": "task_started", "task_id": task_id, "tool_use_id": tool_id,
              "description": "fake background command", "is_backgrounded": True, "task_type": "local_bash",
              "session_id": session_id})
        emit({"type": "user", "parent_tool_use_id": None, "session_id": session_id, "message": {"role": "user",
              "content": [{"type": "tool_result", "tool_use_id": tool_id, "is_error": False,
                           "content": f"Command running in background with ID: {task_id}."}]}})
        threading.Thread(target=background_done, args=(child, tool_id, task_id), daemon=True).start()

    if mode == "badmodel":  # the plan can't use the model asked for, as Claude Code words it
        result("There's an issue with the selected model (x). It may not exist or you may not have access to it. "
               "Run --model to pick a different model.", is_error=True)
        return
    if mode == "limit":
        emit({"type": "rate_limit_event", "rate_limit_info": {"status": "rejected", "rateLimitType": "five_hour",
                                                              "resetsAt": 4102444800}})
        result("You've hit your limit", is_error=True)
        return
    if prompt.startswith("/compact"):  # as Claude Code 2.1.323 reports a compaction
        emit({"type": "system", "subtype": "status", "status": "compacting", "session_id": session_id})
        emit({"type": "system", "subtype": "compact_boundary", "session_id": session_id,
              "compact_metadata": {"trigger": "manual", "pre_tokens": 28812, "post_tokens": 7124}})
        result("")
        return
    emit({"type": "assistant", "message": {"content": [{"type": "text", "text": f"echo: {prompt}"}]},
          "parent_tool_use_id": None})
    text = echo_text(prompt, blocks)
    if mode == "question":
        text += "\n[[NEEDS_INPUT]]"
    result(text)


threading.Thread(target=read_stdin, daemon=True).start()
while True:
    message = user_lines.get()
    if message is None:
        break
    with turn_lock:
        running.set()
        try:
            turn(message)
        finally:
            running.clear()
kill_children()
log("exit", code=0)
sys.stdout.flush()
os._exit(0)
