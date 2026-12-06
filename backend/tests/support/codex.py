"""Revision 11 part A: what fake Codex received (its `FAKE_CODEX_LOG` record), checks on its processes, and running
several turns of one `CodexAdapter` in one event loop (its app server lives across turns). The `codex_log` fixture
that turns the record on is in conftest.py."""

import asyncio
import json
import os
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Callable, Iterable
from pathlib import Path
from typing import Any

from app.adapters.base import AgentEvent
from app.adapters.codex import CodexAdapter
from support.paths import FAKE_CODEX

LOG_ENV = "FAKE_CODEX_LOG"

# The only methods the hub may send to `codex app-server` (spec: the allowlist that replaces `FORBIDDEN`).
ALLOWED_METHODS = {
    "initialize",
    "initialized",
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

# The usage fake Codex reports for each turn: the sum of its calls' `last.totalTokens` (16000 + 16844).
FAKE_TURN_TOKENS = 32844
FAKE_DEFAULT_MODEL = "gpt-6.1-sol"
FAKE_REROUTED_MODEL = "gpt-6.1-sol-safe"


class CodexLog:
    """The JSONL record fake Codex appends to: one entry per launch, message in or out, child process and exit."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def entries(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        rows = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue  # a line being written right now
        return rows

    def launches(self) -> list[dict[str, Any]]:
        """{pid, argv, cwd} for every start of the fake, in order."""
        return [e for e in self.entries() if e["kind"] == "launch"]

    def pids(self) -> list[int]:
        return [e["pid"] for e in self.launches()]

    def children(self) -> list[int]:
        """The processes the fake started as the commands of running turns."""
        return [e["child_pid"] for e in self.entries() if e["kind"] == "child"]

    def received(self, pid: int | None = None) -> list[dict[str, Any]]:
        """Every message the hub sent, as {pid, msg}."""
        return [e for e in self.entries() if e["kind"] == "recv" and (pid is None or e["pid"] == pid)]

    def requests(self, method: str | None = None, pid: int | None = None) -> list[dict[str, Any]]:
        """Requests the hub sent (messages with a method), as {pid, msg}, optionally of one method."""
        return [
            e for e in self.received(pid) if "method" in e["msg"] and (method is None or e["msg"]["method"] == method)
        ]

    def params(self, method: str, pid: int | None = None) -> list[dict[str, Any]]:
        return [e["msg"].get("params") or {} for e in self.requests(method, pid)]

    def methods(self, pid: int | None = None) -> list[str]:
        return [e["msg"]["method"] for e in self.requests(pid=pid)]

    def server_requests(self) -> list[dict[str, Any]]:
        """Requests the fake sent to the hub (an id and a method), as messages."""
        return [e["msg"] for e in self.entries() if e["kind"] == "send" and "method" in e["msg"] and "id" in e["msg"]]

    def answer_to(self, request_id: Any) -> dict[str, Any] | None:
        for e in self.received():
            if e["msg"].get("id") == request_id and "method" not in e["msg"]:
                return e["msg"]
        return None

    def violations(self) -> list[str]:
        """What the fake refused in the hub's answers to its approval requests (revision 7; it exits 8 on one)."""
        return [e["error"] for e in self.entries() if e["kind"] == "violation"]

    def sent_text(self) -> str:
        """Everything the fake sent, as one string (to check that a value never reached the hub's output)."""
        return "\n".join(json.dumps(e["msg"]) for e in self.entries() if e["kind"] == "send")


def alive(pid: int) -> bool:
    """Whether the process still runs."""
    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x00100000 | 0x1000, False, pid)  # SYNCHRONIZE | QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            return kernel32.WaitForSingleObject(handle, 0) == 0x102  # WAIT_TIMEOUT: still running
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def wait_dead(pids: Iterable[int], timeout: float = 10.0) -> list[int]:
    """The pids still running after `timeout` seconds (empty when all ended)."""
    pids = list(pids)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        running = [pid for pid in pids if alive(pid)]
        if not running:
            return []
        time.sleep(0.1)
    return [pid for pid in pids if alive(pid)]


def kill(pid: int) -> None:
    if not alive(pid):
        return
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)
    else:
        os.kill(pid, 9)


def codex_adapter(mode: str, cwd: Path, **kwargs: Any) -> CodexAdapter:
    """A CodexAdapter on fake Codex in `mode` (see the modes in fake_codex.py)."""
    return CodexAdapter(cwd, command=[sys.executable, str(FAKE_CODEX), mode], **kwargs)


async def wait_for(condition: Callable[[], Any], timeout: float = 15.0, what: str = "the condition") -> Any:
    """Poll `condition` (sync) until it returns something truthy; raises AssertionError after `timeout` seconds."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if value := condition():
            return value
        await asyncio.sleep(0.05)
    raise AssertionError(f"timed out waiting for {what}")


Step = Callable[[Any], AsyncIterator[AgentEvent]]


async def collect_turn(events: AsyncIterator[AgentEvent], timeout: float = 30.0) -> list[AgentEvent]:
    async def run() -> list[AgentEvent]:
        return [event async for event in events]

    return await asyncio.wait_for(run(), timeout)


def run_turns(adapter: Any, *steps: Step, close: bool = True, timeout: float = 30.0) -> list[list[AgentEvent]]:
    """Each step (`lambda a: a.start_task("hi")`) run to its end, in one event loop, then the adapter closed
    (`close()`, the adapter's close hook, seam of revision 11 part A) so its app server doesn't outlive the test."""

    async def run() -> list[list[AgentEvent]]:
        results = []
        try:
            for step in steps:
                results.append(await collect_turn(step(adapter), timeout))
        finally:
            if close:
                await adapter.close()
        return results

    return asyncio.run(run())


def types(events: list[AgentEvent]) -> list[Any]:
    """The events' types, in order."""
    return [e.type for e in events]


def echo(events: list[AgentEvent]) -> dict[str, Any]:
    """The JSON fake Codex echoed as the turn's final answer."""
    for event in reversed(events):
        try:
            data = json.loads(event.data.get("text") or "")
        except ValueError, TypeError:
            continue
        if isinstance(data, dict) and "args" in data:
            return data
    raise AssertionError(f"no echo from fake Codex in {[(e.type, e.data) for e in events]}")


def ui_turn_tokens(usage_events: Iterable[tuple[str, dict[str, Any]]]) -> list[int]:
    """Each usage event's tokens for its own turn, computed as the UI does (`turnTokens` in
    frontend/src/features/history/history.ts): a `cumulative` report counts the growth since the previous one (a
    smaller total starts over); otherwise the report is the turn's own. Input is (agent, payload) per usage event, in order."""
    counts, thread = [], 0
    for agent, payload in usage_events:
        usage = payload.get("usage") or {}
        total = sum(
            int(usage.get(key) or 0)
            for key in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens")
        )
        cumulative = payload.get("cumulative")
        if cumulative is None:
            cumulative = agent == "codex"
        if cumulative:
            counts.append(total - thread if total >= thread else total)
            thread = total
        else:
            counts.append(total)
    return counts
