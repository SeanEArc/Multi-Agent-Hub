"""Revision 11 part B acceptance: Claude kept open (one `claude -p` per Claude session).

Written from the spec (`sub-agents/runs/2026-11-29-rev11b-claude-kept-open/spec.md`) and the live probe of Claude Code
2.1.332 (`probe.md` there), before the code. Tests drive the outside only: `ClaudeAdapter`'s public methods, the API
through `hub_app`, and what fake Claude received (`claude_log`, `support.claude.ClaudeLog`). Fake Claude models the
real kept-open CLI: several user lines per process, a `result` per turn, control requests with the probe's shapes,
an interrupt that ends the turn with `error_during_execution`, background tasks followed by an unprompted turn, and
it refuses a `--resume` of a conversation never saved.

Seams the engineer provides (named only in `support.claude.claude_adapter` and here):
- `ClaudeAdapter(idle_timeout=..., background_wait=...)`: seconds idle between turns before the process is closed
  (0 or less: never), and seconds after the last turn ended that a running background task may keep it open.
- the setting `claude_idle_timeout` (`HUB_CLAUDE_IDLE_TIMEOUT`, default 900), used by the real wiring.
"""

import asyncio
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.engine import Engine

from app.adapters.base import AgentEvent, EventType
from app.adapters.runner import HostRunner, RunningProcess
from app.config import get_settings
from app.files.documents import DocumentAccess

from support.claude import (FAKE_TURN_COST, FAKE_TURN_TOKENS, ClaudeLog, background, claude_adapter, echo, make_plugin,
                            run, send, started, terminal, until_command_runs, value)
from support.codex import alive, collect_turn, kill, ui_turn_tokens, wait_dead, wait_for
from support.hub import hub_app
from support.sessions import create, events_of, wait_until_idle
from support.wired import WiredHub, same_path

IDLE_SETTING = "claude_idle_timeout"
UNPROMPTED_TEXT = "The background task"  # what fake Claude's unprompted turn says after a background task


def before_user(log: ClaudeLog, pid: int, subtype: str, nth_user: int) -> bool:
    """Whether a control request of `subtype` came after user line `nth_user - 1` and before user line `nth_user`."""
    kinds = log.kinds(pid)
    users = [i for i, kind in enumerate(kinds) if kind == "user"]
    if len(users) < nth_user:
        return False
    lower = users[nth_user - 2] if nth_user >= 2 else -1
    return any(kind == subtype for kind in kinds[lower + 1:users[nth_user - 1]])


# === What the CLI receives ===========================================================================================


def test_one_process_takes_every_message_and_starts_with_session_id(claude_log: ClaudeLog, tmp_path: Path) -> None:
    """Spec, Design: one `claude -p` per session, started by the first turn with `--session-id <new uuid>` and the
    launch flags of today, `initialize` first, then each message one more user line on the same stdin; a turn ends at
    its `result` and the process stays open. Closed by closing stdin: it exits with code 0 (Closed)."""
    adapter = claude_adapter("ok", tmp_path, model="haiku", effort="low")
    texts = ["one", "two", 'blue & "quotes"']

    async def go() -> tuple[list[list[AgentEvent]], int]:
        try:
            turns = [await collect_turn(adapter.start_task(texts[0]))]
            for text in texts[1:]:
                turns.append(await collect_turn(adapter.send_reply(text)))
            [pid] = claude_log.pids()
            assert alive(pid), "the process ended with the turn"
            return turns, pid
        finally:
            await adapter.close()

    turns, pid = run(go())
    argv = claude_log.argv(pid)
    for name, expected in [("--input-format", "stream-json"), ("--output-format", "stream-json"),
                           ("--session-id", adapter.native_session_id), ("--permission-prompts", "none"),
                           ("--permission-mode", "acceptEdits"), ("--model", "haiku"), ("--effort", "low")]:
        assert value(argv, name) == expected, (name, argv)
    assert "-p" in argv and "--verbose" in argv and value(argv, "--append-system-prompt")
    assert "--resume" not in argv and "--no-session-persistence" not in argv  # saved, so a later process resumes
    assert claude_log.user_texts(pid) == texts
    assert claude_log.kinds(pid)[0] == "initialize"
    for text, events in zip(texts, turns):
        assert terminal(events).type is EventType.COMPLETED, [(e.type, e.data) for e in events]
        assert echo(events)["prompt"] == text  # each turn ends at its own result
        [start] = started(events)  # every turn has its own init (Open 3: capabilities recorded per turn)
        assert start.data["session_id"] == adapter.native_session_id and start.data["capabilities"]["skills"]
    assert wait_dead([pid], 10) == []
    assert claude_log.exits(pid) == [0], "close() should close stdin and let Claude exit, not kill it first"
    assert claude_log.overlaps() == 0


@pytest.mark.parametrize("how", ["killed between turns", "new adapter"])
def test_a_later_process_resumes_with_resume(claude_log: ClaudeLog, tmp_path: Path, how: str) -> None:
    """Spec, Design: with a native session id but no running process (a crash, a kill, a backend restart, a handoff
    back), the next message starts a new process with `--resume <id>`, initializes it and delivers the message."""
    first = claude_adapter("ok", tmp_path)

    async def go() -> list[AgentEvent]:
        adapter = first
        try:
            await collect_turn(first.start_task("one"))
            [old] = claude_log.pids()
            if how == "killed between turns":
                kill(old)
                assert wait_dead([old], 10) == []
            else:
                await first.close()
                adapter = claude_adapter("ok", tmp_path, native_session_id=first.native_session_id)
            return await collect_turn(adapter.send_reply("two"))
        finally:
            await adapter.close()

    events = run(go())
    assert terminal(events).type is EventType.COMPLETED, [(e.type, e.data) for e in events]
    old, new = claude_log.pids()
    argv = claude_log.argv(new)
    assert value(argv, "--resume") == first.native_session_id and "--session-id" not in argv
    assert claude_log.kinds(new)[0] == "initialize" and claude_log.user_texts(new) == ["two"]


def test_a_model_change_goes_to_the_open_process(claude_log: ClaudeLog, tmp_path: Path) -> None:
    """Spec, Settings changed between turns: model by `set_model` before the next user line, no restart; the turn
    then runs on the new model."""
    adapter = claude_adapter("ok", tmp_path, model="haiku")

    async def go() -> list[list[AgentEvent]]:
        try:
            turns = [await collect_turn(adapter.start_task("one"))]
            adapter.model = "sonnet"
            turns.append(await collect_turn(adapter.send_reply("two")))
            return turns
        finally:
            await adapter.close()

    first, second = run(go())
    [pid] = claude_log.pids()
    assert [c.get("model") for c in claude_log.controls("set_model")] in (["sonnet"], ["claude-sonnet-5-5"])
    assert before_user(claude_log, pid, "set_model", 2)
    assert started(first)[0].data["model"] == "claude-haiku-5-5"
    assert started(second)[0].data["model"] == "claude-sonnet-5-5"
    assert echo(second)["settings"]["model"] == "claude-sonnet-5-5"


@pytest.mark.parametrize("before", [None, "low"])
def test_an_effort_change_goes_to_the_open_process(claude_log: ClaudeLog, tmp_path: Path, before: str | None) -> None:
    """Spec, Settings changed between turns: effort by `apply_flag_settings {settings: {effortLevel}}` (a wrong key
    is accepted silently by the real CLI, so the fake checks the effect), no restart."""
    adapter = claude_adapter("ok", tmp_path, effort=before)

    async def go() -> list[AgentEvent]:
        try:
            await collect_turn(adapter.start_task("one"))
            adapter.effort = "high"
            return await collect_turn(adapter.send_reply("two"))
        finally:
            await adapter.close()

    second = run(go())
    [pid] = claude_log.pids()
    assert echo(second)["settings"]["effort"] == "high"
    assert before_user(claude_log, pid, "apply_flag_settings", 2)


def test_a_first_attachment_folder_goes_to_the_open_process(claude_log: ClaudeLog, tmp_path: Path) -> None:
    """Spec, Settings changed between turns: the readable folders (`--add-dir`: the session's first attachment
    folder appears) by `apply_flag_settings {permissions: {additionalDirectories}}`, no restart."""
    files = tmp_path / "attachments"
    work = tmp_path / "work"
    work.mkdir()
    adapter = claude_adapter("ok", work, add_dirs=[files])

    async def go() -> list[list[AgentEvent]]:
        try:
            turns = [await collect_turn(adapter.start_task("one"))]
            files.mkdir()  # the first attachment arrived
            turns.append(await collect_turn(adapter.send_reply("two")))
            return turns
        finally:
            await adapter.close()

    first, second = run(go())
    [pid] = claude_log.pids()
    assert "--add-dir" not in claude_log.argv(pid)
    assert not echo(first)["settings"]["additional_directories"]
    assert any(same_path(d, files) for d in echo(second)["settings"]["additional_directories"])
    assert before_user(claude_log, pid, "apply_flag_settings", 2)


def test_a_skill_toggled_on_reaches_the_open_process(claude_log: ClaudeLog, tmp_path: Path) -> None:
    """Spec, Settings changed between turns: skills toggled (the plugin folder's contents change) by
    `reload_plugins`, no restart; the next turn's init lists the skill (Open 3: capabilities from each turn's init)."""
    plugin = make_plugin(tmp_path / "plugin", "alpha")
    adapter = claude_adapter("ok", tmp_path, plugin_dirs=[plugin])

    async def go() -> list[list[AgentEvent]]:
        try:
            turns = [await collect_turn(adapter.start_task("one"))]
            make_plugin(plugin, "beta")  # toggled on in the hub's library
            turns.append(await collect_turn(adapter.send_reply("two")))
            return turns
        finally:
            await adapter.close()

    first, second = run(go())
    assert len(claude_log.pids()) == 1
    assert "beta" not in started(first)[0].data["capabilities"]["skills"]
    assert "beta" in started(second)[0].data["capabilities"]["skills"]


@pytest.mark.parametrize("change", ["permission mode", "plugin folder list", "appended instructions"])
def test_a_launch_only_change_restarts_the_process_with_resume(claude_log: ClaudeLog, tmp_path: Path,
                                                               change: str) -> None:
    """Spec, Settings changed between turns: anything else that differs from the launch flags (the plugin folder
    list, the appended instructions, the permission mode) restarts the process before the next turn: close, then
    `--resume`."""
    adapter = claude_adapter("ok", tmp_path, plugin_dirs=[make_plugin(tmp_path / "p1", "alpha")])

    async def go() -> list[AgentEvent]:
        try:
            await collect_turn(adapter.start_task("one"))
            if change == "permission mode":
                adapter.permission_mode = "plan"
            elif change == "plugin folder list":
                adapter.plugin_dirs = [*adapter.plugin_dirs, make_plugin(tmp_path / "p2", "beta")]
            else:
                outputs = tmp_path / "outputs"
                outputs.mkdir()
                adapter.documents = DocumentAccess(outputs=outputs)
            return await collect_turn(adapter.send_reply("two"))
        finally:
            await adapter.close()

    second = run(go())
    assert terminal(second).type is EventType.COMPLETED, [(e.type, e.data) for e in second]
    old, new = claude_log.pids()
    assert wait_dead([old], 10) == []
    before, after = claude_log.argv(old), claude_log.argv(new)
    assert value(after, "--resume") == adapter.native_session_id and "--session-id" not in after
    assert claude_log.user_texts(old) == ["one"] and claude_log.user_texts(new) == ["two"]
    if change == "permission mode":
        assert value(after, "--permission-mode") == "plan"
    elif change == "plugin folder list":
        assert after.count("--plugin-dir") == 2
    else:
        assert value(after, "--append-system-prompt") != value(before, "--append-system-prompt")


# === Failures ========================================================================================================


def test_a_crash_mid_turn_is_an_error_and_the_next_message_resumes(claude_log: ClaudeLog, tmp_path: Path) -> None:
    """Spec, Closed: when the process exits on its own mid-turn, an ERROR with the stderr tail, then the turn ends;
    the next message resumes in a new process."""
    adapter = claude_adapter("ok", tmp_path)

    async def go() -> list[list[AgentEvent]]:
        try:
            turns = [await collect_turn(adapter.start_task("one"))]
            turns.append(await collect_turn(adapter.send_reply("!crash")))
            turns.append(await collect_turn(adapter.send_reply("three")))
            return turns
        finally:
            await adapter.close()

    _, crashed, after = run(go())
    end = terminal(crashed)
    assert end.type is EventType.ERROR and not end.data.get("stopped"), [(e.type, e.data) for e in crashed]
    assert "boom" in (end.data.get("stderr") or "")
    assert terminal(after).type is EventType.COMPLETED and echo(after)["prompt"] == "three"
    old, new = claude_log.pids()
    assert value(claude_log.argv(new), "--resume") == adapter.native_session_id


def test_stderr_is_drained_from_the_start_and_only_a_tail_is_kept(claude_log: ClaudeLog, tmp_path: Path) -> None:
    """Spec, Closed: stderr drained from the start, keep only a tail as Codex does. 2 MB of stderr per turn on a
    long-lived process would fill an undrained pipe and block Claude; a crash still reports the last lines."""
    adapter = claude_adapter("ok", tmp_path)

    async def go() -> list[list[AgentEvent]]:
        try:
            turns = [await collect_turn(adapter.start_task("!noisy one"), 30)]
            for text in ("!noisy two", "!noisy three", "!crash"):
                turns.append(await collect_turn(adapter.send_reply(text), 30))
            return turns
        finally:
            await adapter.close()

    *noisy, crashed = run(go())
    assert [terminal(t).type for t in noisy] == [EventType.COMPLETED] * 3
    assert len(claude_log.session_pids()) == 1  # every turn, the crash included, on one process
    stderr = terminal(crashed).data.get("stderr") or ""
    assert stderr.rstrip().endswith("boom") and len(stderr) <= 64 * 1024


def test_stop_interrupts_the_turn_and_ends_it_as_a_stop(claude_log: ClaudeLog, tmp_path: Path) -> None:
    """Spec, Stop: `control_request {subtype: "interrupt"}`; Claude ends the turn with `error_during_execution`
    after a `tool_result` for the running command, which it kills itself. The turn ends the way a stop ends today
    (`stopped`), not as an ERROR from the error result, and the same process takes the next message."""
    adapter = claude_adapter("ok", tmp_path)

    async def go() -> tuple[list[AgentEvent], list[AgentEvent], float]:
        try:
            await collect_turn(adapter.start_task("one"))
            task, events = background(adapter.send_reply("!hang"))
            await until_command_runs(events, claude_log)
            began = time.monotonic()
            await adapter.stop()
            await asyncio.wait_for(task, 20)
            took = time.monotonic() - began
            return events, await collect_turn(adapter.send_reply("three")), took
        finally:
            await adapter.close()

    events, after, took = run(go())
    [pid] = claude_log.pids()
    assert claude_log.controls("interrupt", pid)
    errors = [e for e in events if e.type is EventType.ERROR]
    assert len(errors) == 1 and errors[0].data.get("stopped") is True, [(e.type, e.data) for e in events]
    assert terminal(events).type is EventType.ERROR
    [use] = [e.data for e in events if e.type is EventType.TOOL_USE]
    assert any(e.data["tool_use_id"] == use["tool_use_id"] for e in events if e.type is EventType.TOOL_RESULT)
    assert wait_dead(claude_log.children(), 10) == []
    assert took < 3, "the interrupt was answered at once; the stop shouldn't wait for a kill"
    assert terminal(after).type is EventType.COMPLETED and echo(after)["prompt"] == "three"


def test_a_stop_with_no_result_kills_the_tree_and_closes_the_open_card(claude_log: ClaudeLog, tmp_path: Path) -> None:
    """Spec, Stop: if no `result` arrives within about 3 s, kill the tree (the next message resumes); a tool card
    still open at the end of a stopped turn is closed (`close_open`-style TOOL_RESULT)."""
    adapter = claude_adapter("ok", tmp_path)

    async def go() -> tuple[list[AgentEvent], list[AgentEvent], float]:
        try:
            await collect_turn(adapter.start_task("one"))
            task, events = background(adapter.send_reply("!wedge"))
            await until_command_runs(events, claude_log)
            began = time.monotonic()
            await adapter.stop()
            await asyncio.wait_for(task, 20)
            took = time.monotonic() - began
            assert wait_dead([*claude_log.children(), *claude_log.pids()], 10) == []
            return events, await collect_turn(adapter.send_reply("three")), took
        finally:
            await adapter.close()

    events, after, took = run(go())
    assert took < 10
    end = terminal(events)
    assert end.type is EventType.ERROR and end.data.get("stopped") is True, [(e.type, e.data) for e in events]
    [use] = [e.data for e in events if e.type is EventType.TOOL_USE]
    [closed] = [e.data for e in events if e.type is EventType.TOOL_RESULT]
    assert closed["tool_use_id"] == use["tool_use_id"] and closed["is_error"] is True
    assert terminal(after).type is EventType.COMPLETED
    old, new = claude_log.pids()
    assert value(claude_log.argv(new), "--resume") == adapter.native_session_id


def test_one_turn_at_a_time(claude_log: ClaudeLog, tmp_path: Path) -> None:
    """Spec, One turn at a time: a second message while a turn runs is refused (messages during a turn are not used
    yet), so no user line ever reaches a busy process."""
    adapter = claude_adapter("ok", tmp_path)

    async def go() -> None:
        try:
            await collect_turn(adapter.start_task("one"))
            task, events = background(adapter.send_reply("!hang"))
            await until_command_runs(events, claude_log)
            with pytest.raises(RuntimeError):
                await collect_turn(adapter.send_reply("second"))
            await adapter.stop()
            await asyncio.wait_for(task, 20)
        finally:
            await adapter.close()

    run(go())
    assert claude_log.user_texts() == ["one", "!hang"] and claude_log.overlaps() == 0


def test_the_session_process_runs_in_the_kill_on_close_job(claude_log: ClaudeLog, tmp_path: Path) -> None:
    """Spec, Design: the keep-open process runs in the kill-on-close Windows job (`RunningProcess.contain`), so
    nothing outlives a crashed backend."""
    contained: list[RunningProcess] = []

    class SpyRunner(HostRunner):
        async def start(self, command, cwd, env) -> RunningProcess:
            process = await super().start(command, cwd, env)
            real = process.contain

            def contain() -> None:
                contained.append(process)
                real()

            process.contain = contain  # type: ignore[method-assign]
            return process

    adapter = claude_adapter("ok", tmp_path, runner=SpyRunner())

    async def go() -> None:
        try:
            await collect_turn(adapter.start_task("one"))
            await collect_turn(adapter.send_reply("two"))
        finally:
            await adapter.close()

    run(go())
    assert len(contained) == 1


# === Lifetime and limits =============================================================================================


def test_an_idle_process_is_closed_and_the_next_message_resumes(claude_log: ClaudeLog, tmp_path: Path) -> None:
    """Spec, Idle: closed after the idle timeout between turns (the timer restarts when a turn ends); the next
    message resumes in a new process."""
    adapter = claude_adapter("ok", tmp_path, idle_timeout=1.0)

    async def go() -> list[AgentEvent]:
        try:
            await collect_turn(adapter.start_task("one"))
            await asyncio.sleep(0.6)
            await collect_turn(adapter.send_reply("two"))  # within the timeout: same process
            [pid] = claude_log.pids()
            await asyncio.sleep(0.6)
            assert alive(pid), "the timer must restart when a turn ends"
            await asyncio.sleep(2.5)
            assert not alive(pid), "the idle process is still running"
            return await collect_turn(adapter.send_reply("three"))
        finally:
            await adapter.close()

    after = run(go())
    assert terminal(after).type is EventType.COMPLETED
    old, new = claude_log.pids()
    assert claude_log.user_texts(old) == ["one", "two"]
    assert value(claude_log.argv(new), "--resume") == adapter.native_session_id


def test_the_idle_close_never_cuts_off_a_running_turn(claude_log: ClaudeLog, tmp_path: Path) -> None:
    """Spec, Idle: the timer runs only between turns (a 20-minute turn is never cut off)."""
    adapter = claude_adapter("ok", tmp_path, idle_timeout=0.5)

    async def go() -> list[list[AgentEvent]]:
        try:
            first = await collect_turn(adapter.start_task("one"))
            slow = await collect_turn(adapter.send_reply("!slow 2.5"))
            return [first, slow]
        finally:
            await adapter.close()

    first, slow = run(go())
    assert terminal(slow).type is EventType.COMPLETED, [(e.type, e.data) for e in slow]
    assert len(claude_log.pids()) == 1


def test_an_idle_timeout_of_zero_never_closes(claude_log: ClaudeLog, tmp_path: Path) -> None:
    """Spec, Hard decisions: `HUB_CLAUDE_IDLE_TIMEOUT` 0 or less = never idle-close, like Codex's."""
    adapter = claude_adapter("ok", tmp_path, idle_timeout=0)

    async def go() -> None:
        try:
            await collect_turn(adapter.start_task("one"))
            await asyncio.sleep(2.0)
            assert all(alive(pid) for pid in claude_log.pids())
        finally:
            await adapter.close()

    run(go())


def unprompted_done(log: ClaudeLog) -> bool:
    """Whether fake Claude has finished the turn it starts on its own after a background task."""
    return any(e["kind"] == "send" and e["msg"].get("type") == "result" and e["msg"].get("origin")
               for e in log.entries())


def test_a_background_task_keeps_the_process_open_until_it_finishes(claude_log: ClaudeLog, tmp_path: Path) -> None:
    """Spec, Hard decisions and Idle: a background command still running (`task_started` with no matching
    `task_notification`) keeps the process open past the idle timeout; once it finishes, the idle close goes ahead."""
    adapter = claude_adapter("ok", tmp_path, idle_timeout=1.0, background_wait=60.0)

    async def go() -> None:
        try:
            events = await collect_turn(adapter.start_task("!bg 4"))
            assert terminal(events).type is EventType.COMPLETED
            [pid] = claude_log.pids()
            await asyncio.sleep(2.5)
            assert alive(pid), "closed while a background task was still running"
            await wait_for(lambda: unprompted_done(claude_log), 15, "the background task to finish")
            assert await asyncio.to_thread(wait_dead, [pid], 6) == [], "not closed after the background task finished"
        finally:
            await adapter.close()

    run(go())
    assert wait_dead(claude_log.children(), 5) == []


def test_a_background_task_keeps_the_process_open_only_up_to_the_cap(claude_log: ClaudeLog, tmp_path: Path) -> None:
    """Spec, Hard decisions: a background task keeps the process open up to 60 minutes after the last turn ended,
    then it closes anyway, and nothing it started is left."""
    adapter = claude_adapter("ok", tmp_path, idle_timeout=0.5, background_wait=3.0)

    async def go() -> None:
        try:
            await collect_turn(adapter.start_task("!bg 120"))
            [pid] = claude_log.pids()
            await asyncio.sleep(1.5)
            assert alive(pid), "closed at the idle timeout although a background task runs"
            assert await asyncio.to_thread(wait_dead, [pid], 6) == [], "still open past the background cap"
        finally:
            await adapter.close()

    run(go())
    assert wait_dead(claude_log.children(), 5) == []


def test_lines_between_turns_come_before_the_next_turn(claude_log: ClaudeLog, tmp_path: Path) -> None:
    """Spec, Idle and Open 1 (probe: the real CLI starts an unprompted turn when a background task finishes). Either
    engineer choice passes: the unprompted turn emitted as its own turn, or held and emitted at the start of the next
    turn. Either way the next turn ends at its own `result`, not at the held one, and anything held comes first."""
    adapter = claude_adapter("ok", tmp_path)

    async def go() -> list[AgentEvent]:
        try:
            await collect_turn(adapter.start_task("!bg 1"))
            await wait_for(lambda: unprompted_done(claude_log), 15, "the unprompted turn")
            await asyncio.sleep(0.5)  # the fake's record says it sent the lines, not that the hub has read them
            return await collect_turn(adapter.send_reply("two"))
        finally:
            await adapter.close()

    events = run(go())
    assert terminal(events).type is EventType.COMPLETED and echo(events)["prompt"] == "two"
    texts = [e.data.get("text", "") for e in events if e.type is EventType.MESSAGE]
    own = texts.index("echo: two")
    held = [i for i, text in enumerate(texts) if text.startswith(UNPROMPTED_TEXT)]
    assert all(i < own for i in held), texts
    assert len(claude_log.pids()) == 1


# --- Through the hub: one process per session, closed with the session -----------------------------------------------


def test_a_session_uses_one_process_for_its_messages_and_commands(engine: Engine, tmp_path_factory,
                                                                 claude_log: ClaudeLog, tmp_path: Path) -> None:
    """Spec, Design and Commands: one process per Claude session; with a conversation, a command such as `/compact`
    goes as a user line on the session's process, so it compacts the open conversation."""
    with hub_app(engine, tmp_path_factory) as client:
        session_id = create(client, tmp_path, "ok")
        for text in ("first", "second", "/compact", "third"):
            assert send(client, session_id, text)["status"] == "completed", text
        [pid] = claude_log.pids()
        assert alive(pid)
        assert claude_log.user_texts(pid)[2].startswith("/compact")
        assert [e["payload"]["reason"] for e in events_of(client, session_id) if e["type"] == "notice"] == ["compacted"]


def test_deleting_a_session_closes_its_process(engine: Engine, tmp_path_factory, claude_log: ClaudeLog,
                                               tmp_path: Path) -> None:
    """Spec, Closed and Acceptance: deleting a session leaves no `claude` process."""
    with hub_app(engine, tmp_path_factory) as client:
        session_id = create(client, tmp_path, "ok")
        send(client, session_id, "hi")
        [pid] = claude_log.pids()
        assert alive(pid)
        assert client.delete(f"/api/sessions/{session_id}").status_code == 204
        assert wait_dead([pid], 10) == []


@pytest.mark.parametrize("how", ["automatic", "manual", "manual with wait"])
def test_a_handoff_closes_the_claude_process(engine: Engine, tmp_path_factory, claude_log: ClaudeLog, tmp_path: Path,
                                             how: str) -> None:
    """Spec, Closed: closed on handoff (automatic after a usage limit, manual, manual with `wait`); limit detection
    unchanged on the kept-open process (`rate_limit_event` rejected hands off)."""
    with hub_app(engine, tmp_path_factory) as client:
        session_id = create(client, tmp_path, "claude:limit codex:ok" if how == "automatic" else "ok")
        body = send(client, session_id, "hi")
        if how == "automatic":
            assert body["agent"] == "codex", body
        else:
            response = client.post(f"/api/sessions/{session_id}/handoff",
                                   json={"agent": "codex", "wait": how == "manual with wait"})
            assert response.status_code == 202, response.text
            assert wait_until_idle(client, session_id)["agent"] == "codex"
        assert claude_log.pids() and wait_dead(claude_log.pids(), 10) == []


def test_handing_back_to_claude_starts_a_fresh_session_in_a_new_process(engine: Engine, tmp_path_factory, claude_log: ClaudeLog,
                                                        tmp_path: Path) -> None:
    """Spec, Design and Acceptance (a handoff both ways): Claude -> Codex -> Claude starts a second process with a
    fresh `--session-id` (sessions.md: re-entering an agent always starts a fresh native session; coordinator, 2026-11-29)."""
    with hub_app(engine, tmp_path_factory) as client:
        session_id = create(client, tmp_path, "ok")
        native = send(client, session_id, "hi")["native_session_id"]
        for agent in ("codex", "claude"):
            response = client.post(f"/api/sessions/{session_id}/handoff", json={"agent": agent, "wait": True})
            assert response.status_code == 202, response.text
            wait_until_idle(client, session_id)
        body = send(client, session_id, "back again")
        assert body["status"] == "completed" and body["agent"] == "claude"
        first, second = claude_log.session_pids()
        assert not alive(first) and alive(second)
        assert "--resume" not in claude_log.argv(second)
        assert value(claude_log.argv(second), "--session-id") not in (None, native)


def test_closing_the_backend_closes_every_process(engine: Engine, tmp_path_factory, claude_log: ClaudeLog,
                                                  tmp_path: Path) -> None:
    """Spec, Closed and Acceptance: closed when the backend stops; closing the app leaves no `claude` process."""
    with hub_app(engine, tmp_path_factory) as client:
        for _ in range(2):
            send(client, create(client, tmp_path, "ok"), "hi")
        pids = claude_log.pids()
        assert len(pids) == 2 and all(alive(pid) for pid in pids)
    assert wait_dead(pids, 10) == []


@pytest.mark.parametrize("how", ["delete", "close the app"])
def test_nothing_is_left_when_a_session_ends_mid_command(engine: Engine, tmp_path_factory, claude_log: ClaudeLog,
                                                         tmp_path: Path, how: str) -> None:
    """Spec, Closed and Acceptance: deleting a session or closing the app in the middle of a command leaves neither
    the `claude` process nor the command."""
    with hub_app(engine, tmp_path_factory) as client:
        session_id = create(client, tmp_path, "hang")
        assert client.post(f"/api/sessions/{session_id}/messages", json={"text": "ping"}).status_code == 202
        deadline = time.monotonic() + 15
        while not claude_log.children() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert claude_log.children(), "the command never started"
        if how == "delete":
            assert client.delete(f"/api/sessions/{session_id}").status_code == 204
            assert wait_dead([*claude_log.children(), *claude_log.pids()], 15) == []
    assert wait_dead([*claude_log.children(), *claude_log.pids()], 15) == []


def test_after_a_backend_restart_the_next_message_resumes(engine: Engine, tmp_path_factory, claude_log: ClaudeLog,
                                                          tmp_path: Path) -> None:
    """Spec, Design: a restart leaves a native session id and no process; the next message resumes."""
    with hub_app(engine, tmp_path_factory) as client:
        session_id = create(client, tmp_path, "ok")
        native = send(client, session_id, "hi")["native_session_id"]
    with hub_app(engine, tmp_path_factory) as client:
        assert send(client, session_id, "again")["status"] == "completed"
    old, new = claude_log.pids()
    assert value(claude_log.argv(new), "--resume") == native


def test_a_stop_through_the_api_leaves_the_session_ready(engine: Engine, tmp_path_factory, claude_log: ClaudeLog,
                                                         tmp_path: Path) -> None:
    """Spec, Stop: the interrupted turn ends the way a stop ends today (status and events as now), not as an error;
    the next message works."""
    with hub_app(engine, tmp_path_factory) as client:
        session_id = create(client, tmp_path, "ok")
        send(client, session_id, "hi")
        assert client.post(f"/api/sessions/{session_id}/messages", json={"text": "!hang"}).status_code == 202
        deadline = time.monotonic() + 15
        while not claude_log.children() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert client.post(f"/api/sessions/{session_id}/stop").status_code == 200
        body = wait_until_idle(client, session_id)
        assert body["status"] == "ready", body["status"]
        errors = [e["payload"] for e in events_of(client, session_id) if e["type"] == "error"]
        assert errors and all(p.get("stopped") for p in errors), errors
        assert send(client, session_id, "after")["status"] == "completed"
        assert wait_dead(claude_log.children(), 10) == []


def test_an_unprompted_turn_after_a_background_task_reaches_the_session(engine: Engine, tmp_path_factory,
                                                                       claude_log: ClaudeLog, tmp_path: Path) -> None:
    """Spec, Open 1 (probe: yes, Claude starts a turn on its own). Either choice passes: emitted as its own turn, or
    held for the next turn. Its message reaches the transcript before the next reply's, and the next reply still
    completes with its own answer."""
    with hub_app(engine, tmp_path_factory) as client:
        session_id = create(client, tmp_path, "ok")
        assert send(client, session_id, "!bg 1")["status"] == "completed"
        deadline = time.monotonic() + 15
        while not unprompted_done(claude_log) and time.monotonic() < deadline:
            time.sleep(0.1)
        assert unprompted_done(claude_log)
        time.sleep(0.5)
        body = send(client, session_id, "two")
        assert body["status"] == "completed"
        messages = [e["payload"]["text"] for e in events_of(client, session_id) if e["type"] == "message"]
        held = [i for i, text in enumerate(messages) if text.startswith(UNPROMPTED_TEXT)]
        assert held and held[0] < messages.index("echo: two"), messages
        assert messages[-1] == "echo: two"


def test_the_idle_timeout_is_a_hub_setting(claude_log: ClaudeLog, wired: WiredHub,
                                           monkeypatch: pytest.MonkeyPatch) -> None:
    """Spec, Hard decisions: idle timeout 15 minutes, the new setting `HUB_CLAUDE_IDLE_TIMEOUT`, used by the real
    wiring."""
    settings = get_settings()
    field = type(settings).model_fields.get(IDLE_SETTING)
    assert field is not None, f"no {IDLE_SETTING} setting (HUB_CLAUDE_IDLE_TIMEOUT)"
    assert field.default == 900
    monkeypatch.setattr(settings, IDLE_SETTING, 1.0)
    session_id = wired.chat("claude")
    assert wired.send(session_id, "hi")["status"] == "completed"
    assert claude_log.pids() and wait_dead(claude_log.pids(), 10) == []


# === Regression ======================================================================================================


def test_a_summary_keeps_its_own_short_lived_tools_off_process(claude_log: ClaudeLog, tmp_path: Path) -> None:
    """Spec, Commands: summaries keep their short-lived, tools-off process and never touch the session's process."""
    adapter = claude_adapter("ok", tmp_path)

    async def go() -> list[AgentEvent]:
        try:
            await collect_turn(adapter.start_task("one"))
            summary = await collect_turn(adapter.summarize("Summarize", "Be brief"))
            await collect_turn(adapter.send_reply("two"))
            return summary
        finally:
            await adapter.close()

    summary = run(go())
    assert terminal(summary).type is EventType.COMPLETED
    session, oneoff = claude_log.pids()
    argv = claude_log.argv(oneoff)
    assert value(argv, "--tools") == "" and "--no-session-persistence" in argv
    assert "--resume" not in argv and "--session-id" not in argv
    assert wait_dead([oneoff], 10) == []
    assert claude_log.user_texts(session) == ["one", "two"] and claude_log.user_texts(oneoff) == ["Summarize"]


def test_a_local_command_before_a_conversation_keeps_its_throwaway_process(claude_log: ClaudeLog,
                                                                           tmp_path: Path) -> None:
    """Spec, Commands: before a conversation, `CLAUDE_LOCAL` commands keep `run_command`'s throwaway
    `--no-session-persistence` process, which ends with the command; the first message then starts the session's."""
    adapter = claude_adapter("ok", tmp_path)

    async def go() -> None:
        try:
            await collect_turn(adapter.run_command("/context"))
            [oneoff] = claude_log.pids()
            assert wait_dead([oneoff], 10) == [], "the throwaway process outlived its command"
            assert adapter.native_session_id is None
            await collect_turn(adapter.start_task("hello"))
        finally:
            await adapter.close()

    run(go())
    oneoff, session = claude_log.pids()
    assert "--no-session-persistence" in claude_log.argv(oneoff) and "--session-id" not in claude_log.argv(oneoff)
    assert value(claude_log.argv(session), "--session-id") == adapter.native_session_id


def test_each_turn_reports_its_own_cost_and_tokens(claude_log: ClaudeLog, tmp_path: Path) -> None:
    """Spec, Unchanged (tokens per turn about the same; the UI unchanged). Probe finding: on a kept-open process
    `total_cost_usd` is cumulative (`usage` is the turn's own), so the turn's cost the UI shows must stay the turn's
    own across turns of one process and after a new process."""
    adapter = claude_adapter("ok", tmp_path)

    async def go() -> list[list[AgentEvent]]:
        try:
            turns = [await collect_turn(adapter.start_task("one"))]
            turns.append(await collect_turn(adapter.send_reply("two")))
            turns.append(await collect_turn(adapter.send_reply("three")))
            kill(claude_log.pids()[0])
            assert wait_dead(claude_log.pids(), 10) == []
            turns.append(await collect_turn(adapter.send_reply("four")))
            return turns
        finally:
            await adapter.close()

    turns = run(go())
    usage = [e.data for turn in turns for e in turn if e.type is EventType.USAGE]
    assert len(usage) == 4, usage
    assert [round(u["cost_usd"], 6) for u in usage] == [FAKE_TURN_COST] * 4
    assert ui_turn_tokens([("claude", u) for u in usage]) == [FAKE_TURN_TOKENS] * 4
    assert len(claude_log.pids()) == 2
