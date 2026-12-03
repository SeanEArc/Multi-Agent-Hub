"""Hardening for revision 11 part A (Codex on `codex app-server`): what only shows once the code exists. Windows
process trees, hostile pipes, races between a stop, an idle close, a delete and a turn's end, restart and resume
failures, server requests at odd moments, and the per-agent `close()` hook. The spec's own promises are in
`test_codex_app_server_acceptance.py`; the fake is `support/fake_codex.py` (modes `noisy`, `closeout`, `hugeline`,
`resumefail`, and `hang` for commands)."""

import asyncio
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.engine import Engine

from app.adapters.base import AgentAdapter, AgentEvent, EventType
from app.adapters.claude import ClaudeAdapter
from app.adapters.codex import CodexAdapter
from app.adapters.runner import HostRunner, RunningProcess
from app.models import AgentKind

from support.codex import CodexLog, alive, codex_adapter, collect_turn, run_turns, types, wait_dead, wait_for
from support.hub import fake_adapter_factory, hub_app
from support.paths import FAKE_CLAUDE, FAKE_CODEX
from support.sessions import create, events_of, wait_until_idle


def run(coro: Any) -> Any:
    return asyncio.run(coro)


async def drain_into(adapter_events: Any, into: list[AgentEvent]) -> None:
    async for event in adapter_events:
        into.append(event)


async def until_tool_use(events: list[AgentEvent], log: CodexLog | None = None, children: bool = True) -> None:
    """Wait until the turn shows its running command (and the fake has started the command's process)."""
    await wait_for(lambda: any(e.type is EventType.TOOL_USE for e in events), what="the command's card")
    if log is not None and children:
        await wait_for(log.children, what="the command's process")


# === Process trees: nothing the command started outlives the server ==================================================


@pytest.mark.parametrize("how", ["close", "stop"])
def test_close_or_stop_in_the_middle_of_a_command_kills_its_process_tree(codex_log: CodexLog, tmp_path: Path,
                                                                         how: str) -> None:
    """The probe's `ping` outlived an interrupted turn. `close()` (session delete, handoff, shutdown, idle) and `stop()`
    both end a turn that is running a command, close its card as an error, and leave no process behind."""
    adapter = codex_adapter("hang", tmp_path)

    async def go() -> list[AgentEvent]:
        events: list[AgentEvent] = []
        task = asyncio.create_task(drain_into(adapter.start_task("ping"), events))
        await until_tool_use(events, codex_log)
        await (adapter.close() if how == "close" else adapter.stop())
        await asyncio.wait_for(task, 20)
        await adapter.close()
        return events

    events = run(go())
    assert wait_dead([*codex_log.children(), *codex_log.pids()], 10) == []
    [use] = [e.data for e in events if e.type is EventType.TOOL_USE]
    [closed] = [e.data for e in events if e.type is EventType.TOOL_RESULT]
    assert closed["tool_use_id"] == use["tool_use_id"] and closed["is_error"] is True
    assert events[-1].type is EventType.ERROR
    assert bool(events[-1].data.get("stopped")) is (how == "stop")


@pytest.mark.parametrize("command", ["/compact", "/review"])
def test_stop_during_a_command_kills_the_server_and_the_next_message_resumes(codex_log: CodexLog, tmp_path: Path,
                                                                             command: str) -> None:
    """`/compact` has no turn id to interrupt and `/review` runs a command of its own: a stop kills the server and
    everything under it, reports a stop (not a failure), and the next command resumes the thread on a new server."""
    adapter = codex_adapter("hang", tmp_path, native_session_id="thread-from-before")

    async def go() -> list[AgentEvent]:
        events: list[AgentEvent] = []
        task = asyncio.create_task(drain_into(adapter.run_command(command), events))
        await wait_for(lambda: codex_log.methods() and ({"thread/compact/start", "review/start"} & set(codex_log.methods())),
                       what="the command to start")
        await asyncio.sleep(0.3)
        await adapter.stop()
        await asyncio.wait_for(task, 20)
        assert wait_dead([*codex_log.children(), *codex_log.pids()], 10) == []
        later = await collect_turn(adapter.run_command("/context"))
        await adapter.close()
        return [*events, *later]

    events = run(go())
    stopped = [e for e in events if e.type is EventType.ERROR]
    assert stopped and stopped[0].data.get("stopped") is True, [(e.type, e.data) for e in events]
    old, new = codex_log.pids()
    assert "thread/resume" in codex_log.methods(pid=new)
    assert events[-1].type is EventType.COMPLETED


def test_close_while_a_command_runs_unblocks_a_review(codex_log: CodexLog, tmp_path: Path) -> None:
    """Deleting a session during `/review` (close, not stop): the review ends with an error and nothing is left."""
    adapter = codex_adapter("hang", tmp_path, native_session_id="thread-from-before")

    async def go() -> list[AgentEvent]:
        events: list[AgentEvent] = []
        task = asyncio.create_task(drain_into(adapter.run_command("/review"), events))
        await wait_for(lambda: codex_log.children(), what="the review's command")
        await adapter.close()
        await asyncio.wait_for(task, 20)
        return events

    events = run(go())
    assert events[-1].type is EventType.ERROR
    assert wait_dead([*codex_log.children(), *codex_log.pids()], 10) == []


def start_hanging_turn(client: TestClient, log: CodexLog, tmp_path: Path) -> str:
    """A Codex session whose turn is running a command that never ends; returns once its process exists."""
    session_id = create(client, tmp_path, "hang", agent="codex")
    assert client.post(f"/api/sessions/{session_id}/messages", json={"text": "ping"}).status_code == 202
    deadline = time.monotonic() + 15
    while not log.children() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert log.children(), "the command never started"
    return session_id


def test_deleting_a_session_in_the_middle_of_a_command_leaves_no_process(engine: Engine, tmp_path_factory,
                                                                        codex_log: CodexLog, tmp_path: Path) -> None:
    with hub_app(engine, tmp_path_factory) as client:
        session_id = start_hanging_turn(client, codex_log, tmp_path)
        assert client.delete(f"/api/sessions/{session_id}").status_code == 204
        assert wait_dead([*codex_log.children(), *codex_log.pids()], 10) == []


def test_closing_the_app_in_the_middle_of_a_command_leaves_no_process(engine: Engine, tmp_path_factory,
                                                                     codex_log: CodexLog, tmp_path: Path) -> None:
    with hub_app(engine, tmp_path_factory) as client:
        start_hanging_turn(client, codex_log, tmp_path)
    assert wait_dead([*codex_log.children(), *codex_log.pids()], 10) == []


def test_a_handoff_during_a_turn_is_refused_and_leaves_the_server_running(engine: Engine, tmp_path_factory,
                                                                         codex_log: CodexLog, tmp_path: Path) -> None:
    """A manual handoff needs the turn stopped first; the refusal must not close the busy turn's server. Stopping
    through the API then ends it, command included."""
    with hub_app(engine, tmp_path_factory) as client:
        session_id = start_hanging_turn(client, codex_log, tmp_path)
        response = client.post(f"/api/sessions/{session_id}/handoff", json={"agent": "claude", "wait": True})
        assert response.status_code == 409, response.text
        assert all(alive(pid) for pid in codex_log.pids())
        assert client.post(f"/api/sessions/{session_id}/stop").status_code == 200
        assert wait_dead([*codex_log.children(), *codex_log.pids()], 10) == []
        body = wait_until_idle(client, session_id)
        assert body["status"] == "ready"
        assert client.post(f"/api/sessions/{session_id}/handoff", json={"agent": "claude", "wait": True}).status_code == 202


# === Pipes: a server's output is never trusted =======================================================================


def test_garbage_between_replies_a_split_line_and_huge_lines_dont_disturb_a_turn(codex_log: CodexLog,
                                                                                 tmp_path: Path) -> None:
    """Non-JSON log lines, a blank line, JSON that isn't an object, a half-written line, a 2 MB message (past
    asyncio's default 64 KB limit) and 3 MB on stderr (an undrained pipe would block the server): the turn completes,
    the 2 MB message arrives whole, and the server request in the middle was refused."""
    [events] = run_turns(codex_adapter("noisy", tmp_path), lambda a: a.start_task("hi"), timeout=60)
    assert events[-1].type is EventType.COMPLETED, [(e.type, str(e.data)[:100]) for e in events]
    assert EventType.ERROR not in types(events)
    assert max(len(e.data.get("text") or "") for e in events if e.type is EventType.MESSAGE) >= 2_000_000
    mid = codex_log.answer_to("mid-1")
    assert mid is not None and ("error" in mid or mid["result"]["decision"] == "decline")


def test_a_request_after_the_turn_ended_is_still_answered(codex_log: CodexLog, tmp_path: Path) -> None:
    """The reader answers server requests whether or not a turn is listening: a request sent right after
    `turn/completed` gets its refusal, and the unread notification doesn't leak into the next turn."""
    adapter = codex_adapter("noisy", tmp_path)

    async def go() -> list[list[AgentEvent]]:
        try:
            first = await collect_turn(adapter.start_task("one"), 60)
            await wait_for(lambda: codex_log.answer_to("late-1"), 10, "the answer to the late request")
            second = await collect_turn(adapter.send_reply("two"), 60)
            return [first, second]
        finally:
            await adapter.close()

    first, second = run(go())
    late = codex_log.answer_to("late-1")
    assert late is not None and late["result"]["decision"] == "decline"
    assert [t[-1].type for t in (first, second)] == [EventType.COMPLETED, EventType.COMPLETED]
    assert len(codex_log.pids()) == 1


def test_a_server_that_closes_stdout_but_keeps_running_is_an_error_and_is_killed(codex_log: CodexLog,
                                                                                 tmp_path: Path) -> None:
    """End-of-file on stdout without an exit: the turn ends with an error (not a hang) and the server is killed."""
    began = time.monotonic()
    # The base interpreter, not the venv's python.exe: on Windows that is a launcher that starts the real interpreter
    # as a child and can keep its own copy of the stdout pipe open, so the fake closing its end never reaches the hub
    # as end-of-file (seen on CI, PR #38). The real codex.exe is a native binary with no launcher in between.
    base = getattr(sys, "_base_executable", sys.executable)
    adapter = CodexAdapter(tmp_path, command=[base, str(FAKE_CODEX), "closeout"])
    [events] = run_turns(adapter, lambda a: a.start_task("hi"), timeout=30)
    assert events[-1].type is EventType.ERROR and not events[-1].data.get("stopped")
    assert time.monotonic() - began < 20
    assert wait_dead(codex_log.pids(), 10) == []


def test_a_line_past_the_stream_limit_ends_the_turn_with_an_error(codex_log: CodexLog, tmp_path: Path) -> None:
    """A 68 MB line is past `runner.STREAM_LIMIT` (64 MiB): the reader fails, the turn ends in an error rather than
    hanging, and the server is killed."""
    [events] = run_turns(codex_adapter("hugeline", tmp_path), lambda a: a.start_task("hi"), timeout=60)
    assert events[-1].type is EventType.ERROR
    assert wait_dead(codex_log.pids(), 10) == []


# === Races ===========================================================================================================


def test_stop_right_after_the_turn_began_is_not_lost(codex_log: CodexLog, tmp_path: Path) -> None:
    """A stop that arrives while the server is still starting (nothing to interrupt yet) must still end the turn:
    the user clicked Stop, so the turn can't go on to COMPLETED."""
    adapter = codex_adapter("ok", tmp_path)

    async def go() -> list[AgentEvent]:
        events: list[AgentEvent] = []
        task = asyncio.create_task(drain_into(adapter.start_task("hi"), events))
        await asyncio.sleep(0)  # the turn has begun and is starting the server
        await adapter.stop()
        await asyncio.wait_for(task, 30)
        await adapter.close()
        return events

    events = run(go())
    assert EventType.COMPLETED not in types(events), [(e.type, e.data) for e in events]
    assert events[-1].type is EventType.ERROR and events[-1].data.get("stopped") is True
    assert wait_dead(codex_log.pids(), 10) == []


def test_stop_after_the_turn_completed_changes_nothing(codex_log: CodexLog, tmp_path: Path) -> None:
    """A stop that lands between `turn/completed` and the end of the stream (and a second one on top) leaves the
    finished turn's COMPLETED as its end, doesn't hang, and the next message works."""
    adapter = codex_adapter("ok", tmp_path)

    async def go() -> list[list[AgentEvent]]:
        try:
            events: list[AgentEvent] = []
            stoppers: list[asyncio.Task[None]] = []
            async for event in adapter.start_task("hi"):
                events.append(event)
                if event.type is EventType.COMPLETED:
                    stoppers = [asyncio.create_task(adapter.stop()), asyncio.create_task(adapter.stop())]
                    await asyncio.sleep(0.2)
            await asyncio.wait_for(asyncio.gather(*stoppers), 20)
            return [events, await collect_turn(adapter.send_reply("again"))]
        finally:
            await adapter.close()

    first, second = run(go())
    assert first[-1].type is EventType.COMPLETED and EventType.ERROR not in types(first)
    assert second[-1].type is EventType.COMPLETED


def test_stop_with_nothing_running_does_nothing(codex_log: CodexLog, tmp_path: Path) -> None:
    adapter = codex_adapter("ok", tmp_path)
    run(adapter.stop())
    run(adapter.close())
    assert codex_log.launches() == []


def test_two_stops_in_a_row_during_a_command_end_it_once(codex_log: CodexLog, tmp_path: Path) -> None:
    adapter = codex_adapter("hang", tmp_path)

    async def go() -> list[AgentEvent]:
        events: list[AgentEvent] = []
        task = asyncio.create_task(drain_into(adapter.start_task("ping"), events))
        await until_tool_use(events, codex_log)
        await asyncio.wait_for(asyncio.gather(adapter.stop(), adapter.stop()), 30)
        await asyncio.wait_for(task, 20)
        await adapter.close()
        return events

    events = run(go())
    assert [e.type for e in events].count(EventType.ERROR) == 1 and events[-1].data.get("stopped") is True
    assert wait_dead([*codex_log.children(), *codex_log.pids()], 10) == []


def test_a_second_turn_while_one_runs_is_refused(codex_log: CodexLog, tmp_path: Path) -> None:
    adapter = codex_adapter("hang", tmp_path)

    async def go() -> None:
        events: list[AgentEvent] = []
        task = asyncio.create_task(drain_into(adapter.start_task("ping"), events))
        await until_tool_use(events, codex_log)
        with pytest.raises(RuntimeError, match="already running"):
            await collect_turn(adapter.send_reply("second"))
        with pytest.raises(RuntimeError, match="already running"):
            adapter.run_command("/context")
        await adapter.stop()
        await asyncio.wait_for(task, 20)
        await adapter.close()

    run(go())
    assert len(codex_log.pids()) == 1


@pytest.mark.parametrize("work", ["turn", "command"])
def test_the_idle_close_never_fires_during_a_running_turn_or_command(codex_log: CodexLog, tmp_path: Path,
                                                                    work: str) -> None:
    """The idle timer starts when work ends. A turn or command that outlasts the timeout keeps its server (and
    nothing is closed under it), and the timer then runs from its end."""
    # `start_task` needs a session without a thread id; a command needs a resumed one.
    adapter = codex_adapter("hang", tmp_path, idle_timeout=0.5,
                            **({} if work == "turn" else {"native_session_id": "thread-from-before"}))

    async def check() -> None:
        events: list[AgentEvent] = []
        stream = adapter.start_task("ping") if work == "turn" else adapter.run_command("/compact")
        task = asyncio.create_task(drain_into(stream, events))
        await wait_for(lambda: "turn/start" in codex_log.methods() or "thread/compact/start" in codex_log.methods(),
                       what="the work to start")
        await asyncio.sleep(2.0)  # four idle timeouts
        [pid] = codex_log.pids()
        assert alive(pid) and not task.done(), "the idle close fired under running work"
        await adapter.stop()
        await asyncio.wait_for(task, 20)
        await asyncio.sleep(0.2)
        await adapter.close()

    run(check())
    assert wait_dead([*codex_log.children(), *codex_log.pids()], 10) == []


class SlowKill(RunningProcess):
    """A process whose kill takes a while (a tree that is slow to die)."""

    def __init__(self, inner: RunningProcess, delay: float) -> None:
        self.inner, self.delay = inner, delay

    @property
    def returncode(self) -> int | None:
        return self.inner.returncode

    async def send_input(self, data: bytes) -> None:
        await self.inner.send_input(data)

    async def write(self, data: bytes) -> None:
        await self.inner.write(data)

    def lines(self):
        return self.inner.lines()

    async def read_stderr(self) -> bytes:
        return await self.inner.read_stderr()

    async def wait(self) -> int:
        return await self.inner.wait()

    async def kill(self) -> None:
        await asyncio.sleep(self.delay)
        await self.inner.kill()


class SlowKillRunner(HostRunner):
    def __init__(self, delay: float) -> None:
        self.delay = delay

    async def start(self, command: Sequence[str], cwd: Path, env: Mapping[str, str]) -> RunningProcess:
        return SlowKill(await super().start(command, cwd, env), self.delay)


def test_a_message_sent_while_the_idle_close_is_running_gets_a_new_server(codex_log: CodexLog, tmp_path: Path) -> None:
    """The idle close has taken the server out of use but is still killing it when the user writes: the new turn
    starts its own server, resumes the thread, completes, and the old server still ends."""
    adapter = codex_adapter("ok", tmp_path, idle_timeout=0.3, runner=SlowKillRunner(1.0))

    async def go() -> list[list[AgentEvent]]:
        try:
            first = await collect_turn(adapter.start_task("one"))
            await asyncio.sleep(0.6)  # the idle close began at 0.3 s and its kill takes 1 s
            [old] = codex_log.pids()
            assert alive(old)
            second = await collect_turn(adapter.send_reply("two"))
            return [first, second]
        finally:
            await adapter.close()

    first, second = run(go())
    assert second[-1].type is EventType.COMPLETED, [(e.type, e.data) for e in second]
    old, new = codex_log.pids()
    assert codex_log.methods(pid=new)[:3].count("thread/resume") == 1
    assert wait_dead([old, new], 10) == []


# === Restart and resume ==============================================================================================


def test_a_server_killed_between_turns_is_replaced_without_losing_the_message(codex_log: CodexLog,
                                                                              tmp_path: Path) -> None:
    """The server dies while the session sits idle (taskkill, an out-of-memory kill). The next message starts a new
    server and resumes the thread instead of failing on a broken pipe. (A message in the few milliseconds before the
    hub has seen the exit gets "app server exited" and the one after works; not worth a retry.)"""
    adapter = codex_adapter("ok", tmp_path)

    async def go() -> list[list[AgentEvent]]:
        try:
            turns = [await collect_turn(adapter.start_task("one"))]
            for _ in range(2):
                await asyncio.to_thread(subprocess.run, ["taskkill", "/PID", str(codex_log.pids()[-1]), "/T", "/F"],
                                        capture_output=True)
                await asyncio.sleep(0.3)  # the hub notices the exit
                turns.append(await collect_turn(adapter.send_reply("after the kill")))
            return turns
        finally:
            await adapter.close()

    turns = run(go())
    assert [t[-1].type for t in turns] == [EventType.COMPLETED] * 3, [[(e.type, str(e.data)[:200]) for e in t if e.type is EventType.ERROR] for t in turns]
    assert len(codex_log.pids()) == 3
    assert all(codex_log.methods(pid=pid)[:3] == ["initialize", "initialized", "thread/resume"]
               for pid in codex_log.pids()[1:])


@pytest.mark.parametrize("action", ["turn", "/context", "/review"])
def test_a_thread_codex_doesnt_know_is_a_clean_error_not_a_hang(codex_log: CodexLog, tmp_path: Path,
                                                               action: str) -> None:
    """`thread/resume` fails ("no rollout found for thread id", what an old `exec` chat gets): the turn or command
    ends with an ERROR that says why, quickly, sends no `turn/start`, and the next try asks again on a fresh server."""
    adapter = codex_adapter("resumefail", tmp_path, native_session_id="exec-era-thread")
    step = ((lambda a: a.send_reply("hi")) if action == "turn" else (lambda a: a.run_command(action)))
    began = time.monotonic()
    first, second = run_turns(adapter, step, step, timeout=30)
    assert time.monotonic() - began < 20
    for events in (first, second):
        assert events[-1].type is EventType.ERROR and "no rollout found" in events[-1].data["message"]
        assert EventType.COMPLETED not in types(events)
    methods = [m for pid in codex_log.pids() for m in codex_log.methods(pid=pid)]
    assert methods.count("thread/resume") == 2 and not {"turn/start", "review/start", "thread/compact/start"} & set(methods)
    assert wait_dead(codex_log.pids(), 10) == []


# === The per-agent close() hook and the orchestrator =================================================================


def test_close_on_an_adapter_that_never_ran_does_nothing(tmp_path: Path) -> None:
    """close() on an adapter that never ran starts nothing and may be called twice (revision 11 part B: Claude now
    keeps a process too, so it has a close of its own); the base class keeps close() a no-op."""
    claude = ClaudeAdapter(tmp_path, command=[sys.executable, str(FAKE_CLAUDE), "ok"])
    assert run(claude.close()) is None and run(claude.close()) is None
    assert claude.native_session_id is None
    assert run(AgentAdapter.close(claude)) is None


def test_a_close_that_raises_never_breaks_a_delete_or_a_shutdown(engine: Engine, tmp_path_factory, tmp_path: Path,
                                                                caplog: pytest.LogCaptureFixture) -> None:
    class BrokenClose(CodexAdapter):
        async def close(self) -> None:
            raise RuntimeError("close failed")

    def factory(session, stint, cwd):
        if stint.agent is AgentKind.CODEX:
            return BrokenClose(cwd, command=[sys.executable, str(FAKE_CODEX), "ok"])
        return fake_adapter_factory(session, stint, cwd)

    with hub_app(engine, tmp_path_factory, factory) as client:
        first = create(client, tmp_path, "ok", agent="codex")
        second = create(client, tmp_path, "ok", agent="codex")
        for session_id in (first, second):
            client.post(f"/api/sessions/{session_id}/messages", json={"text": "hi"})
            wait_until_idle(client, session_id)
        assert client.delete(f"/api/sessions/{first}").status_code == 204
    assert "Closing the codex adapter failed" in caplog.text


def test_codex_claude_codex_handoffs_end_each_server_and_start_a_new_one(engine: Engine, tmp_path_factory,
                                                                        codex_log: CodexLog, tmp_path: Path) -> None:
    """Codex -> Claude -> Codex: the first server ends with its stint, handing back starts a second Codex server
    (the Claude stint in between starts none), and the session keeps working."""
    with hub_app(engine, tmp_path_factory) as client:
        session_id = create(client, tmp_path, "ok", agent="codex")
        client.post(f"/api/sessions/{session_id}/messages", json={"text": "hi"})
        wait_until_idle(client, session_id)
        [first] = codex_log.pids()
        for agent in ("claude", "codex"):
            response = client.post(f"/api/sessions/{session_id}/handoff", json={"agent": agent, "wait": True})
            assert response.status_code == 202, response.text
            wait_until_idle(client, session_id)
            if agent == "claude":
                assert wait_dead([first], 10) == [] and len(codex_log.pids()) == 1
        client.post(f"/api/sessions/{session_id}/messages", json={"text": "back again"})
        body = wait_until_idle(client, session_id)
        assert body["status"] == "completed" and body["agent"] == "codex"
        pids = codex_log.pids()
        assert len(pids) == 2 and alive(pids[1]) and not alive(first)
        assert [e["type"] for e in events_of(client, session_id)].count("handoff") == 2


# === Round 2: the kill-on-close job, the stderr tail, one limit rule for commands ====================================

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="job objects are Windows-only")


def recording_jobs(monkeypatch: pytest.MonkeyPatch, fail: str | None = None) -> list[Any]:
    """Every `WindowsJob` the runner makes from now on, counting each call to `close()`; `fail` is "create" or
    "assign" to make that step raise OSError (access denied)."""
    from app.files import extract_worker

    real = extract_worker.WindowsJob
    jobs: list[Any] = []

    class Job(real):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.close_calls = 0
            jobs.append(self)
            if fail == "create":
                raise OSError(5, "Access is denied")
            super().__init__(*args, **kwargs)

        def assign(self, pid: int) -> None:
            if fail == "assign":
                raise OSError(5, "Access is denied")
            super().assign(pid)

        def close(self) -> None:
            self.close_calls += 1
            super().close()

    monkeypatch.setattr(extract_worker, "WindowsJob", Job)
    return jobs


@windows_only
@pytest.mark.parametrize("fail", [None, "create", "assign"])
def test_a_job_that_cant_be_made_or_assigned_never_breaks_a_turn(codex_log: CodexLog, tmp_path: Path,
                                                                 monkeypatch: pytest.MonkeyPatch,
                                                                 fail: str | None) -> None:
    """The kill-on-close job is a safety net: access denied on creating or assigning it leaves the turn working (the
    process tree is still killed by taskkill /T), and the job handle is closed exactly once, with the server."""
    jobs = recording_jobs(monkeypatch, fail)
    [events] = run_turns(codex_adapter("ok", tmp_path), lambda a: a.start_task("hi"))
    assert events[-1].type is EventType.COMPLETED
    [job] = jobs
    assert job.close_calls == (0 if fail == "create" else 1)


@windows_only
def test_the_summary_server_is_contained_too_and_its_job_closes_once(codex_log: CodexLog, tmp_path: Path,
                                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    """Every `AppServer` is contained (`start()` calls `contain()`), the summary's short-lived one included; the
    `skills/list` helper in app/skills.py is a bare process that runs no commands, so there is nothing to orphan."""
    jobs = recording_jobs(monkeypatch)

    async def go() -> list[AgentEvent]:
        return await collect_turn(codex_adapter("ok", tmp_path).summarize("summarize", "be brief"))

    events = run(go())
    assert events[-1].type is EventType.COMPLETED
    [job] = jobs
    assert job.close_calls == 1


@windows_only
def test_kill_twice_or_after_the_process_exited_closes_the_job_once(tmp_path: Path,
                                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    jobs = recording_jobs(monkeypatch)

    async def go() -> None:
        runner = HostRunner()
        process = await runner.start([sys.executable, "-c", "import time; time.sleep(60)"], tmp_path, {})
        process.contain()
        process.contain()  # a second call doesn't make a second job
        await process.kill()
        await process.kill()
        # A process that already exited on its own: the job can't take it, nothing raises, kill stays safe.
        done = await runner.start([sys.executable, "-c", "pass"], tmp_path, {})
        await done.wait()
        done.contain()
        await done.kill()
        await done.kill()

    run(go())
    assert jobs[0].close_calls == 1
    assert all(job.close_calls <= 1 for job in jobs)


@windows_only
def test_a_backend_inside_another_job_still_contains_the_server(codex_log: CodexLog, tmp_path: Path) -> None:
    """The Tauri shell or a CI runner puts the backend in a job of its own; nested jobs (Windows 8+) must still work,
    so the server's commands die with it. Run in a child Python that first joins a job, as the shell would."""
    script = "\n".join([
        "import asyncio, json, sys",
        "from pathlib import Path",
        "from app.files.extract_worker import WindowsJob",
        "from app.adapters.codex_server import AppServer",
        "from app.adapters.runner import HostRunner",
        "outer = WindowsJob(None, None, kill_on_close=False)",
        "outer.assign_current()",
        "async def main():",
        "    server = AppServer([sys.executable, sys.argv[1], 'hang'], Path(sys.argv[2]), HostRunner())",
        "    await server.start()",
        "    contained = server._proc._job is not None",
        "    started = await server.request('thread/start', {})",
        "    await server.request('turn/start', {'threadId': started['thread']['id'],",
        "                                        'input': [{'type': 'text', 'text': 'go'}]})",
        "    await asyncio.sleep(1.0)",
        "    await server.close()",
        "    print(json.dumps({'contained': contained}))",
        "asyncio.run(main())",
    ])
    result = subprocess.run([sys.executable, "-c", script, str(FAKE_CODEX), str(tmp_path)],
                            cwd=Path(__file__).parents[2], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    assert '"contained": true' in result.stdout
    assert codex_log.children() and wait_dead([*codex_log.children(), *codex_log.pids()], 10) == []


@windows_only
def test_an_uncapped_job_lets_commands_spawn_and_a_capped_one_still_limits() -> None:
    """`WindowsJob` with `None` caps (the Codex server) lets its processes start children; the extract worker's caps
    (an active-process limit of 1) are unchanged and still refuse a second process."""
    from app.files.extract_worker import WindowsJob

    # The process waits a second so it is in the job before it starts its child.
    script = ("import subprocess, sys, time; time.sleep(1.0); "
              "sys.exit(subprocess.run([sys.executable, '-c', 'pass']).returncode)")
    for active, expected_ok in ((None, True), (1, False)):
        job = WindowsJob(None if active is None else 512 * 1024 * 1024, active_processes=active)
        process = subprocess.Popen([sys.executable, "-c", script], stderr=subprocess.DEVNULL)
        try:
            job.assign(process.pid)
            assert (process.wait(30) == 0) is expected_ok, active
        finally:
            job.close()


@windows_only
def test_no_handles_leak_across_many_open_close_cycles(codex_log: CodexLog, tmp_path: Path) -> None:
    """20 sessions' worth of server start/close (job object, process and pipes each): the process's handle count
    doesn't grow by anything near one per cycle."""
    import ctypes
    import gc
    from ctypes import wintypes

    from app.adapters.codex_server import AppServer

    kernel32 = ctypes.WinDLL("kernel32")
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.GetProcessHandleCount.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]

    def handles() -> int:
        gc.collect()
        count = wintypes.DWORD()
        assert kernel32.GetProcessHandleCount(kernel32.GetCurrentProcess(), ctypes.byref(count))
        return count.value

    async def many(times: int) -> None:
        for _ in range(times):
            async with AppServer([sys.executable, str(FAKE_CODEX), "ok"], tmp_path, HostRunner()):
                pass

    run(many(3))  # warm-up: loop and library handles
    before = handles()
    run(many(20))
    assert handles() - before < 10


def test_a_stderr_flood_keeps_only_the_tail_and_reports_the_last_lines(codex_log: CodexLog, tmp_path: Path) -> None:
    """300 KB of two-byte characters starting on an odd byte, then a last line, then exit 3: the buffer never holds more
    than the last 64 KB, `exit_details` gives the code and the last line, and the character cut at the buffer's start
    doesn't leak into the message."""
    from app.adapters.codex_server import STDERR_KEPT, AppServer

    async def go() -> tuple[int | None, str, int]:
        server = AppServer([sys.executable, str(FAKE_CODEX), "stderrcrash"], tmp_path, HostRunner())
        await server.start()
        started = await server.request("thread/start", {})
        await server.request("turn/start", {"threadId": started["thread"]["id"],
                                            "input": [{"type": "text", "text": "go"}]}, timeout=20)
        async for _ in server.notifications():  # until the server exits
            pass
        code, text = await server.exit_details()
        size = len(server._stderr_tail)
        await server.close()
        return code, text, size

    code, text, size = run(go())
    assert code == 3
    assert 0 < size <= STDERR_KEPT
    assert text.endswith("LAST LINE ü") and len(text) <= 2000
    assert chr(0xFFFD) not in text


@pytest.mark.parametrize("command", ["/compact", "/review"])
@pytest.mark.parametrize(("mode", "expected"), [
    ("limit", EventType.LIMIT_REACHED),         # the code says it
    ("reachedlimit", EventType.LIMIT_REACHED),  # the window snapshot says it
    ("throttle", EventType.ERROR),              # rateLimitExceeded: a short throttle, no handoff
    ("textlimit", EventType.ERROR),             # only the words say it
])
def test_commands_hand_off_on_the_same_limit_rule_as_turns(codex_log: CodexLog, tmp_path: Path, command: str, mode: str,
                                                          expected: EventType) -> None:
    adapter = codex_adapter(mode, tmp_path, native_session_id="thread-from-before")
    [events] = run_turns(adapter, lambda a: a.run_command(command))
    assert events[-1].type is expected, [(e.type, e.data) for e in events]
    assert EventType.COMPLETED not in types(events)


def test_review_after_the_server_was_closed_resumes_the_thread_first(codex_log: CodexLog, tmp_path: Path) -> None:
    """B1 on the restart path: `/review` on a session whose server is gone resumes the thread (hub settings: never
    ask, the sandbox) before `review/start`, on a new server."""
    adapter = codex_adapter("ok", tmp_path, idle_timeout=0.5)

    async def go() -> list[list[AgentEvent]]:
        try:
            first = await collect_turn(adapter.start_task("one"))
            await asyncio.sleep(2.0)  # the idle close
            return [first, await collect_turn(adapter.run_command("/review"))]
        finally:
            await adapter.close()

    first, review = run(go())
    assert review[-1].type is EventType.COMPLETED
    old, new = codex_log.pids()
    methods = [m for m in codex_log.methods(pid=new) if m != "initialized"]
    assert methods[:3] == ["initialize", "thread/resume", "review/start"], methods
    [resume] = codex_log.params("thread/resume", pid=new)
    assert resume["threadId"] == adapter.native_session_id and resume["approvalPolicy"] == "never"
    assert resume["sandbox"] == adapter.sandbox
