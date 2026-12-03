"""Hardening for revision 11 part B (Claude kept open): what only shows once the code exists. A process that dies,
hangs, floods or garbles its pipes; races between stop, the idle close, close, a new turn and a result; settings that
change while a process starts; process trees; the cost of a turn after a stop or a restart. The spec's own promises
are in `test_claude_kept_open_acceptance.py`; the fake is `support/fake_claude.py` (modes `initdie`, `noinit`,
`slowinit`, `deaf`; directives `!die`, `!junk`, `!huge N`; `FAKE_CLAUDE_UNPROMPTED_DELAY`)."""

import asyncio
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.engine import Engine

from app.adapters import claude as claude_module
from app.adapters.base import AgentEvent, EventType
from app.adapters.claude import ClaudeAdapter
from app.adapters.claude_process import ClaudeProcess, ClaudeProcessError
from app.adapters.runner import HostRunner, RunningProcess

from support.claude import (FAKE_TURN_COST, ClaudeLog, background, claude_adapter, echo, make_plugin, run, send,
                            started, terminal, until_command_runs, value)
from support.codex import alive, collect_turn, kill, wait_dead, wait_for
from support.hub import hub_app
from support.paths import FAKE_CLAUDE
from support.sessions import create, wait_until_idle

LAUNCH_FLAGS = ["-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose"]


def stopped(events: list[AgentEvent]) -> bool:
    return terminal(events).type is EventType.ERROR and terminal(events).data.get("stopped") is True


def user_texts(log: ClaudeLog) -> list[str]:
    """Every user line any process received, process by process."""
    return [text for pid in log.pids() for text in log.user_texts(pid)]


def fake_process(mode: str, cwd: Path, request_timeout: float = 5.0) -> ClaudeProcess:
    return ClaudeProcess([sys.executable, str(FAKE_CLAUDE), mode, *LAUNCH_FLAGS], cwd, HostRunner(), {}, request_timeout)


# === The process itself: dead, silent, garbled =======================================================================


def test_a_process_that_exited_between_turns_is_replaced_on_the_next_send(claude_log: ClaudeLog, tmp_path: Path) -> None:
    """Risk: the process exits (or is killed) while idle; the next message must neither fail nor be lost."""
    adapter = claude_adapter("ok", tmp_path)

    async def go() -> list[AgentEvent]:
        try:
            await collect_turn(adapter.start_task("!die one"))
            assert await asyncio.to_thread(wait_dead, claude_log.pids(), 10) == []
            return await collect_turn(adapter.send_reply("two"))
        finally:
            await adapter.close()

    second = run(go())
    assert terminal(second).type is EventType.COMPLETED and not [e for e in second if e.type is EventType.ERROR]
    old, new = claude_log.pids()
    assert value(claude_log.argv(new), "--resume") == adapter.native_session_id
    assert claude_log.user_texts(old) == ["!die one"] and claude_log.user_texts(new) == ["two"]


def test_a_dead_process_refuses_requests_and_writes_instead_of_hanging(claude_log: ClaudeLog, tmp_path: Path) -> None:
    """Risk: a write to a dead stdin or a control request nobody can answer must fail fast, not wait 60 s."""

    async def go() -> list[str]:
        process = fake_process("ok", tmp_path, request_timeout=30)
        await process.start()
        kill(claude_log.pids()[0])
        assert await asyncio.to_thread(wait_dead, claude_log.pids(), 10) == []
        await wait_for(lambda: not process.alive, what="the reader to see the exit")
        outcomes = []
        for attempt in (process.request("get_settings"), process.send_user(b"{}\n")):
            try:
                await asyncio.wait_for(attempt, 5)
                outcomes.append("answered")
            except (ClaudeProcessError, OSError, RuntimeError) as exc:
                outcomes.append(type(exc).__name__)
        assert process.waiting()[1] is True
        await process.close()
        await process.close()  # twice is fine
        return outcomes

    outcomes = run(go())
    assert "answered" not in outcomes and outcomes[0] == "ClaudeProcessError"


def test_an_unanswered_initialize_times_out_and_leaves_nothing(claude_log: ClaudeLog, tmp_path: Path) -> None:
    """Risk: a process that never answers `initialize` must not leak, and its pending request must be dropped."""

    async def go() -> ClaudeProcess:
        process = fake_process("noinit", tmp_path, request_timeout=0.5)
        with pytest.raises(ClaudeProcessError, match="initialize"):
            await process.start()
        return process

    process = run(go())
    assert process._pending == {}
    assert wait_dead(claude_log.pids(), 10) == []


@pytest.mark.parametrize("mode", ["noinit", "initdie"])
def test_a_turn_whose_process_fails_to_initialize_is_an_error_and_the_adapter_stays_usable(
        claude_log: ClaudeLog, tmp_path: Path, mode: str) -> None:
    """Risk: the process exits during `initialize` or never answers; the turn ends in an ERROR, the process is gone
    and the adapter isn't left busy (a second turn is an error again, not "already running")."""
    adapter = claude_adapter(mode, tmp_path, request_timeout=0.7)

    async def go() -> list[list[AgentEvent]]:
        try:
            return [await collect_turn(adapter.start_task("one")), await collect_turn(adapter.send_reply("two"))]
        finally:
            await adapter.close()

    turns = run(go())
    for events in turns:
        end = terminal(events)
        assert end.type is EventType.ERROR and "couldn't start the turn" in end.data["message"], end.data
    assert wait_dead(claude_log.pids(), 10) == [] and len(claude_log.pids()) == 2


def test_a_control_request_with_no_reply_restarts_the_process_with_the_setting(claude_log: ClaudeLog,
                                                                              tmp_path: Path) -> None:
    """Risk: `set_model` never answered (a hung process). The turn must not wait the full timeout or fail; the
    process is replaced by one launched with the new model."""
    adapter = claude_adapter("deaf", tmp_path, request_timeout=1)

    async def go() -> list[AgentEvent]:
        try:
            await collect_turn(adapter.start_task("one"))
            adapter.model = "sonnet"
            return await collect_turn(adapter.send_reply("two"))
        finally:
            await adapter.close()

    second = run(go())
    assert terminal(second).type is EventType.COMPLETED
    old, new = claude_log.pids()
    assert wait_dead([old], 10) == []
    assert value(claude_log.argv(new), "--model") == "sonnet" and value(claude_log.argv(new), "--resume")
    assert echo(second)["settings"]["model"] == "claude-sonnet-5-5"


def test_a_stop_the_process_never_answers_still_kills_the_tree(claude_log: ClaudeLog, tmp_path: Path,
                                                               monkeypatch: pytest.MonkeyPatch) -> None:
    """Risk: the interrupt gets no reply and the turn never ends; the stop must fall back to killing the tree."""
    monkeypatch.setattr(claude_module, "STOP_GRACE", 0.5)
    adapter = claude_adapter("deaf", tmp_path)

    async def go() -> tuple[list[AgentEvent], list[AgentEvent]]:
        try:
            task, events = background(adapter.start_task("!hang"))
            await until_command_runs(events, claude_log)
            await adapter.stop()
            await asyncio.wait_for(task, 15)
            return events, await collect_turn(adapter.send_reply("two"))
        finally:
            await adapter.close()

    events, after = run(go())
    assert stopped(events) and terminal(after).type is EventType.COMPLETED
    first = claude_log.pids()[0]
    assert wait_dead([first, *claude_log.children()], 10) == []


def test_lines_that_are_not_json_objects_dont_disturb_the_turn(claude_log: ClaudeLog, tmp_path: Path) -> None:
    """Risk: junk on stdout (text, a JSON array, a blank line, a broken object) is reported and skipped; the turn
    still ends at its own result and the same process takes the next one."""
    adapter = claude_adapter("ok", tmp_path)

    async def go() -> list[list[AgentEvent]]:
        try:
            return [await collect_turn(adapter.start_task("!junk one")), await collect_turn(adapter.send_reply("two"))]
        finally:
            await adapter.close()

    first, second = run(go())
    assert terminal(first).type is EventType.COMPLETED and echo(first)["prompt"] == "!junk one"
    junk = [e for e in first if e.type is EventType.ERROR]
    assert [e.data["message"] for e in junk] == ["Unparseable output line"] * 2  # the text and the broken object
    assert terminal(second).type is EventType.COMPLETED and len(claude_log.pids()) == 1


@pytest.mark.parametrize("kilobytes, fits", [(3 * 1024, True), (65 * 1024, False)])
def test_a_huge_stdout_line_is_read_or_ends_the_turn_cleanly(claude_log: ClaudeLog, tmp_path: Path, kilobytes: int,
                                                             fits: bool) -> None:
    """Risk: one line past the runner's 64 MiB stream limit. Below it the turn is normal; above it the turn ends
    in an ERROR, the process is killed and the next message resumes in a new one (no hang, no leak)."""
    adapter = claude_adapter("ok", tmp_path)

    async def go() -> list[list[AgentEvent]]:
        try:
            return [await collect_turn(adapter.start_task(f"!huge {kilobytes}"), 60),
                    await collect_turn(adapter.send_reply("two"), 60)]
        finally:
            await adapter.close()

    first, second = run(go(), timeout=120)
    assert terminal(second).type is EventType.COMPLETED
    if fits:
        assert terminal(first).type is EventType.COMPLETED and len(claude_log.pids()) == 1
        return
    assert terminal(first).type is EventType.ERROR and not terminal(first).data.get("stopped")
    old, new = claude_log.pids()
    assert wait_dead([old], 10) == [] and value(claude_log.argv(new), "--resume") == adapter.native_session_id


def test_a_request_from_claude_is_refused_and_stray_messages_are_ignored(tmp_path: Path,
                                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    """Risk: with `--permission-prompts none` Claude sends no requests, but one that comes must be answered with an
    error (never approved, never left waiting), and replies nobody asked for must not break the reader."""
    sent: list[dict[str, Any]] = []

    async def go() -> ClaudeProcess:
        process = fake_process("ok", tmp_path)

        async def record(message: dict[str, Any]) -> None:
            sent.append(message)

        monkeypatch.setattr(process, "_send", record)
        await process._handle({"type": "control_request", "request_id": "r1",
                               "request": {"subtype": "can_use_tool", "tool_name": "Bash"}})
        await process._handle({"type": "control_request", "request_id": "r2"})  # no request body at all
        await process._handle({"type": "control_response", "response": {"request_id": "nobody", "subtype": "success"}})
        await process._handle({"type": "control_cancel_request", "request_id": "r1"})
        await process._handle({"type": "system", "subtype": "task_started", "task_id": "t1"})
        await process._handle({"type": "system", "subtype": "task_started"})  # no task id: not tracked
        assert process.tasks == {"t1"}
        await process._handle({"type": "system", "subtype": "task_notification", "task_id": "t1"})
        await process._handle({"type": "system", "subtype": "task_notification", "task_id": "unknown"})
        assert process.tasks == set()
        return process

    process = run(go())
    assert [m["response"]["request_id"] for m in sent] == ["r1", "r2"]
    assert all(m["response"]["subtype"] == "error" for m in sent) and "can_use_tool" in sent[0]["response"]["error"]
    assert process.waiting()[0] and not process.turn_open  # the two task lines were queued for the turn's parser


# === Races =========================================================================================================


def test_a_stop_while_the_process_is_starting_ends_the_turn_before_the_message_is_sent(claude_log: ClaudeLog,
                                                                                       tmp_path: Path) -> None:
    """Risk: a stop between launch and `initialize`'s answer. The turn ends as a stop, the user line is never
    written, and the adapter isn't wedged: the next message goes to the process that finished starting."""
    adapter = claude_adapter("slowinit", tmp_path)

    async def go() -> tuple[list[AgentEvent], list[AgentEvent]]:
        try:
            task, events = background(adapter.start_task("one"))
            await wait_for(claude_log.pids, what="the launch")
            await adapter.stop()
            await asyncio.wait_for(task, 15)
            assert user_texts(claude_log) == []
            return events, await collect_turn(adapter.send_reply("two"))
        finally:
            await adapter.close()

    events, after = run(go())
    assert stopped(events) and terminal(after).type is EventType.COMPLETED
    assert len(claude_log.pids()) == 1 and user_texts(claude_log) == ["two"]


async def until_claudes_own_turn(log: ClaudeLog, adapter: ClaudeAdapter) -> None:
    """Until Claude's own turn (the second `init`) is running and the hub's reader has taken its `init` off the pipe
    (the process's `turn_open`), so the next message is sent while the hub knows that turn is open."""
    await wait_for(lambda: sum(1 for e in log.entries() if e["kind"] == "send"
                               and e["msg"].get("subtype") == "init") >= 2, 15, "Claude's own turn")
    await wait_for(lambda: adapter._process is not None and adapter._process.turn_open, 15,
                   "the hub to see Claude's own turn")


def test_a_stop_while_claudes_own_turn_is_followed_ends_the_turn_without_sending_the_message(
        claude_log: ClaudeLog, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Risk: the next message arrives while Claude runs the turn it started on its own, and the user stops. The
    hub interrupts that turn, never writes the message, and the process is still good for the one after."""
    monkeypatch.setenv("FAKE_CLAUDE_UNPROMPTED_DELAY", "30")
    adapter = claude_adapter("ok", tmp_path)

    async def go() -> tuple[list[AgentEvent], list[AgentEvent]]:
        try:
            await collect_turn(adapter.start_task("!bg 1"))
            await until_claudes_own_turn(claude_log, adapter)
            task, events = background(adapter.send_reply("two"))
            await asyncio.sleep(0.3)
            await adapter.stop()
            await asyncio.wait_for(task, 15)
            return events, await collect_turn(adapter.send_reply("three"))
        finally:
            await adapter.close()

    events, after = run(go())
    assert stopped(events) and terminal(after).type is EventType.COMPLETED
    assert user_texts(claude_log) == ["!bg 1", "three"] and len(claude_log.pids()) == 1
    assert claude_log.overlaps() == 0


def test_a_message_waits_for_claudes_own_turn_and_is_written_after_its_result(
        claude_log: ClaudeLog, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Risk: the line written into a turn Claude is running gets folded into it (the real CLI does that). The hub
    must write only after that turn's `result`."""
    monkeypatch.setenv("FAKE_CLAUDE_UNPROMPTED_DELAY", "1.5")
    adapter = claude_adapter("ok", tmp_path)

    async def go() -> list[AgentEvent]:
        try:
            await collect_turn(adapter.start_task("!bg 1"))
            await until_claudes_own_turn(claude_log, adapter)
            return await collect_turn(adapter.send_reply("two"))
        finally:
            await adapter.close()

    events = run(go())
    assert terminal(events).type is EventType.COMPLETED and echo(events)["prompt"] == "two"
    assert claude_log.overlaps() == 0  # the fake counts a user line that arrives while any turn runs


@pytest.mark.parametrize("delay", [0.0, 0.15, 0.3, 0.45])
def test_a_stop_at_any_moment_of_a_short_turn_leaves_the_adapter_usable(claude_log: ClaudeLog, tmp_path: Path,
                                                                        delay: float) -> None:
    """Risk: a stop landing while the process starts, while the turn runs or just as its `result` arrives. Either
    the turn completes or it ends as a stop; never a hang, an overlap or a wedged adapter."""
    adapter = claude_adapter("ok", tmp_path)

    async def go() -> tuple[list[AgentEvent], list[AgentEvent]]:
        try:
            task, events = background(adapter.start_task("!slow 0.3"))
            await asyncio.sleep(delay)
            await adapter.stop()
            await asyncio.wait_for(task, 20)
            return events, await collect_turn(adapter.send_reply("next"))
        finally:
            await adapter.close()

    events, after = run(go())
    assert terminal(events).type is EventType.COMPLETED or stopped(events), [(e.type, e.data) for e in events]
    assert terminal(after).type is EventType.COMPLETED and claude_log.overlaps() == 0
    assert wait_dead(claude_log.pids(), 10) == []


@pytest.mark.parametrize("wait", [0.2, 0.28, 0.3, 0.33, 0.4])
def test_a_message_as_the_idle_close_fires_is_neither_lost_nor_sent_twice(claude_log: ClaudeLog, tmp_path: Path,
                                                                          wait: float) -> None:
    """Risk: the idle timer and a new turn racing around the same instant. Whichever wins, the message reaches a
    process exactly once, never into one being closed, and no process outlives the adapter."""
    adapter = claude_adapter("ok", tmp_path, idle_timeout=0.3)

    async def go() -> list[AgentEvent]:
        try:
            await collect_turn(adapter.start_task("one"))
            await asyncio.sleep(wait)
            return await collect_turn(adapter.send_reply("two"))
        finally:
            await adapter.close()

    second = run(go())
    assert terminal(second).type is EventType.COMPLETED and echo(second)["prompt"] == "two"
    assert user_texts(claude_log) == ["one", "two"] and claude_log.overlaps() == 0
    assert wait_dead(claude_log.pids(), 10) == []


def test_close_during_a_turn_ends_it_kills_the_command_and_a_second_close_is_harmless(claude_log: ClaudeLog,
                                                                                      tmp_path: Path) -> None:
    """Risk: close() (a delete or the backend stopping) while a command runs: the turn ends, nothing is left, and
    closing again, or sending after, works."""
    adapter = claude_adapter("ok", tmp_path)

    async def go() -> tuple[list[AgentEvent], list[AgentEvent]]:
        try:
            task, events = background(adapter.start_task("!hang"))
            await until_command_runs(events, claude_log)
            await adapter.close()
            await asyncio.wait_for(task, 20)
            await adapter.close()
            return events, await collect_turn(adapter.send_reply("two"))
        finally:
            await adapter.close()

    events, after = run(go())
    assert terminal(events).type is EventType.ERROR
    assert terminal(after).type is EventType.COMPLETED
    first, second = claude_log.pids()
    assert wait_dead([first, second, *claude_log.children()], 10) == []
    assert value(claude_log.argv(second), "--resume") == adapter.native_session_id


class DelayedRunner(HostRunner):
    """Runs `before` (async, given the launch's argv) ahead of every start: a slow launch the test can act during."""

    def __init__(self, before: Any) -> None:
        self.before = before

    async def start(self, command: Sequence[str], cwd: Path, env: Any) -> RunningProcess:
        await self.before(list(command))
        return await super().start(command, cwd, env)


def test_a_setting_changed_while_the_process_restarts_is_applied_before_the_next_turn(claude_log: ClaudeLog,
                                                                                     tmp_path: Path) -> None:
    """Risk: the model changes while a launch-only change restarts the process. The new process was launched with
    the old model, so the change must still reach it (a `set_model` before the next user line), not be dropped."""
    launches: list[list[str]] = []
    holder: list[ClaudeAdapter] = []

    async def before(command: list[str]) -> None:
        launches.append(command)
        if len(launches) == 2:  # the restart for the permission mode
            holder[0].model = "sonnet"
        await asyncio.sleep(0.2)

    adapter = claude_adapter("ok", tmp_path, runner=DelayedRunner(before))
    holder.append(adapter)

    async def go() -> list[list[AgentEvent]]:
        try:
            turns = [await collect_turn(adapter.start_task("one"))]
            adapter.permission_mode = "plan"
            turns.append(await collect_turn(adapter.send_reply("two")))
            turns.append(await collect_turn(adapter.send_reply("three")))
            return turns
        finally:
            await adapter.close()

    _, second, third = run(go())
    assert len(claude_log.pids()) == 2 and echo(third)["settings"]["model"] == "claude-sonnet-5-5"
    assert echo(second)["settings"]["permission_mode"] == "plan"
    new = claude_log.pids()[1]
    assert [c["model"] for c in claude_log.controls("set_model", new)] == ["sonnet"]


# === The skills folder appears or disappears =========================================================================


def test_the_first_skill_turned_on_reaches_a_running_session(claude_log: ClaudeLog, tmp_path: Path) -> None:
    """Risk: the hub's plugin folder only exists once a skill is on for Claude, so the first skill changes the
    launch flags (`--plugin-dir`), which `reload_plugins` can't do. The adapter asks `plugin_source` before each turn;
    the folder list changing restarts the process with `--resume`, and the last skill turned off restarts it again."""
    plugin = tmp_path / "views" / "claude"
    adapter = claude_adapter("ok", tmp_path, plugin_source=lambda: [plugin] if (plugin / "skills").is_dir() else [])

    async def go() -> list[list[AgentEvent]]:
        try:
            turns = [await collect_turn(adapter.start_task("one"))]
            make_plugin(plugin, "alpha")  # the first skill turned on
            turns.append(await collect_turn(adapter.send_reply("two")))
            turns.append(await collect_turn(adapter.send_reply("three")))  # nothing changed: same process
            (plugin / "skills" / "alpha" / "SKILL.md").unlink()
            (plugin / "skills" / "alpha").rmdir()
            (plugin / "skills").rmdir()
            turns.append(await collect_turn(adapter.send_reply("four")))
            return turns
        finally:
            await adapter.close()

    one, two, three, four = run(go())
    assert all(terminal(t).type is EventType.COMPLETED for t in (one, two, three, four))
    first, second, third = claude_log.pids()
    assert "--plugin-dir" not in claude_log.argv(first) and value(claude_log.argv(second), "--plugin-dir") == str(plugin)
    assert "--plugin-dir" not in claude_log.argv(third)
    assert value(claude_log.argv(second), "--resume") == adapter.native_session_id
    assert "alpha" in started(two)[0].data["capabilities"]["skills"]
    assert claude_log.user_texts(second) == ["two", "three"]  # "three" didn't restart it
    assert wait_dead([first, second], 10) == []


# === Process trees and lifecycle through the hub =====================================================================


def test_deleting_a_session_during_the_background_wait_leaves_no_process_and_no_late_events(
        engine: Engine, tmp_path_factory, claude_log: ClaudeLog, tmp_path: Path) -> None:
    """Risk: the session rests with a background command running (the idle close is waiting on it); deleting it
    must end the process and the command, and the cancelled idle task must not touch the deleted session."""
    with hub_app(engine, tmp_path_factory) as client:
        session_id = create(client, tmp_path, "ok")
        send(client, session_id, "!bg 60")
        [pid], [child] = claude_log.pids(), claude_log.children()
        assert alive(pid) and alive(child)
        assert client.delete(f"/api/sessions/{session_id}").status_code == 204
        assert wait_dead([pid, child], 10) == []
        assert client.get(f"/api/sessions/{session_id}").status_code == 404
    assert wait_dead([pid, child], 10) == []


def test_a_manual_handoff_with_a_background_command_running_leaves_nothing(engine: Engine, tmp_path_factory,
                                                                           claude_log: ClaudeLog,
                                                                           tmp_path: Path) -> None:
    """Risk: handing off while Claude still has a background command: the process and the command both end, and
    its later notification doesn't reach the session."""
    with hub_app(engine, tmp_path_factory) as client:
        session_id = create(client, tmp_path, "ok")
        send(client, session_id, "!bg 3")
        [pid], [child] = claude_log.pids(), claude_log.children()
        response = client.post(f"/api/sessions/{session_id}/handoff", json={"agent": "codex", "wait": True})
        assert response.status_code == 202, response.text
        assert wait_until_idle(client, session_id)["agent"] == "codex"
        assert wait_dead([pid, child], 10) == []
        time.sleep(3.5)  # past the command's own end: nothing may come from the dead process
        events = client.get(f"/api/sessions/{session_id}/events").json()
        assert not [e for e in events if "background task" in str(e["payload"]).lower() and e["agent"] == "claude"
                    and "!bg" not in str(e["payload"])]


# === Cost of a turn ================================================================================================


@pytest.mark.parametrize("directive", ["!hang", "!wedge"], ids=["interrupted turn", "killed process"])
def test_the_cost_of_the_turn_after_a_stop_is_its_own(claude_log: ClaudeLog, tmp_path: Path, directive: str,
                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    """Risk: `total_cost_usd` counts the whole process. After an interrupted turn (its error result still adds to
    the total) or a kill (a new process starts again from zero), the next turn must report only its own cost."""
    monkeypatch.setattr(claude_module, "STOP_GRACE", 0.5)
    adapter = claude_adapter("ok", tmp_path)

    async def go() -> list[list[AgentEvent]]:
        try:
            turns = [await collect_turn(adapter.start_task("one"))]
            task, events = background(adapter.send_reply(directive))
            await until_command_runs(events, claude_log)
            await adapter.stop()
            await asyncio.wait_for(task, 20)
            turns += [events, await collect_turn(adapter.send_reply("three"))]
            return turns
        finally:
            await adapter.close()

    turns = run(go())
    costs = [round(e.data["cost_usd"], 6) for turn in turns for e in turn if e.type is EventType.USAGE]
    assert costs and all(cost <= FAKE_TURN_COST for cost in costs), costs
    assert costs[-1] == FAKE_TURN_COST and stopped(turns[1])
    assert len(claude_log.pids()) == (1 if directive == "!hang" else 2)


def test_a_skill_imported_after_the_first_message_reaches_the_session_through_the_hubs_wiring(
        wired: Any, claude_log: ClaudeLog, tmp_path: Path) -> None:
    """Risk: the real factory must hand the adapter the library, not the folder list of the day the session began
    (no plugin folder existed then). The skill imported between two messages is in the second process's launch."""
    session_id = wired.chat("claude")
    wired.send(session_id, "one")
    source = tmp_path / "source" / "skills" / "greet"
    source.mkdir(parents=True)
    (source / "SKILL.md").write_text("---\nname: greet\ndescription: Greets the user.\n---\n\nSay hello.\n",
                                     encoding="utf-8")
    pick = wired.client.post("/api/skills/preview", json={"source": str(source.parent.parent)}).json()["skills"][0]
    response = wired.client.post("/api/skills", json={"source": str(source.parent.parent), "picks": [
        {"path": pick["path"], "agents": {"claude": True, "codex": True, "ollama": True}}]})
    assert response.status_code == 201, response.text
    assert wired.send(session_id, "two")["status"] == "completed"
    first, second = claude_log.session_pids()
    assert "--plugin-dir" not in claude_log.argv(first) and "--plugin-dir" in claude_log.argv(second)
    assert claude_log.user_texts(first) == ["one"] and claude_log.user_texts(second) == ["two"]


# === Round 2: stop during a start, `max` effort with other changes, `waiting()` ========================================


@pytest.mark.parametrize("stop_at, grace", [(0.3, 0.4), (0.3, 3.0), (0.9, 0.5), (1.0, 0.5), (1.1, 0.5)],
                         ids=["killed (outside the grace)", "kept (inside the grace)", "just before init",
                              "as init answers", "just after init"])
def test_a_stop_at_each_moment_of_a_start_leaves_a_clean_state_and_a_working_next_message(
        claude_log: ClaudeLog, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stop_at: float, grace: float) -> None:
    """Risk: `initialize` takes 1 s; the stop lands before, at or after its answer, with a grace shorter or longer.
    Either the start finishes and the process is kept, or it is killed once; the turn is one stop, the user line is
    never written, nothing outlives the adapter, and the next message completes (a first conversation killed before
    any line was written is not saved, so it must start with `--session-id` again)."""
    monkeypatch.setattr(claude_module, "STOP_GRACE", grace)
    adapter = claude_adapter("slowinit", tmp_path)

    async def go() -> tuple[list[AgentEvent], list[AgentEvent]]:
        try:
            task, events = background(adapter.start_task("one"))
            await asyncio.sleep(stop_at)
            await adapter.stop()
            await asyncio.wait_for(task, 20)
            written = user_texts(claude_log)  # a stop after the answer may land after the line was written
            assert written in ([], ["one"]) and (written == [] or stop_at >= 1.0)
            return events, await collect_turn(adapter.send_reply("two"), 30)
        finally:
            await adapter.close()

    events, after = run(go())
    wrote_one = "one" in user_texts(claude_log)
    if wrote_one:
        assert terminal(events).type is EventType.COMPLETED or stopped(events)
    else:
        assert stopped(events) and len([e for e in events if e.type is EventType.ERROR]) == 1
        assert value(claude_log.argv(claude_log.pids()[-1]), "--session-id") == adapter.native_session_id
    assert terminal(after).type is EventType.COMPLETED and echo(after)["prompt"] == "two"
    assert user_texts(claude_log)[-1] == "two"
    assert wait_dead([*claude_log.pids(), *claude_log.children()], 10) == []


class LateRunner(HostRunner):
    """A runner that takes `seconds` to launch the process (the stop lands while it is still launching)."""

    def __init__(self, seconds: float) -> None:
        self.seconds = seconds

    async def start(self, command: Sequence[str], cwd: Path, env: Any) -> RunningProcess:
        await asyncio.sleep(self.seconds)
        return await super().start(command, cwd, env)


def test_a_process_the_stop_dropped_while_launching_is_killed_when_it_comes_up(
        claude_log: ClaudeLog, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Risk: the stop gives up on a launch that takes longer than the grace and drops the process; the process then
    appears. It must not leak, must never get the user line, and the turn still ends as one stop."""
    monkeypatch.setattr(claude_module, "STOP_GRACE", 0.4)
    adapter = claude_adapter("ok", tmp_path, runner=LateRunner(1.5))

    async def go() -> tuple[list[AgentEvent], list[AgentEvent]]:
        try:
            task, events = background(adapter.start_task("one"))
            await asyncio.sleep(0.3)
            await adapter.stop()
            await asyncio.wait_for(task, 20)
            assert user_texts(claude_log) == []
            adapter.runner = HostRunner()
            return events, await collect_turn(adapter.send_reply("two"), 30)
        finally:
            await adapter.close()

    events, after = run(go())
    assert stopped(events) and len([e for e in events if e.type is EventType.ERROR]) == 1
    assert terminal(after).type is EventType.COMPLETED
    assert len(claude_log.pids()) == 2 and wait_dead(claude_log.pids()[:1], 10) == []
    assert user_texts(claude_log) == ["two"]


@pytest.mark.parametrize("path", ["model and max together", "max back with a new folder", "low to high with a model",
                                  "to and from the default"])
def test_max_effort_restarts_whatever_else_changes_in_the_same_turn(claude_log: ClaudeLog, tmp_path: Path,
                                                                   path: str) -> None:
    """Risk: 2.1.332 drops `effortLevel: "max"`, so a change to or from it is a restart, and every other change made
    in that turn must ride the new launch (not a control request into the old process, not lost). Without `max`,
    several changes stay on one process as control requests, in order, before the user line."""
    folder = tmp_path / "extra"
    folder.mkdir()
    adapter = claude_adapter("ok", tmp_path, effort="low" if path != "model and max together" else None)

    async def go() -> list[list[AgentEvent]]:
        try:
            turns = [await collect_turn(adapter.start_task("one"))]
            if path == "model and max together":
                adapter.model, adapter.effort = "sonnet", "max"
            elif path == "max back with a new folder":
                adapter.effort = "max"
                turns.append(await collect_turn(adapter.send_reply("mid")))
                adapter.effort = "high"
                adapter.add_dirs = [folder]
            elif path == "low to high with a model":
                adapter.model, adapter.effort = "sonnet", "high"
            else:
                adapter.effort = "max"
                turns.append(await collect_turn(adapter.send_reply("mid")))
                adapter.effort = None
            turns.append(await collect_turn(adapter.send_reply("last")))
            return turns
        finally:
            await adapter.close()

    last = run(go())[-1]
    assert terminal(last).type is EventType.COMPLETED
    pids = claude_log.pids()
    argv = claude_log.argv(pids[-1])
    settings = echo(last)["settings"]
    if path == "low to high with a model":
        assert len(pids) == 1
        assert claude_log.kinds(pids[0]) == ["initialize", "user", "set_model", "apply_flag_settings", "user"]
        assert settings["effort"] == "high" and settings["model"] == "claude-sonnet-5-5"
        return
    for pid in pids[1:]:
        assert not claude_log.controls("set_model", pid) and not claude_log.controls("apply_flag_settings", pid)
        assert value(claude_log.argv(pid), "--resume") == adapter.native_session_id
    assert wait_dead(pids[:-1], 10) == []
    if path == "model and max together":
        assert len(pids) == 2 and value(argv, "--model") == "sonnet" and value(argv, "--effort") == "max"
        assert settings["effort"] == "max"
    elif path == "max back with a new folder":
        assert len(pids) == 3 and value(argv, "--effort") == "high" and "--add-dir" in argv
        assert settings["effort"] == "high" and str(folder) in settings["additional_directories"]
    else:
        assert len(pids) == 3 and "--effort" not in argv


def test_waiting_never_reports_exited_for_a_live_process(claude_log: ClaudeLog, tmp_path: Path) -> None:
    """Risk: `waiting()` now also says "exited" when the process isn't alive; on a healthy idle process, before and
    after a turn and across idle time, it must stay False and lose no line."""

    async def go() -> list[tuple[list[Any], bool]]:
        process = fake_process("ok", tmp_path)
        await process.start()
        seen = [process.waiting()]
        await process.send_user(b'{"type": "user", "message": {"role": "user", "content": "hi"}}\n')
        await wait_for(lambda: process._results, 15, "the result")
        await asyncio.sleep(0.2)
        seen += [process.waiting(), process.waiting()]
        await process.close()
        return seen

    before, after, again = run(go())
    assert before == ([], False) and again == ([], False)
    assert after[1] is False and after[0] and after[0][-1]["type"] == "result"
