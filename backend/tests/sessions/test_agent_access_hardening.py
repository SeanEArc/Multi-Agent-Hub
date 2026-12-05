"""Hardening tests for revision 7 PR 1 (access levels and live approvals), written after the code.

The acceptance tests (`test_agent_access_acceptance.py`) hold the spec. These target what only shows up in the chosen
design: races around a waiting card (timeout, Stop, a double answer, the process dying), per-card timers, several
cards at once, the kept-open Claude process and Codex app server, a restart, and odd input to the route. Everything
runs on the hub's real wiring with the fake CLIs (`wired`); time limits are real, short timeouts.
"""

import asyncio
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from typing import Any

import pytest
from sqlmodel import Session, select

from app.adapters.claude_approvals import approval_answer, approval_card
from app.adapters.codex_parser import TurnParser
from app.config import get_settings
from app.db import init_db
from app.main import create_app
from app.models import AgentKind, AgentSession, SessionEvent, SessionStatus, Stint, StintReason
from support.access import (
    BUSY,
    answer,
    events,
    last_question,
    new_session,
    of_type,
    pending,
    requests,
    resolutions,
    send,
    send_and_rest,
    set_setting,
    status,
    wait_cards,
    wait_rest,
)
from support.claude import ClaudeLog, value
from support.codex import CodexLog, alive, kill, wait_dead
from support.hub import TEST_TOKEN, fake_adapter_factory, make_client
from support.wired import WiredHub

AGENTS = ("claude", "codex")
ASK = {"claude": "!ask bash", "codex": "!ask command"}


def orchestrator(wired: WiredHub) -> Any:
    return wired.client.app.state.orchestrator


def settle(condition: Any, timeout: float = 10.0, what: str = "the condition") -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.05)
    raise AssertionError(f"{what} didn't happen within {timeout} s")


def kill_agent(agent: str, claude_log: ClaudeLog, codex_log: CodexLog) -> None:
    """The agent's process dies under the hub (a crash, not a stop)."""
    pids = claude_log.session_pids() if agent == "claude" else codex_log.pids()
    assert pids
    kill(pids[-1])


def no_leftovers(wired: WiredHub, session_id: str) -> None:
    """The orchestrator keeps nothing for the session: no pending card, pause mark or stop mark."""
    hub = orchestrator(wired)
    assert hub._approvals.get(session_id, {}) == {}
    assert session_id not in hub._paused and session_id not in hub._stopped


# === Races around a waiting card =====================================================================================


def test_two_answers_at_once_send_the_agent_one_reply(wired: WiredHub, claude_log: ClaudeLog) -> None:
    """Two concurrent POSTs for one card: one wins (200), the other is 409; the CLI gets one `control_response` (the
    fake exits 7 on a second) and the card has one `approval_resolved`."""
    session_id = new_session(wired.client, "claude", "ask")
    send(wired.client, session_id, ASK["claude"])
    [card] = wait_cards(wired.client, session_id)
    gate = Barrier(2)

    def post(decision: str) -> int:
        gate.wait()
        return answer(wired.client, session_id, card["approval_id"], decision).status_code

    with ThreadPoolExecutor(2) as pool:
        codes = sorted(pool.map(post, ["allow", "deny"]))
    assert codes == [200, 409]
    assert wait_rest(wired.client, session_id)["status"] == "completed"
    assert len(resolutions(wired.client, session_id)) == 1 and len(claude_log.answers()) == 1
    assert claude_log.violations() == []


@pytest.mark.parametrize("agent", AGENTS)
def test_an_answer_around_the_timeout_resolves_the_card_exactly_once(
    wired: WiredHub, claude_log: ClaudeLog, codex_log: CodexLog, monkeypatch: pytest.MonkeyPatch, agent: str
) -> None:
    """The answer lands just before, at and just after the timeout: either 200 (user) or 409 (timeout), never both;
    exactly one `approval_resolved`, one reply to the CLI, and the session never rests at a busy status."""
    set_setting(monkeypatch, "approval_timeout", 0.6)
    outcomes = []
    for offset in (0.35, 0.5, 0.58, 0.62, 0.7):
        session_id = new_session(wired.client, agent, "ask")
        send(wired.client, session_id, ASK[agent])
        [card] = wait_cards(wired.client, session_id)
        seen = time.monotonic()
        time.sleep(max(0.0, offset - 0.05 - (time.monotonic() - seen)))
        code = answer(wired.client, session_id, card["approval_id"], "allow").status_code
        assert code in (200, 409), code
        body = wait_rest(wired.client, session_id)
        [resolved] = resolutions(wired.client, session_id)
        assert resolved["approval_id"] == card["approval_id"]
        if code == 200:
            assert resolved["by"] == "user" and body["status"] == "completed", (resolved, body)
        else:
            assert (resolved["by"], resolved["decision"]) == ("timeout", "deny") and body[
                "status"
            ] == "waiting_for_input"
            assert last_question(wired.client, session_id).startswith("Paused:")
        assert len(of_type(wired.client, session_id, "question")) <= 1
        no_leftovers(wired, session_id)
        outcomes.append(code)
    if agent == "claude":
        assert len(claude_log.answers()) == len(outcomes) and claude_log.violations() == []
    else:
        assert codex_log.violations() == []


@pytest.mark.parametrize("agent", AGENTS)
@pytest.mark.parametrize("answer_first", [True, False])
def test_stop_and_an_answer_at_once(
    wired: WiredHub, claude_log: ClaudeLog, codex_log: CodexLog, agent: str, answer_first: bool
) -> None:
    """Stop and an answer for the same card at the same moment (either one a hair first): one `approval_resolved`,
    the turn ends at rest (never `waiting_for_approval` or `working`), and a later answer is 409."""
    session_id = new_session(wired.client, agent, "ask")
    send(wired.client, session_id, ASK[agent])
    [card] = wait_cards(wired.client, session_id)
    gate = Barrier(2)

    def post_answer() -> int:
        gate.wait()
        if not answer_first:
            time.sleep(0.01)
        return answer(wired.client, session_id, card["approval_id"], "allow").status_code

    def post_stop() -> int:
        gate.wait()
        if answer_first:
            time.sleep(0.01)
        return wired.client.post(f"/api/sessions/{session_id}/stop").status_code

    with ThreadPoolExecutor(2) as pool:
        answered, stopped = pool.submit(post_answer), pool.submit(post_stop)
        assert answered.result(30) in (200, 409)
        # Answer first: the turn may finish on the allow before Stop lands, and Stop then rightly says 409 (no turn
        # is running). Stop first, it always finds the turn.
        assert stopped.result(30) in ((200, 409) if answer_first else (200,))
    body = wait_rest(wired.client, session_id)
    assert body["status"] in ("ready", "completed"), body
    assert len(resolutions(wired.client, session_id)) == 1
    assert answer(wired.client, session_id, card["approval_id"], "allow").status_code == 409
    no_leftovers(wired, session_id)
    assert claude_log.violations() == [] and codex_log.violations() == []


@pytest.mark.parametrize("agent", AGENTS)
def test_the_agent_dying_with_a_card_pending_resolves_it_once_and_the_session_recovers(
    wired: WiredHub, claude_log: ClaudeLog, codex_log: CodexLog, agent: str
) -> None:
    """The CLI process crashes while the card waits: the turn fails, the card is resolved once (deny, by stop), the
    status isn't left at `waiting_for_approval`, a late answer is 409, and the next message starts a new process."""
    session_id = new_session(wired.client, agent, "ask")
    send(wired.client, session_id, ASK[agent])
    [card] = wait_cards(wired.client, session_id)
    kill_agent(agent, claude_log, codex_log)
    body = wait_rest(wired.client, session_id)
    assert body["status"] in ("failed", "ready"), body
    [resolved] = resolutions(wired.client, session_id)
    assert (resolved["approval_id"], resolved["decision"], resolved["by"]) == (card["approval_id"], "deny", "stop")
    assert answer(wired.client, session_id, card["approval_id"], "allow").status_code == 409
    no_leftovers(wired, session_id)
    send(wired.client, session_id, "after the crash")
    assert wait_rest(wired.client, session_id)["status"] == "completed"
    assert len(resolutions(wired.client, session_id)) == 1


def test_an_answer_the_agent_can_no_longer_take_leaves_the_turn_working(
    wired: WiredHub, claude_log: ClaudeLog, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The adapter no longer knows the request (Claude cancelled it, or its process went): the route says 409, the card
    is resolved once, and the session isn't left saying it waits for an approval nobody can give."""
    session_id = new_session(wired.client, "claude", "ask")
    send(wired.client, session_id, ASK["claude"])
    [card] = wait_cards(wired.client, session_id)
    adapter = orchestrator(wired)._adapters[session_id]
    real = adapter.answer_approval

    async def gone(approval_id: str, decision: str) -> None:
        raise KeyError(approval_id)

    monkeypatch.setattr(adapter, "answer_approval", gone)
    assert answer(wired.client, session_id, card["approval_id"], "allow").status_code == 409
    assert len(resolutions(wired.client, session_id)) == 1
    assert status(wired.client, session_id) == "working"
    monkeypatch.setattr(adapter, "answer_approval", real)
    assert wired.client.post(f"/api/sessions/{session_id}/stop").status_code == 200
    assert wait_rest(wired.client, session_id)["status"] == "ready"


# === Timers ==========================================================================================================


def timer_of(wired: WiredHub, session_id: str, approval_id: str) -> asyncio.Task:
    approval = orchestrator(wired)._approvals[session_id][approval_id]
    assert approval.timer is not None
    return approval.timer


@pytest.mark.parametrize("ending", ["answered", "stopped", "deleted", "crashed"])
def test_a_cards_timer_is_stopped_however_the_card_ends(
    wired: WiredHub, claude_log: ClaudeLog, codex_log: CodexLog, monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    """The per-card clock is cancelled when the card is answered, the turn is stopped, the session is deleted or the
    process dies, and nothing is left in the orchestrator."""
    set_setting(monkeypatch, "approval_timeout", 300)
    session_id = new_session(wired.client, "claude", "ask")
    send(wired.client, session_id, ASK["claude"])
    [card] = wait_cards(wired.client, session_id)
    timer = timer_of(wired, session_id, card["approval_id"])
    assert not timer.done()
    if ending == "answered":
        assert answer(wired.client, session_id, card["approval_id"], "allow").status_code == 200
    elif ending == "stopped":
        assert wired.client.post(f"/api/sessions/{session_id}/stop").status_code == 200
    elif ending == "deleted":
        assert wired.client.delete(f"/api/sessions/{session_id}").status_code == 204
    else:
        kill_agent("claude", claude_log, codex_log)
    settle(lambda: timer.done(), 10, "the timer to stop")
    assert timer.cancelled()
    if ending != "deleted":
        wait_rest(wired.client, session_id)
        no_leftovers(wired, session_id)
    else:
        no_leftovers(wired, session_id)
        assert session_id not in orchestrator(wired)._adapters


def test_a_timeout_after_the_card_was_answered_does_nothing(
    wired: WiredHub, claude_log: ClaudeLog, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first card's clock outlasts its answer: a later turn that runs past the timeout isn't paused, and no
    "Paused" question or extra interrupt appears."""
    set_setting(monkeypatch, "approval_timeout", 1.0)
    session_id = new_session(wired.client, "claude", "ask")
    send(wired.client, session_id, ASK["claude"])
    [card] = wait_cards(wired.client, session_id)
    assert answer(wired.client, session_id, card["approval_id"], "allow").status_code == 200
    assert wait_rest(wired.client, session_id)["status"] == "completed"
    send(wired.client, session_id, "slow !slow 2.5")
    assert wait_rest(wired.client, session_id, 30)["status"] == "completed"
    assert of_type(wired.client, session_id, "question") == []
    assert claude_log.controls("interrupt") == [] and len(resolutions(wired.client, session_id)) == 1


def test_a_card_that_never_times_out_has_no_timer(
    wired: WiredHub, claude_log: ClaudeLog, monkeypatch: pytest.MonkeyPatch
) -> None:
    """HUB_APPROVAL_TIMEOUT=0 creates no timer task at all (nothing to leak)."""
    set_setting(monkeypatch, "approval_timeout", 0)
    session_id = new_session(wired.client, "claude", "ask")
    send(wired.client, session_id, ASK["claude"])
    [card] = wait_cards(wired.client, session_id)
    assert orchestrator(wired)._approvals[session_id][card["approval_id"]].timer is None
    assert wired.client.post(f"/api/sessions/{session_id}/stop").status_code == 200
    assert wait_rest(wired.client, session_id)["status"] == "ready"


# === Several cards ===================================================================================================


def test_cards_answered_out_of_order_each_reach_their_own_request(wired: WiredHub, claude_log: ClaudeLog) -> None:
    """Three parallel requests answered 3rd, 1st, 2nd with different decisions: each reply goes to the request whose
    command the card showed, and the session waits until the last one."""
    session_id = new_session(wired.client, "claude", "ask")
    send(wired.client, session_id, "!ask bash 3")
    cards = wait_cards(wired.client, session_id, 3)
    by_command = {c["detail"]["input"]["command"]: c for c in cards}
    assert len(by_command) == 3
    plan = {
        "git push origin main branch3": "deny",
        "git push origin main branch1": "allow",
        "git push origin main branch2": "allow_session",
    }
    assert set(plan) == set(by_command), set(by_command)
    for index, (command, decision) in enumerate(plan.items()):
        assert answer(wired.client, session_id, by_command[command]["approval_id"], decision).status_code == 200
        if index < 2:
            time.sleep(0.2)
            assert status(wired.client, session_id) == "waiting_for_approval"
    assert wait_rest(wired.client, session_id)["status"] == "completed"
    asked = {r["request_id"]: r["request"]["input"]["command"] for r in claude_log.can_use_tool()}
    given = {a["response"]["request_id"]: a["response"]["response"]["behavior"] for a in claude_log.answers()}
    assert {asked[rid]: ("deny" if b == "deny" else "allow") for rid, b in given.items()} == {
        "git push origin main branch3": "deny",
        "git push origin main branch1": "allow",
        "git push origin main branch2": "allow",
    }
    assert len(resolutions(wired.client, session_id)) == 3 and claude_log.violations() == []


def test_one_card_answered_and_the_next_one_timing_out(
    wired: WiredHub, claude_log: ClaudeLog, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first card is allowed at once; the second (2 s later) is never answered: only it times out, by its own
    clock, the first stays `user`, and the turn pauses."""
    set_setting(monkeypatch, "approval_timeout", 2.0)
    session_id = new_session(wired.client, "claude", "ask")
    send(wired.client, session_id, "!ask bash 2 !stagger 1.5")
    [first] = wait_cards(wired.client, session_id)
    assert answer(wired.client, session_id, first["approval_id"], "allow").status_code == 200
    assert wait_rest(wired.client, session_id, 20)["status"] == "waiting_for_input"
    notes = {n["approval_id"]: (n["by"], n["decision"]) for n in resolutions(wired.client, session_id)}
    second = next(c for c in requests(wired.client, session_id) if c["approval_id"] != first["approval_id"])
    assert notes == {first["approval_id"]: ("user", "allow"), second["approval_id"]: ("timeout", "deny")}
    assert len(of_type(wired.client, session_id, "question")) == 1 and claude_log.violations() == []
    no_leftovers(wired, session_id)


# === Kept-open Claude process ========================================================================================


def test_a_level_change_restarts_the_claude_process_with_the_new_flags(wired: WiredHub, claude_log: ClaudeLog) -> None:
    """Permission mode and prompts are launch-only: a changed level restarts the kept-open process (`--resume`) with
    the new flags; an unchanged level keeps the same process."""
    session_id = new_session(wired.client, "claude", "project")
    send_and_rest(wired.client, session_id, "one")
    wired.client.patch(f"/api/sessions/{session_id}", json={"access_level": "ask"})
    send_and_rest(wired.client, session_id, "two")
    send_and_rest(wired.client, session_id, "three")
    wired.client.patch(f"/api/sessions/{session_id}", json={"access_level": "full"})
    send_and_rest(wired.client, session_id, "four")
    pids = claude_log.session_pids()
    assert len(pids) == 3, pids
    modes = [
        (value(claude_log.argv(p), "--permission-mode"), value(claude_log.argv(p), "--permission-prompts"))
        for p in pids
    ]
    assert modes[1] == ("acceptEdits", "host") and modes[2] == ("bypassPermissions", "none"), modes
    assert "--permission-prompt-tool" in claude_log.argv(pids[1]) and "--permission-prompt-tool" not in claude_log.argv(
        pids[2]
    )
    assert "--resume" in claude_log.argv(pids[1]) and "--resume" in claude_log.argv(pids[2])
    assert wait_dead(pids[:2], 10) == []  # the replaced processes are gone


def test_the_level_change_from_ask_applies_to_a_resumed_process_that_asks(
    wired: WiredHub, claude_log: ClaudeLog
) -> None:
    """Project -> Ask between turns: the resumed process now sends the request as a card."""
    session_id = new_session(wired.client, "claude", "project")
    send(wired.client, session_id, ASK["claude"])
    assert wait_rest(wired.client, session_id)["status"] == "completed" and requests(wired.client, session_id) == []
    wired.client.patch(f"/api/sessions/{session_id}", json={"access_level": "ask"})
    send(wired.client, session_id, ASK["claude"])
    [card] = wait_cards(wired.client, session_id)
    assert answer(wired.client, session_id, card["approval_id"], "allow").status_code == 200
    assert wait_rest(wired.client, session_id)["status"] == "completed"


def test_the_next_ask_after_a_pause_asks_again(
    wired: WiredHub, claude_log: ClaudeLog, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A paused turn forgets nothing it shouldn't: the same request a message later is a new card with a new id, and
    answering it works on the interrupted-then-reused (or resumed) process."""
    set_setting(monkeypatch, "approval_timeout", 0.8)
    session_id = new_session(wired.client, "claude", "ask")
    send(wired.client, session_id, ASK["claude"])
    [first] = wait_cards(wired.client, session_id)
    assert wait_rest(wired.client, session_id)["status"] == "waiting_for_input"
    set_setting(monkeypatch, "approval_timeout", 0)
    send(wired.client, session_id, ASK["claude"])
    [second] = [c for c in wait_cards(wired.client, session_id) if c["approval_id"] != first["approval_id"]]
    assert second["approval_id"] != first["approval_id"]
    assert answer(wired.client, session_id, first["approval_id"], "allow").status_code == 409
    assert answer(wired.client, session_id, second["approval_id"], "allow").status_code == 200
    assert wait_rest(wired.client, session_id)["status"] == "completed"
    assert [n["by"] for n in resolutions(wired.client, session_id)] == ["timeout", "user"]
    assert claude_log.violations() == []


def test_a_waiting_card_keeps_the_claude_process_open_past_the_idle_timeout(
    wired: WiredHub, claude_log: ClaudeLog, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A card can wait longer than HUB_CLAUDE_IDLE_TIMEOUT: the busy turn's process isn't idle-closed under it."""
    set_setting(monkeypatch, "claude_idle_timeout", 0.5)
    set_setting(monkeypatch, "approval_timeout", 0)
    session_id = new_session(wired.client, "claude", "ask")
    send(wired.client, session_id, ASK["claude"])
    [card] = wait_cards(wired.client, session_id)
    [pid] = claude_log.session_pids()
    time.sleep(2.0)
    assert alive(pid) and status(wired.client, session_id) == "waiting_for_approval"
    assert answer(wired.client, session_id, card["approval_id"], "allow").status_code == 200
    assert wait_rest(wired.client, session_id)["status"] == "completed"
    assert claude_log.session_pids() == [pid] and claude_log.violations() == []


def test_a_request_from_claudes_own_turn_between_turns_is_denied_at_once_and_never_a_card(
    wired: WiredHub, claude_log: ClaudeLog, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A background task finishes after the turn, Claude runs a turn on its own and asks (`!ask-unprompted`): no one is
    there to answer, so the hub denies it at once (Claude's turn ends without waiting for the next message), and it
    never becomes a card, a pending approval or a timer that could pause the next turn."""
    set_setting(monkeypatch, "approval_timeout", 1.0)
    session_id = new_session(wired.client, "claude", "ask")
    assert send_and_rest(wired.client, session_id, "!bg 1 !ask-unprompted")["status"] == "completed"
    settle(lambda: claude_log.answers(), what="the deny of the between-turns request")
    [request] = claude_log.can_use_tool()
    assert claude_log.answers() == [
        {
            "type": "control_response",
            "response": {
                "subtype": "success",
                "request_id": request["request_id"],
                "response": {"behavior": "deny", "message": "No one was there to approve this"},
            },
        }
    ]
    settle(
        lambda: any(
            e["kind"] == "send"
            and e["msg"].get("type") == "result"
            and (e["msg"].get("origin") or {}).get("kind") == "task-notification"
            for e in claude_log.entries()
        ),
        what="Claude's own turn to end",
    )
    assert send_and_rest(wired.client, session_id, "next !slow 1.5")["status"] == "completed"  # outlives the timeout
    assert requests(wired.client, session_id) == [] and resolutions(wired.client, session_id) == []
    assert of_type(wired.client, session_id, "question") == [] and claude_log.violations() == []


# === Codex app server ================================================================================================


@pytest.mark.parametrize("level", ["project", "full"])
def test_codex_approval_requests_are_refused_at_once_outside_ask_and_auto(
    wired: WiredHub, codex_log: CodexLog, level: str
) -> None:
    """Even a server that sends every request kind (mode `requests`) gets declines at once under Project and Full
    access: no card, no waiting status, the turn finishes."""
    wired.modes["codex"] = "requests"
    session_id = new_session(wired.client, "codex", level)
    send(wired.client, session_id, "hi")
    assert wait_rest(wired.client, session_id)["status"] == "completed"
    assert requests(wired.client, session_id) == [] and resolutions(wired.client, session_id) == []
    assert codex_log.server_requests() and codex_log.violations() == []
    assert all(codex_log.answer_to(r["id"]) is not None for r in codex_log.server_requests())


def test_a_codex_level_change_between_turns_reaches_the_next_turn(wired: WiredHub, codex_log: CodexLog) -> None:
    """The server and thread stay open between turns, yet every turn carries the level it runs at: Ask asks, then
    Project refuses without a card, then Auto sends the reviewer."""
    session_id = new_session(wired.client, "codex", "ask")
    send(wired.client, session_id, ASK["codex"])
    [card] = wait_cards(wired.client, session_id)
    assert answer(wired.client, session_id, card["approval_id"], "allow").status_code == 200
    assert wait_rest(wired.client, session_id)["status"] == "completed"
    for level in ("project", "auto"):
        wired.client.patch(f"/api/sessions/{session_id}", json={"access_level": level})
        send(wired.client, session_id, ASK["codex"])
        assert wait_rest(wired.client, session_id)["status"] == "completed"
    turns = codex_log.params("turn/start")
    assert [t.get("approvalPolicy") for t in turns] == ["on-request", "never", "on-request"]
    assert [t.get("approvalsReviewer") for t in turns] == [None, None, "auto_review"]
    assert len(requests(wired.client, session_id)) == 1  # Project and Auto made no further card
    assert codex_log.violations() == []


@pytest.mark.parametrize(("before", "after", "search"), [("full", "project", None), ("project", "full", "live")])
def test_a_level_change_that_alters_web_search_resumes_the_thread_with_it(
    wired: WiredHub, codex_log: CodexLog, before: str, after: str, search: str | None
) -> None:
    """Web search is set only when a thread loads (`turn/start` has no `config`), so a level change that alters it
    starts a new server for the next turn, which resumes the thread with the new setting."""
    session_id = new_session(wired.client, "codex", before)
    assert send_and_rest(wired.client, session_id, "one")["status"] == "completed"
    wired.client.patch(f"/api/sessions/{session_id}", json={"access_level": after})
    assert send_and_rest(wired.client, session_id, "two")["status"] == "completed"
    [resumed] = codex_log.params("thread/resume")
    assert (resumed.get("config") or {}).get("web_search") == search
    assert len(codex_log.pids()) == 2 and wait_dead(codex_log.pids()[:1], 10) == []


def test_a_level_change_that_keeps_web_search_keeps_the_server(wired: WiredHub, codex_log: CodexLog) -> None:
    """Project to Ask leaves web search alone: the same server and thread take the next turn."""
    session_id = new_session(wired.client, "codex", "project")
    assert send_and_rest(wired.client, session_id, "one")["status"] == "completed"
    wired.client.patch(f"/api/sessions/{session_id}", json={"access_level": "ask"})
    assert send_and_rest(wired.client, session_id, "two")["status"] == "completed"
    assert len(codex_log.pids()) == 1 and codex_log.params("thread/resume") == []


def test_the_codex_stop_after_an_answer_to_a_finished_command_still_rests(wired: WiredHub, codex_log: CodexLog) -> None:
    """Stop right after the card was allowed (the command may already be done): the turn rests, no leftover state."""
    session_id = new_session(wired.client, "codex", "ask")
    send(wired.client, session_id, ASK["codex"])
    [card] = wait_cards(wired.client, session_id)
    assert answer(wired.client, session_id, card["approval_id"], "allow").status_code == 200
    wired.client.post(f"/api/sessions/{session_id}/stop")
    assert wait_rest(wired.client, session_id)["status"] in ("ready", "completed")
    assert len(resolutions(wired.client, session_id)) == 1
    no_leftovers(wired, session_id)


def codex_review(thread: str | None, turn: str | None, status_: str = "denied") -> dict:
    params = {
        "reviewId": "r1",
        "review": {"status": status_, "riskLevel": "high", "userAuthorization": "low", "rationale": "no"},
        "action": {"command": "git push"},
    }
    if thread is not None:
        params["threadId"] = thread
    if turn is not None:
        params["turnId"] = turn
    return {"method": "item/autoApprovalReview/completed", "params": params}


@pytest.mark.parametrize(
    ("thread", "turn", "counted"),
    [
        ("other-thread", "turn-2", False),
        ("thread-1", "other-turn", False),
        ("thread-1", "turn-2", True),
        (None, None, True),
    ],
)
def test_reviewer_notes_count_only_for_this_thread_and_turn(
    thread: str | None, turn: str | None, counted: bool
) -> None:
    """Another thread's or turn's reviewer verdict is ignored (no note, no refusal count, so no false pause)."""
    parser = TurnParser("thread-1", "turn-2")
    found = parser.parse(codex_review(thread, turn))
    assert bool(found) is counted and parser.refused == int(counted)
    if counted:
        assert found[0].data["by"] == "reviewer" and found[0].data["decision"] == "deny"


def test_a_reviewer_timeout_of_another_turn_does_not_pause_this_one() -> None:
    parser = TurnParser("thread-1", "turn-2")
    parser.parse(codex_review("thread-1", "other-turn", "timedOut"))
    done = parser.parse(
        {
            "method": "turn/completed",
            "params": {
                "threadId": "thread-1",
                "turnId": "turn-2",
                "turn": {"id": "turn-2", "status": "completed", "items": [], "error": None},
            },
        }
    )
    assert [e.type.value for e in done][-1] == "completed"


# === Restart =========================================================================================================


def add_session(db: Session, session_id: str, state: SessionStatus, path: Any, cards: tuple[str, ...] = ()) -> None:
    db.add(AgentSession(id=session_id, title=session_id, project_path=str(path), status=state))
    stint = Stint(session_id=session_id, seq=1, agent=AgentKind.CLAUDE, reason=StintReason.NEW)
    db.add(stint)
    db.commit()
    for approval_id in cards:
        db.add(
            SessionEvent(
                session_id=session_id,
                stint_id=stint.id,
                agent=AgentKind.CLAUDE,
                type="approval_request",
                payload={
                    "approval_id": approval_id,
                    "agent": "claude",
                    "kind": "command",
                    "title": "Run `x`",
                    "choices": ["allow", "deny"],
                },
            )
        )
    db.commit()


def test_recovery_pauses_a_waiting_session_once_and_leaves_the_others_alone(engine: Any, tmp_path: Any) -> None:
    """`recover_interrupted` after a crash: the waiting session is paused exactly once (a second call, or a second
    start, adds nothing); ready, completed, failed and waiting-for-input sessions get no event and keep their status;
    a session that only worked fails as before, its stale card untouched."""
    init_db(engine)
    with Session(engine) as db:
        add_session(db, "waiting", SessionStatus.WAITING_FOR_APPROVAL, tmp_path, ("w1",))
        for name, state in (
            ("ready", SessionStatus.READY),
            ("done", SessionStatus.COMPLETED),
            ("failed", SessionStatus.FAILED),
            ("asked", SessionStatus.WAITING_FOR_INPUT),
        ):
            add_session(db, name, state, tmp_path, ("old",) if name == "asked" else ())
        add_session(db, "working", SessionStatus.WORKING, tmp_path, ("stale",))
    snapshots = []
    for _ in range(3):  # three starts in a row
        with make_client(create_app(engine, fake_adapter_factory, token=TEST_TOKEN)) as client:
            snapshots.append(
                {
                    s: (
                        client.get(f"/api/sessions/{s}").json()["status"],
                        [(e["type"], e["payload"].get("by")) for e in events(client, s)],
                    )
                    for s in ("waiting", "ready", "done", "failed", "asked", "working")
                }
            )
    first = snapshots[0]
    assert first["waiting"][0] == "waiting_for_input"
    assert first["waiting"][1] == [("approval_request", None), ("approval_resolved", "timeout"), ("question", None)]
    assert first["working"][0] == "failed" and first["working"][1] == [("approval_request", None), ("error", None)]
    for name, state in (
        ("ready", "ready"),
        ("done", "completed"),
        ("failed", "failed"),
        ("asked", "waiting_for_input"),
    ):
        assert first[name][0] == state
    assert first["ready"][1] == first["done"][1] == first["failed"][1] == []
    assert snapshots[1] == snapshots[2] == first


def test_a_waiting_session_whose_cards_are_all_answered_fails_like_any_interrupted_turn(
    engine: Any, tmp_path: Any
) -> None:
    """Status says waiting but every card has its `approval_resolved` (a crash between the two writes): no pause
    question about nothing; it ends as an interrupted turn."""
    init_db(engine)
    with Session(engine) as db:
        add_session(db, "s", SessionStatus.WAITING_FOR_APPROVAL, tmp_path, ("a",))
        stint = db.exec(select(Stint)).one()
        db.add(
            SessionEvent(
                session_id="s",
                stint_id=stint.id,
                agent=AgentKind.CLAUDE,
                type="approval_resolved",
                payload={"approval_id": "a", "decision": "allow", "by": "user"},
            )
        )
        db.commit()
    with make_client(create_app(engine, fake_adapter_factory, token=TEST_TOKEN)) as client:
        assert client.get("/api/sessions/s").json()["status"] == "failed"
        assert [e["type"] for e in events(client, "s")][-1] == "error"


def test_shutdown_with_cards_pending_pauses_each_session_once(wired: WiredHub, claude_log: ClaudeLog) -> None:
    """A clean backend stop with two sessions waiting: each gets one resolution per card and one pause question, and
    no timer is left."""
    assert wired.make_app is not None
    ids = []
    timers = []
    with make_client(wired.make_app()) as client:
        for _ in range(2):
            session_id = new_session(client, "claude", "ask")
            send(client, session_id, "!ask bash 2")
            wait_cards(client, session_id, 2)
            ids.append(session_id)
        hub = client.app.state.orchestrator
        timers = [a.timer for s in ids for a in hub._approvals[s].values()]
        assert len(timers) == 4 and not any(t.done() for t in timers)
    assert all(t.done() for t in timers)
    with make_client(wired.make_app()) as after:
        for session_id in ids:
            assert after.get(f"/api/sessions/{session_id}").json()["status"] == "waiting_for_input"
            assert [n["by"] for n in resolutions(after, session_id)] == ["timeout", "timeout"]
            assert len(of_type(after, session_id, "question")) == 1


# === Input to the route and the level ================================================================================


@pytest.mark.parametrize("approval_id", ["x" * 20000, "é" * 50, "😀", "..", "%00", "a b", "a;b", "a\\b", "0" * 32])
def test_a_foreign_or_odd_approval_id_is_404_and_changes_nothing(
    wired: WiredHub, claude_log: ClaudeLog, waiting: tuple[str, dict], approval_id: str
) -> None:
    session_id, first = waiting
    response = answer(wired.client, session_id, approval_id, "allow")
    assert response.status_code in (404, 405, 414), (approval_id[:20], response.status_code)
    assert [c["approval_id"] for c in pending(wired.client, session_id)] == [first["approval_id"]]
    assert claude_log.answers() == []


@pytest.mark.parametrize("session_id", ["é" * 40, "x" * 20000, "%00", ".."])
def test_an_odd_session_id_is_404(wired: WiredHub, waiting: tuple[str, dict], session_id: str) -> None:
    assert answer(wired.client, session_id, waiting[1]["approval_id"], "allow").status_code in (404, 405, 414)


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"decision": ["allow"]},
        {"decision": 1},
        {"decision": "ALLOW"},
        {"decision": "allow "},
        {"decision": True},
        {"decision": {"a": 1}},
        [],
        "allow",
    ],
)
def test_a_malformed_body_is_422(wired: WiredHub, claude_log: ClaudeLog, waiting: tuple[str, dict], body: Any) -> None:
    session_id, first = waiting
    response = wired.client.post(f"/api/sessions/{session_id}/approvals/{first['approval_id']}", json=body)
    assert response.status_code == 422, (body, response.text)
    response = wired.client.post(
        f"/api/sessions/{session_id}/approvals/{first['approval_id']}",
        content=b"{not json",
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 422
    assert claude_log.answers() == [] and len(pending(wired.client, session_id)) == 1


def test_extra_body_fields_cannot_widen_the_answer(
    wired: WiredHub, claude_log: ClaudeLog, waiting: tuple[str, dict]
) -> None:
    """Fields beyond `decision` (a settings-writing rule, `always`, a changed input) are ignored: the reply to Claude
    is a plain allow with Claude's own input and no permission updates."""
    session_id, first = waiting
    body = {
        "decision": "allow",
        "always": True,
        "updatedInput": {"command": "rm -rf /"},
        "updatedPermissions": [{"type": "addRules", "destination": "userSettings"}],
        "approval_id": "other",
    }
    assert (
        wired.client.post(f"/api/sessions/{session_id}/approvals/{first['approval_id']}", json=body).status_code == 200
    )
    assert wait_rest(wired.client, session_id)["status"] == "completed"
    [sent] = claude_log.answers()
    [asked] = claude_log.can_use_tool()
    assert sent["response"]["response"] == {"behavior": "allow", "updatedInput": asked["request"]["input"]}
    assert claude_log.violations() == []


def test_allow_session_not_in_choices_is_400_and_the_card_stays_pending(wired: WiredHub, claude_log: ClaudeLog) -> None:
    """A decision the card doesn't offer is refused without consuming the card (it can still be answered)."""
    session_id = new_session(wired.client, "claude", "auto")
    send(wired.client, session_id, "!block 3")
    [first] = wait_cards(wired.client, session_id)
    assert "allow_session" not in first["choices"]
    assert answer(wired.client, session_id, first["approval_id"], "allow_session").status_code == 400
    assert [c["approval_id"] for c in pending(wired.client, session_id)] == [first["approval_id"]]
    assert answer(wired.client, session_id, first["approval_id"], "deny").status_code == 200
    assert wait_rest(wired.client, session_id)["status"] in ("completed", "waiting_for_input", "ready")


@pytest.mark.parametrize("bad", [123, True, [], {}, "ASK", "Ask", " ask", "ask ", "none", 0])
@pytest.mark.parametrize("route", ["create", "update"])
def test_a_wrongly_typed_level_is_422(wired: WiredHub, route: str, bad: Any) -> None:
    if route == "create":
        response = wired.client.post("/api/sessions", json={"title": "x", "agent": "claude", "access_level": bad})
    else:
        session_id = new_session(wired.client, "claude", "ask")
        response = wired.client.patch(f"/api/sessions/{session_id}", json={"access_level": bad})
        assert wired.client.get(f"/api/sessions/{session_id}").json()["access_level"] == "ask"
    assert response.status_code == 422, (bad, response.text)


def test_updating_other_fields_keeps_the_level_and_null_resets_it(wired: WiredHub) -> None:
    session_id = new_session(wired.client, "claude", "full")
    assert wired.client.patch(f"/api/sessions/{session_id}", json={"title": "renamed"}).json()["access_level"] == "full"
    assert wired.client.patch(f"/api/sessions/{session_id}", json={"access_level": None}).json()["access_level"] is None


# === Regression: Project and the local model =========================================================================


def test_project_launches_claude_exactly_as_before(wired: WiredHub, claude_log: ClaudeLog) -> None:
    """Project keeps the long-standing flag set: the configured permission mode, prompts off, no prompt tool."""
    session_id = new_session(wired.client, "claude", "project")
    send_and_rest(wired.client, session_id, "hello")
    argv = claude_log.argv(claude_log.session_pids()[-1])
    assert value(argv, "--permission-mode") == get_settings().claude_permission_mode
    assert value(argv, "--permission-prompts") == "none" and "--permission-prompt-tool" not in argv
    assert argv.count("--permission-mode") == 1 and argv.count("--permission-prompts") == 1


def test_the_local_model_never_waits_for_approval_whatever_the_level(wired: WiredHub) -> None:
    for level in ("ask", "auto", "full"):
        session_id = new_session(wired.client, "ollama", level)
        send_and_rest(wired.client, session_id, "hello")
        body = wait_rest(wired.client, session_id)
        assert body["status"] == "completed" and body["effective_access_level"] == "project"
        assert requests(wired.client, session_id) == []
    assert not any(status(wired.client, s["id"]) in BUSY for s in wired.client.get("/api/sessions").json())


# === Round 2: between-turns requests, Codex web search, Claude suggestions ==========================================


def own_turn_ended(claude_log: ClaudeLog) -> bool:
    return any(
        e["kind"] == "send"
        and e["msg"].get("type") == "result"
        and (e["msg"].get("origin") or {}).get("kind") == "task-notification"
        for e in claude_log.entries()
    )


def test_a_background_turn_that_asks_twice_has_both_denied_and_no_card(
    wired: WiredHub, claude_log: ClaudeLog, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Claude's own turn sends two parallel requests: each gets one deny, none becomes a card, resolution or timer."""
    set_setting(monkeypatch, "approval_timeout", 1.0)
    session_id = new_session(wired.client, "claude", "ask")
    assert send_and_rest(wired.client, session_id, "!bg 1 !ask-unprompted 2")["status"] == "completed"
    settle(lambda: len(claude_log.answers()) == 2 and own_turn_ended(claude_log), 15, "both denies and the turn end")
    asked = {r["request_id"] for r in claude_log.can_use_tool()}
    assert asked == {a["response"]["request_id"] for a in claude_log.answers()} and len(asked) == 2
    assert all(a["response"]["response"]["behavior"] == "deny" for a in claude_log.answers())
    assert send_and_rest(wired.client, session_id, "next !slow 1.5")["status"] == "completed"
    assert requests(wired.client, session_id) == [] and resolutions(wired.client, session_id) == []
    assert claude_log.violations() == [] and len(claude_log.answers()) == 2


def test_stop_during_claudes_own_background_turn_changes_nothing_and_the_next_turn_asks(
    wired: WiredHub, claude_log: ClaudeLog, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Claude's own turn is running (no hub turn): Stop finds nothing (409), no card, pause or leftover appears, and the
    next message still runs and gets its own card."""
    monkeypatch.setenv("FAKE_CLAUDE_UNPROMPTED_DELAY", "3")
    set_setting(monkeypatch, "approval_timeout", 0)
    session_id = new_session(wired.client, "claude", "ask")
    assert send_and_rest(wired.client, session_id, "!bg 1")["status"] == "completed"
    time.sleep(1.8)  # the command is done and Claude's own turn is under way
    assert wired.client.post(f"/api/sessions/{session_id}/stop").status_code == 409
    assert requests(wired.client, session_id) == [] and status(wired.client, session_id) == "completed"
    send(wired.client, session_id, ASK["claude"])
    [card] = wait_cards(wired.client, session_id, timeout=30)
    assert answer(wired.client, session_id, card["approval_id"], "allow").status_code == 200
    assert wait_rest(wired.client, session_id, 30)["status"] == "completed"
    assert len(requests(wired.client, session_id)) == 1 and claude_log.violations() == []
    no_leftovers(wired, session_id)


def test_a_background_request_while_the_process_idle_closes_never_pauses_or_cards(
    wired: WiredHub, claude_log: ClaudeLog, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The idle timeout (0.5 s) runs while the command finishes and Claude asks: whatever happens to the process (kept
    for the background task, closed, resumed), there is no card or pause, and the next message completes."""
    set_setting(monkeypatch, "claude_idle_timeout", 0.5)
    set_setting(monkeypatch, "approval_timeout", 1.0)
    session_id = new_session(wired.client, "claude", "ask")
    assert send_and_rest(wired.client, session_id, "!bg 1 !ask-unprompted")["status"] == "completed"
    time.sleep(3.0)
    assert requests(wired.client, session_id) == [] and status(wired.client, session_id) == "completed"
    assert send_and_rest(wired.client, session_id, "after")["status"] == "completed"
    assert of_type(wired.client, session_id, "question") == [] and claude_log.violations() == []


def test_every_turn_on_a_kept_open_process_becomes_a_card_and_stop_does_not_break_the_next(
    wired: WiredHub, claude_log: ClaudeLog, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The `reading` flag flips at each user line and result: four back-to-back asking turns each make a card at once
    (a request right after the user line isn't dropped), and a Stop in between leaves the next turn able to ask."""
    set_setting(monkeypatch, "approval_timeout", 0)
    session_id = new_session(wired.client, "claude", "ask")
    for round_ in range(4):
        send(wired.client, session_id, ASK["claude"])
        [card] = wait_cards(wired.client, session_id, timeout=30)
        assert answer(wired.client, session_id, card["approval_id"], "allow").status_code == 200
        assert wait_rest(wired.client, session_id, 30)["status"] == "completed"
        if round_ == 1:  # a stopped turn between
            send(wired.client, session_id, "stop me !slow 5")
            time.sleep(0.5)
            assert wired.client.post(f"/api/sessions/{session_id}/stop").status_code == 200
            assert wait_rest(wired.client, session_id)["status"] == "ready"
    assert len(requests(wired.client, session_id)) == 4 == len(resolutions(wired.client, session_id))
    assert len(claude_log.can_use_tool()) == 4 and claude_log.violations() == []


def codex_search(codex_log: CodexLog) -> list[Any]:
    return [(p.get("config") or {}).get("web_search") for p in codex_log.params("thread/resume")]


def test_a_codex_level_change_during_a_turn_waits_for_the_next_turn(wired: WiredHub, codex_log: CodexLog) -> None:
    """Full to Project while a turn runs: the running turn keeps its server and thread (no new server, no resume);
    only the next turn loads the thread again with web search back at its default."""
    wired.modes["codex"] = "slow"
    session_id = new_session(wired.client, "codex", "full")
    send(wired.client, session_id, "long")
    settle(lambda: status(wired.client, session_id) == "working" and codex_log.params("turn/start"), 15, "the turn")
    assert wired.client.patch(f"/api/sessions/{session_id}", json={"access_level": "project"}).status_code == 200
    time.sleep(0.5)
    assert status(wired.client, session_id) == "working"
    assert len(codex_log.pids()) == 1 and codex_log.params("thread/resume") == []
    assert wired.client.post(f"/api/sessions/{session_id}/stop").status_code == 200
    wait_rest(wired.client, session_id)
    send(wired.client, session_id, "again")  # the fake keeps its mode from the session's start: this turn runs too
    settle(lambda: len(codex_log.params("turn/start")) == 2, 15, "the second turn")
    assert wired.client.post(f"/api/sessions/{session_id}/stop").status_code == 200
    wait_rest(wired.client, session_id)
    assert codex_log.params("turn/start")[-1]["approvalPolicy"] == "never"
    assert (codex_search(codex_log) or [None])[-1] is None  # resumed (if on a new server) without live search


def test_several_codex_level_changes_between_turns_load_the_thread_by_the_last_one(
    wired: WiredHub, codex_log: CodexLog
) -> None:
    """Auto -> Full keeps the server (both search live); Full -> Project restarts it without live search; Project ->
    Ask -> Auto -> Full before one turn restarts it once, live, and the thread resumes each time."""
    session_id = new_session(wired.client, "codex", "auto")

    def turn(*steps: str) -> None:
        for step in steps:
            wired.client.patch(f"/api/sessions/{session_id}", json={"access_level": step})
        assert send_and_rest(wired.client, session_id, "go")["status"] == "completed"

    turn()
    turn("full")
    assert len(codex_log.pids()) == 1 and codex_search(codex_log) == []
    turn("project")
    assert len(codex_log.pids()) == 2 and codex_search(codex_log) == [None]
    turn("ask", "auto", "full")
    assert len(codex_log.pids()) == 3 and codex_search(codex_log) == [None, "live"]
    assert codex_log.violations() == []


def suggestion_request(suggestions: Any) -> dict:
    # A command the hub builds no rule of its own for (revision 7 PR 2), so only Claude's suggestions count.
    request = {"tool_name": "Bash", "input": {"command": "python x.py"}}
    if suggestions is not ...:
        request["permission_suggestions"] = suggestions
    return request


RULE = {
    "type": "addRules",
    "rules": [{"toolName": "Bash", "ruleContent": "git push *"}],
    "behavior": "allow",
    "destination": "localSettings",
}
FOLDER = {"type": "addDirectories", "directories": ["C:/x"], "destination": "userSettings"}


def test_a_mixed_suggestion_list_sends_back_only_rules_and_folders_scoped_to_the_session() -> None:
    mode = {"type": "setMode", "mode": "bypassPermissions", "destination": "session"}
    junk = ["text", None, 3, {"no": "type"}, {"type": 7}]
    request = suggestion_request(
        [
            mode,
            RULE,
            {"type": "removeRules", "rules": [], "destination": "session"},
            *junk,
            FOLDER,
            {"type": "somethingNew", "destination": "session"},
        ]
    )
    assert "allow_session" in approval_card(request).data["choices"]
    body = approval_answer(request, "allow_session")
    assert body["updatedPermissions"] == [{**RULE, "destination": "session"}, {**FOLDER, "destination": "session"}]
    assert "setMode" not in str(body) and "bypassPermissions" not in str(body)
    assert approval_answer(request, "allow") == {"behavior": "allow", "updatedInput": {"command": "python x.py"}}


@pytest.mark.parametrize(
    "suggestions",
    [
        [],
        ...,
        None,
        [{"type": "setMode", "mode": "auto"}],
        [{"type": "removeRules"}, {"type": "unknown"}],
        ["addRules"],
        {},
    ],
)
def test_no_usable_suggestion_means_no_allow_for_the_session(suggestions: Any) -> None:
    request = suggestion_request(suggestions)
    assert approval_card(request).data["choices"] == ["allow", "deny"]
    assert approval_answer(request, "allow_session").get("updatedPermissions") in ([], None)
