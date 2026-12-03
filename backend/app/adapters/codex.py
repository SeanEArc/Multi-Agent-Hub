"""Codex adapter: drives the official `codex` CLI through `codex app-server` (`app.adapters.codex_server`), one
server per session (revision 11; `codex exec` is gone).

Behavior verified against codex-cli 0.164.0 (ChatGPT login, Windows):
- A new task is `thread/start {cwd, model, approvalPolicy, sandbox, developerInstructions}`, then
  `turn/start {threadId, input, model, effort, approvalPolicy, sandboxPolicy}`; a reply is another `turn/start` on
  the same thread. The thread id is the native session id. A new server (after an idle close, a crash, a backend
  restart or a stop) must `thread/resume` the thread first.
- A thread keeps the developer instructions it started with (neither `thread/resume` nor `config` changes them), so
  they hold only what is fixed for the session; the hub library's skills go as a text item at the top of a turn's
  input, when they change. The thread doesn't remember writable roots either, so the sandbox policy (the outputs
  folder as the one extra writable root) goes with every turn, with model and effort.
- `input` holds text items and `localImage {path}` items; Codex echoes it back as a `userMessage` item.
- Items: `agentMessage {text, phase: commentary|final_answer}`, `reasoning`, `commandExecution` (camelCase
  `aggregatedOutput`, `exitCode`; the command wrapped in PowerShell), `fileChange` (each change with its own
  `diff`: the content for an add, a unified hunk for an update), `mcpToolCall`, `webSearch`, `plan`,
  `contextCompaction`. Item ids are unique across turns. Quick items can arrive completed without a start.
- `thread/tokenUsage/updated` follows every model call: `last` is that call's usage, `total` restarts with each
  server, so a turn's tokens are the sum of its calls' `last`. `account/rateLimits/updated` carries the plan's
  windows. The model is in the `thread/start`/`thread/resume` reply, or `model/rerouted` when Codex switches.
- A usage limit is `codexErrorInfo: "usageLimitExceeded"` on the `error` notification or `turn.error` (and the
  rate-limit snapshot's `rateLimitReachedType`). `error` with `willRetry: true` is a retry, not the turn's end.
- `turn/interrupt` ends the turn at once, but a running command gets no `item/completed` and its process keeps
  running under the server, so a stop closes the open tool cards itself and kills the server's process tree.
- With `approvalPolicy: "never"` no approval requests arrive; a blocked action simply fails (a command with exit
  code 1 and "Access denied").
- Access levels (revision 7, `sub-agents/runs/2026-11-30-rev7-access-probe/probe.md`): Ask sends `approvalPolicy:
  "on-request"`, so an escalation (network, a write outside the workspace, git's `.git` lock) arrives as
  `item/commandExecution/requestApproval {reason, command, cwd, availableDecisions, ...}`,
  `item/fileChange/requestApproval {itemId, reason}` (the paths are on the `fileChange` item) or
  `mcpServer/elicitation/request {serverName, message, _meta: {codex_approval_kind, tool_params, persist?}}`, and
  waits for its answer while the turn goes on; an accepted escalation reruns outside the sandbox. `acceptForSession`
  is remembered by the app server (round 4), although `availableDecisions` lists only `accept`, an exec-policy
  amendment and `cancel`. An MCP "for this session" is remembered only when the request's `_meta.persist` offers
  `session` (`mcp_approval_meta.rs`; a server in `prompt` or `writes` mode offers nothing). Auto adds
  `approvalsReviewer: "auto_review"` (thread and every turn): escalations go to Codex's reviewer, reported as
  `item/autoApprovalReview/started|completed {review: {status, riskLevel, userAuthorization, rationale}, action}` (plus
  a duplicate `guardianWarning`), never to the hub; the reviewer interrupts the turn after repeated denials. Auto and
  Full access set `config: {web_search: "live"}`; Full access is `danger-full-access` with `approvalPolicy: never`.
- Images (revision 5, probe 2026-11-29): `imageGeneration` starts as `{status: "in_progress", result: ""}` and
  completes as `{status: "completed", revisedPrompt, savedPath, transparentBackground, failure, result}`, where
  `result` is the whole image in base64 (hundreds of KB) and `savedPath` is
  `$CODEX_HOME/generated_images/<thread id>/<item id>.png`. A failure is `{type: "usageLimitExceeded", limitId,
  resetsAt}`. The turn goes on either way.
The hub never reads Codex's own files (its session logs or login): everything comes from the protocol, except a
generated image's file inside `generated_images`, which the orchestrator copies into the session's attachments.
"""

import asyncio
import contextlib
import json
import logging
import re
import shutil
import time
from collections.abc import AsyncGenerator, Sequence
from pathlib import Path
from typing import Any

from app.adapters import codex_commands
from app.adapters.base import AgentAdapter, AgentEvent, Decision, EventType, approval_request, prepared
from app.adapters.cli import (
    NEEDS_INPUT_MARKER,
    PLAN_MARKER,
    agent_env,
    agent_instructions,
    closed_cards,
    split_plan,
    stopped_event,
)
from app.adapters.codex_server import REQUEST_TIMEOUT, AppServer, AppServerError
from app.adapters.diffs import file_diff, hunks
from app.adapters.runner import HostRunner, Runner
from app.files.attachments import Attachment, with_files
from app.files.mcp_images import keep_images
from app.mcp_tools import McpListError, codex_overrides, codex_status_list, override_servers
from app.model_list import default_codex_home
from app.models import AccessLevel, AgentKind, McpToolList

log = logging.getLogger(__name__)

# The npm package's `codex` launcher is a .cmd / .ps1 / node script; the native binary
# ships in a per-platform package next to it.
NPM_NATIVE_BINARIES = [
    Path("node_modules/@openai/codex/node_modules/@openai/codex-win32-x64/vendor/x86_64-pc-windows-msvc/bin/codex.exe"),
    Path(
        "node_modules/@openai/codex/node_modules/@openai/codex-win32-arm64/vendor/aarch64-pc-windows-msvc/bin/codex.exe"
    ),
]
# Codex runs commands through PowerShell; show the command itself, not the wrapper. The command
# is double-quoted, or single-quoted with each ' inside written as ''.
POWERSHELL_WRAPPER = re.compile(
    r"""^"?[^"]*powershell(?:\.exe)?"? -Command (?:"(?P<double>.*)"|'(?P<single>.*)')$""", re.IGNORECASE | re.DOTALL
)
TOOL_NAMES = {
    "commandExecution": "Shell",
    "fileChange": "Edit",
    "webSearch": "WebSearch",
    "imageGeneration": "GenerateImage",
}
TOOL_ITEMS = {*TOOL_NAMES, "mcpToolCall"}
MCP_PAGES = 100  # `mcpServerStatus/list` pages read at most (a refresh), in case a cursor never ends
# Shown when Codex wouldn't start with the allowed MCP tools (codex-cli 0.164 exits with "invalid transport in
# `mcp_servers.<name>`" for a server that isn't in its config.toml) and the turn ran without them.
REFUSED_NOTE = (
    "Codex wouldn't start with the MCP tools allowed in Settings (a server that is no longer in its "
    "config.toml?), so this turn runs without them: they ask as usual. Press Refresh for Codex under MCP "
    "tools in Settings to update the list."
)
# Where Codex saves the images it generates, inside CODEX_HOME. The hub copies only files from there.
IMAGES_FOLDER = "generated_images"
# Developer instructions: the hub shows each generated image itself, so Codex needn't copy it into the outputs folder
# (the user saw it twice: once as the image, once as the copy).
IMAGES_NOTE = (
    "Images you make with your image generation tool appear in the user's chat by themselves, and "
    "Multi-Agent Hub keeps a copy of each. Don't copy them into the outputs folder or the project unless "
    "the user asks for a file there."
)
PLAN_STATUS = {"inProgress": "in_progress", "completed": "completed", "pending": "pending"}
# Usage windows by length in minutes, named like Claude's so the UI meter labels them.
WINDOW_NAMES = {300: "five_hour", 10080: "seven_day"}
USAGE_LIMIT = "usageLimitExceeded"
IDLE_TIMEOUT = 900.0  # HUB_CODEX_IDLE_TIMEOUT
STOP_GRACE = 3.0  # how long a stop waits for an interrupted turn to end before killing the server
NO_SKILLS = "No skills from Multi-Agent Hub are on now: ignore the hub skills listed earlier in this conversation."
# Approvals (revision 7): each request's answer, by method and decision. Never an exec-policy or network-rule
# amendment, and never an MCP `persist: "always"` (both write the user's Codex config).
DECISIONS = {"allow": "accept", "allow_session": "acceptForSession", "deny": "decline"}
MCP_ANSWERS: dict[str, dict[str, Any]] = {
    "allow": {"action": "accept", "content": {}},
    "allow_session": {"action": "accept", "content": {}, "_meta": {"persist": "session"}},
    "deny": {"action": "decline"},
}


class CodexCliNotFound(RuntimeError):
    pass


def find_codex(configured: str | None = None) -> str:
    """The native codex.exe: the configured path, a codex.exe on PATH, or the one inside the npm install."""
    if configured:
        if not Path(configured).is_file():
            raise CodexCliNotFound(f"HUB_CODEX_PATH points to {configured}, which does not exist.")
        return configured
    path = shutil.which("codex")
    if path is None:
        raise CodexCliNotFound("`codex` is not on PATH. Install the Codex CLI and log in.")
    if Path(path).suffix.lower() == ".exe":
        return path
    # Never run the npm launchers: .cmd re-parses arguments through cmd.exe.
    for relative in NPM_NATIVE_BINARIES:
        native = Path(path).parent / relative
        if native.is_file():
            return str(native)
    raise CodexCliNotFound(f"Found {path} but not the native codex.exe next to it; set HUB_CODEX_PATH.")


class CodexAdapter(AgentAdapter):
    kind = AgentKind.CODEX

    def __init__(
        self,
        cwd: Path,
        model: str | None = None,
        native_session_id: str | None = None,
        sandbox: str = "workspace-write",
        command: Sequence[str] | None = None,
        runner: Runner | None = None,
        effort: str | None = None,
        skill_instructions: str | None = None,
        review_base: str | None = None,
        idle_timeout: float = IDLE_TIMEOUT,
        request_timeout: float = REQUEST_TIMEOUT,
        images_dir: Path | None = None,
    ) -> None:
        self.cwd = Path(cwd)
        # Codex's folder of generated images: an image item's file is passed on only from inside it.
        self.images_dir = Path(images_dir) if images_dir is not None else default_codex_home() / IMAGES_FOLDER
        self._command = list(command or [find_codex()])
        self.runner = runner or HostRunner()
        # The hub library's skills that are on for Codex, sent at the top of a turn's input when they change.
        self.skill_instructions = skill_instructions
        # What `/review` compares against in a worktree session: the commit its branch started from.
        self.review_base = review_base
        self.model = model
        # Reasoning effort for each turn; None leaves Codex's default for the model.
        self.effort = effort
        # The sandbox at the Project, Ask and Auto levels (HUB_CODEX_SANDBOX); Full access has none.
        self.sandbox = sandbox
        self.idle_timeout = idle_timeout
        self.request_timeout = request_timeout
        self._session_id = native_session_id
        self._server: AppServer | None = None  # the session's app server, while it runs
        self._loaded_on: AppServer | None = None  # the server the session's thread is loaded in
        self._loaded_search: str | None = None  # the `web_search` it was loaded with (a thread load is the only way)
        self._server_args: list[str] = []  # the allowed MCP tools' `-c` overrides the server was launched with
        # Overrides Codex refused to start with (an allowed server missing from its config.toml): left out until the
        # allow list changes, and a note for the next turn.
        self._refused_args: list[str] | None = None
        self._refused_stamp: str | None = None  # `mcp_list_stamp` when they were refused
        self._refused_note = False
        self._oneoff: AppServer | None = None  # a summary's short-lived server
        self._skills_sent: str | None = None  # the skills block last sent (None: nothing sent by this adapter)
        self._busy = False  # a turn or command is running
        self._running: tuple[str, str] | None = None  # (thread, turn) of the running turn
        self._stopping = False
        self._idle_task: asyncio.Task[None] | None = None
        # The running turn's pending approval requests by approval id: (their server, the whole request).
        self._approvals: dict[str, tuple[AppServer, dict[str, Any]]] = {}

    @property
    def native_session_id(self) -> str | None:
        return self._session_id

    # --- Turns ---------------------------------------------------------------------------------------

    def start_task(self, prompt: str, attachments: Sequence[Attachment] = ()) -> AsyncGenerator[AgentEvent]:
        if self._session_id is not None:
            raise RuntimeError("Task already started; use send_reply")
        return self._turn(prompt, attachments)

    def send_reply(self, reply: str, attachments: Sequence[Attachment] = ()) -> AsyncGenerator[AgentEvent]:
        if self._session_id is None:
            raise RuntimeError("No task started; use start_task")
        return self._turn(reply, attachments)

    async def _turn(self, text: str, attachments: Sequence[Attachment]) -> AsyncGenerator[AgentEvent]:
        self._begin()
        try:
            try:
                server = await self._open()
                if self._stopping:  # a stop that came in while the server was starting
                    await self._discard()
                    yield self._stopped()
                    return
                if self._refused_note:
                    self._refused_note = False
                    yield AgentEvent(EventType.NOTICE, {"message": REFUSED_NOTE, "reason": "mcp_allow_list_skipped"})
                for event in await self._load_thread(server):
                    yield event
                server.forward_approvals = self.access_level in (AccessLevel.ASK, AccessLevel.AUTO)
                params, skills = self._turn_params(text, attachments)
                server.drain()
                reply = await server.request("turn/start", params)
            except (AppServerError, OSError) as exc:
                await self._discard()
                if self._stopping:  # the stop closed the server under the request
                    yield self._stopped()
                else:
                    yield AgentEvent(EventType.ERROR, {"message": f"Codex couldn't start the turn: {exc}"})
                return
            self._skills_sent = skills
            parser = TurnParser(
                self._session_id or "",
                (reply.get("turn") or {}).get("id") or "",
                self.images_dir,
                self.documents.outputs if self.documents is not None else None,
            )
            self._running = (parser.thread, parser.turn)
            async for event in self._follow(server, parser):
                yield event
        finally:
            self._end()

    def summarize(self, prompt: str, instructions: str) -> AsyncGenerator[AgentEvent]:
        return self._summary(prompt, instructions)

    async def mcp_tool_list(self, timeout: float) -> McpToolList:
        """`mcpServerStatus/list`, every page, on a short-lived app server of its own (no thread, no turn, the user's
        own config). Only names and auth statuses are kept (`codex_status_list`)."""
        server = AppServer(self._command, self.cwd, self.runner, agent_env(None), timeout)
        pages: list[list[Any]] = []
        try:
            async with asyncio.timeout(timeout):
                await server.start()
                cursor = None
                for _ in range(MCP_PAGES):
                    reply = await server.request(
                        "mcpServerStatus/list", _without_none({"detail": "toolsAndAuthOnly", "cursor": cursor})
                    )
                    pages.append(reply.get("data") if isinstance(reply.get("data"), list) else [])
                    cursor = reply.get("nextCursor")
                    if not isinstance(cursor, str) or not cursor:
                        break
        except TimeoutError:
            raise McpListError(f"Codex didn't list its MCP servers within {timeout:g} seconds") from None
        except (AppServerError, OSError) as exc:
            raise McpListError(f"Codex couldn't list its MCP servers: {exc}") from None
        finally:
            await server.close()
        return codex_status_list(pages)

    async def _summary(self, prompt: str, instructions: str) -> AsyncGenerator[AgentEvent]:
        """An ephemeral, read-only thread on a short-lived server: no session file, the session's thread untouched."""
        server = AppServer(self._command, self.cwd, self.runner, agent_env(self.documents), self.request_timeout)
        self._oneoff = server
        try:
            try:
                await server.start()
                started = await server.request(
                    "thread/start", {**self._thread_settings("read-only", instructions), "ephemeral": True}
                )
                thread = (started.get("thread") or {}).get("id") or ""
                reply = await server.request(
                    "turn/start",
                    _without_none(
                        {
                            "threadId": thread,
                            "input": [_text(prompt)],
                            "model": self.model,
                            "approvalPolicy": "never",
                            "sandboxPolicy": {"type": "readOnly"},
                        }
                    ),
                )
            except (AppServerError, OSError) as exc:
                yield AgentEvent(EventType.ERROR, {"message": f"Codex couldn't start the summary: {exc}"})
                return
            async for event in self._follow(server, TurnParser(thread, (reply.get("turn") or {}).get("id") or "")):
                yield event
        finally:
            self._oneoff = None
            await server.close()

    async def _follow(self, server: AppServer, parser: "TurnParser") -> AsyncGenerator[AgentEvent]:
        """The turn's events until it ends; an interrupted turn, or a server that exits, ends it here."""
        async for message in server.notifications():
            for event in parser.parse(message):
                if event.type is EventType.APPROVAL_REQUEST:
                    self._approvals[event.data["approval_id"]] = (server, message)
                yield await prepared(event)
            if parser.finished:
                break
        if parser.finished and parser.status != "interrupted":
            return
        # Interrupted (its commands may still run) or the server exited: no command may outlive the turn.
        exited = not parser.finished
        if exited or parser.open_commands:
            code, stderr = await server.exit_details() if exited else (None, "")
            await self._drop(server)
        for event in parser.close_open():
            yield event
        if parser.tokens:
            yield parser.usage_event()
        if self._stopping:
            yield self._stopped()
        elif not exited and parser.refused:
            yield parser.reviewer_pause()  # the reviewer's breaker stopped the turn after repeated denials
        elif not exited:
            yield AgentEvent(EventType.ERROR, {"message": "Codex interrupted the turn"})
        else:
            yield AgentEvent(
                EventType.ERROR,
                {"message": f"Codex's app server exited with code {code} before the turn finished", "stderr": stderr},
            )

    @staticmethod
    def _stopped() -> AgentEvent:
        return stopped_event()

    async def stop(self) -> None:
        """Interrupt the running turn; kill the server's process tree if it doesn't end in a few seconds (a running
        command or a command's turn, which has no interrupt of its own). The next message resumes the thread."""
        if self._oneoff is not None:
            self._stopping = True
            await self._oneoff.close()
        if not self._busy:
            return
        self._stopping = True
        server, running = self._server, self._running
        if server is not None and running is not None:
            with contextlib.suppress(AppServerError):
                await server.request(
                    "turn/interrupt", {"threadId": running[0], "turnId": running[1]}, timeout=STOP_GRACE
                )
            deadline = time.monotonic() + STOP_GRACE
            while self._busy and self._running == running and time.monotonic() < deadline:
                await asyncio.sleep(0.05)
            if self._running != running:
                return  # ended (the turn closes the server itself if a command was left running)
        await self._discard()

    async def answer_approval(self, approval_id: str, decision: Decision) -> None:
        server, request = self._approvals.pop(approval_id)
        answers = (
            MCP_ANSWERS
            if request.get("method") == "mcpServer/elicitation/request"
            else {key: {"decision": value} for key, value in DECISIONS.items()}
        )
        await server.respond(request.get("id"), answers[decision])

    async def close(self) -> None:
        """End the session's app server (session deleted, handed off, idle or the backend stopping)."""
        self._cancel_idle()
        await self._discard()

    def run_command(self, command: str) -> AsyncGenerator[AgentEvent]:
        """One of Codex's commands (`codex_commands.COMMANDS`), on the session's app server."""
        name, _, rest = command.strip().removeprefix("/").partition(" ")
        if self._busy:
            raise RuntimeError("A turn is already running")
        return codex_commands.run(self, name, rest.strip())

    # --- The session's server -------------------------------------------------------------------------

    def _begin(self) -> None:
        if self._busy:
            raise RuntimeError("A turn is already running")
        self._busy = True
        self._stopping = False
        self._cancel_idle()

    def _end(self) -> None:
        self._busy = False
        self._running = None
        self._approvals.clear()
        if self._server is not None:
            self._server.forward_approvals = False
        if self._server is None or not self.idle_timeout:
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
        await asyncio.sleep(self.idle_timeout)
        server, self._server = self._server, None
        if server is not None:
            await asyncio.shield(server.close())

    async def _open(self, mcp: bool = True) -> AppServer:
        """The session's app server, started (with the turns' environment) if it isn't running. Web search is set only
        when a thread loads, and the allowed MCP tools only at launch (`-c` overrides), so a change to either starts a
        new server, which resumes the thread with it. `mcp=False` (a review) wants a server without them."""
        overrides = self._mcp_overrides() if mcp else []
        if self._refused_stamp != self.mcp_list_stamp:
            self._refused_args = None  # a Refresh stored a new tool list since: try the allow list again
        if overrides and overrides == self._refused_args:
            overrides = []  # refused at the last start; tried again once the allow list or the tool list changes
        if self._server is not None and (
            not self._server.alive
            or self._server_args != overrides
            or (self._loaded_on is self._server and self._loaded_search != self._web_search())
        ):
            await self._discard()
        if self._server is None:
            server = AppServer(
                self._command, self.cwd, self.runner, agent_env(self.documents), self.request_timeout, args=overrides
            )
            try:
                await server.start()
                if overrides:
                    self._refused_args = None  # a clean start with the allow list
            except (AppServerError, OSError) as exc:
                # Codex names a server it refused (one missing from config.toml: "invalid transport in
                # `mcp_servers.<name>`"); an OSError may be the command line itself. Either way, once more without
                # the allow list rather than no Codex at all.
                named = any(f"mcp_servers.{name}" in server.startup_error for name in override_servers(overrides))
                if not overrides or (isinstance(exc, AppServerError) and not named):
                    raise
                log.warning(
                    "Codex wouldn't start with the MCP allow list, starting without it: %s",
                    server.startup_error[-300:] or exc,
                )
                self._refused_args, self._refused_stamp, self._refused_note = overrides, self.mcp_list_stamp, True
                overrides = []
                server = AppServer(
                    self._command, self.cwd, self.runner, agent_env(self.documents), self.request_timeout
                )
                await server.start()
            self._server, self._server_args = server, overrides
        return self._server

    def _mcp_overrides(self) -> list[str]:
        """The allowed MCP tools as launch overrides (revision 7 PR 3); none at Full access, which asks nothing."""
        return [] if self.access_level is AccessLevel.FULL else codex_overrides(self.mcp_tools)

    async def _drop(self, server: AppServer) -> None:
        if self._server is server:
            self._server = None
        await server.close()

    async def _discard(self) -> None:
        if self._server is not None:
            await self._drop(self._server)

    async def _load_thread(self, server: AppServer) -> list[AgentEvent]:
        """Start the session's thread, or resume it in a server that hasn't loaded it; STARTED/MODEL with its model."""
        if self._session_id is None:
            reply = await server.request("thread/start", self._thread_settings())
            thread = (reply.get("thread") or {}).get("id")
            if not thread:
                raise AppServerError("Codex didn't start a thread")
            self._session_id, self._loaded_on, self._loaded_search = thread, server, self._web_search()
            return [
                AgentEvent(
                    EventType.STARTED, _without_none({"session_id": thread, "model": reply.get("model")}), raw=reply
                )
            ]
        if self._loaded_on is server:
            return []
        reply = await server.request(
            "thread/resume", {"threadId": self._session_id, "excludeTurns": True, **self._thread_settings()}
        )
        self._loaded_on, self._loaded_search = server, self._web_search()
        return [AgentEvent(EventType.MODEL, {"model": reply["model"]})] if reply.get("model") else []

    def _thread_settings(self, sandbox: str | None = None, instructions: str | None = None) -> dict[str, Any]:
        """`thread/start` and `thread/resume` params. A one-off thread (a summary or review, with its own `sandbox`)
        asks nothing; the session's thread gets its access level's (Auto and Full access also search the web live)."""
        level = AccessLevel.PROJECT if sandbox is not None else self.access_level
        return _without_none(
            {
                "cwd": str(self.cwd),
                "model": self.model,
                **_approvals(level),
                "sandbox": sandbox or self._sandbox_mode(),
                "config": {"web_search": search} if (search := self._web_search(level)) else None,
                # Fixed for the session (a thread keeps its first ones): HEADLESS_PROMPT, the outputs folder, hub-doc and
                # how generated images reach the user.
                "developerInstructions": instructions
                or f"{agent_instructions(self.documents, 'Codex')}\n\n{IMAGES_NOTE}",
            }
        )

    def _turn_params(self, text: str, attachments: Sequence[Attachment]) -> tuple[dict[str, Any], str]:
        """`turn/start`'s params, and the skills block they bring Codex up to date with.

        Images go as `localImage` items; every attachment is listed in the text by path with its text copy, which
        Codex reads with its shell. The skills block leads the input when it changed since the last turn."""
        images = [a for a in attachments if a.is_image and Path(a.path).is_file()]
        skills = self.skill_instructions or ""
        items = []
        if skills != (self._skills_sent if self._skills_sent is not None else ""):
            items.append(_text(skills or NO_SKILLS))
        items.append(_text(with_files(text, attachments, attached={a.id for a in images})))
        items += [{"type": "localImage", "path": a.path} for a in images]
        params = _without_none(
            {
                "threadId": self._session_id,
                "input": items,
                "model": self.model,
                "effort": self.effort,
                **_approvals(self.access_level),
                "sandboxPolicy": self._sandbox_policy(),
            }
        )
        return params, skills

    def _sandbox_policy(self) -> dict[str, Any]:
        """The thread doesn't keep writable roots, so every turn sends them: the outputs folder is the one extra root,
        never the whole session folder (the sandbox could then clear an original's read-only flag, probe 2026-11-21).
        %TEMP% stays writable, as under `codex exec` before (hub-doc's Office lock folder and many tools need it)."""
        sandbox = self._sandbox_mode()
        if sandbox == "read-only":
            return {"type": "readOnly"}
        if sandbox == "danger-full-access":
            return {"type": "dangerFullAccess"}
        roots = [str(self.documents.outputs)] if self.documents is not None else []
        return {
            "type": "workspaceWrite",
            "writableRoots": roots,
            "networkAccess": False,
            "excludeTmpdirEnvVar": False,
            "excludeSlashTmp": False,
        }

    def _web_search(self, level: AccessLevel | None = None) -> str | None:
        """Auto and Full access search the web live; the others leave Codex's default (`cached`)."""
        return "live" if (level or self.access_level) in (AccessLevel.AUTO, AccessLevel.FULL) else None

    def _sandbox_mode(self) -> str:
        return "danger-full-access" if self.access_level is AccessLevel.FULL else self.sandbox


def _approvals(level: AccessLevel) -> dict[str, Any]:
    """Who approves an escalation at `level`: nobody (Project, Full access), the user (Ask) or Codex's reviewer (Auto)."""
    if level is AccessLevel.ASK:
        return {"approvalPolicy": "on-request"}
    if level is AccessLevel.AUTO:
        return {"approvalPolicy": "on-request", "approvalsReviewer": "auto_review"}
    return {"approvalPolicy": "never"}


def approval_card(method: str, params: dict[str, Any], item: dict[str, Any] | None) -> AgentEvent:
    """The APPROVAL_REQUEST for one of Codex's approval requests; `item` is the item it is about, when started."""
    reason = params.get("reason") or params.get("message")
    if method == "item/commandExecution/requestApproval":
        command = _unwrap_shell(params.get("command") or (item or {}).get("command") or "")
        return approval_request(
            AgentKind.CODEX, "command", f"Run `{command}`", {"command": command, "cwd": params.get("cwd")}, reason, True
        )
    if method == "item/fileChange/requestApproval":
        paths = [c.get("path") for c in (item or {}).get("changes") or [] if isinstance(c, dict) and c.get("path")]
        title = f"Change {', '.join(paths)}" if paths else "Change files"
        return approval_request(
            AgentKind.CODEX, "file_change", title, {"paths": paths, "grant_root": params.get("grantRoot")}, reason, True
        )
    meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
    tool = (item or {}).get("tool") or ""
    persist = meta.get("persist")
    remembered = persist == "session" or (isinstance(persist, list) and "session" in persist)
    return approval_request(
        AgentKind.CODEX,
        "mcp",
        f"Use {tool or 'a tool'} from {params.get('serverName')}",
        {
            "server": params.get("serverName"),
            "tool": tool,
            "input": meta.get("tool_params") or (item or {}).get("arguments"),
        },
        reason,
        remembered,
    )


def _text(text: str) -> dict[str, Any]:
    return {"type": "text", "text": text}


def _without_none(values: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in values.items() if value is not None}


def is_usage_limit(error: dict[str, Any] | None) -> bool:
    """Whether a `TurnError` is the plan's usage limit (by its code, never its text)."""
    return isinstance(error, dict) and error.get("codexErrorInfo") == USAGE_LIMIT


def limit_reached(snapshot: dict[str, Any]) -> bool:
    """Whether an `account/rateLimits/updated` snapshot says the plan's limit is reached."""
    return bool(snapshot.get("rateLimitReachedType"))


def turn_failure(error: dict[str, Any], fallback: str, reached: bool = False) -> AgentEvent:
    """A failed turn's (or command turn's) event: LIMIT_REACHED for the plan's usage limit, known by the error's code
    or a snapshot that said the limit is `reached` during the turn, never by the text; else ERROR. A short-term
    `rateLimitExceeded` is an ERROR: it isn't the plan's window, and handing off would burn the chain."""
    message = error.get("message") or fallback
    limit = is_usage_limit(error) or reached
    return AgentEvent(EventType.LIMIT_REACHED if limit else EventType.ERROR, {"message": message})


def rate_limit_event(snapshot: dict[str, Any]) -> AgentEvent:
    """The app server's rate-limit snapshot as the same RATE_LIMIT shape the Claude adapter emits. Nothing about
    the account is kept (`raw` stays empty)."""
    windows = {}
    for key in ("primary", "secondary"):
        window = snapshot.get(key)
        if isinstance(window, dict) and isinstance(window.get("usedPercent"), int | float):
            minutes = window.get("windowDurationMins")
            windows[WINDOW_NAMES.get(minutes, f"{minutes}m")] = {
                "utilization": window["usedPercent"] / 100,
                "resets_at": window.get("resetsAt"),
            }
    reached = snapshot.get("rateLimitReachedType")
    return AgentEvent(
        EventType.RATE_LIMIT,
        {
            "status": "rejected" if reached else "allowed",
            "rate_limit_type": reached,
            "resets_at": (snapshot.get("primary") or {}).get("resetsAt"),
            "windows": windows,
            "plan_type": snapshot.get("planType"),
        },
    )


class TurnParser:
    """Turns one app-server turn's notifications into shared AgentEvents (other threads' and turns' are skipped)."""

    def __init__(self, thread: str, turn: str, images_dir: Path | None = None, outputs: Path | None = None) -> None:
        self.thread, self.turn = thread, turn
        self.images_dir = images_dir  # a generated image's file is passed on only from inside this folder
        self.outputs = outputs  # images MCP tools return are saved here (`app.files.mcp_images`)
        self.finished = False
        self.status: str | None = None
        self.tokens: dict[str, int] = {}  # the sum of this turn's model calls' `last` usage
        self._open: dict[str, dict[str, Any]] = {}  # tool items started and not completed
        self._failure_reported = False
        self._retry_noted = False  # one notice per turn for Codex's own retries
        self._limit_reached = False  # the latest rate-limit snapshot says the plan's limit is reached
        self._last_limits: dict[str, Any] | None = None
        self._last_message = ""
        self._last_plan: list[dict[str, str]] | None = None
        self._began = time.monotonic()
        # Auto: actions Codex's reviewer refused this turn, and whether one of its reviews timed out.
        self.refused = 0
        self._review_timed_out = False

    @property
    def open_commands(self) -> bool:
        return any(item.get("type") == "commandExecution" for item in self._open.values())

    def parse(self, message: dict[str, Any]) -> list[AgentEvent]:
        method, params = message.get("method"), message.get("params") or {}
        if "id" in message:  # an approval request passed on by the server: shown whatever turn it names
            # The item it is about: by id, or for an MCP elicitation (which names none) the server's latest open call.
            item = self._open.get(params.get("itemId") or "") or next(
                (
                    i
                    for i in reversed(self._open.values())
                    if i.get("type") == "mcpToolCall" and i.get("server") == params.get("serverName")
                ),
                None,
            )
            event = approval_card(method or "", params, item)
            event.raw = message
            return [event]
        if params.get("threadId") not in (None, self.thread) or params.get("turnId") not in (None, self.turn):
            return []
        events = self._events(method, params)
        if events and events[0].type is not EventType.RATE_LIMIT:
            events[0].raw = _without_image_data(message)
        return events

    def _events(self, method: str | None, params: dict[str, Any]) -> list[AgentEvent]:
        match method:
            case "item/started":
                return self._item_started(params.get("item") or {})
            case "item/completed":
                return self._item_completed(params.get("item") or {})
            case "turn/plan/updated":
                steps = params.get("plan") or []
                return self._plan_event(
                    [
                        {"text": s.get("step") or "", "status": PLAN_STATUS.get(s.get("status"), "pending")}
                        for s in steps
                    ]
                )
            case "thread/tokenUsage/updated":
                last = (params.get("tokenUsage") or {}).get("last") or {}
                for key, value in last.items():
                    if isinstance(value, int):
                        self.tokens[key] = self.tokens.get(key, 0) + value
            case "account/rateLimits/updated":
                return self._limits(params.get("rateLimits") or {})
            case "model/rerouted" if params.get("toModel"):
                return [AgentEvent(EventType.MODEL, {"model": params["toModel"]})]
            case "error":
                error = params.get("error") or {}
                if params.get("willRetry"):
                    # Codex retries on its own (up to 5 times per attempt, seen without a login); the turn goes on.
                    if self._retry_noted:
                        return []
                    self._retry_noted = True
                    return [
                        AgentEvent(
                            EventType.NOTICE,
                            {"message": f"Codex is retrying: {error.get('message')}", "reason": "retrying"},
                        )
                    ]
                return self._failure(error)
            case "turn/completed":
                return self._turn_completed(params.get("turn") or {})
            case "item/autoApprovalReview/completed":
                return [self._review(params)]
        # turn/started, deltas, thread/started and anything new are not shown in the UI.
        return []

    def _item_started(self, item: dict[str, Any]) -> list[AgentEvent]:
        if item.get("type") not in TOOL_ITEMS:
            return []
        self._open[item.get("id", "")] = item
        return [self._tool_use(item)]

    def _item_completed(self, item: dict[str, Any]) -> list[AgentEvent]:
        match item.get("type"):
            case "agentMessage":
                # Commentary mid-turn and the final answer alike; the markers belong on the final answer.
                self._last_message = item.get("text") or ""
                text, plan = split_plan(self._last_message.replace(NEEDS_INPUT_MARKER, "").rstrip())
                events = [AgentEvent(EventType.MESSAGE, {"text": text, "parent_tool_use_id": None})] if text else []
                return [*events, *self._plan_event(plan)] if plan else events
            case "plan":
                plan = split_plan(f"{PLAN_MARKER}\n{item.get('text') or ''}")[1]
                return self._plan_event(plan) if plan else []
            case "contextCompaction":
                return [
                    AgentEvent(
                        EventType.NOTICE,
                        {
                            "message": "Codex compacted the conversation on its own",
                            "reason": "compacted",
                            "trigger": "auto",
                            "pre_tokens": None,
                            "post_tokens": None,
                        },
                    )
                ]
            case kind if kind in TOOL_ITEMS:
                # Quick items can arrive completed without a started event.
                events = [] if self._open.pop(item.get("id", ""), None) else [self._tool_use(item)]
                return [*events, self._tool_result(item)]
        # userMessage (the user's own input echoed back) and reasoning are not shown, like Claude's thinking.
        return []

    def _review(self, params: dict[str, Any]) -> AgentEvent:
        """Codex's reviewer decided an escalation (Auto): a note, no card. Anything but `approved` is a refusal."""
        review = params.get("review") or {}
        action = params.get("action") or {}
        approved = review.get("status") == "approved"
        self.refused += not approved
        self._review_timed_out = self._review_timed_out or review.get("status") == "timedOut"
        command = action.get("command")
        return AgentEvent(
            EventType.APPROVAL_RESOLVED,
            {
                "approval_id": params.get("reviewId"),
                "decision": "allow" if approved else "deny",
                "by": "reviewer",
                "status": review.get("status"),
                "risk": review.get("riskLevel"),
                "authorization": review.get("userAuthorization"),
                "rationale": review.get("rationale"),
                "command": _unwrap_shell(command) if isinstance(command, str) else command,
            },
        )

    def reviewer_pause(self) -> AgentEvent:
        """How a turn ends when Codex's reviewer stopped it (repeated denials) or a review timed out."""
        actions = "action" if self.refused == 1 else "actions"
        return AgentEvent(
            EventType.QUESTION,
            {
                "text": f"Paused: Codex's reviewer refused {self.refused} {actions}. Change the level or send a message "
                "to continue.",
                "paused": True,
            },
        )

    def _plan_event(self, items: list[dict[str, str]]) -> list[AgentEvent]:
        """A plan event, from Codex's plan or a message's checklist, only when the plan changed."""
        if items == self._last_plan:
            return []
        self._last_plan = items
        return [AgentEvent(EventType.PLAN, {"items": items})]

    def _limits(self, snapshot: dict[str, Any]) -> list[AgentEvent]:
        self._limit_reached = limit_reached(snapshot)
        if snapshot == self._last_limits:
            return []
        self._last_limits = snapshot
        return [rate_limit_event(snapshot)]

    def _tool_use(self, item: dict[str, Any]) -> AgentEvent:
        kind = item.get("type")
        if kind == "commandExecution":
            tool_input: dict[str, Any] = {"command": _unwrap_shell(item.get("command") or "")}
        elif kind == "fileChange":
            changes = [{"path": c.get("path", ""), "kind": _change_kind(c)} for c in item.get("changes") or []]
            tool_input = {"path": ", ".join(c["path"] for c in changes), "changes": changes}
        elif kind == "webSearch":
            tool_input = {"query": item.get("query")}
        elif kind == "imageGeneration":
            tool_input = {}  # the prompt Codex used arrives with the result (`revisedPrompt`)
        else:
            tool_input = item.get("arguments") or {}
        name = TOOL_NAMES.get(kind) or f"mcp__{item.get('server')}__{item.get('tool')}"
        return AgentEvent(
            EventType.TOOL_USE,
            {"tool_use_id": item.get("id"), "name": name, "input": tool_input, "parent_tool_use_id": None},
        )

    def _tool_result(self, item: dict[str, Any]) -> AgentEvent:
        kind = item.get("type")
        failed = item.get("status") in ("failed", "declined")
        extra: dict[str, Any] = {}
        if kind == "commandExecution":
            failed = failed or item.get("exitCode") not in (0, None)
            content = item.get("aggregatedOutput") or ""
            extra["exit_code"] = item.get("exitCode")
        elif kind == "fileChange":
            changes = item.get("changes") or []
            content = "\n".join(f"{_change_kind(c)}: {c.get('path')}" for c in changes)
            extra["diffs"] = [_diff(c) for c in changes if isinstance(c.get("path"), str)]
        elif kind == "mcpToolCall":
            failed = failed or bool(item.get("error"))
            if isinstance(item.get("result"), dict) and not item.get("error"):
                # Its images go to the outputs folder (off the event loop: `prepared`); their base64 leaves the item,
                # and so the raw, for a note, and only then is the content written.
                event = AgentEvent(
                    EventType.TOOL_RESULT,
                    {"tool_use_id": item.get("id"), "is_error": failed, "content": "", "parent_tool_use_id": None},
                )

                def save() -> None:
                    keep_images(item["result"].get("content"), str(item.get("tool") or ""), self.outputs)
                    event.data["content"] = json.dumps(item["result"], ensure_ascii=False)

                event.prepare = save
                return event
            content = json.dumps(item.get("error") or item.get("result"), ensure_ascii=False)
        elif kind == "imageGeneration":
            failed, content, extra["image"] = self._image(item)
        else:
            content = ""
        return AgentEvent(
            EventType.TOOL_RESULT,
            {
                "tool_use_id": item.get("id"),
                "is_error": failed,
                "content": content,
                "parent_tool_use_id": None,
                **extra,
            },
        )

    def _image(self, item: dict[str, Any]) -> tuple[bool, str, dict[str, Any]]:
        """A finished `imageGeneration` item: (failed, the result text, the result's `image`). `image.source` is the
        file the orchestrator copies into the session; it is set only for a file inside Codex's images folder."""
        image: dict[str, Any] = {
            "revised_prompt": item.get("revisedPrompt"),
            "transparent": item.get("transparentBackground"),
        }
        failure, saved = item.get("failure"), item.get("savedPath")
        if isinstance(failure, dict):
            image["failure"] = "usage_limit" if failure.get("type") == USAGE_LIMIT else str(failure.get("type"))
            image["resets_at"] = failure.get("resetsAt")
            if image["failure"] == "usage_limit":
                return True, "Codex's image generation limit is reached", image
            return True, f"Codex couldn't make the image ({image['failure']})", image
        if item.get("status") != "completed" or not isinstance(saved, str) or not saved:
            return True, f"Codex couldn't make the image ({item.get('status') or 'no file'})", image
        if not self._in_images_dir(Path(saved)):
            return True, "Codex saved the image outside its images folder, so the hub didn't copy it", image
        image["source"] = saved
        return False, item.get("revisedPrompt") or "", image

    def _in_images_dir(self, path: Path) -> bool:
        if self.images_dir is None:
            return False
        try:
            return path.resolve().is_relative_to(self.images_dir.resolve()) and path.is_file()
        except OSError:
            return False

    def close_open(self) -> list[AgentEvent]:
        """Tool cards the turn left open (an interrupted command or image gets no `item/completed`), closed as
        errors marked `stopped`."""
        events = closed_cards(list(self._open))
        self._open.clear()
        return events

    def usage_event(self) -> AgentEvent:
        """This turn's own tokens (not a running total: `total` restarts with each server)."""
        usage = {
            "input_tokens": self.tokens.get("inputTokens", 0),
            "cached_input_tokens": self.tokens.get("cachedInputTokens", 0),
            "output_tokens": self.tokens.get("outputTokens", 0),
            "reasoning_output_tokens": self.tokens.get("reasoningOutputTokens", 0),
        }
        return AgentEvent(
            EventType.USAGE,
            {"usage": usage, "cumulative": False, "duration_ms": round((time.monotonic() - self._began) * 1000)},
        )

    def _turn_completed(self, turn: dict[str, Any]) -> list[AgentEvent]:
        if turn.get("id") not in (None, self.turn):
            return []
        self.finished, self.status = True, turn.get("status")
        if self.status == "interrupted":
            return []  # the adapter ends it (TurnParser.close_open, then a stop)
        if self.status == "failed":
            usage = [self.usage_event()] if self.tokens else []
            return [*self.close_open(), *usage, *self._failure(turn.get("error") or {"message": "The turn failed"})]
        text = split_plan(self._last_message)[0]
        if self._review_timed_out:
            end = self.reviewer_pause()
        elif text.rstrip().endswith(NEEDS_INPUT_MARKER):
            end = AgentEvent(EventType.QUESTION, {"text": text.replace(NEEDS_INPUT_MARKER, "").rstrip()})
        else:
            end = AgentEvent(EventType.COMPLETED, {"text": text})
        return [*self.close_open(), self.usage_event(), end]

    def _failure(self, error: dict[str, Any]) -> list[AgentEvent]:
        # The same failure arrives as an `error` notification and again as `turn.error`.
        if self._failure_reported:
            return []
        self._failure_reported = True
        return [turn_failure(error, "Codex reported an error", self._limit_reached)]


def _without_image_data(message: dict[str, Any]) -> dict[str, Any]:
    """The message as stored in an event's `raw`: a generated image's base64 `result` (the whole picture) is cut, since
    the hub keeps the file itself."""
    item = (message.get("params") or {}).get("item")
    if not isinstance(item, dict) or item.get("type") != "imageGeneration" or not item.get("result"):
        return message
    result = item["result"]
    kept = f"<{len(result)} base64 characters, not kept>" if isinstance(result, str) else "<not kept>"
    return {**message, "params": {**message["params"], "item": {**item, "result": kept}}}


def _change_kind(change: dict[str, Any]) -> str:
    kind = change.get("kind")
    kind = kind.get("type") if isinstance(kind, dict) else kind
    return kind if kind in ("add", "update", "delete") else "update"


def _diff(change: dict[str, Any]) -> dict[str, Any]:
    """A change's own diff in the hub's shape: Codex gives an update as a hunk, an add as the new content."""
    kind, diff = _change_kind(change), change.get("diff")
    if not isinstance(diff, str):
        return file_diff(change["path"], kind, None)
    if not diff.startswith("@@"):
        if kind == "add":
            diff = hunks("", diff)
        elif kind == "delete":
            diff = hunks(diff, "")
    return file_diff(change["path"], kind, diff.rstrip("\n"))


def _unwrap_shell(command: str) -> str:
    match = POWERSHELL_WRAPPER.match(command)
    if not match:
        return command
    return match["double"] if match["double"] is not None else match["single"].replace("''", "'")
