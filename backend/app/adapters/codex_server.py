"""A small client for `codex app-server`, Codex's documented JSON-RPC protocol over stdio.

Every Codex turn, command and summary runs through it (revision 11; `codex exec` is gone). Verified with
codex-cli 0.164.0:
- `initialize` then the `initialized` notification, then requests; replies carry the request's `id`,
  notifications a `method` and no `id`. Errors are JSON-RPC `-32600` replies ("thread not found: …").
- `thread/start` replies `{thread: {id}, model, …}`; a new server must `thread/resume {threadId}` before
  `turn/start` on an existing thread. A resumed thread gets one `thread/tokenUsage/updated` replay of its last
  usage (`last.totalTokens` of `modelContextWindow` is the context in use), but only when the thread's last turn
  reported usage (a review turn doesn't).
- `turn/start` replies at once `{turn: {id}}`; the turn then streams `item/started` / `item/completed`,
  `thread/tokenUsage/updated` and `account/rateLimits/updated` after every model call, and ends with
  `turn/completed`. `turn/interrupt {threadId, turnId}` ends a turn as `interrupted`.
- `thread/compact/start {threadId}` replies `{}` at once and runs as a turn: `turn/started`, a `contextCompaction`
  item, `turn/completed`. The token usage it reports is the compaction call's own, not the new context size.
- `review/start {threadId, target}` runs Codex's reviewer inline on the thread: `commandExecution` items, an
  `exitedReviewMode` item and a final `agentMessage` with the findings, then `turn/completed`.
- `account/rateLimits/read` returns the plan's windows (`primary` 300 min, `secondary` 10080 min). Its `accountId`
  is never kept. `mcpServerStatus/list` takes `detail` `full` or `toolsAndAuthOnly`.
- Closing stdin ends the server cleanly; the hub kills its process tree instead, since a command an interrupted
  turn started keeps running under the server (probe 2026-11-27).

The hub sends only `ALLOWED_METHODS` (never `account/read`, which returns the account's identity) and answers every
request Codex sends at once, approving nothing: approvals are declined, anything else refused, and
`account/chatgptAuthTokens/refresh` always gets an error without the hub touching any login file. The one exception
(revision 7): while `forward_approvals` is on (an Ask or Auto turn), a command, file-change or MCP approval request
(`APPROVAL_METHODS`) is passed on with the notifications instead, and the adapter answers it with `respond` once the
user has; `item/permissions/requestApproval` and everything else are still refused at once.
"""

import asyncio
import contextlib
from collections.abc import AsyncIterator, Mapping, Sequence
from pathlib import Path
from typing import Any

from app.adapters.cli import HEADLESS_GIT_ENV
from app.adapters.runner import Runner
from app.adapters.stdio import STDERR_KEPT, StdioProcess  # noqa: F401 (STDERR_KEPT: where callers look for it)

ALLOWED_METHODS = frozenset(
    {
        "initialize",
        "thread/start",
        "thread/resume",
        "turn/start",
        "turn/interrupt",
        "thread/compact/start",
        "review/start",
        "account/rateLimits/read",
        "mcpServerStatus/list",
        "skills/list",
    }
)
REQUEST_TIMEOUT = 60.0
STARTUP_EXIT_WAIT = 1.0  # after a failed start, how long to wait for the server to exit before reading its stderr
# The "no" answer to each approval Codex can ask for (its `*ApprovalResponse` schema). The two older ones take a
# `ReviewDecision`, whose plain decline is `abort`. Every other request gets an error reply.
DECLINES: dict[str, dict[str, Any]] = {
    "item/commandExecution/requestApproval": {"decision": "decline"},
    "item/fileChange/requestApproval": {"decision": "decline"},
    "applyPatchApproval": {"decision": "abort"},
    "execCommandApproval": {"decision": "abort"},
    "mcpServer/elicitation/request": {"action": "decline"},
}
# Approvals an Ask or Auto turn shows as cards (the adapter answers them).
APPROVAL_METHODS = frozenset(
    {
        "item/commandExecution/requestApproval",
        "item/fileChange/requestApproval",
        "mcpServer/elicitation/request",
    }
)
REFUSALS = {
    "account/chatgptAuthTokens/refresh": "Multi-Agent Hub never handles login tokens",
    "item/permissions/requestApproval": "Multi-Agent Hub grants no extra permissions",
}


class AppServerError(RuntimeError):
    """An error reply, or the app server exiting or not answering."""


class AppServer(StdioProcess):
    """One `codex app-server` process: `async with AppServer(...) as server` (or `start`/`close`), then `request`
    and `notifications`."""

    def __init__(
        self,
        command: Sequence[str],
        cwd: Path,
        runner: Runner,
        env: Mapping[str, str] | None = None,
        request_timeout: float = REQUEST_TIMEOUT,
        args: Sequence[str] = (),
    ) -> None:
        # Added to the environment: headless git, plus what the adapter gives (hub-doc on PATH, the outputs folder).
        # `args` follow `app-server`: config overrides (`-c key=value`, the allowed MCP tools).
        super().__init__([*command, "app-server", *args], cwd, runner, env if env is not None else HEADLESS_GIT_ENV)
        self.request_timeout = request_timeout
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._notifications: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self._next_id = 0
        # The latest `tokenUsage` of each thread, from `thread/tokenUsage/updated` as it passes.
        self.token_usage: dict[str, dict[str, Any]] = {}
        # Set by the adapter during an Ask or Auto turn: approval requests go to the turn instead of being declined.
        self.forward_approvals = False
        # The end of stderr when the server exited before answering `initialize` (a config it refused to load).
        self.startup_error = ""

    async def __aenter__(self) -> AppServer:
        await self.start()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    async def start(self) -> None:
        await super().start()
        try:
            await self.request("initialize", {"clientInfo": {"name": "multi-agent-hub", "version": "1"}})
            await self._send({"method": "initialized"})
        except Exception:
            # A server that refused its config exits at once, but a write can fail (broken pipe) before the reader has
            # seen the end: give it a moment to exit and keep its stderr, so the caller can tell why it failed.
            if self._proc is not None:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(self._proc.wait(), STARTUP_EXIT_WAIT)
                if self._proc.returncode is not None:
                    self.startup_error = (await self.exit_details())[1]
            await self.close()
            raise
        except BaseException:
            await self.close()
            raise

    async def close(self) -> None:
        """Kill the server and everything it started (a command an interrupted turn left running, also after the
        server itself exited)."""
        await self.kill()

    async def request(
        self, method: str, params: dict[str, Any] | None = None, timeout: float | None = None
    ) -> dict[str, Any]:
        """Send a request and return its `result`; raises AppServerError on an error reply or no reply in time."""
        if method not in ALLOWED_METHODS:
            raise ValueError(f"The hub never calls {method}")
        self._next_id += 1
        request_id = self._next_id
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        if self._reader is not None and self._reader.done():
            future.set_exception(AppServerError("Codex's app server exited"))
        try:
            await self._send({"id": request_id, "method": method, "params": params or {}})
            async with asyncio.timeout(timeout or self.request_timeout):
                reply = await future
        except TimeoutError:
            raise AppServerError(f"Codex didn't answer {method} in time") from None
        except (OSError, RuntimeError) as exc:
            if isinstance(exc, AppServerError):
                raise
            raise AppServerError(f"Couldn't reach Codex's app server: {exc}") from exc
        finally:
            self._pending.pop(request_id, None)
        if "error" in reply:
            error = reply["error"] or {}
            raise AppServerError(error.get("message") or f"{method} failed")
        return reply.get("result") or {}

    async def notifications(self, timeout: float | None = None) -> AsyncIterator[dict[str, Any]]:
        """Notifications as they arrive, until the process exits (or nothing arrives for `timeout` seconds)."""
        while True:
            try:
                async with asyncio.timeout(timeout):
                    message = await self._notifications.get()
            except TimeoutError:
                return
            if message is None:
                self._notifications.put_nowait(None)  # every later reader ends too
                return
            yield message

    async def respond(self, request_id: Any, result: dict[str, Any]) -> None:
        """Answer a request Codex sent (an approval passed on with the notifications)."""
        await self._send({"id": request_id, "result": result})

    def drain(self) -> None:
        """Drop notifications nobody read (from before the next turn), keeping the end-of-stream mark."""
        ended = False
        while not self._notifications.empty():
            ended = self._notifications.get_nowait() is None or ended
        if ended:
            self._notifications.put_nowait(None)

    async def _answer(self, request: dict[str, Any]) -> None:
        """Answer a request from Codex at once (approve nothing), or pass an approval on to the turn."""
        method = request.get("method")
        if self.forward_approvals and method in APPROVAL_METHODS:
            await self._notifications.put(request)
            return
        if method in DECLINES:
            answer: dict[str, Any] = {"id": request["id"], "result": DECLINES[method]}
        else:
            message = REFUSALS.get(method, "Not supported by Multi-Agent Hub")  # type: ignore[arg-type]  # None finds nothing; a list or dict key would raise (see docs/TODO.md)
            answer = {"id": request["id"], "error": {"code": -32601, "message": message}}
        await self._send(answer)

    async def _handle(self, message: dict[str, Any]) -> None:
        if "id" in message and "method" in message:
            await self._answer(message)
        elif "id" in message:
            future = self._pending.get(message["id"])
            if future is not None and not future.done():
                future.set_result(message)
        else:
            params = message.get("params") or {}
            if message.get("method") == "thread/tokenUsage/updated" and params.get("threadId"):
                self.token_usage[params["threadId"]] = params.get("tokenUsage") or {}
            await self._notifications.put(message)

    async def _ended(self) -> None:
        for future in self._pending.values():
            if not future.done():
                future.set_exception(AppServerError("Codex's app server exited"))
        await self._notifications.put(None)
