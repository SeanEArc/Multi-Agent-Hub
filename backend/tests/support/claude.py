"""Revision 11 part B: what fake Claude received (its `FAKE_CLAUDE_LOG` record) and a `ClaudeAdapter` on the fake. The
`claude_log` fixture that turns the record on is in conftest.py. Process checks (`alive`, `wait_dead`) and running
several turns in one event loop (`run_turns`, `collect_turn`) are shared with Codex in `support.codex`."""

import asyncio
import json
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from app.adapters.base import AgentEvent, EventType
from app.adapters.claude import ClaudeAdapter

from support.codex import wait_for
from support.paths import FAKE_CLAUDE
from support.sessions import wait_until_idle

LOG_ENV = "FAKE_CLAUDE_LOG"

# What fake Claude adds to `total_cost_usd` for each turn, and the tokens of each turn's `usage`.
FAKE_TURN_COST = 0.001
FAKE_TURN_TOKENS = 3 + 1000 + 9000 + 20


class ClaudeLog:
    """The JSONL record fake Claude appends to: one entry per launch, line in or out, child process and exit."""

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

    def argv(self, pid: int) -> list[str]:
        return next(e["argv"] for e in self.launches() if e["pid"] == pid)

    def session_pids(self) -> list[int]:
        """Launches of the session's own process (not summaries or one-off commands: no --no-session-persistence)."""
        return [e["pid"] for e in self.launches() if "--no-session-persistence" not in e["argv"]]

    def children(self) -> list[int]:
        """The processes the fake started as running commands (background ones too)."""
        return [e["child_pid"] for e in self.entries() if e["kind"] == "child"]

    def received(self, pid: int | None = None) -> list[dict[str, Any]]:
        """Every line the hub wrote to stdin, in order (images without their data)."""
        return [e["msg"] for e in self.entries() if e["kind"] == "recv" and (pid is None or e["pid"] == pid)]

    def user_texts(self, pid: int | None = None) -> list[str]:
        """The text of each user line the hub sent, in order."""
        texts = []
        for msg in self.received(pid):
            if msg.get("type") == "user":
                content = msg["message"]["content"]
                content = [{"type": "text", "text": content}] if isinstance(content, str) else content
                texts.append("\n".join(b.get("text", "") for b in content if b.get("type") == "text"))
        return texts

    def controls(self, subtype: str | None = None, pid: int | None = None) -> list[dict[str, Any]]:
        """The `request` of each control request the hub sent, optionally of one subtype."""
        return [
            m["request"]
            for m in self.received(pid)
            if m.get("type") == "control_request"
            and (subtype is None or (m.get("request") or {}).get("subtype") == subtype)
        ]

    def kinds(self, pid: int) -> list[str]:
        """What the hub sent one process, in order: "user" or the control request's subtype."""
        return [
            "user" if m.get("type") == "user" else (m.get("request") or {}).get("subtype", m.get("type"))
            for m in self.received(pid)
            if m.get("type") in ("user", "control_request")
        ]

    def exits(self, pid: int) -> list[int]:
        """Exit codes the fake logged itself (none when it was killed)."""
        return [e["code"] for e in self.entries() if e["kind"] == "exit" and e["pid"] == pid]

    def violations(self) -> list[str]:
        """What the fake refused in the hub's answers to its approval requests (revision 7; it exits 7 on one)."""
        return [e["error"] for e in self.entries() if e["kind"] == "violation"]

    def can_use_tool(self) -> list[dict[str, Any]]:
        """Every `can_use_tool` control request the fake sent, as the whole line {type, request_id, request}."""
        return [
            e["msg"]
            for e in self.entries()
            if e["kind"] == "send"
            and e["msg"].get("type") == "control_request"
            and (e["msg"].get("request") or {}).get("subtype") == "can_use_tool"
        ]

    def answers(self) -> list[dict[str, Any]]:
        """Every `control_response` line the hub wrote, whole, in order."""
        return [m for m in self.received() if m.get("type") == "control_response"]

    def overlaps(self) -> int:
        """User lines that arrived while a turn was running (the hub must never send one)."""
        return sum(1 for e in self.entries() if e["kind"] == "overlap")


def claude_adapter(mode: str, cwd: Path, **kwargs: Any) -> ClaudeAdapter:
    """A ClaudeAdapter on fake Claude in `mode`. Seam (revision 11 part B): `idle_timeout` (seconds between turns
    before the process is closed; 0 or less never) and `background_wait` (seconds after the last turn ended that a
    running background task may keep the process open), passed through as keyword arguments, like
    `CodexAdapter(idle_timeout=...)`."""
    return ClaudeAdapter(cwd, command=[sys.executable, str(FAKE_CLAUDE), mode], **kwargs)


def echo(events: list[AgentEvent]) -> dict[str, Any]:
    """The JSON fake Claude echoed as the turn's result (the last COMPLETED/QUESTION event's text)."""
    for event in reversed(events):
        if event.type in (EventType.COMPLETED, EventType.QUESTION):
            text = (event.data.get("text") or "").replace("[[NEEDS_INPUT]]", "").strip()
            try:
                data = json.loads(text)
            except ValueError:
                continue
            if isinstance(data, dict) and "args" in data:
                return data
    raise AssertionError(f"no echo from fake Claude in {[(e.type, e.data) for e in events]}")


def run(coro: Any, timeout: float = 90) -> Any:
    return asyncio.run(asyncio.wait_for(coro, timeout))


def background(events: AsyncIterator[AgentEvent]) -> tuple["asyncio.Task[None]", list[AgentEvent]]:
    """Run a turn in the background, collecting its events as they come."""
    into: list[AgentEvent] = []

    async def drain() -> None:
        async for event in events:
            into.append(event)

    return asyncio.create_task(drain()), into


def value(argv: list[str], name: str) -> str | None:
    return argv[argv.index(name) + 1] if name in argv else None


def terminal(events: list[AgentEvent]) -> AgentEvent:
    return events[-1]


def started(events: list[AgentEvent]) -> list[AgentEvent]:
    return [e for e in events if e.type is EventType.STARTED]


def make_plugin(folder: Path, *skills: str) -> Path:
    """A plugin folder (the shape of the hub's `views/claude`) with a skill for each name."""
    (folder / ".claude-plugin").mkdir(parents=True, exist_ok=True)
    (folder / ".claude-plugin" / "plugin.json").write_text('{"name": "multi-agent-hub"}', encoding="utf-8")
    for name in skills:
        (folder / "skills" / name).mkdir(parents=True, exist_ok=True)
        (folder / "skills" / name / "SKILL.md").write_text(f"---\nname: {name}\n---\n", encoding="utf-8")
    return folder


def send(client: Any, session_id: str, text: str) -> dict:
    """A message through the API, waited for until the session rests."""
    response = client.post(f"/api/sessions/{session_id}/messages", json={"text": text})
    assert response.status_code == 202, response.text
    return wait_until_idle(client, session_id)


async def until_command_runs(events: list[AgentEvent], log: ClaudeLog) -> None:
    """Until the turn shows its running command's card and the fake has started the command's process."""
    await wait_for(lambda: any(e.type is EventType.TOOL_USE for e in events), what="the command's card")
    await wait_for(log.children, what="the command's process")


def claude_session_argv(claude_log: ClaudeLog) -> list[str]:
    """The command line of the last fake Claude launched for a session (not a one-off or refresh process)."""
    pids = claude_log.session_pids()
    assert pids, "fake Claude was never launched for a session"
    return claude_log.argv(pids[-1])
