"""A long-lived agent CLI that talks JSON lines over stdio, one process per session: `codex app-server`
(`codex_server.AppServer`) and the kept-open `claude -p` (`claude_process.ClaudeProcess`).

This holds what both need from such a process: started through the session's Runner and tied to a kill-on-close job
(nothing it starts outlives it, even if the hub dies), stdout read as JSON lines from the start, stderr drained as it
arrives with only its end kept, the exit code and that end once it has exited, and a kill of the whole tree.
"""

import asyncio
import contextlib
import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from app.adapters.runner import Runner, RunningProcess

EXIT_WAIT = 2.0  # how long to wait for the exit code and stderr once the process has closed stdout
STDERR_KEPT = 64 * 1024  # the end of stderr kept for an error message; the rest is dropped as it arrives


class StdioProcess:
    """One process: `start`, then `_send` lines; subclasses handle each stdout message (`_handle`) and the end of
    stdout (`_ended`)."""

    def __init__(self, command: Sequence[str], cwd: Path, runner: Runner, env: Mapping[str, str]) -> None:
        self._command = list(command)
        self._cwd = cwd
        self._runner = runner
        self._env = dict(env)
        self._proc: RunningProcess | None = None
        self._reader: asyncio.Task[None] | None = None
        self._stderr: asyncio.Task[None] | None = None
        self._stderr_tail = bytearray()

    async def start(self) -> None:
        self._proc = await self._runner.start(self._command, self._cwd, self._env)
        # A command the agent starts dies with the process, even if the process crashes first or the hub is killed.
        self._proc.contain()
        self._reader = asyncio.create_task(self._read())
        # Drained from the start so a chatty process can't fill the pipe and block.
        self._stderr = asyncio.create_task(self._drain_stderr())

    @property
    def alive(self) -> bool:
        return (
            self._proc is not None
            and self._proc.returncode is None
            and self._reader is not None
            and not self._reader.done()
        )

    async def kill(self) -> None:
        """Kill the process and everything it started (also what it left running after it exited itself)."""
        if self._proc is not None:
            await self._proc.kill()
        for task in (self._reader, self._stderr):
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task

    async def exit_details(self) -> tuple[int | None, str]:
        """The exit code and the end of stderr, once the process has exited (waiting briefly for both)."""
        if self._proc is None:
            return None, ""
        code = None
        with contextlib.suppress(Exception):
            code = await asyncio.wait_for(self._proc.wait(), EXIT_WAIT)
        if self._stderr is not None:
            await asyncio.wait({self._stderr}, timeout=EXIT_WAIT)
        return code, bytes(self._stderr_tail).decode("utf-8", "replace").strip()[-2000:]

    async def _send(self, message: dict[str, Any]) -> None:
        await self._write((json.dumps(message) + "\n").encode("utf-8"))

    async def _write(self, data: bytes) -> None:
        assert self._proc is not None
        await self._proc.write(data)

    async def _handle(self, message: dict[str, Any]) -> None:
        """One JSON object from stdout."""

    async def _ended(self) -> None:
        """stdout closed (the process exited or was killed)."""

    def _unparseable(self, line: bytes) -> None:
        """A stdout line that isn't a JSON object (dropped unless a subclass reports it)."""

    async def _drain_stderr(self) -> None:
        assert self._proc is not None
        async for chunk in self._proc.stderr_chunks():
            self._stderr_tail += chunk
            del self._stderr_tail[:-STDERR_KEPT]

    async def _read(self) -> None:
        assert self._proc is not None
        try:
            async for line in self._proc.lines():
                if not line.strip():
                    continue
                try:
                    message = json.loads(line)
                except ValueError:
                    message = None
                if isinstance(message, dict):
                    await self._handle(message)
                else:
                    self._unparseable(line)
        finally:
            await self._ended()
