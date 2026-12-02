import asyncio
import json
import sys
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from app.adapters.base import AgentEvent, EventType
from app.adapters.claude import ClaudeAdapter, TurnParser, approval_answer

from support.claude import FAKE_TURN_COST, ClaudeLog, claude_adapter
from support.codex import collect_turn, run_turns, wait_dead, wait_for
from support.paths import FAKE_CLAUDE


def collect(events: AsyncIterator[AgentEvent]) -> list[AgentEvent]:
    async def run() -> list[AgentEvent]:
        return [event async for event in events]

    return asyncio.run(run())


def fake_adapter(mode: str, tmp_path: Path, **kwargs) -> ClaudeAdapter:
    return ClaudeAdapter(tmp_path, command=[sys.executable, str(FAKE_CLAUDE), mode], **kwargs)


def parse(*raw_events: dict) -> list[AgentEvent]:
    parser = TurnParser()
    return [event for raw in raw_events for event in parser.feed(json.dumps(raw).encode())]


# --- Parser (event shapes recorded from Claude Code 2.1.305) -----------------


def test_parses_a_tool_turn() -> None:
    events = parse(
        {"type": "system", "subtype": "init", "session_id": "s1", "model": "claude-haiku-5-5", "permissionMode": "acceptEdits"},
        {"type": "system", "subtype": "thinking_tokens", "estimated_tokens": 50},
        {"type": "assistant", "parent_tool_use_id": None, "message": {"content": [
            {"type": "thinking", "thinking": ""},
            {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "git --version"}},
        ]}},
        {"type": "system", "subtype": "permission_denied", "tool_name": "Bash", "tool_use_id": "t1",
         "decision_reason": "no approval surface in this session"},
        {"type": "user", "parent_tool_use_id": None, "message": {"content": [
            {"type": "tool_result", "tool_use_id": "t1", "is_error": True, "content": "Permission denied"},
        ]}},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "I couldn't run it."}]}},
        {"type": "result", "subtype": "success", "is_error": False, "result": "I couldn't run it.",
         "total_cost_usd": 0.0027, "num_turns": 2, "permission_denials": [{"tool_name": "Bash"}]},
    )
    assert [e.type for e in events] == [
        EventType.STARTED,
        EventType.TOOL_USE,
        EventType.PERMISSION_DENIED,
        EventType.TOOL_RESULT,
        EventType.MESSAGE,
        EventType.USAGE,
        EventType.COMPLETED,
    ]
    assert events[0].data["session_id"] == "s1"
    assert events[1].data["input"] == {"command": "git --version"}
    assert events[3].data["is_error"] is True
    assert events[-1].data["permission_denials"] == 1
    assert events[0].raw is not None


def test_edit_result_carries_its_diff() -> None:
    patch = [{"oldStart": 3, "oldLines": 2, "newStart": 3, "newLines": 2, "lines": [" a", "-b", "+B"]}]
    events = parse(
        {"type": "user", "parent_tool_use_id": None,
         "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]},
         "tool_use_result": {"filePath": "C:\\repo\\x.py", "oldString": "b", "newString": "B", "structuredPatch": patch}},
        {"type": "user", "parent_tool_use_id": None,
         "message": {"content": [{"type": "tool_result", "tool_use_id": "t2", "content": "ok"}]},
         "tool_use_result": {"type": "create", "filePath": "C:\\repo\\new.txt", "content": "one\ntwo\n",
                             "structuredPatch": []}},
        {"type": "user", "parent_tool_use_id": None,
         "message": {"content": [{"type": "tool_result", "tool_use_id": "t3", "content": "done"}]},
         "tool_use_result": {"stdout": "done", "stderr": ""}},
    )
    edit, create, command = (e.data for e in events)
    assert edit["diffs"] == [{"path": "C:\\repo\\x.py", "kind": "update", "diff": "@@ -3,2 +3,2 @@\n a\n-b\n+B",
                              "base": None, "truncated": False}]
    assert create["diffs"][0]["kind"] == "add"
    assert create["diffs"][0]["diff"] == "@@ -0,0 +1,2 @@\n+one\n+two"
    assert "diffs" not in command


def test_todo_write_becomes_a_plan_event() -> None:
    todos = [{"content": "Read the model", "status": "completed", "activeForm": "Reading the model"},
             {"content": "Write tests", "status": "in_progress", "activeForm": "Writing tests"}]
    events = parse(
        {"type": "assistant", "parent_tool_use_id": None, "message": {"content": [
            {"type": "tool_use", "id": "t1", "name": "TodoWrite", "input": {"todos": todos}},
        ]}},
        # A subagent's own to-do list stays a tool call.
        {"type": "assistant", "parent_tool_use_id": "t0", "message": {"content": [
            {"type": "tool_use", "id": "t2", "name": "TodoWrite", "input": {"todos": todos}},
        ]}},
    )
    assert [e.type for e in events] == [EventType.PLAN, EventType.TOOL_USE]
    assert events[0].data["items"] == [{"text": "Read the model", "status": "completed"},
                                       {"text": "Write tests", "status": "in_progress"}]


def test_message_checklist_becomes_a_plan_event() -> None:
    text = "Plan:\n[[PLAN]]\n- [X] Read the model\n* [ ] Write tests\n\nStarting now."
    events = parse(
        {"type": "assistant", "parent_tool_use_id": None, "message": {"content": [{"type": "text", "text": text}]}},
        # Unchanged plan: no new event. A subagent's checklist is not the session's plan.
        {"type": "assistant", "parent_tool_use_id": None, "message": {"content": [{"type": "text", "text": text}]}},
        {"type": "assistant", "parent_tool_use_id": "t0", "message": {"content": [
            {"type": "text", "text": "[[PLAN]]\n- [ ] Something else"}]}},
        {"type": "result", "subtype": "success", "is_error": False, "result": text},
    )
    assert [e.type for e in events] == [EventType.MESSAGE, EventType.PLAN, EventType.MESSAGE, EventType.MESSAGE,
                                        EventType.USAGE, EventType.COMPLETED]
    assert events[0].data["text"] == "Plan:\n- [X] Read the model\n* [ ] Write tests\n\nStarting now."
    assert events[1].data["items"] == [{"text": "Read the model", "status": "completed"},
                                       {"text": "Write tests", "status": "in_progress"}]
    assert events[3].data["text"] == "- [ ] Something else"
    assert "[[PLAN]]" not in events[-1].data["text"]


def test_marker_turns_result_into_question_and_is_hidden() -> None:
    text = "What is your favorite color?\n\n[[NEEDS_INPUT]]"
    events = parse(
        {"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}},
        {"type": "result", "subtype": "success", "is_error": False, "result": text},
    )
    assert events[0].data["text"] == "What is your favorite color?"
    assert events[-1].type is EventType.QUESTION
    assert events[-1].data["text"] == "What is your favorite color?"


def test_rate_limit_status() -> None:
    allowed = {"type": "rate_limit_event", "rate_limit_info": {
        "status": "allowed", "rateLimitType": "five_hour", "resetsAt": 1792558200,
        "unifiedWindows": {"five_hour": {"utilization": 0.07}}}}
    rejected = {"type": "rate_limit_event", "rate_limit_info": {"status": "rejected", "rateLimitType": "five_hour"}}
    error_result = {"type": "result", "subtype": "success", "is_error": True, "result": "limit hit"}

    (event,) = parse(allowed)
    assert event.type is EventType.RATE_LIMIT
    assert event.data["windows"]["five_hour"]["utilization"] == 0.07

    # A rejected window is reported once; the failing result after it adds no second error.
    assert [e.type for e in parse(rejected, error_result)] == [EventType.LIMIT_REACHED, EventType.USAGE]


def test_limit_detected_from_error_text() -> None:
    events = parse({"type": "result", "subtype": "success", "is_error": True, "result": "Claude AI usage limit reached"})
    assert events[-1].type is EventType.LIMIT_REACHED


def test_other_errors() -> None:
    events = parse({"type": "result", "subtype": "error_max_turns", "is_error": True, "result": ""})
    assert events[-1].type is EventType.ERROR
    assert events[-1].data["subtype"] == "error_max_turns"


def test_unparseable_line() -> None:
    (event,) = TurnParser().feed(b"not json\n")
    assert event.type is EventType.ERROR


@pytest.mark.parametrize(("tool", "tool_input", "kind", "title"), [
    ("Write", {"file_path": "C:/elsewhere/a.txt", "content": "x"}, "file_change", "Change C:/elsewhere/a.txt"),
    ("WebFetch", {"url": "https://example.com"}, "web", "Fetch https://example.com"),
    ("Task", {"prompt": "go"}, "tool", "Use Task"),
])
def test_a_can_use_tool_request_becomes_a_card_of_its_kind(tool: str, tool_input: dict, kind: str, title: str) -> None:
    """Revision 7: kinds the acceptance tests don't drive (they cover commands, web search and MCP)."""
    [event] = parse({"type": "control_request", "request_id": "r1", "request": {
        "subtype": "can_use_tool", "tool_name": tool, "input": tool_input, "tool_use_id": "t1"}})
    assert event.type is EventType.APPROVAL_REQUEST
    assert (event.data["kind"], event.data["title"], event.data["choices"]) == (kind, title, ["allow", "deny"])


@pytest.mark.parametrize(("suggestions", "sent"), [
    ([{"type": "setMode", "mode": "bypassPermissions", "destination": "session"},
      {"type": "addRules", "rules": [{"toolName": "Bash", "ruleContent": "git push *"}], "behavior": "allow",
       "destination": "localSettings"}],
     [{"type": "addRules", "rules": [{"toolName": "Bash", "ruleContent": "git push *"}], "behavior": "allow",
       "destination": "session"}]),
    ([{"type": "setMode", "mode": "acceptEdits", "destination": "session"},
      {"type": "removeRules", "rules": [{"toolName": "Bash"}], "behavior": "deny", "destination": "session"}], None),
])
def test_allow_for_the_session_sends_back_only_rules_and_folders(suggestions: list, sent: list | None) -> None:
    """Coordinator's decision (rev 7): only `addRules` / `addDirectories` suggestions go back, so an answer can never
    change the session's permission mode; with none left, "allow for this session" isn't offered."""
    request = {"subtype": "can_use_tool", "tool_name": "Bash", "input": {"command": "git push"}, "tool_use_id": "t1",
               "permission_suggestions": suggestions}
    [event] = parse({"type": "control_request", "request_id": "r1", "request": request})
    assert ("allow_session" in event.data["choices"]) is (sent is not None)
    if sent is not None:
        assert approval_answer(request, "allow_session")["updatedPermissions"] == sent


@pytest.mark.parametrize("tool", ["PowerShell", "Bash"])
@pytest.mark.parametrize(("command", "rule"), [
    ("git push origin hub-claude", "git push *"),
    ("git add a.txt", "git add *"),
    ("git.exe status", "git.exe status *"),
    ("Get-ChildItem -Path src", None),  # an option where the subcommand would be: no rule that wide
    ("whoami", "whoami"),
    ("  git   commit -m 'fix it'  ", "git commit *"),
])
def test_a_simple_shell_command_without_suggestions_offers_its_own_session_rule(tool: str, command: str,
                                                                               rule: str | None) -> None:
    """Revision 7 PR 2: Claude suggests no rule for PowerShell (nor sometimes Bash), so the hub builds one like
    Claude's Bash suggestion: program and subcommand, destination always `session`, named on the card."""
    request = {"subtype": "can_use_tool", "tool_name": tool, "input": {"command": command}, "tool_use_id": "t1"}
    [event] = parse({"type": "control_request", "request_id": "r1", "request": request})
    assert event.data["detail"].get("rule") == rule
    if rule is None:
        assert event.data["choices"] == ["allow", "deny"]
        return
    assert event.data["choices"] == ["allow", "allow_session", "deny"]
    assert approval_answer(request, "allow_session")["updatedPermissions"] == [
        {"type": "addRules", "rules": [{"toolName": tool, "ruleContent": rule}], "behavior": "allow",
         "destination": "session"}]


@pytest.mark.parametrize("tool", ["PowerShell", "Bash"])
@pytest.mark.parametrize("command", [
    "git add a.txt; git push", "git status | Out-File x", "git add . && git push", "git add . || exit",
    "git push &", "git log > out.txt", "git apply < patch", "git commit -m `\"x`\"", "git push $(whoami)",
    "git log (Remove-Item x)", "git push\nrm -rf x", "git push\r\nx", "ForEach-Object { git push }",
    "powershell -Command git push", "pwsh -c x", "cmd /c git push", "bash -c x", "sh x", "node x.js",
    "python x.py", "py -m x", "python3.exe x", "iex x", "Invoke-Expression x", "Start-Process git", "saps git",
    "Invoke-Command x", "wsl git push", "& git push", ".\\deploy.ps1", "./run.sh", "C:\\tools\\git.exe push",
    "deploy.ps1", "'git' push", "", "   ", "git -c core.pager=x log", "git --exec-path=x push",
    # Round 2: a subcommand that runs what follows, package runners, wrappers, and alias or function definitions.
    "uv run pytest", "go run .", "cargo run", "npm run build", "npm exec x", "npm x x", "npm run-script x",
    "pnpm dlx x", "pnpm exec x", "yarn dlx x", "poetry run x", "pipx run x", "conda run x", "dotnet run",
    "deno run x.ts", "npx x", "uvx x", "nohup git push", "nice git push", "time git push", "timeout 5 git push",
    "wt pwsh", "runas /user:x git", "doas git push", "Start-Job x", "sajb x", "icm x", "git bash x",
    "Set-Alias git iex", "New-Alias git iex", "sal git iex", "nal git iex", "function git", "filter git",
    "Set-Item alias:git iex", "New-Item alias:git -Value iex", "ni function:git -Value x",
])
def test_no_session_rule_for_compound_commands_scripts_or_programs_that_run_other_code(tool: str, command: str) -> None:
    """Revision 7 PR 2: the hub's rule is narrow on purpose; anything that could chain or start other code offers
    allow once and deny only, and allow_session sends nothing to remember."""
    request = {"subtype": "can_use_tool", "tool_name": tool, "input": {"command": command}, "tool_use_id": "t1"}
    [event] = parse({"type": "control_request", "request_id": "r1", "request": request})
    assert event.data["choices"] == ["allow", "deny"] and "rule" not in event.data["detail"]
    assert approval_answer(request, "allow_session").get("updatedPermissions") in ([], None)


@pytest.mark.parametrize("request_extra", [
    {"tool_name": "Write", "input": {"file_path": "x", "command": "git push"}},  # not a shell tool
    {"decision_reason_type": "classifier"},  # auto mode's block-limit request: the reviewer judged it dangerous
    {"permission_suggestions": [{"type": "setMode", "mode": "acceptEdits", "destination": "session"}]},  # Claude's own
])
def test_the_hub_builds_no_rule_beside_claudes_own_or_for_other_tools(request_extra: dict) -> None:
    request = {"subtype": "can_use_tool", "tool_name": "PowerShell", "input": {"command": "git push origin x"},
               "tool_use_id": "t1", **request_extra}
    [event] = parse({"type": "control_request", "request_id": "r1", "request": request})
    assert event.data["choices"] == ["allow", "deny"]


def test_a_card_clips_a_huge_request_but_claude_gets_it_whole() -> None:
    """Revision 7: the card shows a long command clipped; `updatedInput` carries the request's input unchanged."""
    command = "echo " + "x" * 5000
    request = {"subtype": "can_use_tool", "tool_name": "Bash", "input": {"command": command}, "tool_use_id": "t1"}
    [event] = parse({"type": "control_request", "request_id": "r1", "request": request})
    assert len(event.data["detail"]["input"]["command"]) < 2100 and len(event.data["title"]) < 210
    assert approval_answer(request, "allow") == {"behavior": "allow", "updatedInput": {"command": command}}


# --- Process handling (fake CLI) ---------------------------------------------


def test_start_then_reply_uses_same_session(tmp_path: Path) -> None:
    # Revision 11 part B: one kept-open process, launched with --session-id, takes both messages.
    adapter = fake_adapter("ok", tmp_path, model="haiku")
    first, second = run_turns(adapter, lambda a: a.start_task("hello there"), lambda a: a.send_reply('blue & "quotes"'))
    assert first[-1].type is EventType.COMPLETED
    sent = json.loads(first[-1].data["text"])
    assert sent["prompt"] == "hello there"
    assert sent["args"][sent["args"].index("--session-id") + 1] == adapter.native_session_id
    assert sent["args"][sent["args"].index("--permission-prompts") + 1] == "none"
    assert sent["args"][sent["args"].index("--model") + 1] == "haiku"

    again = json.loads(second[-1].data["text"])
    assert again["prompt"] == 'blue & "quotes"'
    assert again["pid"] == sent["pid"] and again["args"] == sent["args"]


def test_question_turn(tmp_path: Path) -> None:
    [events] = run_turns(fake_adapter("question", tmp_path), lambda a: a.start_task("hi"))
    assert events[-1].type is EventType.QUESTION


def test_crash_without_result_is_an_error(tmp_path: Path) -> None:
    [events] = run_turns(fake_adapter("crash", tmp_path), lambda a: a.start_task("hi"))
    assert events[-1].type is EventType.ERROR
    assert "code 2" in events[-1].data["message"]
    assert events[-1].data["stderr"] == "boom"


def test_stop_kills_a_running_turn(tmp_path: Path) -> None:
    adapter = fake_adapter("hang", tmp_path)

    async def run() -> list[AgentEvent]:
        events = []
        try:
            async for event in adapter.start_task("hi"):
                events.append(event)
                if event.type is EventType.STARTED:
                    asyncio.get_running_loop().call_later(0.1, lambda: asyncio.ensure_future(adapter.stop()))
        finally:
            await adapter.close()  # revision 11 part B: the process outlives an interrupted turn
        return events

    events = asyncio.run(asyncio.wait_for(run(), timeout=15))
    assert events[-1].type is EventType.ERROR
    assert events[-1].data.get("stopped") is True


def test_reply_before_start_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError):
        fake_adapter("ok", tmp_path).send_reply("hi")


# --- The kept-open process: settings and lines between turns (revision 11 part B) ---------------------------


def _argv_value(argv: list[str], name: str) -> str | None:
    return argv[argv.index(name) + 1] if name in argv else None


def test_a_model_claude_refuses_restarts_with_it_on_the_launch(claude_log: ClaudeLog, tmp_path: Path) -> None:
    """`set_model` with a model Claude doesn't know is an error reply; the process is restarted with `--model`, so
    the turn fails (or works) the way a launch with that model always did, and the model pickers can learn from it."""
    adapter = claude_adapter("ok", tmp_path, model="haiku")

    def change(a: ClaudeAdapter):
        a.model = "not-a-model"
        return a.send_reply("two")

    _, second = run_turns(adapter, lambda a: a.start_task("one"), change)
    assert second[-1].type is EventType.COMPLETED, [(e.type, e.data) for e in second]
    old, new = claude_log.pids()
    assert claude_log.controls("set_model", old) == [{"subtype": "set_model", "model": "not-a-model"}]
    assert _argv_value(claude_log.argv(new), "--model") == "not-a-model"
    assert _argv_value(claude_log.argv(new), "--resume") == adapter.native_session_id


@pytest.mark.parametrize("setting", ["model", "effort"])
def test_back_to_the_default_restarts_the_process(claude_log: ClaudeLog, tmp_path: Path, setting: str) -> None:
    """No control request clears a model or effort back to Claude Code's default: the process restarts without the
    flag."""
    adapter = claude_adapter("ok", tmp_path, model="haiku", effort="low")

    def change(a: ClaudeAdapter):
        setattr(a, setting, None)
        return a.send_reply("two")

    _, second = run_turns(adapter, lambda a: a.start_task("one"), change)
    assert second[-1].type is EventType.COMPLETED
    old, new = claude_log.pids()
    assert f"--{setting}" in claude_log.argv(old) and f"--{setting}" not in claude_log.argv(new)


def test_the_held_unprompted_turn_keeps_its_own_cost_and_no_start(claude_log: ClaudeLog, tmp_path: Path) -> None:
    """The turn Claude runs on its own after a background task is held for the next turn: its text and usage (with
    its own cost) come first, but not its `init` or outcome, so the next turn has one STARTED and ends at its own
    result with its own cost."""
    adapter = claude_adapter("ok", tmp_path)

    async def go() -> list[AgentEvent]:
        try:
            await collect_turn(adapter.start_task("!bg 0.2"))
            await wait_for(lambda: any(e["kind"] == "send" and e["msg"].get("origin") for e in claude_log.entries()),
                           what="the unprompted turn")
            return await collect_turn(adapter.send_reply("two"))
        finally:
            await adapter.close()

    events = asyncio.run(asyncio.wait_for(go(), 60))
    assert [e.type for e in events].count(EventType.STARTED) == 1
    assert [e.type for e in events if e.type in (EventType.COMPLETED, EventType.QUESTION, EventType.ERROR)] == [
        EventType.COMPLETED]
    usage = [round(e.data["cost_usd"], 6) for e in events if e.type is EventType.USAGE]
    assert usage == [FAKE_TURN_COST, FAKE_TURN_COST]
    texts = [e.data["text"] for e in events if e.type is EventType.MESSAGE]
    assert texts[0].startswith("The background task") and texts[-1] == "echo: two"


@pytest.mark.parametrize(("before", "after"), [("low", "max"), ("max", "low")])
def test_an_effort_change_to_or_from_max_restarts_with_the_flag(claude_log: ClaudeLog, tmp_path: Path, before: str,
                                                                after: str) -> None:
    """Claude Code 2.1.332 drops `apply_flag_settings {effortLevel: "max"}` (the effort falls back to the default;
    the fake does the same), so a change to or from `max` restarts the process with `--resume --effort <new>`."""
    adapter = claude_adapter("ok", tmp_path, effort=before)

    def change(a: ClaudeAdapter):
        a.effort = after
        return a.send_reply("two")

    _, second = run_turns(adapter, lambda a: a.start_task("one"), change)
    assert second[-1].type is EventType.COMPLETED
    sent = json.loads(second[-1].data["text"])
    assert sent["settings"]["effort"] == after
    old, new = claude_log.pids()
    assert _argv_value(claude_log.argv(new), "--effort") == after
    assert _argv_value(claude_log.argv(new), "--resume") == adapter.native_session_id
    assert not claude_log.controls("apply_flag_settings")


def test_a_stop_while_the_start_hangs_kills_it_and_ends_as_a_stop(claude_log: ClaudeLog, tmp_path: Path) -> None:
    """A process that never answers `initialize`: a stop kills it after the stop's grace and the turn ends as a stop
    (not an error, and not only when the orchestrator gives up); the message is never written."""
    adapter = claude_adapter("noinit", tmp_path)

    async def go() -> tuple[list[AgentEvent], float]:
        events: list[AgentEvent] = []

        async def drain() -> None:
            async for event in adapter.start_task("one"):
                events.append(event)

        task = asyncio.create_task(drain())
        try:
            await wait_for(claude_log.pids, what="the launch")
            began = asyncio.get_running_loop().time()
            await adapter.stop()
            await asyncio.wait_for(task, 10)
            return events, asyncio.get_running_loop().time() - began
        finally:
            await adapter.close()

    events, took = asyncio.run(asyncio.wait_for(go(), 30))
    assert [(e.type, e.data.get("stopped")) for e in events] == [(EventType.ERROR, True)]
    assert took < 8 and claude_log.user_texts() == []
    assert wait_dead(claude_log.pids(), 10) == []
