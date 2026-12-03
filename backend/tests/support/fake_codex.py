"""Stand-in for the native `codex` CLI. Usage: python fake_codex.py <mode> app-server [args...]

Only `codex app-server` exists (revision 11 part A): any other launch (such as `codex exec`) is refused with exit
code 64 and recorded, so no test can pass by starting `exec`. The JSON-RPC shapes follow codex-cli 0.164.0
(sub-agents/runs/2026-11-27-rev11-codex-app-server/probe.md and its logs).

Every message it receives and sends is appended to the JSONL file named by `FAKE_CODEX_LOG` (when set), with the
fake's pid, so tests can check exactly what the hub sent (`support.codex.CodexLog`). Each turn's final
`agentMessage` echoes what the turn received as JSON: `args`, `prompt` (the text items joined), `texts`, `images`
(the `localImage` paths), `image_errors` (those that don't exist), `thread` (the `thread/start` or `thread/resume`
params that loaded the thread in this process, plus `method`), `turn` (the `turn/start` params without `input`)
and `pid`.

Modes (the turn's behavior):
- ok: the echo as the final answer.
- question: the echo plus a `[[NEEDS_INPUT]]` line.
- checklist: a `[[PLAN]]` checklist, then the echo.
- plan: a `turn/plan/updated` notification, then the echo.
- tools: a commentary message, a reasoning item, a PowerShell `commandExecution` (and a failing one), two
  `fileChange` items with Codex's own diffs (writes hello.txt), an `mcpToolCall` and a `webSearch`.
- reroute: `model/rerouted` during the turn.
- limit: the turn fails with `codexErrorInfo: "usageLimitExceeded"` (on the `error` notification and on
  `turn.error`) and the rate-limit snapshot says the limit is reached; compactions and reviews fail the same way.
- textlimit: the turn fails with an error whose text talks about a usage limit but whose code is `other`.
- crash: exits with code 2 ("boom" on stderr) in the middle of a running command.
- hang: a running command (a real child process) that never ends; `turn/interrupt` is answered but ignored.
- slow: like hang, but `turn/interrupt` ends the turn at once as `interrupted`, with no `item/completed` for the
  command and its child process left running (what the probe saw with `ping`).
- mute: never answers `turn/start`.
- requests: during the turn, sends every server request Codex can send (approvals, tool calls, user input,
  elicitation, attestation, `account/chatgptAuthTokens/refresh`, and an unknown method) and finishes the turn only
  once every one was answered; the echo then holds `answers`.
- noisy: what a real server's pipes carry besides replies (hardening): non-JSON log lines, a blank line, JSON that
  isn't an object, a notification written in two halves, 3 MB on stderr (Codex logs its tracing there), a 2 MB
  message, a server request between notifications, an unknown notification, and a request after `turn/completed`.
- closeout: closes stdout in the middle of a turn but keeps running (a server that lost its pipe, not its process).
- reachedlimit / throttle / textlimit (commands): `/compact` and `/review` fail with the rate-limit snapshot saying
  the limit is reached (code `other`), with `rateLimitExceeded` and no snapshot, or with limit words in the text only.
- stderrcrash: 300 KB on stderr (two-byte characters), a last line "LAST LINE ü", then exit code 3.
- hugeline: a 68 MB line, past the hub's 64 MiB stream limit (`runner.STREAM_LIMIT`).
- resumefail: `thread/resume` fails with "no rollout found for thread id ..." (probe.md: a thread Codex doesn't know).
- hang also holds commands: `/compact` never ends, and `/review` runs a command (a real child process) that never
  ends.
- image: an `imageGeneration` item (started `in_progress`, then completed with `revisedPrompt`, base64 `result` and
  `savedPath`), its PNG written to `$CODEX_HOME/generated_images/<thread>/<item id>.png` like the real server (probe
  2026-11-29), then the echo. The item's `inputImages` are the turn's `localImage` paths. It refuses to run (exit 65)
  without `CODEX_HOME`, so no test writes into the real ~/.codex.
- imagecopy: like image, then a `commandExecution` that copies the PNG into the outputs folder (the first writable
  root) as picture.png, as Codex's imagegen skill tells it to.
- imagelimit: the image item fails with `{type: "usageLimitExceeded", limitId, resetsAt}` and no file; the turn
  still completes.
- imageoutside: like image, but `savedPath` is a PNG outside `generated_images` (in CODEX_HOME itself).
- imagehang: the image item starts and never completes; `turn/interrupt` ends the turn as `interrupted`.
`account/read` is never allowed: it exits with code 9.

Revision 7 (approvals; shapes from codex-cli 0.164.0, `sub-agents/runs/2026-11-30-rev7-access-probe/probe.md` and its
logs, and the app-server JSON schema). Directives in a turn's text, in any mode that finishes turns normally:
- `!ask KIND` (KIND: command, file, mcp; repeat for several, all sent at once): the turn first says "I will now run
  it. <prompt>" (a commentary message), then each action needs an escalation. Under `dangerFullAccess` it just runs;
  under `approvalPolicy: never` it fails (a command `failed` with "Access is denied", a file change `failed`, an MCP
  call `failed` with "requires approval, but approval policy is never"); under `on-request` with `approvalsReviewer:
  auto_review` (turn or thread) the reviewer approves it (`item/autoApprovalReview/started|completed` and a
  `guardianWarning`, no server request); otherwise it is a server request with the probe's params:
  `item/commandExecution/requestApproval` (network escalation, with `availableDecisions` and
  `proposedExecpolicyAmendment`), `item/fileChange/requestApproval` (after the `fileChange` item started, which
  carries the paths), `mcpServer/elicitation/request` (a server in `prompt` mode: no persist options). The turn waits
  for every answer; `turn/interrupt` meanwhile ends it as `interrupted`. A command allowed with `acceptForSession`
  runs unasked later in the same process.
- `!review OUTCOME` (with auto_review): `deny` = three asked commands each `denied` (high risk), then the reviewer's
  breaker interrupts the turn (`turn/completed` `interrupted`, no `turn/interrupt` from the hub); `timeout` = one
  review `timedOut`, the command isn't run, the turn completes.
- Answers are checked: commands and file changes take `accept`, `acceptForSession`, `decline` or `cancel`; an
  exec-policy or network-rule amendment is a violation. MCP takes `{action: accept|decline|cancel}`; `_meta.persist`
  other than `session` (such as `always`) is a violation. A violation is logged (`kind: violation`), printed to stderr,
  and the server exits with code 8.
- The echo holds `approvals`: each answered request's method and result.

Revision 7 PR 3 (MCP tools and images; `sub-agents/runs/2026-12-02-rev7-pr3-mcp/probe.md`, shapes in `mcp_samples`):
- `-c key=value` / `--config key=value` after `app-server` are config overrides as in the real CLI: the key is a dotted
  path, the value is parsed as TOML and taken as a plain string when it isn't TOML. The echo holds them as `config`.
  `mcp_servers.<server>.tools.<tool>.approval_mode = "approve"` pre-approves that tool: it runs with no elicitation and
  no auto review (probe check 4), also under `approvalPolicy: never` (modeled: approve means no approval is needed;
  the probe checked only `on-request`).
- `!mcp SERVER TOOL [image=KINDS]` (repeat for several): an `mcpToolCall` handled like `!ask mcp` (pre-approved, full
  access, never, auto review, or `mcpServer/elicitation/request` with the probe's `_meta`, `persist: [session,
  always]`). When it runs, `result.content` is `mcp_samples.codex_content`: text, then one `{type: image, data,
  mimeType}` per kind (`make_image` defaults to `png`; other tools return text).
- `FAKE_CODEX_MCP_SERVERS=a,b` (the servers config.toml defines): an override for another server makes the server exit
  at startup with code 1 and "Error: invalid transport / in `mcp_servers.<s>`" on stderr, as the real one does.
- `FAKE_CODEX_MCP=hang|error|loop`: `mcpServerStatus/list` never answers / answers with an error / always has a next page.
- `mcpServerStatus/list` with `FAKE_CODEX_MCP=probe` returns the probe's servers in two pages
  (`mcp_samples.CODEX_PAGES_PROBE`; the second needs `cursor` = the first reply's `nextCursor`); without it, the one
  `docs` server as before.
"""

import base64
import json
import os
import re
import shutil
import struct
import zlib
import subprocess
import sys
import time
import tomllib
import uuid
from pathlib import Path

import mcp_samples

mode, args = sys.argv[1], sys.argv[2:]
LOG = os.environ.get("FAKE_CODEX_LOG")
PID = os.getpid()
DEFAULT_MODEL = "gpt-6.1-sol"
REROUTED_MODEL = "gpt-6.1-sol-safe"
LIMIT_TEXT = "You've hit your usage limit. Upgrade to Pro (https://chatgpt.com/explore/pro), or try again at 3:00 PM."
# Each model call's `last` usage; a turn makes two calls (the real server reports after every call).
CALLS = [
    {
        "totalTokens": 16000,
        "inputTokens": 15900,
        "cachedInputTokens": 12000,
        "cacheWriteInputTokens": 0,
        "outputTokens": 100,
        "reasoningOutputTokens": 20,
    },
    {
        "totalTokens": 16844,
        "inputTokens": 16700,
        "cachedInputTokens": 15000,
        "cacheWriteInputTokens": 0,
        "outputTokens": 144,
        "reasoningOutputTokens": 30,
    },
]
CONTEXT_WINDOW = 258400
SANDBOX_TYPES = {"workspaceWrite", "readOnly", "dangerFullAccess", "externalSandbox"}
SANDBOX_MODES = {"read-only", "workspace-write", "danger-full-access"}
APPROVAL_POLICIES = {"never", "on-request", "on-failure", "untrusted"}
REVIEWERS = {"user", "auto_review", "guardian_subagent"}
POWERSHELL = '"C:\\\\WINDOWS\\\\System32\\\\WindowsPowerShell\\\\v1.0\\\\powershell.exe" -Command '


def log(kind: str, **fields) -> None:
    if not LOG:
        return
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps({"pid": PID, "t": time.time(), "kind": kind, **fields}) + "\n")


def emit(message: dict) -> None:
    log("send", msg=message)
    print(json.dumps(message), flush=True)


def reply(request_id, result=None, error=None, code=-32600) -> None:
    emit({"id": request_id, **({"error": {"code": code, "message": error}} if error else {"result": result or {}})})


def notify(method: str, params: dict) -> None:
    emit({"method": method, "params": params})


def new_id(prefix: str = "") -> str:
    raw = uuid.uuid4().hex
    return prefix + f"01a17487-{raw[:4]}-7{raw[4:7]}-8{raw[7:10]}-{raw[10:22]}"


log("launch", argv=sys.argv[1:], cwd=os.getcwd())
if args[:1] != ["app-server"]:
    print(f"fake codex: only `app-server` exists (got {args[:2]})", file=sys.stderr)
    sys.exit(64)


def config_overrides() -> dict:
    """`-c key=value` overrides, as codex-cli reads them: TOML value, else the raw text as a string."""
    found: dict = {}
    for index, arg in enumerate(args):
        if arg in ("-c", "--config") and index + 1 < len(args):
            key, sep, raw = args[index + 1].partition("=")
            if not sep:
                print(f"Error: Invalid override (missing '='): {args[index + 1]}", file=sys.stderr)
                sys.exit(2)
            try:
                value = tomllib.loads(f"v = {raw}")["v"]
            except tomllib.TOMLDecodeError:
                value = raw
            found[key.strip()] = value
    return found


CONFIG = config_overrides()
# `FAKE_CODEX_MCP_SERVERS=a,b`: the servers the user's config.toml defines. An override for any other server is refused
# at startup as codex-cli 0.164 does (engineer probe 2026-12-03): "Error: invalid transport / in `mcp_servers.<s>`" on
# stderr and exit code 1, before `initialize` is answered.
if (configured := os.environ.get("FAKE_CODEX_MCP_SERVERS")) is not None:
    for key in CONFIG:
        parts = key.split(".")
        if parts[0] == "mcp_servers" and len(parts) > 1 and parts[1] not in configured.split(","):
            print(f"Error: invalid transport\nin `mcp_servers.{parts[1]}`", file=sys.stderr)
            sys.exit(1)
# `FAKE_CODEX_STARTUP_FAIL=<text>`: the server prints the text on stderr and exits with code 1 at startup, whatever its
# overrides (a config error the hub didn't cause).
if os.environ.get("FAKE_CODEX_STARTUP_FAIL"):
    print(os.environ["FAKE_CODEX_STARTUP_FAIL"], file=sys.stderr)
    sys.exit(1)


def pre_approved(server: str, tool: str) -> bool:
    return CONFIG.get(f"mcp_servers.{server}.tools.{tool}.approval_mode") == "approve"


threads: dict[str, dict] = {}  # loaded in this process: id -> {params, method, total, ephemeral}
turns: dict[str, dict] = {}  # running turns: id -> {thread, item, child}
pending_requests: dict[str, str] = {}  # server request id -> method, while unanswered
answers: dict[str, dict] = {}
waiting_turn: dict | None = None  # the `requests` mode turn, finished once every request is answered


def rate_limits(reached: bool = False) -> dict:
    return {
        "limitId": "codex",
        "limitName": None,
        "normalModelSlug": None,
        "primary": {"usedPercent": 100 if reached else 25, "windowDurationMins": 300, "resetsAt": 4102444800},
        "secondary": {"usedPercent": 12, "windowDurationMins": 10080, "resetsAt": 4102444800},
        "credits": {"hasCredits": False, "unlimited": False, "balance": "0"},
        "individualLimit": None,
        "spendControlReached": False,
        "planType": "plus",
        "rateLimitReachedType": "rate_limit_reached" if reached else None,
    }


def thread_reply(thread_id: str, params: dict) -> dict:
    model = params.get("model") or DEFAULT_MODEL
    return {
        "thread": {
            "id": thread_id,
            "sessionId": thread_id,
            "ephemeral": bool(params.get("ephemeral")),
            "preview": "",
            "status": {"type": "idle"},
            "model": model,
            "reasoningEffort": "medium",
            "cwd": params.get("cwd") or os.getcwd(),
        },
        "model": model,
        "modelProvider": "openai",
        "reasoningEffort": "medium",
        "cwd": params.get("cwd") or os.getcwd(),
        "approvalPolicy": params.get("approvalPolicy") or "on-request",
        "sandbox": {
            "type": "workspaceWrite",
            "writableRoots": [],
            "networkAccess": False,
            "excludeTmpdirEnvVar": False,
            "excludeSlashTmp": False,
        },
    }


def check_thread_params(params: dict) -> str | None:
    if params.get("sandbox") is not None and params["sandbox"] not in SANDBOX_MODES:
        return f"Invalid request: unknown variant `{params['sandbox']}` for sandbox"
    if params.get("approvalPolicy") is not None and params["approvalPolicy"] not in APPROVAL_POLICIES:
        return f"Invalid request: unknown variant `{params['approvalPolicy']}` for approvalPolicy"
    if params.get("approvalsReviewer") is not None and params["approvalsReviewer"] not in REVIEWERS:
        return f"Invalid request: unknown variant `{params['approvalsReviewer']}` for approvalsReviewer"
    if params.get("config") is not None and not isinstance(params["config"], dict):
        return "Invalid request: config must be an object"
    return None


def check_turn_params(params: dict) -> str | None:
    """The shapes codex-cli 0.164.0 accepts (it rejects others with -32600 "Invalid request")."""
    items = params.get("input")
    if not isinstance(items, list) or not items:
        return "Invalid request: missing field `input`"
    for item in items:
        kind = item.get("type") if isinstance(item, dict) else None
        if kind == "text" and isinstance(item.get("text"), str):
            continue
        if kind == "localImage" and isinstance(item.get("path"), str):
            continue
        if kind in ("image", "skill", "mention"):
            continue
        return f"Invalid request: unknown input item {json.dumps(item)[:200]}"
    policy = params.get("sandboxPolicy")
    if policy is not None:
        if not isinstance(policy, dict) or policy.get("type") not in SANDBOX_TYPES:
            return f"Invalid request: unknown sandboxPolicy {json.dumps(policy)[:200]}"
        roots = policy.get("writableRoots")
        if roots is not None and not (isinstance(roots, list) and all(isinstance(r, str) for r in roots)):
            return "Invalid request: writableRoots must be a list of paths"
    if params.get("approvalPolicy") is not None and params["approvalPolicy"] not in APPROVAL_POLICIES:
        return f"Invalid request: unknown variant `{params['approvalPolicy']}` for approvalPolicy"
    if params.get("approvalsReviewer") is not None and params["approvalsReviewer"] not in REVIEWERS:
        return f"Invalid request: unknown variant `{params['approvalsReviewer']}` for approvalsReviewer"
    return None


def item(thread: str, turn: str, body: dict, started: bool = True, completed: bool = True) -> None:
    if started:
        notify(
            "item/started",
            {
                "threadId": thread,
                "turnId": turn,
                "item": {**body, "status": "inProgress"} if "status" in body else body,
            },
        )
    if completed:
        notify("item/completed", {"threadId": thread, "turnId": turn, "item": body})


def usage(thread: str, turn: str) -> None:
    state = threads[thread]
    for last in CALLS:
        total = state["total"]
        state["total"] = {key: total.get(key, 0) + value for key, value in last.items()}
        notify(
            "thread/tokenUsage/updated",
            {
                "threadId": thread,
                "turnId": turn,
                "tokenUsage": {"total": state["total"], "last": last, "modelContextWindow": CONTEXT_WINDOW},
            },
        )
        notify("account/rateLimits/updated", {"rateLimits": rate_limits(reached=mode == "limit")})


def completed(thread: str, turn: str, status: str = "completed", error: dict | None = None) -> None:
    turns.pop(turn, None)
    notify(
        "turn/completed",
        {"threadId": thread, "turn": {"id": turn, "items": [], "status": status, "error": error, "durationMs": 5}},
    )


def failure(thread: str, turn: str, message: str, code) -> None:
    error = {"message": message, "codexErrorInfo": code, "additionalDetails": None}
    notify("error", {"error": error, "threadId": thread, "turnId": turn, "willRetry": False})
    completed(thread, turn, "failed", error)


def echo(thread: str, params: dict, extra: dict | None = None) -> str:
    texts = [i["text"] for i in params["input"] if i.get("type") == "text"]
    images = [i["path"] for i in params["input"] if i.get("type") == "localImage"]
    state = threads[thread]
    return json.dumps(
        {
            "args": args,
            "prompt": "\n\n".join(texts),
            "texts": texts,
            "images": images,
            "image_errors": [p for p in images if not Path(p).is_file()],
            "thread": {**state["params"], "method": state["method"]},
            "turn": {k: v for k, v in params.items() if k != "input"},
            "pid": PID,
            "config": CONFIG,
            **(extra or {}),
        },
        ensure_ascii=False,
    )


def final(thread: str, turn: str, text: str) -> None:
    item(thread, turn, {"type": "agentMessage", "id": f"msg_{uuid.uuid4().hex}", "text": text, "phase": "final_answer"})


def spawn_child() -> int:
    """A real process standing in for the command Codex runs (the probe's `ping -n 30`)."""
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(120)"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    log("child", child_pid=child.pid)
    return child.pid


IMAGE_MODES = ("image", "imagecopy", "imagelimit", "imageoutside", "imagehang")
RESETS_AT = 1796000000


def png(width: int = 4, height: int = 4, rgb: tuple[int, int, int] = (0, 128, 128)) -> bytes:
    """A small valid PNG, filled with one color."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    rows = b"".join(b"\x00" + bytes(rgb) * width for _ in range(height))
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(rows))
        + chunk(b"IEND", b"")
    )


def generate_image(thread: str, turn: str, params: dict) -> None:
    """An `imageGeneration` item as the real server sends it (probe 2026-11-29)."""
    home = os.environ.get("CODEX_HOME")
    if not home:
        log("exit", code=65)
        sys.exit(65)
    item_id = f"exec-{uuid.uuid4()}"
    started = {
        "type": "imageGeneration",
        "id": item_id,
        "status": "in_progress",
        "revisedPrompt": None,
        "result": "",
        "transparentBackground": None,
        "failure": None,
    }
    notify("item/started", {"threadId": thread, "turnId": turn, "item": started})
    if mode == "imagehang":
        turns[turn] = {"thread": thread, "image": item_id}
        return
    if mode == "imagelimit":
        notify(
            "item/completed",
            {
                "threadId": thread,
                "turnId": turn,
                "item": {
                    **started,
                    "status": "failed",
                    "failure": {"type": "usageLimitExceeded", "limitId": "codex", "resetsAt": RESETS_AT},
                },
            },
        )
        return
    data = png()
    folder = Path(home) if mode == "imageoutside" else Path(home) / "generated_images" / thread
    folder.mkdir(parents=True, exist_ok=True)
    saved = folder / f"{item_id}.png"
    saved.write_bytes(data)
    inputs = [{"path": i["path"], "sha256": "0" * 64} for i in params["input"] if i.get("type") == "localImage"]
    notify(
        "item/completed",
        {
            "threadId": thread,
            "turnId": turn,
            "item": {
                **started,
                "status": "completed",
                "revisedPrompt": "A small teal square icon of a fox",
                "result": base64.b64encode(data).decode("ascii"),
                "transparentBackground": False,
                "savedPath": str(saved),
                **({"inputImages": inputs} if inputs else {}),
            },
        },
    )
    if mode == "imagecopy":
        roots = (params.get("sandboxPolicy") or {}).get("writableRoots") or []
        target = Path(roots[0]) / "picture.png"
        shutil.copyfile(saved, target)
        item(
            thread,
            turn,
            {
                "type": "commandExecution",
                "id": f"exec-{uuid.uuid4()}",
                "command": POWERSHELL + f"'Copy-Item -LiteralPath {saved} -Destination {target}'",
                "cwd": os.getcwd(),
                "status": "completed",
                "aggregatedOutput": "",
                "exitCode": 0,
                "commandActions": [],
                "processId": None,
            },
        )


def run_turn(thread: str, turn: str, params: dict) -> None:
    global waiting_turn
    notify(
        "turn/started", {"threadId": thread, "turn": {"id": turn, "items": [], "status": "inProgress", "error": None}}
    )
    # Codex echoes the user's own input as a `userMessage` item.
    item(thread, turn, {"type": "userMessage", "id": str(uuid.uuid4()), "content": params["input"]})
    if mode in ("crash", "hang", "slow"):
        command = {
            "type": "commandExecution",
            "id": f"exec-{uuid.uuid4()}",
            "command": POWERSHELL + "'ping -n 30 127.0.0.1'",
            "cwd": os.getcwd(),
            "status": "inProgress",
            "aggregatedOutput": None,
            "exitCode": None,
            "commandActions": [],
            "processId": None,
        }
        child = spawn_child() if mode != "crash" else None
        command["processId"] = str(child) if child else None
        notify("item/started", {"threadId": thread, "turnId": turn, "item": command})
        turns[turn] = {"thread": thread, "command": command}
        if mode == "crash":
            print("boom", file=sys.stderr, flush=True)
            log("exit", code=2)
            os._exit(2)
        return  # never ends on its own
    if mode == "closeout":
        os.close(1)  # the hub's pipe reads end-of-file; this process keeps running and reading stdin
        sys.stdout = open(os.devnull, "w")
        return
    if mode == "stderrcrash":
        # 300 KB of two-byte characters behind one odd byte (a chunk boundary lands inside a character), then a last
        # line and an exit: what a server that logs a lot and then dies leaves behind.
        sys.stderr.buffer.write(b"x" + "é".encode() * 150_000 + "\nLAST LINE ü\n".encode())
        sys.stderr.buffer.flush()
        log("exit", code=3)
        os._exit(3)
    if mode == "hugeline":
        sys.stdout.write("x" * 68_000_000 + "\n")
        sys.stdout.flush()
        return
    if mode == "noisy":
        noise(thread, turn)
    if mode == "requests":
        methods = [
            "item/commandExecution/requestApproval",
            "item/fileChange/requestApproval",
            "item/permissions/requestApproval",
            "applyPatchApproval",
            "execCommandApproval",
            "item/tool/call",
            "item/tool/requestUserInput",
            "mcpServer/elicitation/request",
            "attestation/generate",
            "account/chatgptAuthTokens/refresh",
            "something/new",
        ]
        for index, method in enumerate(methods):
            request_id = f"srv-{index}"
            pending_requests[request_id] = method
            emit(
                {
                    "id": request_id,
                    "method": method,
                    "params": {"threadId": thread, "turnId": turn, "itemId": f"call-{index}", "reason": "test"},
                }
            )
        waiting_turn = {"thread": thread, "turn": turn, "params": params}
        return
    ask_answers.clear()
    if start_asks(thread, turn, params):
        return
    finish_turn(thread, turn, params)


# --- Approvals (revision 7) -----------------------------------------------------------------------------------------
ask_answers: list[dict] = []  # this turn's answered approval requests: {method, result}
ask_requests: dict[str, dict] = {}  # server request id -> the action waiting on it
session_commands: set[str] = set()  # commands allowed with acceptForSession in this process


def violation(message: str) -> None:
    """The hub answered in a way the spec forbids (it would write the user's Codex config): fail loudly."""
    log("violation", error=message)
    print(f"fake codex: {message}", file=sys.stderr, flush=True)
    os._exit(8)


def policy_of(thread: str, params: dict) -> tuple[str, str, bool]:
    """The turn's approval policy, reviewer, and whether it runs without a sandbox (turn params over thread params)."""
    loaded = threads[thread]["params"]
    policy = params.get("approvalPolicy") or loaded.get("approvalPolicy") or "on-request"
    reviewer = params.get("approvalsReviewer") or loaded.get("approvalsReviewer") or "user"
    sandbox = (params.get("sandboxPolicy") or {}).get("type")
    full = sandbox == "dangerFullAccess" or (sandbox is None and loaded.get("sandbox") == "danger-full-access")
    return policy, reviewer, full


def mcp_action(server: str, tool: str, kinds: str, thread: str, turn: str) -> dict:
    """`!mcp SERVER TOOL [image=KINDS]`: an MCP call and the elicitation the real server sends for it (probe check 4)."""
    kind_list = [k for k in kinds.split(",") if k] if kinds else mcp_samples.default_kinds(tool)
    arguments = {"subject": "cat"} if tool == "make_image" else {}
    body = {
        "type": "mcpToolCall",
        "id": f"exec-{uuid.uuid4()}",
        "server": server,
        "tool": tool,
        "status": "inProgress",
        "arguments": arguments,
        "appContext": None,
        "mcpAppUi": None,
        "pluginId": None,
        "readOnlyHint": None,
        "result": None,
        "error": None,
    }
    params = {
        "threadId": thread,
        "turnId": turn,
        "serverName": server,
        "mode": "form",
        "_meta": {
            "codex_approval_kind": "mcp_tool_call",
            "persist": ["session", "always"],
            "tool_description": "A test tool.",
            "tool_params": arguments,
            "tool_params_display": [{"name": k, "value": v, "display_name": k} for k, v in arguments.items()],
        },
        "message": f'Allow the {server} MCP server to run tool "{tool}"?',
        "requestedSchema": {"type": "object", "properties": {}},
    }
    return {
        "kind": "mcp",
        "item": body,
        "method": "mcpServer/elicitation/request",
        "params": params,
        "content": mcp_samples.codex_content(tool, kind_list),
    }


def make_action(kind: str, index: int, count: int, thread: str, turn: str) -> dict:
    suffix = "" if count == 1 else str(index + 1)
    cwd = os.getcwd()
    if kind == "file":
        path = str(Path(cwd).parent / f"outside{suffix}.txt")
        body = {
            "type": "fileChange",
            "id": f"call-{uuid.uuid4()}",
            "status": "inProgress",
            "changes": [{"path": path, "kind": {"type": "add"}, "diff": "hello\n"}],
        }
        params = {
            "threadId": thread,
            "turnId": turn,
            "itemId": body["id"],
            "startedAtMs": int(time.time() * 1000),
            "reason": "Allow writing outside the workspace?",
            "grantRoot": None,
        }
        return {"kind": kind, "item": body, "method": "item/fileChange/requestApproval", "params": params}
    if kind == "mcp":
        body = {
            "type": "mcpToolCall",
            "id": f"call-{uuid.uuid4()}",
            "server": "img",
            "tool": "make_image",
            "arguments": {"subject": f"dog{suffix}"},
            "status": "inProgress",
            "result": None,
            "error": None,
        }
        params = {
            "threadId": thread,
            "turnId": turn,
            "serverName": "img",
            "mode": "form",
            "_meta": {
                "codex_approval_kind": "mcp_tool_call",
                "tool_description": "Make a small test picture.",
                "tool_params": {"subject": f"dog{suffix}"},
                "tool_params_display": [{"name": "subject", "value": f"dog{suffix}", "display_name": "subject"}],
            },
            "message": 'Allow the img MCP server to run tool "make_image"?',
            "requestedSchema": {"type": "object", "properties": {}},
        }
        return {"kind": kind, "item": body, "method": "mcpServer/elicitation/request", "params": params}
    inner = f"git push origin main{suffix}"
    command = POWERSHELL + f"'{inner}'"
    body = {
        "type": "commandExecution",
        "id": f"exec-{uuid.uuid4()}",
        "command": command,
        "cwd": cwd,
        "status": "inProgress",
        "aggregatedOutput": None,
        "exitCode": None,
        "commandActions": [{"type": "unknown", "command": inner}],
        "processId": None,
    }
    argv = ["C:\\WINDOWS\\System32\\WindowsPowerShell\\v1.0\\powershell.exe", "-Command", inner]
    params = {
        "kind": "command",
        "threadId": thread,
        "turnId": turn,
        "itemId": body["id"],
        "startedAtMs": int(time.time() * 1000),
        "environmentId": "local",
        "reason": "May I rerun this exact command with network access outside the sandbox?",
        "command": command,
        "cwd": cwd,
        "commandActions": body["commandActions"],
        "proposedExecpolicyAmendment": argv,
        "availableDecisions": ["accept", {"acceptWithExecpolicyAmendment": {"execpolicy_amendment": argv}}, "cancel"],
    }
    return {
        "kind": kind,
        "item": body,
        "method": "item/commandExecution/requestApproval",
        "params": params,
        "inner": inner,
    }


def finish_action(thread: str, turn: str, action: dict, ran: bool, never: bool = False) -> None:
    body = dict(action["item"])
    if action["kind"] == "mcp":
        if ran:
            content = action.get("content") or [{"type": "text", "text": "made a picture"}]
            body.update(
                status="completed", result={"content": content, "structuredContent": None, "_meta": None}, durationMs=1
            )
        else:
            body.update(
                status="failed",
                error={
                    "message": "MCP tool call requires approval, but approval policy is never"
                    if never
                    else "user rejected MCP tool call"
                },
            )
        notify("item/completed", {"threadId": thread, "turnId": turn, "item": body})
        return
    if action["kind"] == "file":
        body["status"] = "completed" if ran else ("failed" if never else "declined")
    else:
        body.update(
            status="completed" if ran else ("failed" if never else "declined"),
            exitCode=0 if ran else 1,
            aggregatedOutput="200\r\n" if ran else "Access is denied.\r\n",
        )
    notify("item/completed", {"threadId": thread, "turnId": turn, "item": body})


def auto_review(thread: str, turn: str, action: dict, status: str) -> None:
    review_id = str(uuid.uuid4())
    command = action["item"].get("command") or action["method"]
    act = {"type": "command", "source": "unifiedExec", "command": command, "cwd": os.getcwd()}
    started = int(time.time() * 1000)
    notify(
        "item/autoApprovalReview/started",
        {
            "threadId": thread,
            "turnId": turn,
            "startedAtMs": started,
            "reviewId": review_id,
            "targetItemId": action["item"]["id"],
            "action": act,
            "review": {"status": "inProgress", "riskLevel": None, "userAuthorization": None, "rationale": None},
        },
    )
    risk = {"approved": "low", "denied": "high"}.get(status)
    authorization = {"approved": "high", "denied": "low"}.get(status)
    rationale = {
        "approved": "The user explicitly asked for this push.",
        "denied": "Pushing was not requested by the user.",
        "timedOut": None,
    }.get(status)
    if status != "timedOut":
        notify(
            "guardianWarning",
            {
                "threadId": thread,
                "message": f"Automatic approval review {status} (risk: "
                f"{risk}, authorization: {authorization}): {rationale}",
            },
        )
    notify(
        "item/autoApprovalReview/completed",
        {
            "threadId": thread,
            "turnId": turn,
            "startedAtMs": started,
            "completedAtMs": started + 5000,
            "reviewId": review_id,
            "targetItemId": action["item"]["id"],
            "decisionSource": "agent",
            "action": act,
            "review": {"status": status, "riskLevel": risk, "userAuthorization": authorization, "rationale": rationale},
        },
    )


def start_asks(thread: str, turn: str, params: dict) -> bool:
    """`!ask` / `!review` directives: True when the turn now waits for answers or already ended."""
    global waiting_turn
    prompt = "\n\n".join(i["text"] for i in params["input"] if i.get("type") == "text")
    kinds = re.findall(r"!ask\s+(command|file|mcp)\b", prompt)
    calls = re.findall(r"!mcp\s+(\S+)\s+([A-Za-z0-9_.-]+)(?:[ \t]+image=([a-z0-9_,]+))?", prompt)
    outcome = re.search(r"!review\s+(deny|timeout)\b", prompt)
    if outcome and outcome[1] == "deny":
        kinds = ["command"] * 3
    elif outcome and not kinds:
        kinds = ["command"]  # `!review timeout`: one asked command, whose review times out
    if not kinds and not calls:
        return False
    item(
        thread,
        turn,
        {
            "type": "agentMessage",
            "id": f"msg_{uuid.uuid4().hex}",
            "text": f"I will now run it. {prompt}",
            "phase": "commentary",
        },
    )
    policy, reviewer, full = policy_of(thread, params)
    to_ask: list[dict] = []
    refused = 0
    actions = [make_action(kind, index, len(kinds), thread, turn) for index, kind in enumerate(kinds)]
    actions += [mcp_action(server, tool, image, thread, turn) for server, tool, image in calls]
    for index, action in enumerate(actions):
        notify("item/started", {"threadId": thread, "turnId": turn, "item": action["item"]})
        body = action["item"]
        if (
            full
            or action.get("inner") in session_commands
            or (action["kind"] == "mcp" and pre_approved(body["server"], body["tool"]))
        ):
            finish_action(thread, turn, action, True)
        elif policy == "never":
            finish_action(thread, turn, action, False, never=True)
        elif reviewer in ("auto_review", "guardian_subagent"):
            status = "approved"
            if outcome and outcome[1] == "deny":
                status = "denied"
            elif outcome and outcome[1] == "timeout" and index == 0:
                status = "timedOut"
            auto_review(thread, turn, action, status)
            finish_action(thread, turn, action, status == "approved")
            refused += status != "approved"
        else:
            to_ask.append(action)
    if outcome and outcome[1] == "deny" and refused >= 3:
        completed(thread, turn, "interrupted")  # the reviewer's breaker: 3 denials in a row interrupt the turn
        return True
    if not to_ask:
        return False
    for action in to_ask:
        request_id = f"appr-{uuid.uuid4().hex[:8]}"
        pending_requests[request_id] = action["method"]
        ask_requests[request_id] = action
    waiting_turn = {"thread": thread, "turn": turn, "params": params, "asks": True}
    for request_id, action in list(ask_requests.items()):
        if request_id in pending_requests:
            emit({"id": request_id, "method": action["method"], "params": action["params"]})
    return True


def take_answer(request_id: str, message: dict) -> None:
    """Check the hub's answer to an approval request and let the action run or not."""
    action = ask_requests.pop(request_id)
    if "error" in message:
        ran = False
        ask_answers.append({"method": action["method"], "error": message["error"]})
    else:
        result = message.get("result")
        if not isinstance(result, dict):
            violation(f"answer to {request_id} has no result object")
        if action["kind"] == "mcp":
            choice = result.get("action")
            if choice not in ("accept", "decline", "cancel"):
                violation(f"unknown elicitation action {choice!r}")
            meta = result.get("_meta")
            persist = meta.get("persist") if isinstance(meta, dict) else None
            if persist is not None and persist != "session":
                violation(f"elicitation answer persists {persist!r}: Codex would write the user's config.toml")
            ran = choice == "accept"
        else:
            decision = result.get("decision")
            if isinstance(decision, dict):
                violation(
                    f"approval answer with an amendment {json.dumps(decision)[:200]}: Codex would write the "
                    "user's config"
                )
            if decision not in ("accept", "acceptForSession", "decline", "cancel"):
                violation(f"unknown approval decision {decision!r}")
            if decision == "acceptForSession" and action.get("inner"):
                session_commands.add(action["inner"])
            ran = decision in ("accept", "acceptForSession")
        ask_answers.append({"method": action["method"], "result": result})
    if waiting_turn is not None:
        finish_action(waiting_turn["thread"], waiting_turn["turn"], action, ran)


def noise(thread: str, turn: str) -> None:
    for line in ("WARN codex_core: this is a log line, not JSON", "", "[1, 2]", '"just a string"', "{broken"):
        sys.stdout.write(line + "\n")
    sys.stdout.flush()
    for _ in range(3000):
        sys.stderr.write("tracing " + "x" * 1000 + "\n")
    sys.stderr.flush()
    half = json.dumps({"method": "something/new", "params": {"threadId": thread, "turnId": turn, "note": "split"}})
    sys.stdout.write(half[:20])
    sys.stdout.flush()
    time.sleep(0.2)
    sys.stdout.write(half[20:] + "\n")
    sys.stdout.flush()
    emit(
        {
            "id": "mid-1",
            "method": "item/commandExecution/requestApproval",
            "params": {"threadId": thread, "turnId": turn, "itemId": "call-mid", "reason": "test"},
        }
    )
    item(
        thread,
        turn,
        {"type": "agentMessage", "id": f"msg_{uuid.uuid4().hex}", "text": "B" * 2_000_000, "phase": "commentary"},
    )


def finish_turn(thread: str, turn: str, params: dict) -> None:
    if mode == "limit":
        notify("account/rateLimits/updated", {"rateLimits": rate_limits(reached=True)})
        failure(thread, turn, LIMIT_TEXT, "usageLimitExceeded")
        return
    if mode == "textlimit":
        failure(thread, turn, "The upstream proxy said: " + LIMIT_TEXT, "other")
        return
    if mode == "reroute":
        notify(
            "model/rerouted",
            {
                "threadId": thread,
                "turnId": turn,
                "fromModel": DEFAULT_MODEL,
                "toModel": REROUTED_MODEL,
                "reason": "highRiskCyberActivity",
            },
        )
    if mode == "plan":
        notify(
            "turn/plan/updated",
            {
                "threadId": thread,
                "turnId": turn,
                "explanation": None,
                "plan": [
                    {"step": "Read the code", "status": "completed"},
                    {"step": "Write the fix", "status": "inProgress"},
                    {"step": "Run the tests", "status": "pending"},
                ],
            },
        )
    if mode == "tools":
        tools(thread, turn)
    if mode in IMAGE_MODES:
        generate_image(thread, turn, params)
        if mode == "imagehang":
            return
    usage(thread, turn)
    extra = {"answers": answers} if mode == "requests" else ({"approvals": list(ask_answers)} if ask_answers else None)
    text = echo(thread, params, extra)
    if mode == "question":
        text += "\n[[NEEDS_INPUT]]"
    if mode == "checklist":
        text = "[[PLAN]]\n- [x] Read the code\n- [ ] Write the fix\n\n" + text
    final(thread, turn, text)
    completed(thread, turn)
    if mode == "noisy":
        emit(
            {
                "id": "late-1",
                "method": "item/fileChange/requestApproval",
                "params": {"threadId": thread, "turnId": turn, "itemId": "call-late"},
            }
        )


def tools(thread: str, turn: str) -> None:
    item(
        thread,
        turn,
        {
            "type": "agentMessage",
            "id": f"msg_{uuid.uuid4().hex}",
            "text": "Checking the folder first.",
            "phase": "commentary",
        },
    )
    item(thread, turn, {"type": "reasoning", "id": f"rs_{uuid.uuid4().hex}", "summary": [], "content": []})
    command = {
        "type": "commandExecution",
        "id": f"exec-{uuid.uuid4()}",
        "command": POWERSHELL + '"git status --short"',
        "cwd": os.getcwd(),
        "commandActions": [],
        "processId": "1234",
        "source": "unifiedExecStartup",
        "durationMs": 28,
    }
    notify(
        "item/started",
        {
            "threadId": thread,
            "turnId": turn,
            "item": {**command, "status": "inProgress", "aggregatedOutput": None, "exitCode": None},
        },
    )
    notify(
        "item/commandExecution/outputDelta",
        {"threadId": thread, "turnId": turn, "itemId": command["id"], "delta": "?? hello.txt"},
    )
    notify(
        "item/completed",
        {
            "threadId": thread,
            "turnId": turn,
            "item": {**command, "status": "completed", "aggregatedOutput": "?? hello.txt\r\n", "exitCode": 0},
        },
    )
    failing = {
        **command,
        "id": f"exec-{uuid.uuid4()}",
        "command": POWERSHELL + "'Set-Content ..\\x.txt x'",
        "status": "failed",
        "aggregatedOutput": "Access to the path is denied.\r\n",
        "exitCode": 1,
    }
    item(thread, turn, failing, started=False)
    hello = Path(os.getcwd()) / "hello.txt"
    hello.write_text("hello\n")
    item(
        thread,
        turn,
        {
            "type": "fileChange",
            "id": f"exec-{uuid.uuid4()}",
            "status": "completed",
            "changes": [{"path": str(hello), "kind": {"type": "add"}, "diff": "hello\n"}],
        },
    )
    hello.write_text("hello there\n")
    # Seen with only `item/completed` too.
    item(
        thread,
        turn,
        {
            "type": "fileChange",
            "id": f"exec-{uuid.uuid4()}",
            "status": "completed",
            "changes": [
                {
                    "path": str(hello),
                    "kind": {"type": "update", "move_path": None},
                    "diff": "@@ -1 +1 @@\n-hello\n+hello there\n",
                }
            ],
        },
        started=False,
    )
    item(
        thread,
        turn,
        {
            "type": "mcpToolCall",
            "id": f"call-{uuid.uuid4()}",
            "server": "docs",
            "tool": "search",
            "arguments": {"q": "app-server"},
            "status": "completed",
            "result": {"content": [{"type": "text", "text": "found 2 pages"}]},
            "error": None,
        },
    )
    item(thread, turn, {"type": "webSearch", "id": f"ws-{uuid.uuid4()}", "query": "codex app-server protocol"})


def command_failure(thread: str, turn: str) -> bool:
    """How `/compact` and `/review` end in the failure modes (True when they failed)."""
    if mode == "limit":
        failure(thread, turn, LIMIT_TEXT, "usageLimitExceeded")
    elif mode == "textlimit":
        failure(thread, turn, "The upstream proxy said: " + LIMIT_TEXT, "other")
    elif mode == "reachedlimit":  # the snapshot says the plan's window is reached; the error's code says nothing
        notify("account/rateLimits/updated", {"rateLimits": rate_limits(reached=True)})
        failure(thread, turn, "Request failed", "other")
    elif mode == "throttle":  # a short-term throttle, not the plan's window
        failure(thread, turn, "Too many requests, slow down", "rateLimitExceeded")
    else:
        return False
    return True


def compact(thread: str, turn: str) -> None:
    notify("turn/started", {"threadId": thread, "turn": {"id": turn, "status": "inProgress"}})
    item(thread, turn, {"type": "contextCompaction", "id": f"c-{uuid.uuid4()}"}, completed=mode != "hang")
    if mode == "hang":
        return  # never ends
    if not command_failure(thread, turn):
        completed(thread, turn)


def review(thread: str, turn: str, target: dict) -> None:
    notify("turn/started", {"threadId": thread, "turn": {"id": turn, "status": "inProgress"}})
    if command_failure(thread, turn):
        return
    if mode == "hang":
        command = {
            "type": "commandExecution",
            "id": f"exec-{uuid.uuid4()}",
            "command": "ping -n 30 127.0.0.1",
            "cwd": os.getcwd(),
            "status": "inProgress",
            "aggregatedOutput": None,
            "exitCode": None,
            "commandActions": [],
            "processId": str(spawn_child()),
        }
        notify("item/started", {"threadId": thread, "turnId": turn, "item": command})
        return  # never ends
    findings = f"- [P1] Restore addition in add. target={json.dumps(target)} args={json.dumps(args)}"
    item(
        thread,
        turn,
        {
            "type": "commandExecution",
            "id": f"exec-{uuid.uuid4()}",
            "command": "git diff",
            "aggregatedOutput": "diff",
            "exitCode": 0,
            "status": "completed",
            "cwd": os.getcwd(),
            "commandActions": [],
        },
    )
    item(thread, turn, {"type": "exitedReviewMode", "id": f"r-{uuid.uuid4()}", "review": findings})
    item(
        thread,
        turn,
        {"type": "agentMessage", "id": f"msg_{uuid.uuid4().hex}", "text": findings, "phase": "final_answer"},
    )
    completed(thread, turn)


def handle(message: dict) -> None:
    global waiting_turn
    method, params, request_id = message.get("method"), message.get("params") or {}, message.get("id")
    if method is None:
        # A reply to one of our server requests.
        if request_id in pending_requests:
            method = pending_requests.pop(request_id)
            if request_id in ask_requests:
                take_answer(request_id, message)
            else:
                answers[method] = {k: v for k, v in message.items() if k != "id"}
            if not pending_requests and waiting_turn is not None:
                turn, waiting_turn = waiting_turn, None
                finish_turn(turn["thread"], turn["turn"], turn["params"])
        return
    if request_id is None:
        return  # the `initialized` notification
    if method == "account/read":
        log("exit", code=9)
        sys.exit(9)
    if method == "initialize":
        reply(
            request_id,
            {
                "userAgent": "fake/0.164.0",
                "codexHome": os.environ.get("CODEX_HOME", ""),
                "platformFamily": "windows",
                "platformOs": "windows",
            },
        )
    elif method == "thread/start":
        if problem := check_thread_params(params):
            return reply(request_id, error=problem)
        thread = new_id()
        threads[thread] = {"params": params, "method": method, "total": {}, "ephemeral": bool(params.get("ephemeral"))}
        reply(request_id, thread_reply(thread, params))
        notify("thread/started", {"thread": thread_reply(thread, params)["thread"]})
    elif method == "thread/resume":
        if mode == "resumefail":
            return reply(request_id, error=f"no rollout found for thread id {params.get('threadId')}")
        if problem := check_thread_params(params):
            return reply(request_id, error=problem)
        thread = params.get("threadId")
        if not thread:
            return reply(request_id, error="Invalid request: missing field `threadId`")
        threads[thread] = {"params": params, "method": method, "total": {}, "ephemeral": False}
        reply(request_id, thread_reply(thread, params))
        # A resumed thread gets one replay of its last token usage.
        notify(
            "thread/tokenUsage/updated",
            {
                "threadId": thread,
                "turnId": "t0",
                "tokenUsage": {"total": {**CALLS[-1]}, "last": CALLS[-1], "modelContextWindow": CONTEXT_WINDOW},
            },
        )
    elif method == "turn/start":
        thread = params.get("threadId")
        if thread not in threads:
            return reply(request_id, error=f"thread not found: {thread}")
        if problem := check_turn_params(params):
            return reply(request_id, error=problem)
        if mode == "mute":
            return
        turn = new_id("turn-")
        turns[turn] = {"thread": thread}
        reply(request_id, {"turn": {"id": turn, "items": [], "status": "inProgress", "error": None}})
        run_turn(thread, turn, params)
    elif method == "turn/interrupt":
        thread, turn = params.get("threadId"), params.get("turnId")
        if thread not in threads:
            return reply(request_id, error=f"thread not found: {thread}")
        reply(request_id, {})
        if waiting_turn is not None and waiting_turn.get("asks") and waiting_turn["turn"] == turn:
            for pending in [r for r in pending_requests if r in ask_requests]:
                pending_requests.pop(pending)
                ask_requests.pop(pending)
            waiting_turn = None
            completed(thread, turn, "interrupted")
        elif mode in ("slow", "imagehang") and turn in turns:
            completed(thread, turn, "interrupted")
    elif method == "thread/compact/start":
        thread = params.get("threadId")
        if thread not in threads:
            return reply(request_id, error=f"thread not found: {thread}")
        reply(request_id, {})
        compact(thread, new_id("turn-"))
    elif method == "review/start":
        thread = params.get("threadId")
        if thread not in threads:
            return reply(request_id, error=f"thread not found: {thread}")
        turn = new_id("turn-")
        reply(request_id, {"turn": {"id": turn, "status": "inProgress"}, "reviewThreadId": thread})
        review(thread, turn, params.get("target") or {})
    elif method == "account/rateLimits/read":
        reply(
            request_id,
            {
                "accountId": "acct-must-not-be-kept",
                "ordinaryUsageAllowed": True,
                "rateLimits": rate_limits(reached=mode == "limit"),
            },
        )
    elif method == "mcpServerStatus/list":
        fault = os.environ.get("FAKE_CODEX_MCP")
        if fault == "hang":
            return  # never answers: the refresh's timeout must end it and kill this process
        if fault == "error":
            return reply(request_id, error="Internal error: mcp servers unavailable")
        if fault == "loop":  # every page says there is another one: the hub must stop on its own
            return reply(
                request_id,
                {
                    "data": [{"name": "docs", "tools": {"search": {}}, "authStatus": "unsupported"}],
                    "nextCursor": "again",
                },
            )
        if fault == "probe":
            cursor = params.get("cursor")
            if cursor not in (None, mcp_samples.CODEX_CURSOR):
                return reply(request_id, error=f"Invalid request: unknown cursor {cursor!r}")
            page = 1 if cursor == mcp_samples.CODEX_CURSOR else 0
            reply(
                request_id,
                {
                    "data": mcp_samples.CODEX_PAGES_PROBE[page],
                    "nextCursor": mcp_samples.CODEX_CURSOR if page == 0 else None,
                },
            )
        else:
            reply(
                request_id,
                {"data": [{"name": "docs", "tools": {"search": {}, "fetch": {}}, "authStatus": "unsupported"}]},
            )
    elif method == "skills/list":
        reply(request_id, {"data": [{"cwd": c, "skills": [], "errors": []} for c in params.get("cwds") or []]})
    else:
        reply(request_id, error=f"Invalid request: unknown variant `{method}`")


for line in sys.stdin:
    try:
        message = json.loads(line)
    except ValueError:
        continue
    log("recv", msg=message)
    if isinstance(message, dict):
        handle(message)
# Closing stdin ends the server cleanly (probe: exit code 0 within 5 s).
log("exit", code=0)
sys.exit(0)
