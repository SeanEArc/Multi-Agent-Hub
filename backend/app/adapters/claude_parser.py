"""Claude's stream-json output: `TurnParser` turns one turn's lines into the hub's shared `AgentEvent`s."""

import json
import re
from pathlib import Path
from typing import Any

from app.adapters.base import AgentEvent, EventType, _tokens
from app.adapters.claude_approvals import approval_card
from app.adapters.cli import NEEDS_INPUT_MARKER, split_plan
from app.adapters.diffs import claude_diffs
from app.files.mcp_images import keep_images, replace_images
from app.mcp_tools import claude_init_list
from app.skills import claude_capabilities

# Wording of subscription-limit errors is not verified; rate_limit_event "rejected" is the primary signal.
LIMIT_TEXT = re.compile(r"usage limit|limit reached|out of (extra )?usage", re.IGNORECASE)
# Not shown in the transcript: Claude loading a deferred tool's definition (an MCP tool's, before its first call) acts
# on nothing and needs no approval (revision 7 PR 3 probe).
HIDDEN_TOOLS = {"ToolSearch"}


class TurnParser:
    """Turns Claude stream-json lines into shared AgentEvents for one turn."""

    def __init__(self, save_session: bool = True, outputs: Path | None = None) -> None:
        # False for a one-off run that isn't saved: its session id must not become the stint's.
        self.save_session = save_session
        # The session's outputs folder: images MCP tools return are saved there (`app.files.mcp_images`).
        self.outputs = outputs
        self._tools: dict[str | None, str] = {}  # tool names by tool_use id
        self._hidden: set[str | None] = set()  # ids of HIDDEN_TOOLS calls, whose results aren't shown either
        self.finished = False
        self.failed = False  # the result was an error (an interrupted turn's is `error_during_execution`)
        self._open: dict[str, None] = {}  # tool cards with no result yet, in order
        self._limit_reported = False
        self._last_plan: list[dict[str, str]] | None = None

    def feed(self, line: bytes) -> list[AgentEvent]:
        text = line.decode("utf-8", "replace").strip()
        if not text:
            return []
        try:
            raw = json.loads(text)
        except json.JSONDecodeError:
            return [AgentEvent(EventType.ERROR, {"message": "Unparseable output line", "line": text[:2000]})]
        return self.take(raw) if isinstance(raw, dict) else []

    def take(self, raw: dict[str, Any]) -> list[AgentEvent]:
        """One parsed line's events, the first carrying the raw line."""
        events = self.parse(raw)
        if events:
            events[0].raw = raw
        for event in events:
            if event.type is EventType.TOOL_USE and event.data.get("tool_use_id"):
                self._open[event.data["tool_use_id"]] = None
            elif event.type is EventType.TOOL_RESULT:
                self._open.pop(event.data.get("tool_use_id"), None)  # type: ignore[arg-type]  # None finds nothing; a list or dict key would raise (see docs/TODO.md)
        return events

    def open_tools(self) -> list[str]:
        """Tool cards still without a result (a stopped turn closes them: `cli.closed_cards`)."""
        return list(self._open)

    def parse(self, raw: dict[str, Any]) -> list[AgentEvent]:
        match raw.get("type"), raw.get("subtype"):
            case "system", "init":
                return [
                    AgentEvent(
                        EventType.STARTED,
                        {
                            "session_id": raw.get("session_id") if self.save_session else None,
                            "model": raw.get("model"),
                            "permission_mode": raw.get("permissionMode"),
                            "cwd": raw.get("cwd"),
                            # What Claude can use this turn, for the `/` menu; the orchestrator takes it
                            # out before saving the event (the raw line keeps it).
                            "capabilities": claude_capabilities(raw),
                            # Its MCP servers and tools, for Settings' allow list (taken out before saving, too).
                            "mcp_tools": (
                                tools.model_dump(mode="json") if (tools := claude_init_list(raw)) is not None else None
                            ),
                        },
                    )
                ]
            case "system", "permission_denied":
                return [
                    AgentEvent(
                        EventType.PERMISSION_DENIED,
                        {
                            "tool_name": raw.get("tool_name"),
                            "tool_use_id": raw.get("tool_use_id"),
                            "reason": raw.get("decision_reason"),
                        },
                    )
                ]
            case "control_request", _ if (raw.get("request") or {}).get("subtype") == "can_use_tool":
                return [approval_card(raw["request"])]
            case "system", "compact_boundary":
                return [compacted_notice(raw.get("compact_metadata") or {})]
            case "assistant", _:
                return self._assistant(raw)
            case "user", _:
                return self._tool_results(raw)
            case "rate_limit_event", _:
                return self._rate_limit(raw)
            case "result", _:
                return self._result(raw)
        # thinking_tokens, hook events and anything new are not shown in the UI.
        return []

    def _assistant(self, raw: dict[str, Any]) -> list[AgentEvent]:
        parent = raw.get("parent_tool_use_id")
        events = []
        for block in _content_blocks(raw):
            if block.get("type") == "text":
                text, plan = split_plan(block.get("text", "").replace(NEEDS_INPUT_MARKER, "").rstrip())
                if text:
                    events.append(AgentEvent(EventType.MESSAGE, {"text": text, "parent_tool_use_id": parent}))
                # The main agent's checklist under PLAN_MARKER, only when it changed.
                if plan and parent is None and plan != self._last_plan:
                    self._last_plan = plan
                    events.append(AgentEvent(EventType.PLAN, {"items": plan}))
            elif block.get("type") == "tool_use" and block.get("name") == "TodoWrite" and parent is None:
                # The to-do list, when the CLI offers it (2.1.310 headless doesn't): a plan event, not a tool row.
                todos = (block.get("input") or {}).get("todos") or []
                items = [{"text": t.get("content") or "", "status": t.get("status") or "pending"} for t in todos]
                events.append(AgentEvent(EventType.PLAN, {"items": items}))
            elif block.get("type") == "tool_use" and block.get("name") in HIDDEN_TOOLS:
                self._hidden.add(block.get("id"))
            elif block.get("type") == "tool_use":
                self._tools[block.get("id")] = block.get("name") or ""
                events.append(
                    AgentEvent(
                        EventType.TOOL_USE,
                        {
                            "tool_use_id": block.get("id"),
                            "name": block.get("name"),
                            "input": block.get("input", {}),
                            "parent_tool_use_id": parent,
                        },
                    )
                )
        return events

    def _tool_results(self, raw: dict[str, Any]) -> list[AgentEvent]:
        blocks = [
            block
            for block in _content_blocks(raw)
            if block.get("type") == "tool_result" and block.get("tool_use_id") not in self._hidden
        ]
        events, mcp = [], []
        for block in blocks:
            tool = self._tools.get(block.get("tool_use_id") or "", "")
            events.append(
                AgentEvent(
                    EventType.TOOL_RESULT,
                    {
                        "tool_use_id": block.get("tool_use_id"),
                        "is_error": bool(block.get("is_error")),
                        "content": _text_of(block.get("content")),
                        "parent_tool_use_id": raw.get("parent_tool_use_id"),
                    },
                )
            )
            if tool.startswith("mcp__"):
                mcp.append((events[-1], block, tool.split("__")[-1]))
        if mcp:
            outputs = self.outputs

            def save() -> None:
                """The MCP results' images to the outputs folder (run off the event loop: `prepared`); their base64
                leaves the line for notes, in the tool_result blocks and in `tool_use_result` (the line's copy of its
                results, given every note in order)."""
                every: list[str] = []
                for event, block, tool in mcp:
                    notes = keep_images(block.get("content"), tool, outputs)
                    if notes:
                        event.data["content"] = "\n".join(part for part in (event.data["content"], *notes) if part)
                    every += notes
                if every:
                    replace_images(raw.get("tool_use_result"), every)

            events[0].prepare = save
        # `tool_use_result` describes the message's one tool result; an edit's has the structured patch.
        if len(events) == 1 and (diffs := claude_diffs(raw.get("tool_use_result"))):
            events[0].data["diffs"] = diffs
        return events

    def _rate_limit(self, raw: dict[str, Any]) -> list[AgentEvent]:
        info = raw.get("rate_limit_info") or {}
        data = {
            "status": info.get("status"),
            "rate_limit_type": info.get("rateLimitType"),
            "resets_at": info.get("resetsAt"),
            "windows": info.get("unifiedWindows"),
        }
        if info.get("status") == "rejected":
            self._limit_reported = True
            return [AgentEvent(EventType.LIMIT_REACHED, data)]
        return [AgentEvent(EventType.RATE_LIMIT, data)]

    def _result(self, raw: dict[str, Any]) -> list[AgentEvent]:
        self.finished = True
        self.failed = bool(raw.get("is_error")) or raw.get("subtype") != "success"
        text = raw.get("result") or ""
        events = [
            AgentEvent(
                EventType.USAGE,
                {
                    "cost_usd": raw.get("total_cost_usd"),
                    "num_turns": raw.get("num_turns"),
                    "duration_ms": raw.get("duration_ms"),
                    "usage": raw.get("usage"),
                },
            )
        ]

        if raw.get("is_error") or raw.get("subtype") != "success":
            if self._limit_reported:
                return events
            if LIMIT_TEXT.search(text):
                events.append(AgentEvent(EventType.LIMIT_REACHED, {"message": text}))
            else:
                events.append(
                    AgentEvent(
                        EventType.ERROR,
                        {"subtype": raw.get("subtype"), "message": text, "errors": raw.get("errors")},
                    )
                )
        elif (text := split_plan(text)[0]).rstrip().endswith(NEEDS_INPUT_MARKER):
            events.append(AgentEvent(EventType.QUESTION, {"text": text.replace(NEEDS_INPUT_MARKER, "").rstrip()}))
        else:
            events.append(
                AgentEvent(
                    EventType.COMPLETED,
                    {"text": text, "permission_denials": len(raw.get("permission_denials") or [])},
                )
            )
        return events


def compacted_notice(meta: dict[str, Any]) -> AgentEvent:
    """A `NOTICE` for a compaction: `/compact` (trigger manual) or Claude's own when the context fills (auto)."""
    trigger = meta.get("trigger") or "manual"
    before, after = meta.get("pre_tokens"), meta.get("post_tokens")
    message = "Conversation compacted" if trigger == "manual" else "Claude compacted the conversation on its own"
    if isinstance(before, int) and isinstance(after, int):
        message += f" · {_tokens(before)} → {_tokens(after)} tokens"
    return AgentEvent(
        EventType.NOTICE,
        {"message": message, "reason": "compacted", "trigger": trigger, "pre_tokens": before, "post_tokens": after},
    )


def _content_blocks(raw: dict[str, Any]) -> list[dict[str, Any]]:
    message = raw.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    return [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []


def _text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    return ""
