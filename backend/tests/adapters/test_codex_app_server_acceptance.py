"""Acceptance tests for revision 11 part A: Codex runs only on `codex app-server` (`codex exec` removed).

Written from the spec (sub-agents/runs/2026-11-27-rev11-codex-app-server/spec.md) and the live probe of codex-cli
0.164.0 (probe.md there), before the feature exists. They go through the adapter's public methods, the API and fake
Codex (`support/fake_codex.py`), which records every JSON-RPC message it gets (`support.codex.CodexLog`).

Seams the feature must provide (named only here and in `support.codex.run_turns`):
- `AgentAdapter.close()` (async, a no-op by default): ends the adapter's app server; the orchestrator calls it on
  session delete, handoff and backend shutdown.
- `CodexAdapter(..., idle_timeout=<seconds>, request_timeout=<seconds>)`: when an idle server is closed, and how
  long a request may go unanswered.
- The setting `codex_idle_timeout` (`HUB_CODEX_IDLE_TIMEOUT`, seconds, about 15 minutes), which
  `default_adapter_factory` hands to the adapter.
"""

import asyncio
import json
import re
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.engine import Engine
from sqlmodel import Session, select

from app.adapters.base import AgentEvent, EventType
from app.adapters.codex import CodexAdapter
from app.adapters.codex_server import AppServer
from app.adapters.runner import HostRunner
from app.config import get_settings
from app.files.documents import DocumentAccess
from app.main import create_app
from app.models import AgentKind, SessionEvent

from support import attachment_samples as samples
from support.attachments import stored, upload
from support.codex import (ALLOWED_METHODS, FAKE_DEFAULT_MODEL, FAKE_REROUTED_MODEL, FAKE_TURN_TOKENS, CodexLog,
                           alive, collect_turn, echo, run_turns, types, ui_turn_tokens, wait_dead)
from support.codex import codex_adapter as codex  # a CodexAdapter on fake Codex in `mode`
from support.hub import TEST_TOKEN, fake_adapter_factory, fake_mode, make_client, opened_files, pr2_seams
from support.paths import BACKEND, FAKE_CODEX
from support.sessions import create, events_of, wait_until_idle
from support.wired import WiredHub, same_path

CODEX_THEN_CLAUDE = [{"agent": "codex"}, {"agent": "claude"}]
SKILLS_A = "## Skills from Multi-Agent Hub\n\n- greet: Greets the user. SKILL.md: C:/skills/greet/SKILL.md"
SKILLS_B = "## Skills from Multi-Agent Hub\n\n- wave: Waves at the user. SKILL.md: C:/skills/wave/SKILL.md"
IDLE_SETTING = "codex_idle_timeout"


@pytest.fixture(autouse=True)
def never_the_real_codex_home(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An empty CODEX_HOME: nothing here may read or write the user's real ~/.codex."""
    home = tmp_path_factory.mktemp("codex-home")
    monkeypatch.setenv("CODEX_HOME", str(home))
    return home


def outputs_folder(tmp_path: Path) -> Path:
    outputs = tmp_path / "attachments" / "session-1" / "outputs"
    outputs.mkdir(parents=True)
    return outputs


def turn_ids(log: CodexLog) -> list[str]:
    """The turn ids fake Codex gave in its `turn/start` replies, in order."""
    return [e["msg"]["result"]["turn"]["id"] for e in log.entries()
            if e["kind"] == "send" and isinstance((e["msg"].get("result") or {}).get("turn"), dict)
            and e["msg"]["result"]["turn"].get("status") == "inProgress" and "reviewThreadId" not in e["msg"]["result"]]


def reported_models(events: list[AgentEvent]) -> list[str]:
    return [e.data["model"] for e in events if e.type in (EventType.MODEL, EventType.STARTED) and e.data.get("model")]


def sandbox_policy(outputs: Path) -> dict:
    return {"type": "workspaceWrite", "writableRoots": [str(outputs)], "networkAccess": False,
            "excludeTmpdirEnvVar": False, "excludeSlashTmp": False}


# === What the CLI receives ===========================================================================================


def test_launch_is_codex_app_server_and_one_server_serves_every_turn(codex_log: CodexLog, tmp_path: Path) -> None:
    """Spec: `codex exec` removed; one `codex app-server` per session, owned by its CodexAdapter. (Fake Codex refuses
    any launch but `app-server`, so an `exec` launch fails every Codex test.)"""
    adapter = codex("ok", tmp_path)
    turns = run_turns(adapter, lambda a: a.start_task("hello"), lambda a: a.send_reply("again"))
    assert [t[-1].type for t in turns] == [EventType.COMPLETED, EventType.COMPLETED]
    launches = codex_log.launches()
    assert [launch["argv"][1:2] for launch in launches] == [["app-server"]], launches
    assert "exec" not in launches[0]["argv"]


def test_new_task_is_thread_start_then_turn_start(codex_log: CodexLog, tmp_path: Path) -> None:
    """Spec, New task: `thread/start {cwd, model, approvalPolicy: "never", sandbox: "workspace-write",
    developerInstructions}` then `turn/start {threadId, input, model, effort, approvalPolicy: "never", sandboxPolicy}`;
    the thread id from `thread/start` is the native session id (the STARTED event)."""
    outputs = outputs_folder(tmp_path)
    adapter = codex("ok", tmp_path, model="gpt-6-sol", effort="high")
    adapter.documents = DocumentAccess(outputs=outputs)
    [events] = run_turns(adapter, lambda a: a.start_task("hello"))

    methods = codex_log.methods()
    assert methods[:2] == ["initialize", "initialized"], methods
    assert methods.index("thread/start") < methods.index("turn/start") and "thread/resume" not in methods
    [thread] = codex_log.params("thread/start")
    assert same_path(thread["cwd"], tmp_path)
    assert (thread["model"], thread["approvalPolicy"], thread["sandbox"]) == ("gpt-6-sol", "never", "workspace-write")
    assert "[[NEEDS_INPUT]]" in thread["developerInstructions"] and str(outputs) in thread["developerInstructions"]
    assert not thread.get("ephemeral")

    [turn] = codex_log.params("turn/start")
    assert adapter.native_session_id and turn["threadId"] == adapter.native_session_id
    assert [e.data.get("session_id") for e in events if e.type is EventType.STARTED] == [adapter.native_session_id]
    assert [i for i in turn["input"] if i["type"] == "text"][-1]["text"] == "hello"
    assert (turn["model"], turn["effort"], turn["approvalPolicy"]) == ("gpt-6-sol", "high", "never")
    assert turn["sandboxPolicy"] == sandbox_policy(outputs)  # the outputs folder only, never the session folder


def test_reply_is_turn_start_on_the_same_thread_with_this_turns_settings(codex_log: CodexLog, tmp_path: Path) -> None:
    """Spec: a reply is `turn/start` on the same thread; model, effort and sandbox go with every turn (a mid-chat
    effort change, `PATCH effort`, sets `adapter.effort`)."""
    outputs = outputs_folder(tmp_path)
    adapter = codex("ok", tmp_path, model="gpt-6-sol", effort="high")
    adapter.documents = DocumentAccess(outputs=outputs)

    def change(a: CodexAdapter, model: str | None, effort: str | None, text: str):
        a.model, a.effort = model, effort
        return a.send_reply(text)

    turns = run_turns(adapter, lambda a: a.start_task("hello"),
                      lambda a: change(a, "gpt-6-luna", "low", 'blue & "quotes" ü 😀'),
                      lambda a: change(a, "gpt-6-luna", None, "third"))
    assert echo(turns[1])["prompt"] == 'blue & "quotes" ü 😀'
    assert codex_log.methods().count("thread/start") == 1 and "thread/resume" not in codex_log.methods()
    first, second, third = codex_log.params("turn/start")
    assert first["threadId"] == second["threadId"] == third["threadId"] == adapter.native_session_id
    assert (second["model"], second["effort"]) == ("gpt-6-luna", "low")
    assert third["model"] == "gpt-6-luna" and third.get("effort") is None  # Codex's default for the model
    assert [t["sandboxPolicy"] for t in (first, second, third)] == [sandbox_policy(outputs)] * 3
    assert all(t["approvalPolicy"] == "never" for t in (first, second, third))


def test_images_go_as_local_image_items_and_other_files_by_path(codex_log: CodexLog, tmp_path: Path) -> None:
    """Spec: `input` = text items plus `localImage {path}` items for image attachments; other attachments listed by
    path in the text, as now (also for a resumed turn). An image missing from disk isn't sent as an item."""
    files = tmp_path / "files"
    image = stored(files, "shot.png", samples.png())
    second = stored(files, "second.png", samples.png((0, 0, 255)))
    doc = stored(files, "letter.docx", samples.docx(), text_path="C:/x/letter.docx.txt")
    gone = stored(files, "gone.png", samples.png((0, 255, 0)))
    Path(gone.path).unlink()
    adapter = codex("ok", tmp_path)
    first, again = run_turns(adapter, lambda a: a.start_task("Look", attachments=[image, doc, second, gone]),
                             lambda a: a.send_reply("Again", attachments=[image]))

    sent = echo(first)
    assert sent["images"] == [image.path, second.path] and sent["image_errors"] == []
    assert sent["prompt"].startswith("Look") and "text copy: `C:/x/letter.docx.txt`" in sent["prompt"]
    assert f"`{image.path}`" in sent["prompt"] and gone.path in sent["prompt"]
    assert echo(again)["images"] == [image.path] and echo(again)["image_errors"] == []
    for params in codex_log.params("turn/start"):
        assert {i["type"] for i in params["input"]} <= {"text", "localImage"}


def test_skills_block_is_a_leading_text_item_sent_only_when_it_changes(codex_log: CodexLog, tmp_path: Path) -> None:
    """Spec, Developer instructions vs skills: `developerInstructions` holds only what is fixed for the session; the
    skills block goes as a text item at the top of the turn's input on the first turn when any are on, again on the
    first turn after it changes, and a short "no hub skills are on now" note when all are turned off."""
    adapter = codex("ok", tmp_path, skill_instructions=SKILLS_A)

    def with_skills(a: CodexAdapter, block: str | None, text: str):
        a.skill_instructions = block
        return a.send_reply(text)

    turns = run_turns(adapter, lambda a: a.start_task("one"), lambda a: a.send_reply("two"),
                      lambda a: with_skills(a, SKILLS_B, "three"), lambda a: with_skills(a, None, "four"),
                      lambda a: a.send_reply("five"))
    texts = [echo(t)["texts"] for t in turns]
    assert len(texts[0]) == 2 and "greet" in texts[0][0] and texts[0][1] == "one"
    assert texts[1] == ["two"]
    assert len(texts[2]) == 2 and "wave" in texts[2][0] and "greet" not in texts[2][0] and texts[2][1] == "three"
    note = texts[3][0]
    assert len(texts[3]) == 2 and texts[3][1] == "four" and "skill" in note.lower() and "wave" not in note
    assert texts[4] == ["five"]
    [thread] = codex_log.params("thread/start")
    assert "Skills from Multi-Agent Hub" not in thread["developerInstructions"]
    assert "greet" not in thread["developerInstructions"] and "[[NEEDS_INPUT]]" in thread["developerInstructions"]


@pytest.mark.parametrize("block", [SKILLS_A, None])
def test_a_new_adapter_sends_the_current_skills_block_once(codex_log: CodexLog, tmp_path: Path,
                                                           block: str | None) -> None:
    """Spec: a new adapter (backend restart, handoff back) sends the current block once on its first turn if it
    isn't empty; it resumes the saved thread with `thread/resume`."""
    adapter = codex("ok", tmp_path, native_session_id="01a17487-aaaa-7000-8000-000000000001", skill_instructions=block)
    first, second = run_turns(adapter, lambda a: a.send_reply("hi"), lambda a: a.send_reply("again"))
    if block:
        assert echo(first)["texts"][1:] == ["hi"] and "greet" in echo(first)["texts"][0]
    else:
        assert echo(first)["texts"] == ["hi"]
    assert echo(second)["texts"] == ["again"]
    [resume] = codex_log.params("thread/resume")
    assert resume["threadId"] == "01a17487-aaaa-7000-8000-000000000001"
    assert "thread/start" not in codex_log.methods()
    assert "Skills from Multi-Agent Hub" not in (resume.get("developerInstructions") or "")


def test_summary_is_an_ephemeral_read_only_thread_on_a_short_lived_server(codex_log: CodexLog, tmp_path: Path) -> None:
    """Spec, Summaries: an `ephemeral: true`, read-only thread (turn `sandboxPolicy {type: "readOnly"}`) on a
    short-lived server, outside the session's conversation."""
    adapter = codex("ok", tmp_path)
    outputs = outputs_folder(tmp_path)
    adapter.documents = DocumentAccess(outputs=outputs)

    async def run() -> tuple[list[AgentEvent], int, list[int]]:
        try:
            await collect_turn(adapter.start_task("build it"))
            [session_pid] = codex_log.pids()
            summary = await collect_turn(adapter.summarize("Summarize this chat", "You summarise text."))
            pids_after_summary = codex_log.pids()
            await collect_turn(adapter.send_reply("next"))
            return summary, session_pid, pids_after_summary
        finally:
            await adapter.close()

    summary, session_pid, pids = asyncio.run(run())
    assert summary[-1].type is EventType.COMPLETED and echo(summary)["prompt"] == "Summarize this chat"
    [summary_pid] = [pid for pid in pids if pid != session_pid]
    assert wait_dead([summary_pid], 10) == []  # short-lived
    [thread] = codex_log.params("thread/start", pid=summary_pid)
    assert thread.get("ephemeral") is True and thread.get("sandbox") == "read-only"
    assert "You summarise text." in thread.get("developerInstructions", "")
    [turn] = codex_log.params("turn/start", pid=summary_pid)
    assert turn["sandboxPolicy"]["type"] == "readOnly" and str(outputs) not in json.dumps(turn)
    assert "thread/resume" not in codex_log.methods(pid=summary_pid)
    # The session's own thread and server are untouched: the next reply runs on them.
    assert codex_log.pids() == pids
    assert codex_log.params("turn/start", pid=session_pid)[-1]["threadId"] != turn["threadId"]


def test_commands_run_on_the_sessions_own_server(codex_log: CodexLog, tmp_path: Path) -> None:
    """Spec, Commands: `/compact`, `/review`, `/status`, `/usage`, `/context`, `/mcp` use the session's server
    instead of starting their own."""
    adapter = codex("ok", tmp_path)
    commands = ["/compact", "/context", "/usage", "/status", "/mcp", "/review"]
    turns = run_turns(adapter, lambda a: a.start_task("build it"),
                      *[(lambda a, c=c: a.run_command(c)) for c in commands], lambda a: a.send_reply("more"))
    for command, events in zip(commands, turns[1:-1]):
        assert events[-1].type is EventType.COMPLETED, (command, [(e.type, e.data) for e in events])
    assert len(codex_log.pids()) == 1, codex_log.launches()
    assert codex_log.methods().count("thread/start") == 1
    assert {"thread/compact/start", "review/start", "account/rateLimits/read", "mcpServerStatus/list"} <= set(
        codex_log.methods())


def test_a_command_before_the_first_turn_starts_the_server_the_turn_then_uses(codex_log: CodexLog,
                                                                              tmp_path: Path) -> None:
    """Spec, Lifetime: the server starts on the session's first turn *or command*; `/review` before a thread uses a
    throwaway (ephemeral) thread, so the conversation's own thread is still started by the first message."""
    adapter = codex("ok", tmp_path)
    usage, review, first = run_turns(adapter, lambda a: a.run_command("/usage"), lambda a: a.run_command("/review"),
                                     lambda a: a.start_task("hi"))
    assert usage[-1].type is EventType.COMPLETED and review[-1].type is EventType.COMPLETED
    assert first[-1].type is EventType.COMPLETED
    assert len(codex_log.pids()) == 1
    review_thread, task_thread = codex_log.params("thread/start")
    assert review_thread.get("ephemeral") is True and not task_thread.get("ephemeral")
    assert codex_log.params("turn/start")[-1]["threadId"] == adapter.native_session_id


# === Event shapes the orchestrator gets ==============================================================================


def test_tool_items_become_tool_cards_with_codex_diffs(codex_log: CodexLog, tmp_path: Path) -> None:
    """Spec, Events: `agentMessage` (both phases) -> MESSAGE; `commandExecution`/`fileChange`/`mcpToolCall`/
    `webSearch` -> TOOL_USE + TOOL_RESULT; skip `userMessage` and `reasoning`. Diffs come from the `fileChange`
    item's own per-change `diff` (no FileSnapshots). PowerShell's wrapper is still taken off the command."""
    [events] = run_turns(codex("tools", tmp_path), lambda a: a.start_task("make hello.txt"))
    messages = [e.data["text"] for e in events if e.type is EventType.MESSAGE]
    assert messages[0] == "Checking the folder first." and echo(events)["prompt"] == "make hello.txt"
    assert "make hello.txt" not in messages  # the echoed userMessage isn't shown
    uses = [e.data for e in events if e.type is EventType.TOOL_USE]
    results = {e.data["tool_use_id"]: e.data for e in events if e.type is EventType.TOOL_RESULT}
    assert len(uses) == 6 and set(results) == {u["tool_use_id"] for u in uses}
    by_name = {}
    for use in uses:
        by_name.setdefault(use["name"], []).append(use)
    assert sorted(by_name) == ["Edit", "Shell", "WebSearch", "mcp__docs__search"]

    ok, failing = by_name["Shell"]
    assert ok["input"]["command"] == "git status --short"
    assert (results[ok["tool_use_id"]]["exit_code"], results[ok["tool_use_id"]]["is_error"]) == (0, False)
    assert results[ok["tool_use_id"]]["content"] == "?? hello.txt\r\n"
    assert results[failing["tool_use_id"]]["is_error"] is True and results[failing["tool_use_id"]]["exit_code"] == 1

    add, update = (results[u["tool_use_id"]] for u in by_name["Edit"])
    [added] = add["diffs"]
    assert Path(added["path"]).name == "hello.txt" and added["kind"] == "add"
    assert added["diff"].startswith("@@") and "+hello" in added["diff"].splitlines()
    [updated] = update["diffs"]
    assert updated["kind"] == "update" and updated["diff"].startswith("@@ -1 +1 @@")
    assert {"-hello", "+hello there"} <= set(updated["diff"].splitlines())
    assert {"path", "kind", "diff", "truncated"} <= set(updated) and "changes" not in update

    [mcp] = by_name["mcp__docs__search"]
    assert mcp["input"] == {"q": "app-server"} and "found 2 pages" in results[mcp["tool_use_id"]]["content"]
    assert by_name["WebSearch"][0]["input"] == {"query": "codex app-server protocol"}
    assert all(u["parent_tool_use_id"] is None for u in uses)


def test_turn_ends_with_usage_then_completed(codex_log: CodexLog, tmp_path: Path) -> None:
    """Spec: `turn/completed` -> USAGE then COMPLETED; the final message is the turn's text."""
    [events] = run_turns(codex("ok", tmp_path), lambda a: a.start_task("hi"))
    kinds = types(events)
    assert kinds[-1] is EventType.COMPLETED and EventType.USAGE in kinds
    assert kinds.index(EventType.USAGE) < kinds.index(EventType.COMPLETED)
    assert EventType.ERROR not in kinds
    assert json.loads(events[-1].data["text"])["prompt"] == "hi"


def test_needs_input_marker_on_the_final_answer_is_a_question(codex_log: CodexLog, tmp_path: Path) -> None:
    """Spec: `[[NEEDS_INPUT]]` keeps working on the final message (QUESTION, marker hidden)."""
    [events] = run_turns(codex("question", tmp_path), lambda a: a.start_task("hi"))
    assert events[-1].type is EventType.QUESTION and "[[NEEDS_INPUT]]" not in events[-1].data["text"]
    assert all("[[NEEDS_INPUT]]" not in e.data["text"] for e in events if e.type is EventType.MESSAGE)


def test_plan_checklist_on_the_final_answer_is_a_plan(codex_log: CodexLog, tmp_path: Path) -> None:
    """Spec: `[[PLAN]]` keeps working on the final message (PLAN event, marker taken out of the text)."""
    [events] = run_turns(codex("checklist", tmp_path), lambda a: a.start_task("hi"))
    [plan] = [e.data for e in events if e.type is EventType.PLAN]
    assert plan["items"] == [{"text": "Read the code", "status": "completed"},
                             {"text": "Write the fix", "status": "in_progress"}]
    # The marker line itself is gone. (The fake's echo quotes the developer instructions, whose prose names the
    # marker, so a substring check would match the echo, not a leftover marker; coordinator's ruling, round 1.)
    assert all(line.strip() != "[[PLAN]]" for e in events if e.type in (EventType.MESSAGE, EventType.COMPLETED)
               for line in e.data.get("text", "").splitlines())


def test_plan_notification_is_a_plan(codex_log: CodexLog, tmp_path: Path) -> None:
    """Spec: `turn/plan/updated` (or a `plan` item) -> PLAN, in the hub's shape (`in_progress`, not `inProgress`)."""
    [events] = run_turns(codex("plan", tmp_path), lambda a: a.start_task("hi"))
    plans = [e.data["items"] for e in events if e.type is EventType.PLAN]
    assert plans and plans[0] == [{"text": "Read the code", "status": "completed"},
                                  {"text": "Write the fix", "status": "in_progress"},
                                  {"text": "Run the tests", "status": "pending"}]


def test_rate_limits_and_model_come_from_the_protocol(codex_log: CodexLog, tmp_path: Path,
                                                      never_the_real_codex_home: Path) -> None:
    """Spec, Usage, limits and model from the protocol only: `account/rateLimits/updated` -> RATE_LIMIT in the same
    shape as Claude's; the model from the `thread/start` reply. CODEX_HOME has no session files at all."""
    [events] = run_turns(codex("ok", tmp_path), lambda a: a.start_task("hi"))
    assert not (never_the_real_codex_home / "sessions").exists()
    limits = [e.data for e in events if e.type is EventType.RATE_LIMIT]
    assert limits, "no RATE_LIMIT from account/rateLimits/updated"
    latest = limits[-1]
    assert latest["status"] == "allowed" and latest["plan_type"] == "plus"
    assert latest["windows"]["five_hour"]["utilization"] == pytest.approx(0.25)
    assert latest["windows"]["seven_day"]["utilization"] == pytest.approx(0.12)
    assert latest["windows"]["five_hour"]["resets_at"] == 4102444800
    assert reported_models(events)[-1] == FAKE_DEFAULT_MODEL


def test_a_rerouted_model_is_reported(codex_log: CodexLog, tmp_path: Path) -> None:
    """Spec: the model from the thread reply or `model/rerouted`."""
    [events] = run_turns(codex("reroute", tmp_path), lambda a: a.start_task("hi"))
    assert reported_models(events)[-1] == FAKE_REROUTED_MODEL


@pytest.mark.parametrize(("mode", "expected", "never"), [
    ("limit", EventType.LIMIT_REACHED, EventType.ERROR),  # codexErrorInfo == "usageLimitExceeded"
    ("textlimit", EventType.ERROR, EventType.LIMIT_REACHED),  # says "usage limit", code "other": no handoff
])
def test_a_limit_is_known_by_its_code_not_its_text(codex_log: CodexLog, tmp_path: Path, mode: str,
                                                   expected: EventType, never: EventType) -> None:
    """Spec: a limit is detected from `codexErrorInfo == "usageLimitExceeded"` on the `error` notification or
    `turn.error`; no regex on error text. Reported once although both carry it."""
    [events] = run_turns(codex(mode, tmp_path), lambda a: a.start_task("hi"))
    kinds = types(events)
    assert kinds.count(expected) == 1 and never not in kinds, [(e.type, e.data) for e in events]
    assert EventType.COMPLETED not in kinds and kinds[-1] in (expected, EventType.USAGE, EventType.RATE_LIMIT)
    assert "usage limit" in [e for e in events if e.type is expected][0].data["message"]


# === Failure promises ================================================================================================


@pytest.mark.parametrize("mode", ["slow", "hang"])
def test_stop_interrupts_closes_the_open_tool_and_leaves_no_process(codex_log: CodexLog, tmp_path: Path,
                                                                    mode: str) -> None:
    """Spec, Stop: `turn/interrupt {threadId, turnId}`, then kill the server's process tree if the turn hasn't ended
    within a few seconds; the hub closes open tool cards itself (TOOL_RESULT marked error) and the command's process
    doesn't outlive the stop. `slow` is what the probe saw (the turn ends at once, the command keeps running);
    `hang` never ends the turn."""
    adapter = codex(mode, tmp_path)

    async def run() -> tuple[list[AgentEvent], float]:
        events: list[AgentEvent] = []
        stopper = None
        began = 0.0
        try:
            async with asyncio.timeout(40):
                async for event in adapter.start_task("ping for a while"):
                    events.append(event)
                    if event.type is EventType.TOOL_USE and stopper is None:
                        began = time.monotonic()
                        stopper = asyncio.create_task(adapter.stop())
                assert stopper is not None, [(e.type, e.data) for e in events]
                await stopper
            return events, time.monotonic() - began
        finally:
            await adapter.close()

    events, took = asyncio.run(run())
    assert took < 20, took
    [interrupt] = codex_log.params("turn/interrupt")
    assert interrupt == {"threadId": adapter.native_session_id, "turnId": turn_ids(codex_log)[-1]}
    [use] = [e.data for e in events if e.type is EventType.TOOL_USE]
    closed = [e.data for e in events if e.type is EventType.TOOL_RESULT and e.data["tool_use_id"] == use["tool_use_id"]]
    assert len(closed) == 1 and closed[0]["is_error"] is True
    assert events[-1].type is EventType.ERROR and events[-1].data.get("stopped") is True
    assert wait_dead(codex_log.children(), 10) == [], "the command's process outlived the stop"
    if mode == "hang":
        assert wait_dead(codex_log.pids(), 10) == [], "the server wasn't killed though its turn never ended"


def test_a_server_exiting_mid_turn_is_an_error_and_the_next_message_resumes(codex_log: CodexLog,
                                                                            tmp_path: Path) -> None:
    """Spec, Failures: a server exiting mid-turn -> ERROR and the turn ends; a later message starts a new server and
    `thread/resume`s the thread."""
    adapter = codex("crash", tmp_path)
    first, second = run_turns(adapter, lambda a: a.start_task("hi"), lambda a: a.send_reply("again"))
    assert first[-1].type is EventType.ERROR and EventType.COMPLETED not in types(first)
    thread = adapter.native_session_id
    assert thread
    old, new = codex_log.pids()
    assert codex_log.methods(pid=new).index("thread/resume") < codex_log.methods(pid=new).index("turn/start")
    assert codex_log.params("thread/resume", pid=new)[0]["threadId"] == thread
    assert codex_log.params("turn/start", pid=new)[0]["threadId"] == thread
    assert second[-1].type is EventType.ERROR


def test_a_request_with_no_reply_times_out(codex_log: CodexLog, tmp_path: Path) -> None:
    """Spec, Failures: a request with no reply times out (an ERROR; the turn ends instead of hanging)."""
    adapter = codex("mute", tmp_path, request_timeout=1.0)
    began = time.monotonic()
    [events] = run_turns(adapter, lambda a: a.start_task("hi"), timeout=25)
    assert time.monotonic() - began < 20
    assert events[-1].type is EventType.ERROR


# === Safety ==========================================================================================================


DECLINES = {"decline", "cancel", "denied", "abort"}


def refused(answer: dict | None) -> bool:
    """An error reply, or a result that declines (never one that approves or answers)."""
    if answer is None:
        return False
    if "error" in answer:
        return True
    result = answer.get("result") or {}
    return result.get("decision") in DECLINES or result.get("action") in ("decline", "cancel")


def test_every_server_request_is_answered_and_refused(codex_log: CodexLog, tmp_path: Path) -> None:
    """Spec, Safety: every server request is answered at once; approvals declined; tool calls, user input,
    elicitation, attestation and unknown methods get an error or decline; `account/chatgptAuthTokens/refresh` is
    always refused. (Fake Codex finishes the turn only once every request has its answer.)"""
    [events] = run_turns(codex("requests", tmp_path), lambda a: a.start_task("hi"), timeout=20)
    assert events[-1].type is EventType.COMPLETED, [(e.type, e.data) for e in events]
    requests = codex_log.server_requests()
    assert len(requests) == 11
    for request in requests:
        answer = codex_log.answer_to(request["id"])
        assert refused(answer), (request["method"], answer)
    refresh = next(r for r in requests if r["method"] == "account/chatgptAuthTokens/refresh")
    assert "error" in codex_log.answer_to(refresh["id"])


@pytest.mark.parametrize("method", ["account/read", "thread/fork", "config/read", "account/logout", "thread/delete"])
def test_methods_outside_the_allowlist_raise_before_they_are_sent(codex_log: CodexLog, tmp_path: Path,
                                                                  method: str) -> None:
    """Spec, Safety: the client sends only the allowlisted methods; anything else raises before it is sent."""
    async def run() -> None:
        async with AppServer([sys.executable, str(FAKE_CODEX), "ok"], tmp_path, HostRunner()) as server:
            with pytest.raises(Exception):
                await server.request(method, {})

    asyncio.run(run())
    assert method not in codex_log.methods()


# === Lifecycle =======================================================================================================


def test_an_idle_server_is_closed_and_the_next_message_resumes(codex_log: CodexLog, tmp_path: Path) -> None:
    """Spec, Lifetime: closed when the session sits idle (`idle_timeout`); a later message starts a new server and
    `thread/resume`s the thread."""
    adapter = codex("ok", tmp_path, idle_timeout=1.0)

    async def run() -> int:
        try:
            await collect_turn(adapter.start_task("one"))
            await collect_turn(adapter.send_reply("two"))  # well within the timeout: same server
            [pid] = codex_log.pids()
            await asyncio.sleep(3.0)
            assert not alive(pid), "the idle server is still running"
            await collect_turn(adapter.send_reply("three"))
            return pid
        finally:
            await adapter.close()

    first_pid = asyncio.run(run())
    pids = codex_log.pids()
    assert len(pids) == 2 and pids[0] == first_pid
    new = pids[1]
    assert "thread/start" not in codex_log.methods(pid=new)
    assert codex_log.params("thread/resume", pid=new)[0]["threadId"] == adapter.native_session_id
    assert codex_log.params("turn/start", pid=new)[0]["threadId"] == adapter.native_session_id


def test_each_turn_reports_its_own_tokens_across_server_restarts(codex_log: CodexLog, tmp_path: Path) -> None:
    """Spec: tokens per turn unchanged. `thread/tokenUsage/updated` comes after every model call and its `total`
    restarts with each server, so the USAGE events must still give the UI (`turnTokens`) each turn's own tokens:
    two turns on one server, then one on a new server after an idle close."""
    adapter = codex("ok", tmp_path, idle_timeout=1.0)

    async def run() -> list[list[AgentEvent]]:
        try:
            turns = [await collect_turn(adapter.start_task("one")), await collect_turn(adapter.send_reply("two"))]
            await asyncio.sleep(3.0)
            turns.append(await collect_turn(adapter.send_reply("three")))
            return turns
        finally:
            await adapter.close()

    turns = asyncio.run(run())
    usage = [("codex", e.data) for turn in turns for e in turn if e.type is EventType.USAGE]
    assert len(usage) == 3, usage
    assert ui_turn_tokens(usage) == [FAKE_TURN_TOKENS] * 3
    assert len(codex_log.pids()) == 2


def test_the_idle_timeout_is_a_hub_setting(codex_log: CodexLog, wired: WiredHub, monkeypatch: pytest.MonkeyPatch) -> None:
    """Spec: idle close after about 15 minutes, a new `HUB_*` setting, used by the real wiring."""
    settings = get_settings()
    field = type(settings).model_fields.get(IDLE_SETTING)
    assert field is not None, f"no {IDLE_SETTING} setting (HUB_CODEX_IDLE_TIMEOUT)"
    assert 600 <= field.default <= 1200
    monkeypatch.setattr(settings, IDLE_SETTING, 1.0)
    session_id = wired.chat("codex")
    assert wired.send(session_id, "hi")["status"] == "completed"
    assert wait_dead(codex_log.pids(), 10) == []


@pytest.fixture
def codex_hub(engine: Engine, tmp_path_factory: pytest.TempPathFactory, codex_log: CodexLog):
    """Apps on the test engine whose Codex adapters run fake Codex (mode from the title, as `fake_adapter_factory`),
    other agents are the usual fakes. Call it to get a running client."""

    def factory(session, stint, cwd):
        if stint.agent is AgentKind.CODEX:
            return CodexAdapter(cwd, model=stint.model, native_session_id=stint.native_session_id, effort=stint.effort,
                                command=[sys.executable, str(FAKE_CODEX), fake_mode(session.title, stint.agent)])
        return fake_adapter_factory(session, stint, cwd)

    folders = {name: tmp_path_factory.mktemp(name) for name in
               ("worktrees", "chats", "codex-home", "skills", "claude-home", "attachments")}

    @contextmanager
    def running() -> Iterator[TestClient]:
        app = create_app(engine, factory, token=TEST_TOKEN, worktrees_dir=folders["worktrees"],
                         chats_dir=folders["chats"], codex_home=folders["codex-home"], skills_dir=folders["skills"],
                         claude_home=folders["claude-home"], discover_native=False,
                         attachments_dir=folders["attachments"], open_file=opened_files.append_call,
                         **pr2_seams(tmp_path_factory))
        with make_client(app) as client:
            yield client

    return running


def send(client: TestClient, session_id: str, text: str, **extra: Any) -> dict:
    response = client.post(f"/api/sessions/{session_id}/messages", json={"text": text, **extra})
    assert response.status_code == 202, response.text
    return wait_until_idle(client, session_id)


def test_one_server_per_session_across_turns_and_commands(codex_hub, codex_log: CodexLog, tmp_path: Path) -> None:
    """Spec: one `codex app-server` per Codex session, used by its turns and commands; it stays open between
    turns."""
    with codex_hub() as client:
        session_id = create(client, tmp_path, "ok", agent="codex")
        for text in ("first", "second", "/compact", "/usage", "/review", "third"):
            assert send(client, session_id, text)["status"] == "completed", text
        [pid] = codex_log.pids()
        assert alive(pid)


def test_deleting_the_session_ends_its_server(codex_hub, codex_log: CodexLog, tmp_path: Path) -> None:
    """Spec: closed when the session is deleted; deleting a session leaves no `codex` process."""
    with codex_hub() as client:
        session_id = create(client, tmp_path, "ok", agent="codex")
        send(client, session_id, "hi")
        [pid] = codex_log.pids()
        assert alive(pid)
        assert client.delete(f"/api/sessions/{session_id}").status_code == 204
        assert wait_dead([pid], 10) == []


def test_handing_off_ends_the_codex_server(codex_hub, codex_log: CodexLog, tmp_path: Path) -> None:
    """Spec: closed when the session hands off to another agent."""
    with codex_hub() as client:
        session_id = create(client, tmp_path, "ok", agent="codex")
        send(client, session_id, "hi")
        [pid] = codex_log.pids()
        response = client.post(f"/api/sessions/{session_id}/handoff", json={"agent": "claude", "wait": True})
        assert response.status_code == 202, response.text
        assert wait_dead([pid], 10) == []


def test_backend_shutdown_ends_every_server(codex_hub, codex_log: CodexLog, tmp_path: Path) -> None:
    """Spec: closed when the backend stops (the `create_app` lifespan); closing the app leaves no `codex` process."""
    with codex_hub() as client:
        for _ in range(2):
            send(client, create(client, tmp_path, "ok", agent="codex"), "hi")
        pids = codex_log.pids()
        assert len(pids) == 2 and all(alive(pid) for pid in pids)
    assert wait_dead(pids, 10) == []


def test_after_a_backend_restart_the_next_message_resumes_on_a_new_server(codex_hub, codex_log: CodexLog,
                                                                          tmp_path: Path) -> None:
    """Spec, Failures: after a backend restart the next message starts a new server and resumes."""
    with codex_hub() as client:
        session_id = create(client, tmp_path, "ok", agent="codex")
        thread = send(client, session_id, "hi")["native_session_id"]
    assert thread
    with codex_hub() as client:
        assert send(client, session_id, "again")["status"] == "completed"
    old, new = codex_log.pids()
    assert "thread/start" not in codex_log.methods(pid=new)
    assert codex_log.params("thread/resume", pid=new)[0]["threadId"] == thread
    assert codex_log.params("turn/start", pid=new)[0]["threadId"] == thread


def test_a_usage_limit_message_without_the_code_does_not_hand_off(codex_hub, codex_log: CodexLog,
                                                                  tmp_path: Path) -> None:
    """Spec: no regex on error text. A failure that only *says* "usage limit" is an error, not a handoff. (The real
    limit handing off along the chain is `test_codex_limit_hands_off_along_session_chain`.)"""
    with codex_hub() as client:
        session_id = create(client, tmp_path, "codex:textlimit claude:ok", agent="codex", chain=CODEX_THEN_CLAUDE)
        session = send(client, session_id, "start")
        assert (session["agent"], len(session["stints"])) == ("codex", 1)
        assert session["status"] == "failed"
        kinds = [e["type"] for e in events_of(client, session_id)]
        assert "limit_reached" not in kinds and "handoff" not in kinds and "error" in kinds


def test_usage_meter_and_reported_model_come_from_the_protocol(codex_hub, codex_log: CodexLog, tmp_path: Path) -> None:
    """Spec: the usage meter shows the plan's windows from the protocol; the session reports Codex's model from the
    thread reply (the fake writes no session file anywhere)."""
    with codex_hub() as client:
        session_id = create(client, tmp_path, "ok", agent="codex")
        session = send(client, session_id, "hi")
        assert session["reported_model"] == FAKE_DEFAULT_MODEL
        usage = client.get("/api/usage").json()["codex"]
        assert usage["windows"]["five_hour"]["utilization"] == pytest.approx(0.25)
        assert usage["plan_type"] == "plus"


def test_a_whole_session_sends_only_allowlisted_methods_and_keeps_no_account_id(
        codex_hub, codex_log: CodexLog, engine: Engine, tmp_path: Path) -> None:
    """Spec, Safety: the allowlist holds across a whole session's flows (turns, a reply, an effort change, an image,
    every command, a summary, deletion); `accountId` is never kept."""
    with codex_hub() as client:
        session_id = create(client, tmp_path, "ok", agent="codex")
        send(client, session_id, "first")
        send(client, session_id, "second")
        client.patch(f"/api/sessions/{session_id}", json={"effort": "low"})
        image = upload(client, session_id, "shot.png", samples.png())
        send(client, session_id, "look", attachments=[image["id"]])
        for command in ("/compact", "/context", "/usage", "/status", "/mcp", "/review", "/review the parser"):
            send(client, session_id, command)
        assert client.post(f"/api/sessions/{session_id}/summary").status_code == 201
        with Session(engine) as db:
            rows = db.exec(select(SessionEvent).where(SessionEvent.session_id == session_id)).all()
            saved = json.dumps([[row.payload, row.raw] for row in rows], default=str)
        assert client.delete(f"/api/sessions/{session_id}").status_code == 204
    assert "acct-must-not-be-kept" in codex_log.sent_text()  # the fake did send one
    assert "acct-must-not-be-kept" not in saved
    sent = set(codex_log.methods())
    assert sent <= ALLOWED_METHODS, sent - ALLOWED_METHODS
    assert {"thread/start", "turn/start", "thread/compact/start", "review/start"} <= sent
    assert all(launch["argv"][1] == "app-server" for launch in codex_log.launches())


# === Removal =========================================================================================================


def test_the_hub_never_launches_exec_or_reads_codex_session_files() -> None:
    """Spec, Deleted / hard decisions: no `exec` code path; the hub never reads `$CODEX_HOME/sessions` or any
    `rollout-*` file, never `auth.json`, and no regex on limit text."""
    app = BACKEND / "app"
    problems = []
    for path in sorted(app.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        name = path.relative_to(BACKEND).as_posix()
        if re.search(r"""["']exec["']""", text):
            problems.append(f"{name}: an 'exec' argument")
        if "rollout" in text:
            problems.append(f"{name}: reads rollout files")
        if "auth.json" in text and "never" not in text[max(0, text.find("auth.json") - 80):text.find("auth.json")]:
            problems.append(f"{name}: mentions auth.json")
    for path in sorted((app / "adapters").glob("codex*.py")):
        text = path.read_text(encoding="utf-8")
        name = path.relative_to(BACKEND).as_posix()
        for banned in ('"sessions"', "LIMIT_TEXT", "read_rate_limits", "read_model", "FileSnapshots"):
            if banned in text:
                problems.append(f"{name}: {banned}")
    assert not problems, problems
