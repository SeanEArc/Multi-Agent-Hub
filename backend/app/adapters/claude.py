"""Claude Code adapter: runs the official `claude` CLI headless, one kept-open process per session (revision 11
part B; the process itself is `claude_process.ClaudeProcess`).

Behavior verified against Claude Code 2.1.305:
- `claude -p --output-format stream-json --verbose` prints one JSON event per line,
  ending with a `result` event.
- AskUserQuestion is unavailable in -p mode, so Claude asks in plain text and ends
  the turn. HEADLESS_PROMPT asks it to mark such turns with NEEDS_INPUT_MARKER.
- A session's first turn starts its process with `--session-id <new id>`; each message is one more user line on its
  stdin. A later process (after an idle close, a stop that had to kill it, a crash or a backend restart)
  starts with `--resume <session id>`. Settings changed between turns go to the open process as control requests
  (2.1.332): `set_model`, `apply_flag_settings` (`effortLevel`, `permissions.additionalDirectories`) and
  `reload_plugins`; anything else only a launch sets restarts it with `--resume`. `effortLevel: "max"` is dropped
  (the effort falls back to the default), so a change to or from `max` restarts it with `--effort max` too.
- A stop is `control_request {subtype: interrupt}`: Claude kills the running command, prints its `tool_result` and
  ends the turn with `result` `error_during_execution`, which the hub shows as a stop.
- With `--permission-prompts none`, anything that needs approval is denied and
  reported as a `system/permission_denied` event instead of hanging the run.
- Access levels (revision 7, 2.1.332; `sub-agents/runs/2026-11-30-rev7-access-probe/probe.md` and
  `2026-12-01-rev7-pr1-approvals/probe.md`): Ask and Auto add `--permission-prompts host --permission-prompt-tool
  stdio`, so what needs approval arrives as `control_request {subtype: can_use_tool, tool_name, input, description,
  decision_reason, blocked_path, mcp_server, display_name, permission_suggestions, tool_use_id}` and waits for its
  `control_response`; several can wait at once (parallel tool calls). `{behavior: allow, updatedInput: <input>}`
  runs it, plus `updatedPermissions` (the request's suggestions with every destination `session`) for "allow for this
  session", which Claude remembers without writing any settings file; PowerShell requests carry no suggestions and
  `git -C <repo> ...` gets only its exact command, so the hub builds its own rule for local git commands (`hub_rule`,
  `command_rule`); `{behavior: deny, message}` refuses it. Under
  `--permission-mode auto` a classifier block is a `system/permission_denied` (`classifier`), and after three blocks in
  a row Claude asks with an ordinary `can_use_tool` that has no suggestions.
- Every turn carries a `rate_limit_event` with usage-window status.
- A command is sent as the prompt (2.1.323): `/compact` emits `system/status` `compacting`, then
  `system/compact_boundary` (`compact_metadata`: `trigger`, `pre_tokens`, `post_tokens`) and an empty result;
  Claude's own compaction when the context fills has `trigger: auto`. `/context` and `/usage` answer as an
  assistant message with no model request.
- Every turn's input is one `--input-format stream-json` line, `{"type": "user", "message": {"role": "user",
  "content": [text, image..., document...]}}` (checked with 2.1.323: new and `--resume`d turns, commands such as
  `/context` as the text block, PNG `image` and PDF `document` blocks in base64). Claude Code downsizes large
  images itself (a 21 MB, 2700 px PNG and a 9000 px wide one were taken). `--add-dir` gives Claude the session's
  attachments folder without moving its working folder (`init` still reports the session's cwd).
"""

import asyncio
import base64
import contextlib
import json
import os
import re
import shutil
import time
import uuid
from collections.abc import AsyncGenerator, Callable, Sequence
from pathlib import Path
from typing import Any

from app.adapters.base import AgentEvent, Decision, EventType, approval_request, prepared
from app.adapters.claude_process import REQUEST_TIMEOUT, UNATTENDED, ClaudeProcess, ClaudeProcessError, Line
from app.adapters.cli import NEEDS_INPUT_MARKER, CliAdapter, closed_cards, split_plan, stopped_event
from app.adapters.diffs import claude_diffs
from app.adapters.runner import Runner
from app.files.attachments import Attachment, claude_blocks, with_files
from app.files.documents import CLAUDE_RULES
from app.files.mcp_images import keep_images, replace_images
from app.mcp_tools import McpListError, claude_init_list, claude_rules, claude_status_list
from app.models import AccessLevel, AgentKind, McpToolList
from app.skills import claude_capabilities

# Wording of subscription-limit errors is not verified; rate_limit_event "rejected" is the primary signal.
LIMIT_TEXT = re.compile(r"usage limit|limit reached|out of (extra )?usage", re.IGNORECASE)
IDLE_TIMEOUT = 900.0  # HUB_CLAUDE_IDLE_TIMEOUT
BACKGROUND_WAIT = 3600.0  # a background task keeps an idle process open up to this long after the last turn ended
STOP_GRACE = 3.0  # how long a stop waits for the interrupted turn's result before killing the process tree
# Left out of what arrived between turns when it is shown at the next turn's start: what would start or end a turn.
HELD_LEFT_OUT = {EventType.STARTED, EventType.COMPLETED, EventType.QUESTION, EventType.ERROR, EventType.LIMIT_REACHED}
# Ask and Auto: what needs approval comes to the hub as a `can_use_tool` request (revision 7).
HOST_PROMPTS = ["--permission-prompts", "host", "--permission-prompt-tool", "stdio"]
DENIED = {"behavior": "deny", "message": "The user denied this"}
# The suggestions "allow for this session" may send back: rules and folders, never e.g. `setMode` (which would change the
# session's permission mode).
SESSION_SUGGESTIONS = {"addRules", "addDirectories"}
SHELL_TOOLS = {"Bash", "PowerShell"}
# Revision 7 PR 2: Claude suggests no rule for a PowerShell command, and only the exact command for `git -C <repo> ...`,
# so the hub builds its own (`command_rule`, docs/architecture/adapters.md), only for one simple command: none of these
# characters outside quotes (chaining, pipes, redirects, subexpressions, script blocks), and never a backtick, `$(`, a
# newline or a backslash-escaped quote (which a shell may not read as a quote) anywhere...
COMPOUND = re.compile(r"[;|&`<>(){}\r\n]|\$\(")
ANYWHERE = re.compile(r"""[`\r\n]|\$\(|\\["']""")
QUOTED = re.compile(r""""[^"]*"|'[^']*'""")
# ...then a rule only for git with one of these subcommands, whose arguments can't run a program, write outside the
# repository or send data anywhere (not push, fetch, pull, clone, remote, config, log, diff, and not stash: `stash show`
# and `stash list` take `--output=<file>`). One string, so the test guarding against a Codex exec code path doesn't
# read a word list as one.
SAFE_GIT = set("add commit status restore switch branch mv rm".split())
# `git` (or `git.exe`, any case), exactly one `-C <folder>` kept verbatim, then the subcommand; any other option before
# the subcommand (`-c`, `--git-dir`, `--exec-path`, a second `-C`, ...) doesn't match, nor does the plain form (`git add
# x` runs in whatever folder the shell is in). The folder goes into the rule as typed and Claude reads `*` anywhere in a
# rule as a wildcard, so its characters are an ASCII allow-list (no `* ? [ ] @ % , #`, no curly quotes), with spaces
# only inside "..." or '...'; `folder_ok` refuses the rest.
FOLDER_CHAR = r"[A-Za-z0-9._:/\\~-]"
GIT_COMMAND = re.compile(
    rf"""(?P<git>(?i:git(?:\.exe)?))[ \t]+-C[ \t]+(?P<folder>"(?:{FOLDER_CHAR}|[ ])+"|'(?:{FOLDER_CHAR}|[ ])+'"""
    rf"""|{FOLDER_CHAR}+)[ \t]+(?P<sub>[a-z]+)(?=[ \t]|$)"""
)
# An absolute folder on a drive (`C:\...`, `C:/...`): not relative to the shell's folder, `~`, or drive-relative `C:x`.
ABSOLUTE = re.compile(r"[A-Za-z]:[\\/].*")
FILE_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
# Not shown in the transcript: Claude loading a deferred tool's definition (an MCP tool's, before its first call) acts
# on nothing and needs no approval (revision 7 PR 3 probe).
HIDDEN_TOOLS = {"ToolSearch"}
# Revision 9: Claude has no image generator but draws with code; the hub draws SVG in the chat and HTML in its preview
# pane, with scripts, outside resources and links turned off (frontend/src/visuals.ts). Only with an outputs folder.
DRAWINGS_NOTE = (
    "## Drawings\n\n"
    "You can't generate photos or illustrations, but you can draw with code. When the user asks for a picture, "
    "logo, icon, chart or diagram, write it as an SVG file in the outputs folder; for a poster, card or page layout, "
    "a single self-contained HTML file there. Multi-Agent Hub draws SVG files in the chat and HTML files in its "
    "preview pane. Keep them self-contained: inline styles and shapes, images only as data: URIs, no scripts, "
    "outside images, fonts or links (the hub turns those off, so they wouldn't show). For a photo-style image, "
    "suggest switching this chat to Codex, which can generate images."
)


class ClaudeCliNotFound(RuntimeError):
    pass


def find_claude() -> str:
    path = shutil.which("claude")
    if path is None:
        raise ClaudeCliNotFound("`claude` is not on PATH. Install Claude Code and log in.")
    # npm installs a .cmd shim; batch files re-parse arguments through cmd.exe, which is
    # unsafe for prompt text. The native installer provides claude.exe.
    if Path(path).suffix.lower() in (".cmd", ".bat"):
        raise ClaudeCliNotFound(f"Found {path}; use the native Claude Code install (claude.exe).")
    return path


class ClaudeAdapter(CliAdapter):
    kind = AgentKind.CLAUDE
    cli_name = "claude"

    def __init__(
        self,
        cwd: Path,
        model: str | None = None,
        native_session_id: str | None = None,
        permission_mode: str = "acceptEdits",
        effort: str | None = None,
        command: Sequence[str] | None = None,
        runner: Runner | None = None,
        plugin_dirs: Sequence[Path] = (),
        plugin_source: Callable[[], Sequence[Path]] | None = None,
        add_dirs: Sequence[Path] = (),
        idle_timeout: float = IDLE_TIMEOUT,
        background_wait: float = BACKGROUND_WAIT,
        request_timeout: float = REQUEST_TIMEOUT,
    ) -> None:
        super().__init__(cwd, command or [find_claude()], runner)
        # Folders Claude may read besides its working folder (--add-dir): the session's attachments, once it has any.
        self.add_dirs = list(add_dirs)
        # Skill folders loaded for each turn (--plugin-dir): the hub library's skills that are on for Claude.
        self.plugin_dirs = list(plugin_dirs)
        # Asked before each turn for the current folders (the first skill turned on makes the folder appear), and
        # then replaces `plugin_dirs`.
        self.plugin_source = plugin_source
        self.model = model
        # Reasoning effort for each turn (--effort); None leaves Claude Code's default. Can change between turns.
        self.effort = effort
        # The permission mode at the Project level (HUB_CLAUDE_PERMISSION_MODE); the other levels set their own.
        self.permission_mode = permission_mode
        # Seconds the session's process may sit idle between turns before it is closed (0 or less: never), and how
        # long after the last turn ended a background task still running may keep it open past that.
        self.idle_timeout = idle_timeout
        self.background_wait = background_wait
        self.request_timeout = request_timeout
        self._session_id = native_session_id
        # A new conversation that no process has been given a message for yet is not saved by Claude Code: the next
        # process (after a stop or a failure while the first one started) must start it with `--session-id` again.
        self._unsaved = False
        self._process: ClaudeProcess | None = None  # the session's kept-open process, while it runs
        self._launched: tuple[Any, ...] | None = None  # what only a launch can set, as the process was started
        self._applied: dict[str, Any] = {}  # the settings the open process has (changed by control requests)
        self._busy = False  # a turn is running on the session's process
        self._turns = 0  # counts turns, so a stop knows whether the turn it interrupted has ended
        self._idle_task: asyncio.Task[None] | None = None
        # The running turn's pending `can_use_tool` requests by approval id: (their process, the whole request line).
        self._approvals: dict[str, tuple[ClaudeProcess, dict[str, Any]]] = {}

    @property
    def native_session_id(self) -> str | None:
        return self._session_id

    def start_task(self, prompt: str, attachments: Sequence[Attachment] = ()) -> AsyncGenerator[AgentEvent]:
        if self._session_id is not None:
            raise RuntimeError("Task already started; use send_reply")
        self._session_id = str(uuid.uuid4())
        self._unsaved = True
        return self._turn(prompt, attachments, new=True)

    def send_reply(self, reply: str, attachments: Sequence[Attachment] = ()) -> AsyncGenerator[AgentEvent]:
        if self._session_id is None:
            raise RuntimeError("No task started; use start_task")
        return self._turn(reply, attachments)

    def run_command(self, command: str) -> AsyncGenerator[AgentEvent]:
        # Before a conversation only (with one, a command is a user line on the session's process, `send_reply`).
        # Not saved, so no empty conversation is left behind; the parser drops the throwaway session id.
        return self._stream(
            self._args(["--no-session-persistence"], AccessLevel.PROJECT),
            user_line(command),
            TurnParser(save_session=False),
        )

    def summarize(self, prompt: str, instructions: str) -> AsyncGenerator[AgentEvent]:
        # A short-lived process of its own: no tools, not saved, and a short system prompt in place of Claude Code's
        # own (fewer tokens). The session's process is never touched.
        args = [
            "-p",
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--verbose",
            "--no-session-persistence",
            "--tools",
            "",
            "--system-prompt",
            instructions,
        ]
        if self.model:
            args += ["--model", self.model]
        return self._stream(args, user_line(prompt), TurnParser())

    async def mcp_tool_list(self, timeout: float) -> McpToolList:
        """`initialize`, then `control_request mcp_status` (no user line, so no model turn) on a process of its own at
        Project, not saved, killed when done. Only names and statuses are kept (`claude_status_list`): the answer also
        holds each server's launch config."""
        process = ClaudeProcess(
            [*self._command, *self._args(["--no-session-persistence"], AccessLevel.PROJECT)],
            self.cwd,
            self.runner,
            self._env(),
            timeout,
        )
        try:
            async with asyncio.timeout(timeout):
                await process.start()
                response = await process.request("mcp_status")
        except TimeoutError:
            raise McpListError(f"Claude didn't list its MCP servers within {timeout:g} seconds") from None
        except (ClaudeProcessError, OSError) as exc:
            raise McpListError(f"Claude couldn't list its MCP servers: {exc}") from None
        finally:
            await process.kill()
        return claude_status_list(response)

    async def stop(self) -> None:
        """Interrupt the running turn (Claude stops its running command itself); kill the process tree if the turn
        doesn't end in a few seconds. The next message resumes the conversation in a new process."""
        if self._proc is not None:  # a one-off command or summary
            await super().stop()
        if not self._busy:
            return
        self._stopping = True
        process, turn = self._process, self._turns
        if process is None:
            return  # launching: the turn sees the stop before it sends the message
        if not process.started:
            # Still starting: a start that finishes soon keeps its process (the turn sees the stop before it sends the
            # message); one that hangs is killed, which fails `initialize` and ends the turn as a stop.
            deadline = time.monotonic() + STOP_GRACE
            while process.starting and time.monotonic() < deadline:
                await asyncio.sleep(0.05)
            if not process.started:
                await self._drop(process, kill=True)
            return
        if not process.alive:
            return
        with contextlib.suppress(ClaudeProcessError):
            await process.request("interrupt", timeout=STOP_GRACE)
        deadline = time.monotonic() + STOP_GRACE
        while self._busy and self._turns == turn and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        if self._busy and self._turns == turn:
            await self._discard(kill=True)

    async def answer_approval(self, approval_id: str, decision: Decision) -> None:
        process, line = self._approvals.pop(approval_id)
        await process.respond(line.get("request_id"), approval_answer(line.get("request") or {}, decision))

    async def close(self) -> None:
        """End the session's process (session deleted, handed off, idle or the backend stopping)."""
        self._cancel_idle()
        await self._discard()

    # --- A turn on the session's process ----------------------------------------------------------------

    async def _turn(
        self, text: str, attachments: Sequence[Attachment], new: bool = False
    ) -> AsyncGenerator[AgentEvent]:
        self._begin()  # before the try: a refused second turn must not end the running one
        try:
            retry = True
            # Reading and encoding attachments (up to a few tens of MB) stays off the event loop.
            line = await asyncio.to_thread(user_line, text, attachments) if attachments else user_line(text)
            while True:
                try:
                    process, fresh, held = await self._prepare(line, new)
                except (ClaudeProcessError, OSError) as exc:
                    await self._discard(kill=True)
                    yield (
                        stopped_event()
                        if self._stopping
                        else AgentEvent(EventType.ERROR, {"message": f"Claude couldn't start the turn: {exc}"})
                    )
                    return
                new = False
                for event in held:
                    yield event
                if process is None:  # stopped before the message was sent
                    yield stopped_event()
                    return
                gone: list[bool] = []
                async for event in self._follow(
                    process, TurnParser(outputs=self._outputs()), gone if retry and not fresh else None
                ):
                    yield event
                if not gone:
                    return
                # The open process had already exited (its end not seen yet): once more, on a new one.
                retry = False
                await self._discard(kill=True)
        finally:
            self._end()

    async def _prepare(self, line: bytes, new: bool) -> tuple[ClaudeProcess | None, bool, list[AgentEvent]]:
        """The session's process, up to date and with `line` sent: (process, started for this turn, the events of
        what arrived since the last turn). The process is None when a stop came first."""
        held: list[AgentEvent] = []
        for _ in range(2):
            process, fresh = await self._ready(new)
            events, ended = await self._held(process)
            held += events
            if self._stopping:
                return None, fresh, held
            if not ended or fresh:
                try:
                    process.reading = True  # this turn's requests become cards (`_follow` clears it)
                    await process.send_user(line)
                    self._unsaved = False
                    return process, fresh, held
                except OSError, RuntimeError:
                    if fresh:  # it exited at once: `_follow` reports its exit code and stderr
                        return process, fresh, held
            await self._discard(kill=True)
        raise ClaudeProcessError("Claude's process kept exiting")

    async def _ready(self, new: bool) -> tuple[ClaudeProcess, bool]:
        """The session's process with the current settings: the open one (settings changed since the last turn go by
        control requests), or a new one (`--session-id` for a new conversation, `--resume` otherwise) when none is
        open or something only a launch can set has changed. Also True when it was started now."""
        launch, current = self._launch_settings(), self._settings()
        process = self._process
        if process is not None and (not process.alive or launch != self._launched or self._restart_for(current)):
            await self._discard(kill=not process.alive)
            process = None
        if process is not None:
            try:
                await self._apply(process, current)
                return process, False
            except ClaudeProcessError:
                # A model Claude doesn't know (a launch with it fails the turn the usual way), or the process is gone.
                await self._discard(kill=not process.alive)
        assert self._session_id is not None
        session = ["--session-id" if new or self._unsaved else "--resume", self._session_id]
        process = ClaudeProcess(
            [*self._command, *self._args(session, mcp=True)],
            self.cwd,
            self.runner,
            self._env(),
            self.request_timeout,
            approvals=self.access_level in (AccessLevel.ASK, AccessLevel.AUTO),
        )
        # Kept before it starts, so a stop can kill a start that hangs.
        self._process, self._launched, self._applied = process, launch, current
        try:
            await process.start()
        except BaseException:
            if self._process is process:
                self._process = None
            raise
        if self._process is not process:  # a stop dropped it while the runner was still launching it
            await process.kill()
            raise ClaudeProcessError("stopped while starting")
        return process, True

    def _refresh_plugins(self) -> list[Path]:
        if self.plugin_source is not None:
            self.plugin_dirs = list(self.plugin_source())
        return self.plugin_dirs

    def _launch_settings(self) -> tuple[Any, ...]:
        """What only a new process can change: the access level's permission flags, the appended instructions, hub-doc's
        and the allowed MCP tools, the plugin folders and the environment (the outputs folder, hub-doc on PATH)."""
        toolkit = self.documents is not None and bool(self.documents.toolkit)
        return (
            tuple(self._permission_args(self.access_level)),
            self._instructions("Claude"),
            toolkit,
            tuple(map(str, self._refresh_plugins())),
            tuple(sorted(self._env().items())),
            tuple(self._mcp_rules()),
        )

    def _mcp_rules(self) -> list[str]:
        """The allowed MCP tools' `--allowedTools` rules (revision 7 PR 3); none at Full access, which asks nothing."""
        return [] if self.access_level is AccessLevel.FULL else claude_rules(self.mcp_tools)

    def _outputs(self) -> Path | None:
        """Where images from MCP results are saved: the session's outputs folder."""
        return self.documents.outputs if self.documents is not None else None

    def _settings(self) -> dict[str, Any]:
        """What the open process can change by control requests."""
        return {
            "model": self.model,
            "effort": self.effort,
            "folders": [str(f) for f in self._readable_folders()],
            "plugins": _plugin_state(self.plugin_dirs),
        }

    def _restart_for(self, current: dict[str, Any]) -> bool:
        """A change no control request makes: back to Claude Code's default model or effort, an effort to or from
        `max` (2.1.332 drops `effortLevel: "max"`), or a folder no longer readable."""
        applied = self._applied
        return (
            (applied["model"] is not None and current["model"] is None)
            or (applied["effort"] is not None and current["effort"] is None)
            or (applied["effort"] != current["effort"] and "max" in (applied["effort"], current["effort"]))
            or not set(applied["folders"]) <= set(current["folders"])
        )

    async def _apply(self, process: ClaudeProcess, current: dict[str, Any]) -> None:
        """Bring the open process up to the current settings before the user line (no model call)."""
        applied = self._applied
        if current["model"] != applied["model"]:
            await process.request("set_model", model=current["model"])
        settings: dict[str, Any] = {}
        if current["effort"] != applied["effort"]:
            settings["effortLevel"] = current["effort"]
        if current["folders"] != applied["folders"]:
            settings["permissions"] = {"additionalDirectories": current["folders"]}
        if settings:
            await process.request("apply_flag_settings", settings=settings)
        if current["plugins"] != applied["plugins"]:
            await process.request("reload_plugins")  # skills toggled in the hub's plugin folder
        self._applied = current

    async def _held(self, process: ClaudeProcess) -> tuple[list[AgentEvent], bool]:
        """Events of the lines that arrived since the last turn (a background task's notification and the turn Claude
        then ran on its own), shown at the start of this turn; and whether the process has exited. A turn Claude is
        still running on its own is followed to its end first, so this turn ends at its own `result`. What would start
        or end a turn (`init`, the result's outcome) is left out; the result's usage is kept."""
        lines, ended = process.waiting()
        parser, events, open_turn = TurnParser(outputs=self._outputs()), [], False

        async def take(line: Line) -> None:
            nonlocal open_turn
            if isinstance(line, dict) and line.get("type") == "control_request":
                # Queued just as the last turn ended: no one is there to answer it, and it never becomes a card.
                with contextlib.suppress(OSError, RuntimeError):
                    await process.respond(line.get("request_id"), UNATTENDED)
                return
            if isinstance(line, dict) and line.get("type") == "system" and line.get("subtype") == "init":
                open_turn = True
            elif isinstance(line, dict) and line.get("type") == "result":
                open_turn = False
            events.extend([await prepared(e) for e in self._take(process, parser, line) if e.type not in HELD_LEFT_OUT])

        for line in lines:
            await take(line)
        if open_turn and not ended:
            async for line in process.lines():
                await take(line)
                if not open_turn:
                    break
            else:
                ended = True
        return events, ended

    async def _follow(
        self, process: ClaudeProcess, parser: "TurnParser", gone: list[bool] | None
    ) -> AsyncGenerator[AgentEvent]:
        """The turn's events until its `result`. A stopped turn ends as a stop, also when Claude ends it with an
        error result; a process that exits first ends it with an error and is dropped (the next message resumes).
        With `gone`, a process that exits before printing anything only marks it, for the caller to try again."""
        received = False
        try:
            async for line in process.lines():
                received = True
                events = self._take(process, parser, line)
                if parser.finished and self._stopping and parser.failed:
                    events = [e for e in events if e.type is not EventType.ERROR]
                for event in events:
                    if event.type is EventType.APPROVAL_REQUEST and isinstance(line, dict):
                        self._approvals[event.data["approval_id"]] = (process, line)
                    yield await prepared(event)
                if parser.finished:
                    break
        finally:
            process.reading = False
        if parser.finished and not (self._stopping and parser.failed):
            return
        code, stderr = None, ""
        if not parser.finished:
            if not received and gone is not None and not self._stopping:
                gone.append(True)
                return
            code, stderr = await process.exit_details()
            await self._drop(process, kill=True)
        for event in closed_cards(parser.open_tools()):
            yield event
        if self._stopping:
            yield stopped_event()
        else:
            yield AgentEvent(
                EventType.ERROR,
                {"message": f"{self.cli_name} exited with code {code} before finishing", "stderr": stderr},
            )

    @staticmethod
    def _take(process: ClaudeProcess, parser: "TurnParser", line: Line) -> list[AgentEvent]:
        """A line's events, with a result's cost made the turn's own (`total_cost_usd` counts the whole process)."""
        if isinstance(line, bytes):
            return parser.feed(line)
        events = parser.take(line)
        total = line.get("total_cost_usd") if line.get("type") == "result" else None
        if isinstance(total, int | float):
            own = total - process.cost if total >= process.cost else total
            process.cost = total
            for event in events:
                if event.type is EventType.USAGE:
                    event.data["cost_usd"] = own
        return events

    # --- The session's process ------------------------------------------------------------------------------

    def _begin(self) -> None:
        if self._busy or self._proc is not None:
            raise RuntimeError("A turn is already running")
        self._busy = True
        self._stopping = False
        self._turns += 1
        self._cancel_idle()

    def _end(self) -> None:
        self._busy = False
        self._approvals.clear()
        if self._process is not None:
            self._process.reading = False  # also when the turn ended before `_follow` ran
        if self._process is None or self.idle_timeout <= 0:
            return
        try:
            self._idle_task = asyncio.get_running_loop().create_task(self._close_when_idle())
        except RuntimeError:
            pass  # no event loop (a generator closed by garbage collection)

    def _cancel_idle(self) -> None:
        if self._idle_task is not None and not self._idle_task.done():
            self._idle_task.cancel()
        self._idle_task = None

    async def _close_when_idle(self) -> None:
        """Close the process once it has been idle for `idle_timeout`, but not while a background task runs (or the
        turn Claude starts on its own when one finishes), up to `background_wait` after the turn ended."""
        ended = time.monotonic()
        await asyncio.sleep(self.idle_timeout)
        process = self._process
        if process is None:
            return
        await process.settle(ended + self.background_wait)
        if self._process is process and not self._busy:
            self._process = None
            await asyncio.shield(process.close())

    async def _drop(self, process: ClaudeProcess, kill: bool = False) -> None:
        if self._process is process:
            self._process = None
        await (process.kill() if kill else process.close())

    async def _discard(self, kill: bool = False) -> None:
        if self._process is not None:
            await self._drop(self._process, kill)

    def _instructions(self, author: str) -> str:
        base = super()._instructions(author)
        return f"{base}\n\n{DRAWINGS_NOTE}" if self.documents is not None else base

    def _permission_args(self, level: AccessLevel) -> list[str]:
        """The permission flags of an access level. Project is the hub's long-standing launch
        (HUB_CLAUDE_PERMISSION_MODE, no prompts); Full access is `bypassPermissions` (the user's deny rules still
        apply)."""
        match level:
            case AccessLevel.ASK:
                return ["--permission-mode", "acceptEdits", *HOST_PROMPTS]
            case AccessLevel.AUTO:
                return ["--permission-mode", "auto", *HOST_PROMPTS]
            case AccessLevel.FULL:
                return ["--permission-mode", "bypassPermissions", "--permission-prompts", "none"]
        return ["--permission-mode", self.permission_mode, "--permission-prompts", "none"]

    def _args(self, session_args: list[str], level: AccessLevel | None = None, mcp: bool = False) -> list[str]:
        """The launch flags of the session's process (or a one-off command's, always at Project: no one could answer
        a request there), after the command itself. `mcp`: with the allowed MCP tools (the session's chat turns only)."""
        args = [
            "-p",
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--verbose",
            *session_args,
            *self._permission_args(level or self.access_level),
            "--append-system-prompt",
            self._instructions("Claude"),
        ]
        # The only program Claude's shell may run under the hub's settings, by its bare name (decided with the user;
        # hub-doc itself refuses to write outside the outputs folder), and the MCP tools the user allowed in Settings.
        # One variadic flag holds them all.
        rules = [
            *(CLAUDE_RULES if self.documents is not None and self.documents.toolkit else ()),
            *(self._mcp_rules() if mcp else ()),
        ]
        if rules:
            args += ["--allowedTools", *rules]
        if self.model:
            args += ["--model", self.model]
        if self.effort:
            args += ["--effort", self.effort]
        for folder in self.plugin_dirs:
            args += ["--plugin-dir", str(folder)]
        for folder in self._readable_folders():
            args += ["--add-dir", str(folder)]
        return args

    def _readable_folders(self) -> list[Path]:
        """`--add-dir` folders that exist: the session's attachments, and its outputs folder unless that is already
        inside one (it is, under the attachments folder; Claude writes there through the same --add-dir)."""
        folders = [Path(folder) for folder in self.add_dirs if Path(folder).is_dir()]
        outputs = self.documents.outputs if self.documents is not None else None
        if (
            outputs is not None
            and outputs.is_dir()
            and not any(outputs.resolve().is_relative_to(folder.resolve()) for folder in folders)
        ):
            folders.append(outputs)
        return folders


def _plugin_state(folders: Sequence[Path]) -> list[tuple[str, int | None]]:
    """The skills in the plugin folders and when each SKILL.md last changed: a change means skills were toggled."""
    state: list[tuple[str, int | None]] = []
    for folder in folders:
        try:
            entries = sorted((Path(folder) / "skills").iterdir())
        except OSError:
            continue
        for entry in entries:
            try:
                changed: int | None = (entry / "SKILL.md").stat().st_mtime_ns
            except OSError:
                changed = None
            state.append((str(entry), changed))
    return state


def approval_card(request: dict[str, Any]) -> AgentEvent:
    """The APPROVAL_REQUEST for a `can_use_tool` request. "Allow for this session" is offered only when there are rules
    to remember (`session_suggestions`; the block-limit request has none)."""
    tool = request.get("tool_name") or ""
    tool_input = request.get("input") if isinstance(request.get("input"), dict) else {}
    name = request.get("display_name") or tool
    detail: dict[str, Any] = {"tool": tool, "input": tool_input}
    if request.get("blocked_path"):
        detail["path"] = request["blocked_path"]
    if isinstance(request.get("mcp_server"), dict) and request["mcp_server"].get("name"):
        detail["server"] = request["mcp_server"]["name"]
    if rule := session_rule(request):
        detail["rule"] = rule  # what "allow for this session" remembers, named on the card's button
    if tool.startswith("mcp__"):
        kind, title = "mcp", f"Use {name}"
    elif tool == "WebSearch":
        kind, title = "web", f"Search the web for “{tool_input.get('query') or ''}”"
    elif tool == "WebFetch":
        kind, title = "web", f"Fetch {tool_input.get('url') or 'a web page'}"
    elif tool in SHELL_TOOLS:
        kind = "folder" if request.get("blocked_path") else "command"
        title = f"Run `{tool_input.get('command') or ''}`"
    elif tool in FILE_TOOLS:
        kind = "file_change"
        title = f"Change {tool_input.get('file_path') or tool_input.get('notebook_path') or 'a file'}"
    else:
        kind, title = "tool", f"Use {name}"
    reasons = [r for r in (request.get("description"), request.get("decision_reason")) if isinstance(r, str) and r]
    return approval_request(
        AgentKind.CLAUDE, kind, title, detail, "\n\n".join(reasons) or None, bool(session_suggestions(request))
    )


def approval_answer(request: dict[str, Any], decision: Decision) -> dict[str, Any]:
    """The `control_response` body for a decision. "Allow for this session" sends back Claude's own suggestions with
    every destination `session`: never a settings file (`localSettings`, `projectSettings`, `userSettings`)."""
    if decision == "deny":
        return dict(DENIED)
    body: dict[str, Any] = {"behavior": "allow", "updatedInput": request.get("input") or {}}
    if decision == "allow_session":
        body["updatedPermissions"] = [
            {**suggestion, "destination": "session"} for suggestion in session_suggestions(request)
        ]
    return body


def session_suggestions(request: dict[str, Any]) -> list[dict[str, Any]]:
    """The rules "allow for this session" sends back: the request's own suggestions (`SESSION_SUGGESTIONS` types only),
    or the hub's own rule for a shell command (`hub_rule`) when Claude suggested no rule, or only rules for this exact
    command (they never match again: `git -C <repo> add one.txt`); a folder suggestion beside those is kept."""
    suggestions = [
        s
        for s in request.get("permission_suggestions") or []
        if isinstance(s, dict) and s.get("type") in SESSION_SUGGESTIONS
    ]
    rules = [s for s in suggestions if s.get("type") == "addRules"]
    hub = hub_rule(request)
    # Claude's own broader rules are its judgment; a folder alone has nothing exact to replace.
    if hub is None or (suggestions and not rules) or not all(_exact_rule(s, request) for s in rules):
        return suggestions
    return [s for s in suggestions if s.get("type") != "addRules"] + [hub]


def hub_rule(request: dict[str, Any]) -> dict[str, Any] | None:
    """The hub's rule for a shell request, or None: not a shell tool, auto mode's block-limit request (its reviewer
    judged the command dangerous), or a command `command_rule` builds nothing for."""
    tool, tool_input = request.get("tool_name"), request.get("input")
    if (
        tool not in SHELL_TOOLS
        or not isinstance(tool_input, dict)
        or request.get("decision_reason_type") == "classifier"
    ):
        return None
    rule = command_rule(tool_input.get("command"), tool)
    if rule is None:
        return None
    return {
        "type": "addRules",
        "rules": [{"toolName": tool, "ruleContent": rule}],
        "behavior": "allow",
        "destination": "session",
    }


def _exact_rule(suggestion: dict[str, Any], request: dict[str, Any]) -> bool:
    """Whether a suggestion is one rule for this tool matching only this exact command (no wildcard)."""
    rules = suggestion.get("rules")
    if not isinstance(rules, list) or len(rules) != 1 or not isinstance(rules[0], dict):
        return False
    content, command = rules[0].get("ruleContent"), (request.get("input") or {}).get("command")
    return (
        rules[0].get("toolName") == request.get("tool_name")
        and isinstance(content, str)
        and isinstance(command, str)
        and "*" not in content
        and content.strip() == command.strip()
    )


def command_rule(command: Any, tool: str) -> str | None:
    """The rule a shell command is remembered by: `git -C <folder> <SAFE_GIT subcommand> *` (`git -C "C:/x" add one.txt`
    → `git -C "C:/x" add *`), only while `<folder>` holds a `.git` (folder, or file for a worktree). Git looks for
    `<folder>/.git` before treating the folder itself as a repository, and `.git` is a protected path (writing there
    asks), so the agent can't turn an ordinary folder into a repository with hooks by writing files. None for anything
    else: chained, piped, redirected or nested commands, other programs and git subcommands, git options other than one
    leading `-C`, the plain form, or a folder `folder_ok` refuses. Only the part up to the subcommand enters the rule;
    the rest (a commit message) may quote `<` or `;`."""
    if not isinstance(command, str) or ANYWHERE.search(command) or COMPOUND.search(QUOTED.sub('""', command)):
        return None
    git = GIT_COMMAND.match(command.strip())
    if not git or git["sub"] not in SAFE_GIT or not folder_ok(git["folder"], tool):
        return None
    return f"{git['git']} -C {git['folder']} {git['sub']} *"


def folder_ok(folder: str, tool: str) -> bool:
    """Whether a `-C` folder (allow-listed characters already) reaches git as written and is a real repository: an
    absolute folder on a drive (so never an option, `@x` splatting, `~`, relative or a network share), not ending in `\`
    (it would escape what follows), no `\` outside quotes in Bash (it escapes the next character), holding `.git`."""
    quoted = folder[0] in "\"'"
    bare = folder[1:-1] if quoted else folder
    if not ABSOLUTE.fullmatch(bare) or bare.endswith("\\") or (tool == "Bash" and not quoted and "\\" in bare):
        return False
    return is_repository(Path(bare))


def is_repository(folder: Path) -> bool:
    """Whether `folder` has an entry named exactly `.git` (`exists()` ignores case on Windows, and `.GIT` isn't a
    protected path): a folder, or a worktree's or submodule's file whose `gitdir:` points into `.../.git/worktrees/<n>`
    or `.../.git/modules/<n>` (a relative one resolves against the folder). Anything else, or a read error, is no."""
    try:
        if ".git" not in os.listdir(folder):
            return False
        if (folder / ".git").is_dir():
            return True
        with open(folder / ".git", encoding="utf-8") as file:
            line = file.read(4096).splitlines()[0]
    except OSError, ValueError, IndexError:
        return False
    if not line.startswith("gitdir:"):
        return False
    target = Path(os.path.normpath(folder / line.removeprefix("gitdir:").strip())).parts
    return len(target) >= 4 and target[-3] == ".git" and target[-2] in ("worktrees", "modules")


def session_rule(request: dict[str, Any]) -> str | None:
    """The one rule "allow for this session" would remember, for the card to name ("Allow `git push *` for this
    session"); None when there are several, a folder, or a rule with no content (a whole tool)."""
    suggestions = session_suggestions(request)
    if len(suggestions) != 1 or suggestions[0].get("type") != "addRules":
        return None
    rules = suggestions[0].get("rules")
    if not isinstance(rules, list) or len(rules) != 1 or not isinstance(rules[0], dict):
        return None
    content = rules[0].get("ruleContent")
    return content if isinstance(content, str) and content else None


def user_line(prompt: str, attachments: Sequence[Attachment] = ()) -> bytes:
    """One turn's stream-json input: the text first (a command must start it), then images and PDFs as content
    blocks, within the request's budget (`claude_blocks`). Every attachment is also listed by path, with its text copy, so Claude can open the rest itself."""
    blocks, attached = [], set()
    # Within the request's page and size budget; the rest are listed by path below.
    for attachment in claude_blocks(attachments):
        try:
            data = base64.b64encode(Path(attachment.path).read_bytes()).decode("ascii")
        except OSError:
            continue  # gone from disk: the path is still listed
        source = {"type": "base64", "media_type": attachment.mime, "data": data}
        blocks.append({"type": "image" if attachment.is_image else "document", "source": source})
        attached.add(attachment.id)
    text = with_files(prompt, attachments, attached=attached)
    content = [{"type": "text", "text": text}, *blocks]
    return (json.dumps({"type": "user", "message": {"role": "user", "content": content}}) + "\n").encode("utf-8")


class TurnParser:
    """Turns Claude stream-json lines into shared AgentEvents for one turn."""

    def __init__(self, save_session: bool = True, outputs: Path | None = None) -> None:
        # False for a one-off run that isn't saved: its session id must not become the stint's.
        self.save_session = save_session
        # The session's outputs folder: images MCP tools return are saved there (`app.files.mcp_images`).
        self.outputs = outputs
        self._tools: dict[str, str] = {}  # tool names by tool_use id
        self._hidden: set[str] = set()  # ids of HIDDEN_TOOLS calls, whose results aren't shown either
        self.finished = False
        self.failed = False  # the result was an error (an interrupted turn's is `error_during_execution`)
        self._open: dict[str, None] = {}  # tool cards with no result yet, in order
        self._limit_reported = False
        self._last_plan: list[dict[str, str]] | None = None

    def feed(self, line: bytes) -> list[AgentEvent]:
        text = line.decode("utf-8", "replace").strip()
        if not text:
            return []
        try:
            raw = json.loads(text)
        except json.JSONDecodeError:
            return [AgentEvent(EventType.ERROR, {"message": "Unparseable output line", "line": text[:2000]})]
        return self.take(raw) if isinstance(raw, dict) else []

    def take(self, raw: dict[str, Any]) -> list[AgentEvent]:
        """One parsed line's events, the first carrying the raw line."""
        events = self.parse(raw)
        if events:
            events[0].raw = raw
        for event in events:
            if event.type is EventType.TOOL_USE and event.data.get("tool_use_id"):
                self._open[event.data["tool_use_id"]] = None
            elif event.type is EventType.TOOL_RESULT:
                self._open.pop(event.data.get("tool_use_id"), None)
        return events

    def open_tools(self) -> list[str]:
        """Tool cards still without a result (a stopped turn closes them: `cli.closed_cards`)."""
        return list(self._open)

    def parse(self, raw: dict[str, Any]) -> list[AgentEvent]:
        match raw.get("type"), raw.get("subtype"):
            case "system", "init":
                return [
                    AgentEvent(
                        EventType.STARTED,
                        {
                            "session_id": raw.get("session_id") if self.save_session else None,
                            "model": raw.get("model"),
                            "permission_mode": raw.get("permissionMode"),
                            "cwd": raw.get("cwd"),
                            # What Claude can use this turn, for the `/` menu; the orchestrator takes it
                            # out before saving the event (the raw line keeps it).
                            "capabilities": claude_capabilities(raw),
                            # Its MCP servers and tools, for Settings' allow list (taken out before saving, too).
                            "mcp_tools": (
                                tools.model_dump(mode="json") if (tools := claude_init_list(raw)) is not None else None
                            ),
                        },
                    )
                ]
            case "system", "permission_denied":
                return [
                    AgentEvent(
                        EventType.PERMISSION_DENIED,
                        {
                            "tool_name": raw.get("tool_name"),
                            "tool_use_id": raw.get("tool_use_id"),
                            "reason": raw.get("decision_reason"),
                        },
                    )
                ]
            case "control_request", _ if (raw.get("request") or {}).get("subtype") == "can_use_tool":
                return [approval_card(raw["request"])]
            case "system", "compact_boundary":
                return [compacted_notice(raw.get("compact_metadata") or {})]
            case "assistant", _:
                return self._assistant(raw)
            case "user", _:
                return self._tool_results(raw)
            case "rate_limit_event", _:
                return self._rate_limit(raw)
            case "result", _:
                return self._result(raw)
        # thinking_tokens, hook events and anything new are not shown in the UI.
        return []

    def _assistant(self, raw: dict[str, Any]) -> list[AgentEvent]:
        parent = raw.get("parent_tool_use_id")
        events = []
        for block in _content_blocks(raw):
            if block.get("type") == "text":
                text, plan = split_plan(block.get("text", "").replace(NEEDS_INPUT_MARKER, "").rstrip())
                if text:
                    events.append(AgentEvent(EventType.MESSAGE, {"text": text, "parent_tool_use_id": parent}))
                # The main agent's checklist under PLAN_MARKER, only when it changed.
                if plan and parent is None and plan != self._last_plan:
                    self._last_plan = plan
                    events.append(AgentEvent(EventType.PLAN, {"items": plan}))
            elif block.get("type") == "tool_use" and block.get("name") == "TodoWrite" and parent is None:
                # The to-do list, when the CLI offers it (2.1.310 headless doesn't): a plan event, not a tool row.
                todos = (block.get("input") or {}).get("todos") or []
                items = [{"text": t.get("content") or "", "status": t.get("status") or "pending"} for t in todos]
                events.append(AgentEvent(EventType.PLAN, {"items": items}))
            elif block.get("type") == "tool_use" and block.get("name") in HIDDEN_TOOLS:
                self._hidden.add(block.get("id"))
            elif block.get("type") == "tool_use":
                self._tools[block.get("id")] = block.get("name") or ""
                events.append(
                    AgentEvent(
                        EventType.TOOL_USE,
                        {
                            "tool_use_id": block.get("id"),
                            "name": block.get("name"),
                            "input": block.get("input", {}),
                            "parent_tool_use_id": parent,
                        },
                    )
                )
        return events

    def _tool_results(self, raw: dict[str, Any]) -> list[AgentEvent]:
        blocks = [
            block
            for block in _content_blocks(raw)
            if block.get("type") == "tool_result" and block.get("tool_use_id") not in self._hidden
        ]
        events, mcp = [], []
        for block in blocks:
            tool = self._tools.get(block.get("tool_use_id") or "", "")
            events.append(
                AgentEvent(
                    EventType.TOOL_RESULT,
                    {
                        "tool_use_id": block.get("tool_use_id"),
                        "is_error": bool(block.get("is_error")),
                        "content": _text_of(block.get("content")),
                        "parent_tool_use_id": raw.get("parent_tool_use_id"),
                    },
                )
            )
            if tool.startswith("mcp__"):
                mcp.append((events[-1], block, tool.split("__")[-1]))
        if mcp:
            outputs = self.outputs

            def save() -> None:
                """The MCP results' images to the outputs folder (run off the event loop: `prepared`); their base64
                leaves the line for notes, in the tool_result blocks and in `tool_use_result` (the line's copy of its
                results, given every note in order)."""
                every: list[str] = []
                for event, block, tool in mcp:
                    notes = keep_images(block.get("content"), tool, outputs)
                    if notes:
                        event.data["content"] = "\n".join(part for part in (event.data["content"], *notes) if part)
                    every += notes
                if every:
                    replace_images(raw.get("tool_use_result"), every)

            events[0].prepare = save
        # `tool_use_result` describes the message's one tool result; an edit's has the structured patch.
        if len(events) == 1 and (diffs := claude_diffs(raw.get("tool_use_result"))):
            events[0].data["diffs"] = diffs
        return events

    def _rate_limit(self, raw: dict[str, Any]) -> list[AgentEvent]:
        info = raw.get("rate_limit_info") or {}
        data = {
            "status": info.get("status"),
            "rate_limit_type": info.get("rateLimitType"),
            "resets_at": info.get("resetsAt"),
            "windows": info.get("unifiedWindows"),
        }
        if info.get("status") == "rejected":
            self._limit_reported = True
            return [AgentEvent(EventType.LIMIT_REACHED, data)]
        return [AgentEvent(EventType.RATE_LIMIT, data)]

    def _result(self, raw: dict[str, Any]) -> list[AgentEvent]:
        self.finished = True
        self.failed = bool(raw.get("is_error")) or raw.get("subtype") != "success"
        text = raw.get("result") or ""
        events = [
            AgentEvent(
                EventType.USAGE,
                {
                    "cost_usd": raw.get("total_cost_usd"),
                    "num_turns": raw.get("num_turns"),
                    "duration_ms": raw.get("duration_ms"),
                    "usage": raw.get("usage"),
                },
            )
        ]

        if raw.get("is_error") or raw.get("subtype") != "success":
            if self._limit_reported:
                return events
            if LIMIT_TEXT.search(text):
                events.append(AgentEvent(EventType.LIMIT_REACHED, {"message": text}))
            else:
                events.append(
                    AgentEvent(
                        EventType.ERROR,
                        {"subtype": raw.get("subtype"), "message": text, "errors": raw.get("errors")},
                    )
                )
        elif (text := split_plan(text)[0]).rstrip().endswith(NEEDS_INPUT_MARKER):
            events.append(AgentEvent(EventType.QUESTION, {"text": text.replace(NEEDS_INPUT_MARKER, "").rstrip()}))
        else:
            events.append(
                AgentEvent(
                    EventType.COMPLETED,
                    {"text": text, "permission_denials": len(raw.get("permission_denials") or [])},
                )
            )
        return events


def compacted_notice(meta: dict[str, Any]) -> AgentEvent:
    """A `NOTICE` for a compaction: `/compact` (trigger manual) or Claude's own when the context fills (auto)."""
    trigger = meta.get("trigger") or "manual"
    before, after = meta.get("pre_tokens"), meta.get("post_tokens")
    message = "Conversation compacted" if trigger == "manual" else "Claude compacted the conversation on its own"
    if isinstance(before, int) and isinstance(after, int):
        message += f" · {_tokens(before)} → {_tokens(after)} tokens"
    return AgentEvent(
        EventType.NOTICE,
        {"message": message, "reason": "compacted", "trigger": trigger, "pre_tokens": before, "post_tokens": after},
    )


def _tokens(count: int) -> str:
    return f"{count / 1000:.1f}k" if count >= 1000 else str(count)


def _content_blocks(raw: dict[str, Any]) -> list[dict[str, Any]]:
    message = raw.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    return [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []


def _text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    return ""
