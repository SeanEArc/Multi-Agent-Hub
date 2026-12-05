"""Codex adapter basics and the app-server parser's edge cases. Turns, events, stop, limits and the app server's
lifetime end to end are in test_codex_app_server_acceptance.py (revision 11 part A: `codex exec`, its parser and the
session-file readers were removed with their tests)."""

import asyncio
import os
import subprocess
from pathlib import Path

import pytest

from app.adapters.base import EventType
from app.adapters.codex import CodexAdapter, CodexCliNotFound, find_codex
from app.adapters.codex_parser import TurnParser, _diff
from support.codex import CodexLog, codex_adapter, run_turns, wait_dead, wait_for

# --- Finding the binary ------------------------------------------------------


def test_find_codex_uses_native_binary_inside_npm_install(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    launcher = tmp_path / "codex.cmd"
    launcher.write_text("")
    native = (
        tmp_path
        / "node_modules/@openai/codex/node_modules/@openai/codex-win32-x64/vendor/x86_64-pc-windows-msvc/bin/codex.exe"
    )
    native.parent.mkdir(parents=True)
    native.write_text("")
    monkeypatch.setattr("shutil.which", lambda name: str(launcher))
    assert find_codex() == str(native)


def test_find_codex_refuses_launcher_without_native_binary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    launcher = tmp_path / "codex.cmd"
    launcher.write_text("")
    monkeypatch.setattr("shutil.which", lambda name: str(launcher))
    with pytest.raises(CodexCliNotFound):
        find_codex()


def test_reply_before_start_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError):
        codex_adapter("ok", tmp_path).send_reply("hi")


# --- The app-server parser (shapes from codex-cli 0.164.0's schema) ---------------------------------------------------

THREAD, TURN = "thread-1", "turn-2"


def parse(*messages: dict) -> tuple[TurnParser, list]:
    parser = TurnParser(THREAD, TURN)
    return parser, [event for message in messages for event in parser.parse(message)]


def failed(code, with_snapshot: bool = False) -> list[dict]:
    error = {"message": "Codex stopped", "codexErrorInfo": code, "additionalDetails": None}
    snapshot = (
        [
            {
                "method": "account/rateLimits/updated",
                "params": {
                    "rateLimits": {
                        "primary": {"usedPercent": 100, "windowDurationMins": 300},
                        "rateLimitReachedType": "rate_limit_reached",
                    }
                },
            }
        ]
        if with_snapshot
        else []
    )
    return [
        *snapshot,
        {"method": "error", "params": {"threadId": THREAD, "turnId": TURN, "error": error, "willRetry": False}},
        {
            "method": "turn/completed",
            "params": {"threadId": THREAD, "turn": {"id": TURN, "status": "failed", "error": error}},
        },
    ]


@pytest.mark.parametrize(
    ("messages", "ending"),
    [
        (failed("usageLimitExceeded"), EventType.LIMIT_REACHED),
        # A short-term rate limit isn't the plan's usage limit: an error, no handoff.
        (failed("rateLimitExceeded"), EventType.ERROR),
        (failed({"httpConnectionFailed": {"httpStatusCode": 502}}), EventType.ERROR),
        # The snapshot says the plan's window is used up, whatever the error's code.
        (failed("other", with_snapshot=True), EventType.LIMIT_REACHED),
    ],
)
def test_a_failed_turn_reports_its_failure_once(messages: list[dict], ending: EventType) -> None:
    parser, events = parse(*messages)
    endings = [e.type for e in events if e.type in (EventType.ERROR, EventType.LIMIT_REACHED)]
    assert endings == [ending] and parser.finished and parser.status == "failed"


def test_a_retried_error_is_one_notice_and_the_turn_goes_on() -> None:
    retry = {
        "method": "error",
        "params": {
            "threadId": THREAD,
            "turnId": TURN,
            "willRetry": True,
            "error": {"message": "Reconnecting... 2/5", "codexErrorInfo": "usageLimitExceeded"},
        },
    }
    parser, events = parse(retry, retry, retry)  # the real server sends one per attempt
    assert [e.type for e in events] == [EventType.NOTICE] and not parser.finished


@pytest.mark.parametrize(
    ("persist", "remembered"),
    [
        (None, False),  # a server in `prompt` or `writes` mode (the probe's shape): "for this session" would be once
        ("session", True),
        (["session", "always"], True),
        ("always", False),  # only "always" is offered, and the hub never sends it (it writes the user's config.toml)
    ],
)
def test_an_mcp_card_offers_allow_for_the_session_only_when_codex_remembers_it(
    tmp_path: Path, persist: object, remembered: bool
) -> None:
    """Revision 7: `_meta.persist` says what Codex can remember (`mcp_approval_meta.rs`); allow_session answers with
    `persist: "session"`, never `always`."""
    started = {
        "method": "item/started",
        "params": {
            "threadId": THREAD,
            "turnId": TURN,
            "item": {
                "type": "mcpToolCall",
                "id": "call-1",
                "server": "img",
                "tool": "make_image",
                "arguments": {"subject": "dog"},
                "status": "inProgress",
            },
        },
    }
    meta = {
        "codex_approval_kind": "mcp_tool_call",
        "tool_params": {"subject": "dog"},
        **({"persist": persist} if persist is not None else {}),
    }
    request = {
        "id": 7,
        "method": "mcpServer/elicitation/request",
        "params": {
            "threadId": THREAD,
            "turnId": TURN,
            "serverName": "img",
            "mode": "form",
            "_meta": meta,
            "message": 'Allow the img MCP server to run tool "make_image"?',
            "requestedSchema": {},
        },
    }
    _, events = parse(started, request)
    card = events[-1].data
    assert (card["kind"], card["title"], card["detail"]["tool"]) == ("mcp", "Use make_image from img", "make_image")
    assert ("allow_session" in card["choices"]) is remembered

    sent: list[tuple[object, dict]] = []

    class Server:
        async def respond(self, request_id: object, result: dict) -> None:
            sent.append((request_id, result))

    adapter = CodexAdapter(tmp_path, command=["codex.exe"])
    for decision in card["choices"]:
        adapter._approvals[decision] = (Server(), request)  # as `_follow` registers the card
        asyncio.run(adapter.answer_approval(decision, decision))
    answers = {decision: result for decision, (_, result) in zip(card["choices"], sent, strict=False)}
    expected = {
        "allow": {"action": "accept", "content": {}},
        "deny": {"action": "decline"},
        "allow_session": {"action": "accept", "content": {}, "_meta": {"persist": "session"}},
    }
    assert answers == {decision: expected[decision] for decision in card["choices"]}
    assert {request_id for request_id, _ in sent} == {7}


def test_other_turns_are_skipped_and_tokens_are_this_turns_own() -> None:
    usage = {"last": {"totalTokens": 100, "inputTokens": 90, "cachedInputTokens": 80, "outputTokens": 10}}
    parser, events = parse(
        # A resumed thread's replay of the previous turn's usage, and another thread's item.
        {
            "method": "thread/tokenUsage/updated",
            "params": {"threadId": THREAD, "turnId": "turn-1", "tokenUsage": usage},
        },
        {
            "method": "item/completed",
            "params": {
                "threadId": "other",
                "turnId": "x",
                "item": {"type": "agentMessage", "id": "m0", "text": "not ours"},
            },
        },
        {"method": "thread/tokenUsage/updated", "params": {"threadId": THREAD, "turnId": TURN, "tokenUsage": usage}},
        {
            "method": "item/completed",
            "params": {
                "threadId": THREAD,
                "turnId": TURN,
                "item": {"type": "plan", "id": "p1", "text": "- [x] One\n- [ ] Two"},
            },
        },
        {
            "method": "item/completed",
            "params": {"threadId": THREAD, "turnId": TURN, "item": {"type": "contextCompaction", "id": "c1"}},
        },
        {"method": "turn/completed", "params": {"threadId": THREAD, "turn": {"id": "turn-1", "status": "completed"}}},
    )
    assert [e.type for e in events] == [EventType.PLAN, EventType.NOTICE] and not parser.finished
    assert events[0].data["items"] == [{"text": "One", "status": "completed"}, {"text": "Two", "status": "in_progress"}]
    assert events[1].data["trigger"] == "auto"
    assert parser.usage_event().data["usage"]["input_tokens"] == 90 and parser.usage_event().data["cumulative"] is False


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({"kind": {"type": "add"}, "diff": "hi\n"}, "@@ -0,0 +1 @@\n+hi"),
        ({"kind": {"type": "update", "move_path": None}, "diff": "@@ -1 +1 @@\n-hi\n+ho\n"}, "@@ -1 +1 @@\n-hi\n+ho"),
        ({"kind": {"type": "delete"}, "diff": "hi\n"}, "@@ -1 +0,0 @@\n-hi"),
        ({"kind": {"type": "update"}}, None),  # no diff given: none shown
    ],
)
def test_file_changes_carry_codexs_own_diff(change: dict, expected: str | None) -> None:
    diff = _diff({"path": "C:/repo/a.txt", **change})
    assert diff["diff"] == expected and diff["kind"] == change["kind"]["type"] and diff["truncated"] is False


# --- Sandbox and process safety ---------------------------------------------------------------------------------------


def test_every_thread_carries_the_hubs_sandbox_and_approval_policy(codex_log: CodexLog, tmp_path: Path) -> None:
    """QA B1: a thread started without `sandbox`/`approvalPolicy` takes them from the user's Codex config, which can
    lift the sandbox (seen on codex-cli 0.164.0). The throwaway `/review` thread before the first message, the task's
    thread, a summary's and a resumed one all carry the hub's own."""
    adapter = codex_adapter("ok", tmp_path)
    run_turns(
        adapter,
        lambda a: a.run_command("/review"),
        lambda a: a.start_task("hi"),
        lambda a: a.summarize("Summarize", "You summarise."),
    )
    run_turns(
        codex_adapter("ok", tmp_path, native_session_id=adapter.native_session_id), lambda a: a.run_command("/compact")
    )
    review, task, summary = codex_log.params("thread/start")
    [resumed] = codex_log.params("thread/resume")
    assert all(t["approvalPolicy"] == "never" for t in (review, task, summary, resumed))
    assert (review["sandbox"], review["ephemeral"]) == ("read-only", True)
    assert (task["sandbox"], resumed["sandbox"], summary["sandbox"]) == (
        "workspace-write",
        "workspace-write",
        "read-only",
    )


@pytest.mark.skipif(os.name != "nt", reason="the kill-on-close job object is Windows-only")
def test_a_command_dies_with_its_server_even_after_the_server_exits(codex_log: CodexLog, tmp_path: Path) -> None:
    """QA S3: a server that dies while its command runs (here killed alone, not its tree) can't orphan the command:
    `taskkill /T` can't reach a dead parent's children, so the server runs in a kill-on-close job."""
    adapter = codex_adapter("slow", tmp_path)

    async def run() -> list:
        events = []
        try:
            async for event in adapter.start_task("ping for a while"):
                events.append(event)
                if event.type is EventType.TOOL_USE:
                    await wait_for(codex_log.children, what="the command's process")
                    [server] = codex_log.pids()
                    subprocess.run(["taskkill", "/PID", str(server), "/F"], capture_output=True)
            return events
        finally:
            await adapter.close()

    events = asyncio.run(asyncio.wait_for(run(), 30))
    assert events[-1].type is EventType.ERROR and not events[-1].data.get("stopped")
    assert codex_log.children() and wait_dead(codex_log.children(), 10) == []
