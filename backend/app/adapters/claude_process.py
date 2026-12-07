"""The kept-open `claude -p` of one Claude session (revision 11 part B): stream-json in and out, plus control requests.

Verified with Claude Code 2.1.332 (`sub-agents/runs/2026-11-29-rev11b-claude-kept-open/probe.md`):
- The hub writes `{"type": "control_request", "request_id", "request": {"subtype", ...}}`; Claude answers
  `{"type": "control_response", "response": {"subtype": "success" | "error", "request_id", "response" | "error"}}`,
  also during a turn. Control requests make no model call. `initialize` answers in about 0.4 s; an unknown subtype is
  an error (`unsupported_request`), but `apply_flag_settings` accepts keys it doesn't know without a word.
- Each `user` line is one turn, which starts with its own `system:init` and ends at its `result`; the process stays
  open. `total_cost_usd` on a `result` counts the whole process (`usage` is the turn's own).
- `system:task_started` / `system:task_notification` (same `task_id`) wrap every shell command and subagent; a
  background one (`is_backgrounded: true`) outlives its turn. When it finishes between turns, Claude prints the
  notification and then runs a turn on its own: `system:init`, `assistant` lines and a `result` with
  `origin: {kind: "task-notification"}`.
- Closing stdin ends the process with code 0 in under a second.

Claude may send control requests of its own: `can_use_tool` with `--permission-prompts host --permission-prompt-tool
stdio` (revision 7). A process started with `approvals` passes each one on with the turn's lines while a user's turn
reads them (`reading`), for the adapter to show as a card and answer later with `respond` (other lines keep coming
meanwhile); between turns (in a turn Claude started on its own) no one could answer, so it is denied at once
(`UNATTENDED`). With `--permission-prompts none` none come, and any other request is refused at once (`_answer`).
"""

import asyncio
import contextlib
import time
from collections.abc import AsyncIterator, Mapping, Sequence
from pathlib import Path
from typing import Any

from app.adapters.runner import Runner
from app.adapters.stdio import StdioProcess

REQUEST_TIMEOUT = 60.0  # a first launch loads plugins and MCP servers before it answers `initialize`
# The answer to a `can_use_tool` request no user's turn is there to show.
UNATTENDED = {"behavior": "deny", "message": "No one was there to approve this"}
CLOSE_WAIT = 3.0  # how long a close waits for Claude to exit after stdin is closed, before killing the tree
# After the last background task finished, how long an idle close still waits for the turn Claude starts on its own.
UNPROMPTED_GRACE = 1.0

# A stdout line that isn't JSON, as it is queued for the turn's parser (which reports it).
Line = dict[str, Any] | bytes


class ClaudeProcessError(RuntimeError):
    """An error reply to a control request, or the process exiting or not answering."""


class ClaudeProcess(StdioProcess):
    """One `claude -p --input-format stream-json --output-format stream-json --verbose` process: `start` (which
    initializes it), then `request` control requests, `send_user` lines, and read the turn's lines from `lines`."""

    def __init__(
        self,
        command: Sequence[str],
        cwd: Path,
        runner: Runner,
        env: Mapping[str, str],
        request_timeout: float = REQUEST_TIMEOUT,
        approvals: bool = False,
    ) -> None:
        super().__init__(command, cwd, runner, env)
        self.request_timeout = request_timeout
        # Launched with host permission prompts: `can_use_tool` requests go to the turn instead of being refused.
        self.approvals = approvals
        # A user's turn is reading the lines (set by the adapter): only then can a `can_use_tool` become a card.
        self.reading = False
        self._pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._lines: asyncio.Queue[Line | None] = asyncio.Queue()
        self._next_id = 0
        # Shell commands and subagents started and not yet reported finished (by task id).
        self.tasks: set[str] = set()
        # A turn has printed its `init` and not yet its `result` (a user's turn or one Claude started on its own).
        self.turn_open = False
        self._results = 0  # `result` lines seen
        self._changed = asyncio.Event()  # tasks or turn_open changed, or the process ended
        # `total_cost_usd` of the last `result` the adapter took from this process (a new process starts from zero).
        self.cost = 0.0
        self.started = False  # `initialize` answered

    async def start(self) -> None:
        await super().start()
        try:
            await self.request("initialize")
        except BaseException:
            await self.kill()
            raise
        self.started = True

    @property
    def starting(self) -> bool:
        """Launching or waiting for `initialize`'s answer (not yet started, not yet exited)."""
        return not self.started and (self._proc is None or self.alive)

    async def close(self) -> None:
        """Close stdin and let Claude exit; kill the tree if it hasn't in `CLOSE_WAIT` seconds. The kill also ends
        whatever it left running (the kill-on-close job)."""
        if self.alive and self._proc is not None:
            with contextlib.suppress(OSError, RuntimeError, TimeoutError):
                await self._proc.send_input(b"")  # writes nothing and closes stdin
                await asyncio.wait_for(self._proc.wait(), CLOSE_WAIT)
        await self.kill()

    async def request(self, subtype: str, timeout: float | None = None, **fields: Any) -> dict[str, Any]:
        """Send a control request and return its `response`; ClaudeProcessError on an error reply, no reply in time,
        or the process gone."""
        if self._reader is not None and self._reader.done():
            raise ClaudeProcessError("Claude's process exited")
        self._next_id += 1
        request_id = f"hub_{self._next_id}"
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        try:
            await self._send(
                {"type": "control_request", "request_id": request_id, "request": {"subtype": subtype, **fields}}
            )
            async with asyncio.timeout(timeout or self.request_timeout):
                reply = await future
        except TimeoutError:
            raise ClaudeProcessError(f"Claude didn't answer {subtype} in time") from None
        except (OSError, RuntimeError) as exc:
            if isinstance(exc, ClaudeProcessError):
                raise
            raise ClaudeProcessError(f"Couldn't reach Claude's process: {exc}") from exc
        finally:
            self._pending.pop(request_id, None)
        if reply.get("subtype") == "error":
            raise ClaudeProcessError(reply.get("error") or f"{subtype} failed")
        return reply.get("response") or {}

    async def respond(self, request_id: Any, response: dict[str, Any]) -> None:
        """Answer one of Claude's control requests (a `can_use_tool` passed on with the lines)."""
        await self._send(
            {
                "type": "control_response",
                "response": {"subtype": "success", "request_id": request_id, "response": response},
            }
        )

    async def send_user(self, line: bytes) -> None:
        """One user line (`claude.user_line`): a turn that ends at its `result`."""
        await self._write(line)

    async def lines(self) -> AsyncIterator[Line]:
        """stdout lines other than control messages, in order, until the process exits."""
        while True:
            line = await self._lines.get()
            if line is None:
                self._lines.put_nowait(None)  # every later reader ends too
                return
            yield line

    def waiting(self) -> tuple[list[Line], bool]:
        """The lines that arrived since the last turn (without waiting), and whether the process has exited."""
        lines, ended = [], False
        while not self._lines.empty():
            line = self._lines.get_nowait()
            if line is None:
                ended = True
            else:
                lines.append(line)
        if ended:
            self._lines.put_nowait(None)
        # Exited also when its exit code is known before the reader has reached the end of stdout.
        return lines, ended or not self.alive

    async def settle(self, until: float) -> None:
        """Wait while a task runs or a turn Claude started on its own is open, but not past `until` (monotonic):
        what keeps an idle process open. A finished task gives Claude `UNPROMPTED_GRACE` to start its own turn."""
        results, ran_task = self._results, False
        while self.alive and time.monotonic() < until:
            self._changed.clear()
            if self.tasks or self.turn_open:
                ran_task = ran_task or bool(self.tasks)
                wait = until - time.monotonic()
            elif ran_task and self._results == results:  # a task finished and Claude hasn't run its turn yet
                ran_task = False
                wait = min(UNPROMPTED_GRACE, until - time.monotonic())
            else:
                return
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(max(0.0, wait)):
                    await self._changed.wait()

    async def _answer(self, request_id: Any, request: dict[str, Any]) -> None:
        """Refuse a control request from Claude that isn't passed on: nothing is approved here."""
        await self._send(
            {
                "type": "control_response",
                "response": {
                    "subtype": "error",
                    "request_id": request_id,
                    "error": f"Multi-Agent Hub doesn't support {request.get('subtype')} requests",
                },
            }
        )

    async def _handle(self, message: dict[str, Any]) -> None:
        kind = message.get("type")
        if kind == "control_response":
            response = message.get("response") or {}
            future = self._pending.get(response.get("request_id"))  # type: ignore[arg-type]  # None finds nothing; a list or dict key would raise (see docs/TODO.md)
            if future is not None and not future.done():
                future.set_result(response)
            return
        if kind == "control_request":
            if self.approvals and (message.get("request") or {}).get("subtype") == "can_use_tool":
                if self.reading:
                    await self._lines.put(message)  # the adapter answers it (`respond`) when the user has
                else:
                    with contextlib.suppress(OSError, RuntimeError):
                        await self.respond(message.get("request_id"), UNATTENDED)
                return
            with contextlib.suppress(OSError, RuntimeError):
                await self._answer(message.get("request_id"), message.get("request") or {})
            return
        if kind == "control_cancel_request":
            return
        self._track(message)
        await self._lines.put(message)

    def _track(self, message: dict[str, Any]) -> None:
        kind, subtype = message.get("type"), message.get("subtype")
        if kind == "system" and subtype == "task_started" and message.get("task_id"):
            self.tasks.add(message["task_id"])
        elif kind == "system" and subtype == "task_notification":
            self.tasks.discard(message.get("task_id"))
        elif kind == "system" and subtype == "init":
            self.turn_open = True
        elif kind == "result":
            self.turn_open = False
            self._results += 1
        else:
            return
        self._changed.set()

    def _unparseable(self, line: bytes) -> None:
        self._lines.put_nowait(line)

    async def _ended(self) -> None:
        for future in self._pending.values():
            if not future.done():
                future.set_exception(ClaudeProcessError("Claude's process exited"))
        self._changed.set()
        await self._lines.put(None)
