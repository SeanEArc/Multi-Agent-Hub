"""Where an agent CLI runs: every launch goes through a Runner.

Adapters build the command line and parse the output; the runner starts the
process in a folder, carries the prompt and output, and kills it. Phase 4 ships
only the host runner (a process on this PC). Phase 9 adds a Docker runner behind
the same interface, so adapters, the orchestrator and handoff stay unchanged.
"""

import asyncio
import os
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.files.extract_worker import WindowsJob

# One JSON line can hold a whole file or diff, far past asyncio's 64 KB default, or an MCP tool's image of up to 10 MB,
# which Claude prints twice in one line as base64 (about 27 MB; revision 7 PR 3).
STREAM_LIMIT = 64 * 1024 * 1024
STDERR_CHUNK = 64 * 1024


class RunningProcess(ABC):
    """One started CLI process: stdin in, stdout lines and stderr out."""

    @property
    @abstractmethod
    def returncode(self) -> int | None:
        """The exit code, or None while it runs."""

    @abstractmethod
    async def send_input(self, data: bytes) -> None:
        """Write all of stdin and close it."""

    async def write(self, data: bytes) -> None:
        """Write to stdin and leave it open, for a CLI that keeps a conversation over stdio (`codex app-server`)."""
        raise NotImplementedError("This runner can't keep stdin open")

    @abstractmethod
    def lines(self) -> AsyncIterator[bytes]:
        """stdout, one line at a time, until the process closes it."""

    @abstractmethod
    async def read_stderr(self) -> bytes:
        """All of stderr, once the process has closed it."""

    async def stderr_chunks(self) -> AsyncIterator[bytes]:
        """stderr as it arrives, for a long-lived process whose stderr must not pile up in memory."""
        yield await self.read_stderr()

    def contain(self) -> None:  # noqa: B027 (optional hook: only long-lived processes need it)
        """Tie the process's whole tree to it: everything it starts is killed with it, even after it has exited on its
        own or the hub itself dies (a long-lived server whose commands could otherwise be orphaned)."""

    @abstractmethod
    async def wait(self) -> int:
        """Wait for exit and return the exit code."""

    @abstractmethod
    async def kill(self) -> None:
        """Kill the process and everything it started (agents run shells and subagents)."""


class Runner(ABC):
    @abstractmethod
    async def start(self, command: Sequence[str], cwd: Path, env: Mapping[str, str]) -> RunningProcess:
        """Start `command` in `cwd`, with `env` added to the runner's environment."""


class HostRunner(Runner):
    """Runs the CLI as a process on this PC, under the user's account and logins."""

    async def start(self, command: Sequence[str], cwd: Path, env: Mapping[str, str]) -> RunningProcess:
        proc = await asyncio.create_subprocess_exec(
            *command,
            cwd=cwd,
            env={**os.environ, **env},
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=STREAM_LIMIT,
        )
        return HostProcess(proc)


class HostProcess(RunningProcess):
    def __init__(self, proc: asyncio.subprocess.Process) -> None:
        self._proc = proc
        self._job: WindowsJob | None = None  # a kill-on-close job object (Windows), once `contain` made one

    @property
    def returncode(self) -> int | None:
        return self._proc.returncode

    async def send_input(self, data: bytes) -> None:
        assert self._proc.stdin is not None  # started with pipes
        self._proc.stdin.write(data)
        await self._proc.stdin.drain()
        self._proc.stdin.close()

    async def write(self, data: bytes) -> None:
        assert self._proc.stdin is not None
        self._proc.stdin.write(data)
        await self._proc.stdin.drain()

    async def lines(self) -> AsyncIterator[bytes]:
        assert self._proc.stdout is not None
        async for line in self._proc.stdout:
            yield line

    async def read_stderr(self) -> bytes:
        assert self._proc.stderr is not None
        return await self._proc.stderr.read()

    async def stderr_chunks(self) -> AsyncIterator[bytes]:
        assert self._proc.stderr is not None
        while chunk := await self._proc.stderr.read(STDERR_CHUNK):
            yield chunk

    def contain(self) -> None:
        """A kill-on-close Windows job object (the same `WindowsJob` the text extractor uses, with no caps): killing
        the process, or the hub's handle closing when it dies, ends every process in it. Processes started before this
        call aren't in it, so call it right after the start. A no-op elsewhere, or if the job can't be made."""
        if os.name != "nt" or self._job is not None:
            return
        from app.files.extract_worker import WindowsJob

        try:
            job = WindowsJob(None, active_processes=None)
        except OSError:
            return
        try:
            job.assign(self._proc.pid)
        except OSError:
            job.close()  # it already exited, or it runs in a job that refuses nesting: taskkill /T still applies
            return
        self._job = job

    async def wait(self) -> int:
        return await self._proc.wait()

    async def kill(self) -> None:
        proc = self._proc
        if proc.returncode is not None:
            self._close_job()  # whatever it left running (taskkill /T can't reach a dead parent's children)
            return
        if os.name == "nt":
            killer = await asyncio.create_subprocess_exec(
                "taskkill",
                "/PID",
                str(proc.pid),
                "/T",
                "/F",
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await killer.wait()
        else:
            proc.kill()
        await proc.wait()
        self._close_job()

    def _close_job(self) -> None:
        if self._job is not None:
            self._job.close()
            self._job = None
