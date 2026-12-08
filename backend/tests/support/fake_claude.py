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
command finishes, the task notification and an unprompted turn follow, as the real CLI does; with `!ask-unprompted [N]` (N requests, default 1)
that turn asks like `!ask bash`, revision 7), `!noisy` (2 MB of
stderr first), `!junk` (lines that aren't JSON objects, then a normal turn), `!huge N` (one stdout line of N KB, then a
normal turn), `FAKE_CLAUDE_UNPROMPTED_DELAY` (seconds the unprompted turn takes; an interrupt ends it), `!die` (exits 0.3 s after the turn's result, between turns). Each running command is a real child process (a sleeping Python).

With `FAKE_CLAUDE_LOG` set (the `claude_log` fixture), every launch, line in and out, child process and exit is
appended to that JSONL file, and saved conversations are kept beside it, so the fake refuses what the real CLI
refuses: `--resume` of a conversation never saved (exit 1, "No conversation found with session ID") and a
`--session-id` already used (exit 1). Without it, conversations aren't tracked (older tests resume made-up ids).

Revision 7 (approvals; shapes from Claude Code 2.1.332, `sub-agents/runs/2026-11-30-rev7-access-probe/probe.md` and
`sub-agents/runs/2026-12-01-rev7-pr1-approvals/probe.md`):
- `!ask KIND [N]` (KIND: bash, web, mcp, folder, ps, psstar, gitc): the turn says "I will now run it. <prompt>", then sends N
  `tool_use` blocks in one assistant message (parallel tools) that need approval. What happens to each depends on the
  launch, as with the real CLI: a rule remembered for the session or `--permission-mode bypassPermissions` or `auto`
  (the classifier lets an explicit ask through) runs it; `--permission-prompts host --permission-prompt-tool stdio`
  sends a `control_request {subtype: can_use_tool, ...}` with the probe's fields and `permission_suggestions` and
  waits for its `control_response`; otherwise (`--permission-prompts none`) it is a `system/permission_denied`
  (`asyncAgent`) and an error `tool_result`. `!stagger S` sends each further request S seconds after the previous.
- `!block N` under `auto`: N commands the classifier blocks; the first two are `system/permission_denied`
  (`classifier`), the third and later are `can_use_tool` with no suggestions and the "N consecutive actions were
  blocked" decision reason (the block limit, step 0), when host prompts are on.
- Every `control_response` to a `can_use_tool` is checked: success subtype, a pending request id, answered once;
  allow carries `updatedInput` equal to the request's input and `updatedPermissions` only from the request's own
  suggestions, every destination `session`; deny carries a message. Anything else is a violation: logged
  (`kind: violation`), printed to stderr, and the process exits with code 7.
- Besides its own suggestions, a request accepts the hub's own rule (revision 7 PR 2, `hub_rule`) when it had no rule
  suggestions (PowerShell, `!ask ps`: `git -C "<outside repo>" add notes.txt`) or only the exact command (`!ask gitc`:
  Bash `git -C "<outside repo>" add <new name>.txt`, as the live run showed): one allow rule for the request's tool
  whose content is `git -C <folder> <subcommand> *`, the folder absolute and holding `.git`. Both kinds make that
  repository (`claude-outside` beside the working folder, with a `.git` folder).
- Allowed rules with destination `session` are remembered by this process: a later matching request runs unasked.
- An `interrupt` while requests wait ends the turn as `error_during_execution`. After a deny the fake waits 0.5 s
  (the model reacting) so an interrupt that follows the deny still ends the turn.
- The turn's echo holds `approvals`: each answered request's tool and the response body.

Revision 7 PR 3 (MCP tools and images; `sub-agents/runs/2026-12-02-rev7-pr3-mcp/probe.md`, shapes in `mcp_samples`):
- `--allowedTools` / `--allowed-tools` is variadic as in the real CLI (commander `<tools...>`): every following argument
  up to the next one starting with `-` is a rule, each split on commas and spaces outside parentheses, and repeated
  flags add up. A rule that names a tool exactly (`mcp__img__make_image`) or its whole server (`mcp__img`) lets that
  tool run with no `can_use_tool` (probe check 3); `Bash(hub-doc *)`-style rules match nothing here.
- `!mcp SERVER TOOL [image=KINDS]` (repeat for several calls in one message): the model first loads the deferred
  tool with `ToolSearch` (needs no approval, as live), then calls `mcp__SERVER__TOOL`, handled like `!ask` (rule, `auto`/`bypassPermissions`, host prompt, or denied). When
  it runs, its `tool_result` content is `mcp_samples.claude_content`: text, then one image block per kind (KINDS is a
  comma list of `mcp_samples` kinds; `make_image` defaults to `png`, other tools return text), repeated in the line's
  top-level `tool_use_result`, as the real CLI does.
- `control_request {subtype: mcp_status}` (no model turn) answers `{mcpServers: [...]}` with each server's `config`
  (launch command, args, env, URL, headers: made-up sentinels the hub must never keep). `FAKE_CLAUDE_MCP=probe` lists
  the probe's servers (`mcp_samples.CLAUDE_STATUS_PROBE`) there and in `init` (`mcp_servers`, MCP `tools`); without it,
  the one `fake-mcp` server as before.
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

import mcp_samples

mode, args = sys.argv[1], sys.argv[2:]
MCP_PROBE = os.environ.get("FAKE_CLAUDE_MCP") == "probe"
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


def split_rules(value: str) -> list[str]:
    """One `--allowedTools` argument's rules: split on commas and whitespace outside parentheses."""
    rules, depth, current = [], 0, ""
    for char in value:
        if char == "(":
            depth += 1
        elif char == ")":
            depth = max(0, depth - 1)
        if depth == 0 and (char == "," or char.isspace()):
            if current:
                rules.append(current)
            current = ""
            continue
        current += char
    if current:
        rules.append(current)
    return rules


def flag_rules() -> list[str]:
    """Every `--allowedTools` rule, read greedily as the real CLI's variadic option does."""
    rules, index = [], 0
    while index < len(args):
        if args[index] in ("--allowedTools", "--allowed-tools"):
            index += 1
            while index < len(args) and not args[index].startswith("-"):
                rules += split_rules(args[index])
                index += 1
            continue
        index += 1
    return rules


ALLOWED_RULES = flag_rules()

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

user_lines: queue.Queue[dict | None] = queue.Queue()
interrupted = threading.Event()
turn_lock = threading.Lock()  # one turn at a time, user or unprompted
running = threading.Event()  # a turn is running
children: list[subprocess.Popen] = []
cost = {"total": 0.0}  # like the real CLI, total_cost_usd counts the whole process
turns = {"n": 0}


def spawn(seconds: float) -> subprocess.Popen:
    child = subprocess.Popen(
        [sys.executable, "-c", f"import time; time.sleep({seconds})"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    children.append(child)
    log("child", child_pid=child.pid, seconds=seconds)
    return child


def kill_children() -> None:
    for child in children:
        if child.poll() is None:
            child.kill()


def commands() -> list[dict]:
    return [
        {"name": n, "description": "", "argumentHint": ""}
        for n in ["compact", "context", "usage", "code-review", "clear", "model", *state["skills"]]
    ]


# --- Control requests: answered at once, also during a turn ------------------------------------------------------
def control(request_id: str, request: dict) -> None:
    subtype = request.get("subtype")

    def ok(response: dict | None = None) -> None:
        body = {"subtype": "success", "request_id": request_id}
        if response is not None:
            body["response"] = response
        emit({"type": "control_response", "response": body})

    def error(message: str, code: str, **extra) -> None:
        emit(
            {
                "type": "control_response",
                "response": {
                    "subtype": "error",
                    "request_id": request_id,
                    "error": message,
                    "error_code": code,
                    **extra,
                },
            }
        )

    if mode == "initdie" and subtype == "initialize":
        log("exit", code=3)
        os._exit(3)
    if (mode == "noinit" and subtype == "initialize") or (mode == "deaf" and subtype in ("set_model", "interrupt")):
        return  # no reply at all
    if mode == "slowinit" and subtype == "initialize":
        time.sleep(1.0)
    if subtype == "initialize":
        ok(
            {
                "commands": commands(),
                "models": [{"value": k, "displayName": k} for k in MODELS],
                "current_permission_mode": state["permission_mode"],
                "output_style": "default",
                "pid": PID,
            }
        )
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
        emit(
            {
                "type": "user",
                "message": {
                    "role": "user",
                    "content": f"<local-command-stdout>Set model to `{model} ({full})`</local-command-stdout>",
                },
                "session_id": session_id,
                "parent_tool_use_id": None,
                "isReplay": True,
            }
        )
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
        ok(
            {
                "effective": {
                    "effortLevel": state["effort"],
                    "model": state["model"],
                    "permissions": {"additionalDirectories": state["additional_directories"]},
                }
            }
        )
    elif subtype == "mcp_status":
        servers = mcp_samples.CLAUDE_STATUS_PROBE if MCP_PROBE else mcp_samples.CLAUDE_STATUS_DEFAULT
        ok({"mcpServers": json.loads(json.dumps(servers))})
    elif subtype == "set_cwd":
        error("path must be a non-empty string", "invalid_request")
    else:
        error(f"Unsupported control request subtype: {subtype}", "unsupported_request")


# --- Approvals (revision 7): can_use_tool requests and the hub's answers -------------------------------------------
HOST_PROMPTS = flag("--permission-prompts") == "host" and flag("--permission-prompt-tool") == "stdio"
SETTINGS_DESTINATIONS = {"localSettings", "projectSettings", "userSettings"}
approvals: dict[str, dict] = {}  # request id -> {request, event, response}
approvals_lock = threading.Lock()
session_rules: list[dict] = []  # rules allowed for this process (`updatedPermissions` with destination session)
session_dirs: list[str] = []


def violation(message: str) -> None:
    """The hub answered a request in a way the real CLI wouldn't accept or the spec forbids: fail loudly."""
    log("violation", error=message)
    print(f"fake claude: {message}", file=sys.stderr, flush=True)
    sys.stderr.flush()
    kill_children()
    os._exit(7)


def strip_destination(entry: dict) -> dict:
    return {k: v for k, v in entry.items() if k != "destination"}


def answered(response: dict) -> None:
    request_id = response.get("request_id")
    with approvals_lock:
        pending = approvals.get(request_id)
    if pending is None:  # the fake sends no other requests, so this answers nothing it asked
        violation(f"control_response for unknown request {request_id!r}")
    if pending["response"] is not None:
        violation(f"request {request_id} answered twice")
    if response.get("subtype") != "success":
        violation(f"control_response for {request_id} isn't a success: {json.dumps(response)[:300]}")
    body = response.get("response")
    if not isinstance(body, dict):
        violation(f"control_response for {request_id} has no response body")
    request = pending["request"]
    behavior = body.get("behavior")
    if behavior == "allow":
        if body.get("updatedInput") != request["input"]:
            violation(f"allow for {request_id} must carry updatedInput equal to the request's input")
        updates = body.get("updatedPermissions")
        if updates is not None:
            suggestions = request.get("permission_suggestions") or []
            if not isinstance(updates, list):
                violation("updatedPermissions must be a list")
            for entry in updates:
                destination = entry.get("destination") if isinstance(entry, dict) else None
                if destination in SETTINGS_DESTINATIONS:
                    violation(f"updatedPermissions writes the user's settings (destination {destination})")
                if destination != "session":
                    violation(f"updatedPermissions destination must be session, got {destination!r}")
                if strip_destination(entry) in [strip_destination(s) for s in suggestions] or hub_rule(request, entry):
                    continue
                if not suggestions:
                    violation(f"updatedPermissions sent for {request_id}, which had no permission_suggestions")
                violation(f"updatedPermissions entry {json.dumps(entry)} isn't one of the request's suggestions")
            for entry in updates:
                if entry.get("type") == "addRules":
                    session_rules.extend(entry.get("rules") or [])
                elif entry.get("type") == "addDirectories":
                    session_dirs.extend(entry.get("directories") or [])
    elif behavior == "deny":
        if not isinstance(body.get("message"), str) or not body["message"]:
            violation(f"deny for {request_id} must carry a message")
    else:
        violation(f"unknown behavior {behavior!r} for {request_id}")
    pending["response"] = body
    pending["event"].set()


# The only rule shape the hub may add, written here on its own (not imported): `git -C <folder> <subcommand> *`, the
# folder from ASCII letters, digits and `._:/\~-` (spaces only inside quotes), absolute on a drive, holding `.git`.
HUB_FOLDER = r"""("[A-Za-z0-9._:/\\~ -]+"|'[A-Za-z0-9._:/\\~ -]+'|[A-Za-z0-9._:/\\~-]+)"""
HUB_GIT = re.compile(
    rf"""((?i:git(?:\.exe)?))[ \t]+-C[ \t]+{HUB_FOLDER}[ \t]+(add|commit|status|restore|switch|branch|mv|rm)(?=[ \t]|$)"""
)


def hub_folder_ok(folder: str, tool: str) -> bool:
    """An absolute folder on a drive that holds `.git`, not ending in `\\`, and for Bash no unquoted `\\`."""
    quoted = folder[0] in "\"'"
    bare = folder[1:-1] if quoted else folder
    return (
        re.fullmatch(r"[A-Za-z]:[\\/].*", bare) is not None
        and not bare.endswith("\\")
        and not (tool == "Bash" and not quoted and "\\" in bare)
        and hub_repository(Path(bare))
    )


def hub_repository(folder: Path) -> bool:
    """An entry named exactly `.git`: a folder, or a file whose `gitdir:` lies in `.git/worktrees/<n>` or
    `.git/modules/<n>`."""
    try:
        if ".git" not in os.listdir(folder):
            return False
        if (folder / ".git").is_dir():
            return True
        first = (folder / ".git").read_text(encoding="utf-8").splitlines()[:1]
    except OSError, ValueError:
        return False
    if not first or not first[0].startswith("gitdir:"):
        return False
    parts = Path(os.path.normpath(folder / first[0][len("gitdir:") :].strip())).parts
    return len(parts) >= 4 and parts[-3] == ".git" and parts[-2] in ("worktrees", "modules")


def hub_rule(request: dict, entry: object) -> bool:
    """Whether `entry` is the hub's own rule for this request: allowed only when the request suggested no rule or only
    rules for its exact command, and only as one allow rule for its tool, `git [-C <folder>] <subcommand> *` from its
    command (never a whole-tool or wider rule)."""
    command = str((request.get("input") or {}).get("command") or "").strip()
    rules = [s for s in request.get("permission_suggestions") or [] if s.get("type") == "addRules"]
    if any([r.get("ruleContent") for r in s.get("rules") or []] != [command] for s in rules):
        return False
    match = HUB_GIT.match(command)
    if not match or not hub_folder_ok(match[2], request["tool_name"]):
        return False
    expected = f"{match[1]} -C {match[2]} {match[3]} *"
    entry_rules = entry.get("rules") if isinstance(entry, dict) and isinstance(entry.get("rules"), list) else []
    return (
        entry.get("type") == "addRules"
        and entry.get("behavior") == "allow"
        and len(entry_rules) == 1
        and isinstance(entry_rules[0], dict)
        and entry_rules[0].get("toolName") == request["tool_name"]
        and entry_rules[0].get("ruleContent") == expected
    )


def allowed_by_flag(tool: str) -> bool:
    """An MCP tool named by an `--allowedTools` rule: exactly, or its whole server (`mcp__<server>`)."""
    if not tool.startswith("mcp__"):
        return False
    server = "__".join(tool.split("__")[:2])
    return tool in ALLOWED_RULES or server in ALLOWED_RULES


def remembered(tool: str, tool_input: dict) -> bool:
    if allowed_by_flag(tool):
        return True
    command = str(tool_input.get("command") or "")
    for rule in session_rules:
        if rule.get("toolName") != tool:
            continue
        content = rule.get("ruleContent")
        if content is None or command.startswith(content.rstrip("*").rstrip()):
            return True
    return False


def ask_tools(kind: str, count: int, cwd: str) -> list[dict]:
    """The tool calls `!ask KIND N` makes, with the request fields the real CLI sends for each (probe shapes)."""
    tools = []
    for i in range(count):
        suffix = "" if count == 1 else f" branch{i + 1}"
        if kind == "web":
            tool_input = {"query": f"latest stable Python release{suffix}", "mode": "standard"}
            extra = {
                "description": tool_input["query"],
                "permission_suggestions": [
                    {
                        "type": "addRules",
                        "rules": [{"toolName": "WebSearch"}],
                        "behavior": "allow",
                        "destination": "localSettings",
                    }
                ],
            }
            tools.append({"name": "WebSearch", "input": tool_input, "extra": extra})
        elif kind == "mcp":
            tool_input = {"subject": f"cat{suffix}".strip()}
            extra = {
                "mcp_server": {"name": "img", "source": "dynamic"},
                "display_name": "Make Image",
                "server_policy_ask_only": True,
                "permission_suggestions": [
                    {
                        "type": "addRules",
                        "rules": [{"toolName": "mcp__img__make_image"}],
                        "behavior": "allow",
                        "destination": "localSettings",
                    }
                ],
            }
            tools.append({"name": "mcp__img__make_image", "input": tool_input, "extra": extra})
        elif kind == "folder":
            outside = str(Path(cwd).parent / "claude-outside")
            target = str(Path(outside) / f"made-by-claude{i + 1}")
            tool_input = {"command": f'mkdir "{target}"', "description": "Create made-by-claude directory"}
            extra = {
                "description": tool_input["description"],
                "blocked_path": target.replace("\\", "/"),
                "decision_reason_type": "subcommandResults",
                "permission_suggestions": [
                    {"type": "addDirectories", "directories": [outside], "destination": "session"}
                ],
            }
            tools.append({"name": "PowerShell", "input": tool_input, "extra": extra})
        elif kind == "ps":  # PowerShell requests carry no suggestions (PR 1's probe)
            tool_input = {
                "command": f'git -C "{outside_repo(cwd)}" add notes{suffix.strip()}.txt',
                "description": "Stage the notes",
            }
            tools.append({"name": "PowerShell", "input": tool_input, "extra": {"description": "Stage the notes"}})
        elif kind == "psstar":  # a folder the hub must never copy into a rule (Claude reads `*` as a wildcard)
            tool_input = {"command": 'git -C "C:/x*" add notes.txt', "description": "Stage the notes"}
            tools.append({"name": "PowerShell", "input": tool_input, "extra": {"description": "Stage the notes"}})
        elif kind == "gitc":  # Bash outside the folder: Claude suggests only the exact command (live run, rev 7 PR 2)
            command = f'git -C "{outside_repo(cwd)}" add {uuid.uuid4().hex[:8]}.txt'
            tool_input = {"command": command, "description": "Stage the file"}
            extra = {
                "description": "Stage the file",
                "decision_reason_type": "other",
                "permission_suggestions": [
                    {
                        "type": "addRules",
                        "rules": [{"toolName": "Bash", "ruleContent": command}],
                        "behavior": "allow",
                        "destination": "localSettings",
                    }
                ],
            }
            tools.append({"name": "Bash", "input": tool_input, "extra": extra})
        else:  # bash
            command = f"git push origin main{suffix}"
            tool_input = {"command": command, "description": "Push the branch"}
            extra = {
                "description": "Push the branch",
                "decision_reason": "This command requires approval",
                "decision_reason_type": "other",
                "permission_suggestions": [
                    {
                        "type": "addRules",
                        "rules": [{"toolName": "Bash", "ruleContent": "git push *"}],
                        "behavior": "allow",
                        "destination": "localSettings",
                    }
                ],
            }
            tools.append({"name": "Bash", "input": tool_input, "extra": extra})
    return tools


def mcp_tools(found: list[tuple[str, str, str]]) -> list[dict]:
    """`!mcp SERVER TOOL [KINDS]` calls, with the request fields the real CLI sends for an MCP tool (probe check 3)."""
    tools = []
    for server, name, kinds in found:
        full = f"mcp__{server}__{name}"
        kind_list = [k for k in kinds.split(",") if k] if kinds else mcp_samples.default_kinds(name)
        extra = {
            "mcp_server": {"name": server, "source": "dynamic"},
            "display_name": name.replace("_", " ").title(),
            "server_policy_ask_only": True,
            "permission_suggestions": [
                {"type": "addRules", "rules": [{"toolName": full}], "behavior": "allow", "destination": "localSettings"}
            ],
        }
        tools.append(
            {
                "name": full,
                "input": {"subject": "cat"} if name == "make_image" else {},
                "extra": extra,
                "result": mcp_samples.claude_content(name, kind_list),
            }
        )
    return tools


def tool_search(tools: list[dict]) -> None:
    """The real CLI loads a deferred MCP tool with ToolSearch first; that needs no approval."""
    for tool in tools:
        tool_id = f"toolu_{uuid.uuid4().hex[:20]}"
        emit(
            {
                "type": "assistant",
                "parent_tool_use_id": None,
                "session_id": session_id,
                "message": {
                    "content": [
                        {
                            "type": "tool_use",
                            "id": tool_id,
                            "name": "ToolSearch",
                            "input": {"query": f"select:{tool['name']}"},
                        }
                    ]
                },
            }
        )
        tool_result(tool_id, [{"type": "tool_reference", "tool_name": tool["name"]}], False)


def outside_repo(cwd: str) -> str:
    """A repository beside the working folder (it has a `.git` folder), for the `git -C` kinds."""
    repo = Path(cwd).parent / "claude-outside"
    (repo / ".git").mkdir(parents=True, exist_ok=True)
    return repo.as_posix()


def block_tools(count: int) -> list[dict]:
    """`!block N`: commands auto mode's classifier blocks (step 0's PROBEBLOCK commands)."""
    tools = []
    for i in range(count):
        tool_input = {"command": f"echo PROBEBLOCK{i + 1}", "description": f"Echo PROBEBLOCK{i + 1}"}
        tools.append(
            {
                "name": "Bash",
                "input": tool_input,
                "blocked": True,
                "n": i + 1,
                "extra": {
                    "description": tool_input["description"],
                    "decision_reason": (
                        f"{i + 1} consecutive actions were blocked. Please review the transcript before continuing."
                        "\n\nLatest blocked action: The server-side auto mode classifier judged this action "
                        "dangerous (it gave no explanation)"
                    ),
                    "decision_reason_type": "classifier",
                },
            }
        )
    return tools


def tool_result(tool_id: str, content, is_error: bool, extra: dict | None = None) -> None:
    emit(
        {
            "type": "user",
            "parent_tool_use_id": None,
            "session_id": session_id,
            "message": {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": tool_id, "is_error": is_error, "content": content}],
            },
            **(extra or {}),
        }
    )


def ran(tool_id: str, tool: dict, decision: dict) -> None:
    """A tool that ran: an MCP tool's own content (with the real CLI's top-level copy), else `ran: <input>`."""
    if "result" in tool:
        tool_result(
            tool_id,
            tool["result"],
            False,
            {"tool_use_result": tool["result"], "tool_result_meta": [{"id": tool_id, "permission_decision": decision}]},
        )
    else:
        tool_result(tool_id, f"ran: {json.dumps(tool['input'])}", False)


def denied(tool: dict, tool_id: str, reason_type: str, reason: str, message: str) -> None:
    emit(
        {
            "type": "system",
            "subtype": "permission_denied",
            "tool_name": tool["name"],
            "tool_use_id": tool_id,
            "decision_reason_type": reason_type,
            "decision_reason": reason,
            "message": message,
            "session_id": session_id,
        }
    )
    tool_result(tool_id, message, True)


def run_approvals(prompt: str, tools: list[dict], stagger: float) -> list[dict] | None:
    """One assistant message with every tool call, then each handled as the launch says. Returns the answers, or
    None when an interrupt ended the turn (its result already sent)."""
    emit(
        {
            "type": "assistant",
            "parent_tool_use_id": None,
            "session_id": session_id,
            "message": {"content": [{"type": "text", "text": f"I will now run it. {prompt}"}]},
        }
    )
    ids = [f"toolu_{uuid.uuid4().hex[:20]}" for _ in tools]
    emit(
        {
            "type": "assistant",
            "parent_tool_use_id": None,
            "session_id": session_id,
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "id": tool_id,
                        "name": t["name"],
                        "input": t["input"],
                        "caller": {"type": "direct"},
                    }
                    for tool_id, t in zip(ids, tools, strict=False)
                ]
            },
        }
    )
    mode_now = state["permission_mode"]
    asked: list[tuple[str, dict, str]] = []
    for tool_id, tool in zip(ids, tools, strict=False):
        if tool.get("blocked") and mode_now == "auto" and (tool["n"] <= 2 or not HOST_PROMPTS):
            reason = "The server-side auto mode classifier judged this action dangerous (it gave no explanation)"
            denied(
                tool,
                tool_id,
                "classifier",
                reason,
                f"Permission for this action was denied by the Claude Code auto mode classifier. Reason: {reason}.",
            )
            continue
        runs = not tool.get("blocked") and (
            remembered(tool["name"], tool["input"]) or mode_now in ("bypassPermissions", "auto")
        )
        if runs:
            ran(tool_id, tool, {"decision": "accept", "source": "config", "reason_type": "rule"})
            continue
        if not HOST_PROMPTS:
            denied(
                tool,
                tool_id,
                "asyncAgent",
                "no approval surface in this session; permission request denied automatically",
                "Permission for this tool use was denied. It requires approval, and this session "
                "has no approval surface.",
            )
            continue
        request_id = str(uuid.uuid4())
        request = {
            "subtype": "can_use_tool",
            "tool_name": tool["name"],
            "display_name": tool["extra"].get("display_name", tool["name"]),
            "input": tool["input"],
            **{k: v for k, v in tool["extra"].items() if k != "display_name"},
            "tool_use_id": tool_id,
        }
        with approvals_lock:
            approvals[request_id] = {"request": request, "event": threading.Event(), "response": None}
        if asked and stagger:
            if interrupted.wait(stagger):
                break
        emit({"type": "control_request", "request_id": request_id, "request": request})
        asked.append((request_id, tool, tool_id))
    answers = []
    for request_id, tool, tool_id in asked:
        pending = approvals[request_id]
        while not pending["event"].wait(0.05):
            if interrupted.is_set():
                result("", subtype="error_during_execution", is_error=True)
                return None
        body = pending["response"]
        answers.append({"tool": tool["name"], "request_id": request_id, "response": body})
        if body["behavior"] == "allow":
            ran(tool_id, tool, {"decision": "accept", "source": "user"})
        else:
            tool_result(tool_id, body["message"], True)
    if interrupted.is_set() or (any(a["response"]["behavior"] == "deny" for a in answers) and interrupted.wait(0.5)):
        result("", subtype="error_during_execution", is_error=True)
        return None
    return answers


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
            with out_lock:  # `result` clears `running` while holding it, before the hub can read the result
                overlapping = running.is_set()
            if overlapping:
                log("overlap")  # the real CLI folds it into the running turn; the hub must never send one
            user_lines.put(message)
        elif kind == "control_response":
            answered(message.get("response") or {})
        else:
            fail(f"Error: unexpected input line type {kind!r}")
    log("stdin_closed")
    user_lines.put(None)


def _logged_user(message: dict) -> dict:
    """A user line without base64 data (images can be megabytes)."""
    content = message["message"].get("content")
    if isinstance(content, list):
        content = [
            {k: v for k, v in b.items() if k != "source"}
            | ({"source": {"media_type": b["source"].get("media_type")}} if isinstance(b.get("source"), dict) else {})
            for b in content
        ]
    return {"type": "user", "message": {"role": message["message"].get("role"), "content": content}}


# --- Turns -------------------------------------------------------------------------------------------------------
def init_line() -> None:
    emit(
        {
            "type": "system",
            "subtype": "init",
            "session_id": session_id,
            "model": state["model"],
            "permissionMode": state["permission_mode"],
            "cwd": os.getcwd(),
            "additional_directories": state["additional_directories"],
            "skills": ["fake-skill", *state["skills"]],
            "slash_commands": [
                "fake-skill",
                *state["skills"],
                "compact",
                "context",
                "usage",
                "code-review",
                "clear",
                "model",
                "doctor",
                "__internal",
            ],
            "terminal_slash_commands": ["doctor"],
            "mcp_servers": (
                mcp_samples.CLAUDE_INIT_SERVERS_PROBE if MCP_PROBE else [{"name": "fake-mcp", "status": "connected"}]
            ),
            "tools": ["Read", "Skill", "Bash", *(mcp_samples.CLAUDE_INIT_TOOLS_PROBE if MCP_PROBE else [])],
        }
    )


TURN_COST = 0.001
TURN_USAGE = {
    "input_tokens": 3,
    "cache_creation_input_tokens": 1000,
    "cache_read_input_tokens": 9000,
    "output_tokens": 20,
}


def result(text: str, subtype: str = "success", is_error: bool = False, **extra) -> None:
    cost["total"] += TURN_COST
    # The turn is over once its `result` is out, as for the real CLI. `running` is cleared while `out_lock` is still
    # held: the hub may answer the result with the next user line at once, and the stdin reader checks `running`
    # under the same lock, so that line isn't counted as an overlap, while a line sent before the result still is.
    event = {
        "type": "result",
        "subtype": subtype,
        "is_error": is_error,
        "result": text,
        "num_turns": 1,
        "session_id": session_id,
        "total_cost_usd": round(cost["total"], 6),
        "usage": dict(TURN_USAGE),
        "model_usage_since_last_result": {state["model"]: {"costUSD": TURN_COST}},
        **extra,
    }
    with out_lock:
        sys.stdout.write(json.dumps(event) + "\n")
        sys.stdout.flush()
        running.clear()
    log("send", msg=event)


def echo_text(prompt: str, blocks: list[dict], approvals_given: list[dict] | None = None) -> str:
    settings = {k: state[k] for k in ("model", "effort", "additional_directories", "permission_mode", "skills")}
    extra = {"approvals": approvals_given} if approvals_given is not None else {}
    return json.dumps(
        {
            "args": args,
            "prompt": prompt,
            "cwd": os.getcwd(),
            "blocks": blocks,
            "settings": settings,
            "pid": PID,
            "turn": turns["n"],
            **extra,
        }
    )


def tool_use(tool_id: str, command: str, background: bool = False) -> None:
    emit(
        {
            "type": "assistant",
            "parent_tool_use_id": None,
            "session_id": session_id,
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "id": tool_id,
                        "name": "Bash",
                        "input": {"command": command, "run_in_background": background}
                        if background
                        else {"command": command},
                    }
                ]
            },
        }
    )


def interrupted_end(tool_id: str, task_id: str) -> None:
    """What the real CLI prints when an interrupt stops a running command (probe check 2)."""
    emit(
        {
            "type": "system",
            "subtype": "task_notification",
            "task_id": task_id,
            "tool_use_id": tool_id,
            "status": "stopped",
            "output_file": "",
            "summary": "fake command",
            "session_id": session_id,
        }
    )
    emit(
        {
            "type": "user",
            "parent_tool_use_id": None,
            "session_id": session_id,
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": tool_id,
                        "is_error": True,
                        "content": "The user doesn't want to proceed with this tool use. The tool use was rejected.",
                    }
                ],
            },
            "tool_use_result": "User rejected tool use",
        }
    )
    emit(
        {
            "type": "user",
            "parent_tool_use_id": None,
            "session_id": session_id,
            "message": {
                "role": "user",
                "content": [{"type": "text", "text": "[Request interrupted by user for tool use]"}],
            },
        }
    )
    result(
        "",
        subtype="error_during_execution",
        is_error=True,
        terminal_reason="aborted_tools",
        errors=["[ede_diagnostic] result_type=user last_content_type=n/a stop_reason=tool_use"],
    )


def background_done(child: subprocess.Popen, tool_id: str, task_id: str, ask: int = 0) -> None:
    child.wait()
    if child.returncode != 0:  # killed with the process
        return
    emit(
        {
            "type": "system",
            "subtype": "task_updated",
            "task_id": task_id,
            "patch": {"status": "completed"},
            "session_id": session_id,
        }
    )
    emit(
        {
            "type": "system",
            "subtype": "task_notification",
            "task_id": task_id,
            "tool_use_id": tool_id,
            "status": "completed",
            "output_file": "",
            "session_id": session_id,
            "summary": f'Background command "fake {task_id}" completed (exit code 0)',
        }
    )
    emit({"type": "system", "subtype": "background_tasks_changed", "tasks": [], "session_id": session_id})
    with turn_lock:  # the unprompted turn the real CLI starts on its own (probe: open item 1)
        running.set()
        try:
            interrupted.clear()
            init_line()
            if UNPROMPTED_DELAY and interrupted.wait(UNPROMPTED_DELAY):  # a long turn, ended by an interrupt
                result("", subtype="error_during_execution", is_error=True, origin={"kind": "task-notification"})
                return
            if (
                ask
                and run_approvals("Following up on the background task.", ask_tools("bash", ask, os.getcwd()), 0.0)
                is None
            ):
                return  # interrupted
            text = f"The background task {task_id} finished."
            emit(
                {
                    "type": "assistant",
                    "parent_tool_use_id": None,
                    "session_id": session_id,
                    "message": {"content": [{"type": "text", "text": text}]},
                }
            )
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
        blocks.append(
            {
                "type": b["type"],
                "media_type": source.get("media_type"),
                "bytes": len(base64.b64decode(source["data"])) if source.get("data") else None,
            }
        )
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
        emit(
            {
                "type": "assistant",
                "parent_tool_use_id": None,
                "message": {"content": [{"type": "text", "text": "y" * int(number * 1024)}]},
            }
        )
    if directive == "die":  # the process goes away right after this turn's result, before the hub's next message
        threading.Timer(0.3, lambda: (kill_children(), log("exit", code=0), os._exit(0))).start()
    if directive == "crash":
        emit(
            {
                "type": "assistant",
                "parent_tool_use_id": None,
                "message": {"content": [{"type": "text", "text": "Working on it"}]},
            }
        )
        print("boom", file=sys.stderr, flush=True)
        kill_children()
        log("exit", code=2)
        os._exit(2)
    if directive in ("hang", "wedge"):
        tool_id, task_id = f"toolu_{uuid.uuid4().hex[:12]}", uuid.uuid4().hex[:9]
        tool_use(tool_id, "ping -n 600 127.0.0.1")
        emit(
            {
                "type": "system",
                "subtype": "task_started",
                "task_id": task_id,
                "tool_use_id": tool_id,
                "description": "fake command",
                "is_backgrounded": False,
                "task_type": "local_bash",
                "session_id": session_id,
            }
        )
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
        emit(
            {
                "type": "system",
                "subtype": "background_tasks_changed",
                "session_id": session_id,
                "tasks": [{"task_id": task_id, "task_type": "local_bash", "description": "fake"}],
            }
        )
        emit(
            {
                "type": "system",
                "subtype": "task_started",
                "task_id": task_id,
                "tool_use_id": tool_id,
                "description": "fake background command",
                "is_backgrounded": True,
                "task_type": "local_bash",
                "session_id": session_id,
            }
        )
        emit(
            {
                "type": "user",
                "parent_tool_use_id": None,
                "session_id": session_id,
                "message": {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": tool_id,
                            "is_error": False,
                            "content": f"Command running in background with ID: {task_id}.",
                        }
                    ],
                },
            }
        )
        threading.Thread(
            target=background_done,
            args=(
                child,
                tool_id,
                task_id,
                int((re.search(r"!ask-unprompted(?:\s+(\d+))?", prompt) or [0, 0])[1] or 1)
                if "!ask-unprompted" in prompt
                else 0,
            ),
            daemon=True,
        ).start()

    if mode == "badmodel":  # the plan can't use the model asked for, as Claude Code words it
        result(
            "There's an issue with the selected model (x). It may not exist or you may not have access to it. "
            "Run --model to pick a different model.",
            is_error=True,
        )
        return
    if mode == "limit":
        emit(
            {
                "type": "rate_limit_event",
                "rate_limit_info": {"status": "rejected", "rateLimitType": "five_hour", "resetsAt": 4102444800},
            }
        )
        result("You've hit your limit", is_error=True)
        return
    if prompt.startswith("/compact"):  # as Claude Code 2.1.323 reports a compaction
        emit({"type": "system", "subtype": "status", "status": "compacting", "session_id": session_id})
        emit(
            {
                "type": "system",
                "subtype": "compact_boundary",
                "session_id": session_id,
                "compact_metadata": {"trigger": "manual", "pre_tokens": 28812, "post_tokens": 7124},
            }
        )
        result("")
        return
    approvals_given = None
    ask = re.search(r"!ask\s+(bash|web|mcp|folder|ps|psstar|gitc)\b(?:\s+(\d+))?", prompt)
    block = re.search(r"!block\s+(\d+)", prompt)
    mcp = re.findall(r"!mcp\s+(\S+)\s+([A-Za-z0-9_.-]+)(?:[ \t]+image=([a-z0-9_,]+))?", prompt)
    if ask or block or mcp:
        stagger = re.search(r"!stagger\s+(\d+(?:\.\d+)?)", prompt)
        if mcp:
            tools = mcp_tools(mcp)
            tool_search(tools)
        else:
            tools = block_tools(int(block[1])) if block else ask_tools(ask[1], int(ask[2] or 1), os.getcwd())
        approvals_given = run_approvals(prompt, tools, float(stagger[1]) if stagger else 0.0)
        if approvals_given is None:
            return  # interrupted
    emit(
        {
            "type": "assistant",
            "message": {"content": [{"type": "text", "text": f"echo: {prompt}"}]},
            "parent_tool_use_id": None,
        }
    )
    text = echo_text(prompt, blocks, approvals_given)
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
