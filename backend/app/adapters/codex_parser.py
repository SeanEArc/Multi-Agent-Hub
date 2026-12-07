"""Codex's app-server notifications: `TurnParser` turns one turn's into the hub's shared `AgentEvent`s; also the
rate-limit and usage-limit helpers Codex's commands share."""

import json
import time
from pathlib import Path
from typing import Any

from app.adapters.base import AgentEvent, EventType
from app.adapters.cli import NEEDS_INPUT_MARKER, PLAN_MARKER, closed_cards, split_plan
from app.adapters.codex_approvals import _unwrap_shell, approval_card
from app.adapters.diffs import file_diff, hunks
from app.files.mcp_images import keep_images

TOOL_NAMES = {
    "commandExecution": "Shell",
    "fileChange": "Edit",
    "webSearch": "WebSearch",
    "imageGeneration": "GenerateImage",
}
TOOL_ITEMS = {*TOOL_NAMES, "mcpToolCall"}
PLAN_STATUS = {"inProgress": "in_progress", "completed": "completed", "pending": "pending"}
# Usage windows by length in minutes, named like Claude's so the UI meter labels them.
WINDOW_NAMES = {300: "five_hour", 10080: "seven_day"}
USAGE_LIMIT = "usageLimitExceeded"


def is_usage_limit(error: dict[str, Any] | None) -> bool:
    """Whether a `TurnError` is the plan's usage limit (by its code, never its text)."""
    return isinstance(error, dict) and error.get("codexErrorInfo") == USAGE_LIMIT


def limit_reached(snapshot: dict[str, Any]) -> bool:
    """Whether an `account/rateLimits/updated` snapshot says the plan's limit is reached."""
    return bool(snapshot.get("rateLimitReachedType"))


def turn_failure(error: dict[str, Any], fallback: str, reached: bool = False) -> AgentEvent:
    """A failed turn's (or command turn's) event: LIMIT_REACHED for the plan's usage limit, known by the error's code
    or a snapshot that said the limit is `reached` during the turn, never by the text; else ERROR. A short-term
    `rateLimitExceeded` is an ERROR: it isn't the plan's window, and handing off would burn the chain."""
    message = error.get("message") or fallback
    limit = is_usage_limit(error) or reached
    return AgentEvent(EventType.LIMIT_REACHED if limit else EventType.ERROR, {"message": message})


def rate_limit_event(snapshot: dict[str, Any]) -> AgentEvent:
    """The app server's rate-limit snapshot as the same RATE_LIMIT shape the Claude adapter emits. Nothing about
    the account is kept (`raw` stays empty)."""
    windows = {}
    for key in ("primary", "secondary"):
        window = snapshot.get(key)
        if isinstance(window, dict) and isinstance(window.get("usedPercent"), int | float):
            minutes = window.get("windowDurationMins")
            windows[WINDOW_NAMES.get(minutes, f"{minutes}m")] = {  # type: ignore[arg-type]  # None finds nothing; a list or dict key would raise (see docs/TODO.md)
                "utilization": window["usedPercent"] / 100,
                "resets_at": window.get("resetsAt"),
            }
    reached = snapshot.get("rateLimitReachedType")
    return AgentEvent(
        EventType.RATE_LIMIT,
        {
            "status": "rejected" if reached else "allowed",
            "rate_limit_type": reached,
            "resets_at": (snapshot.get("primary") or {}).get("resetsAt"),
            "windows": windows,
            "plan_type": snapshot.get("planType"),
        },
    )


class TurnParser:
    """Turns one app-server turn's notifications into shared AgentEvents (other threads' and turns' are skipped)."""

    def __init__(self, thread: str, turn: str, images_dir: Path | None = None, outputs: Path | None = None) -> None:
        self.thread, self.turn = thread, turn
        self.images_dir = images_dir  # a generated image's file is passed on only from inside this folder
        self.outputs = outputs  # images MCP tools return are saved here (`app.files.mcp_images`)
        self.finished = False
        self.status: str | None = None
        self.tokens: dict[str, int] = {}  # the sum of this turn's model calls' `last` usage
        self._open: dict[str, dict[str, Any]] = {}  # tool items started and not completed
        self._failure_reported = False
        self._retry_noted = False  # one notice per turn for Codex's own retries
        self._limit_reached = False  # the latest rate-limit snapshot says the plan's limit is reached
        self._last_limits: dict[str, Any] | None = None
        self._last_message = ""
        self._last_plan: list[dict[str, str]] | None = None
        self._began = time.monotonic()
        # Auto: actions Codex's reviewer refused this turn, and whether one of its reviews timed out.
        self.refused = 0
        self._review_timed_out = False

    @property
    def open_commands(self) -> bool:
        return any(item.get("type") == "commandExecution" for item in self._open.values())

    def parse(self, message: dict[str, Any]) -> list[AgentEvent]:
        method, params = message.get("method"), message.get("params") or {}
        if "id" in message:  # an approval request passed on by the server: shown whatever turn it names
            # The item it is about: by id, or for an MCP elicitation (which names none) the server's latest open call.
            item = self._open.get(params.get("itemId") or "") or next(
                (
                    i
                    for i in reversed(self._open.values())
                    if i.get("type") == "mcpToolCall" and i.get("server") == params.get("serverName")
                ),
                None,
            )
            event = approval_card(method or "", params, item)
            event.raw = message
            return [event]
        if params.get("threadId") not in (None, self.thread) or params.get("turnId") not in (None, self.turn):
            return []
        events = self._events(method, params)
        if events and events[0].type is not EventType.RATE_LIMIT:
            events[0].raw = _without_image_data(message)
        return events

    def _events(self, method: str | None, params: dict[str, Any]) -> list[AgentEvent]:
        match method:
            case "item/started":
                return self._item_started(params.get("item") or {})
            case "item/completed":
                return self._item_completed(params.get("item") or {})
            case "turn/plan/updated":
                return self._plan_updated(params)
            case "thread/tokenUsage/updated":
                self._add_tokens(params)
            case "account/rateLimits/updated":
                return self._limits(params.get("rateLimits") or {})
            case "model/rerouted" if params.get("toModel"):
                return [AgentEvent(EventType.MODEL, {"model": params["toModel"]})]
            case "error":
                return self._error(params)
            case "turn/completed":
                return self._turn_completed(params.get("turn") or {})
            case "item/autoApprovalReview/completed":
                return [self._review(params)]
        # turn/started, deltas, thread/started and anything new are not shown in the UI.
        return []

    def _plan_updated(self, params: dict[str, Any]) -> list[AgentEvent]:
        """`turn/plan/updated`: Codex's plan steps as a plan event, when the plan changed."""
        steps = params.get("plan") or []
        return self._plan_event(
            [{"text": s.get("step") or "", "status": PLAN_STATUS.get(s.get("status"), "pending")} for s in steps]
        )

    def _add_tokens(self, params: dict[str, Any]) -> None:
        """`thread/tokenUsage/updated`: one model call's `last` usage, added to the turn's tokens."""
        last = (params.get("tokenUsage") or {}).get("last") or {}
        for key, value in last.items():
            if isinstance(value, int):
                self.tokens[key] = self.tokens.get(key, 0) + value

    def _error(self, params: dict[str, Any]) -> list[AgentEvent]:
        """An `error` notification: one notice per turn for a retry (the turn goes on), else the turn's failure."""
        error = params.get("error") or {}
        if params.get("willRetry"):
            # Codex retries on its own (up to 5 times per attempt, seen without a login); the turn goes on.
            if self._retry_noted:
                return []
            self._retry_noted = True
            return [
                AgentEvent(
                    EventType.NOTICE,
                    {"message": f"Codex is retrying: {error.get('message')}", "reason": "retrying"},
                )
            ]
        return self._failure(error)

    def _item_started(self, item: dict[str, Any]) -> list[AgentEvent]:
        if item.get("type") not in TOOL_ITEMS:
            return []
        self._open[item.get("id", "")] = item
        return [self._tool_use(item)]

    def _item_completed(self, item: dict[str, Any]) -> list[AgentEvent]:
        match item.get("type"):
            case "agentMessage":
                # Commentary mid-turn and the final answer alike; the markers belong on the final answer.
                self._last_message = item.get("text") or ""
                text, plan = split_plan(self._last_message.replace(NEEDS_INPUT_MARKER, "").rstrip())
                events = [AgentEvent(EventType.MESSAGE, {"text": text, "parent_tool_use_id": None})] if text else []
                return [*events, *self._plan_event(plan)] if plan else events
            case "plan":
                plan = split_plan(f"{PLAN_MARKER}\n{item.get('text') or ''}")[1]
                return self._plan_event(plan) if plan else []
            case "contextCompaction":
                return [
                    AgentEvent(
                        EventType.NOTICE,
                        {
                            "message": "Codex compacted the conversation on its own",
                            "reason": "compacted",
                            "trigger": "auto",
                            "pre_tokens": None,
                            "post_tokens": None,
                        },
                    )
                ]
            case kind if kind in TOOL_ITEMS:
                # Quick items can arrive completed without a started event.
                events = [] if self._open.pop(item.get("id", ""), None) else [self._tool_use(item)]
                return [*events, self._tool_result(item)]
        # userMessage (the user's own input echoed back) and reasoning are not shown, like Claude's thinking.
        return []

    def _review(self, params: dict[str, Any]) -> AgentEvent:
        """Codex's reviewer decided an escalation (Auto): a note, no card. Anything but `approved` is a refusal."""
        review = params.get("review") or {}
        action = params.get("action") or {}
        approved = review.get("status") == "approved"
        self.refused += not approved
        self._review_timed_out = self._review_timed_out or review.get("status") == "timedOut"
        command = action.get("command")
        return AgentEvent(
            EventType.APPROVAL_RESOLVED,
            {
                "approval_id": params.get("reviewId"),
                "decision": "allow" if approved else "deny",
                "by": "reviewer",
                "status": review.get("status"),
                "risk": review.get("riskLevel"),
                "authorization": review.get("userAuthorization"),
                "rationale": review.get("rationale"),
                "command": _unwrap_shell(command) if isinstance(command, str) else command,
            },
        )

    def reviewer_pause(self) -> AgentEvent:
        """How a turn ends when Codex's reviewer stopped it (repeated denials) or a review timed out."""
        actions = "action" if self.refused == 1 else "actions"
        return AgentEvent(
            EventType.QUESTION,
            {
                "text": f"Paused: Codex's reviewer refused {self.refused} {actions}. Change the level or send a message "
                "to continue.",
                "paused": True,
            },
        )

    def _plan_event(self, items: list[dict[str, str]]) -> list[AgentEvent]:
        """A plan event, from Codex's plan or a message's checklist, only when the plan changed."""
        if items == self._last_plan:
            return []
        self._last_plan = items
        return [AgentEvent(EventType.PLAN, {"items": items})]

    def _limits(self, snapshot: dict[str, Any]) -> list[AgentEvent]:
        self._limit_reached = limit_reached(snapshot)
        if snapshot == self._last_limits:
            return []
        self._last_limits = snapshot
        return [rate_limit_event(snapshot)]

    def _tool_use(self, item: dict[str, Any]) -> AgentEvent:
        kind = item.get("type")
        if kind == "commandExecution":
            tool_input: dict[str, Any] = {"command": _unwrap_shell(item.get("command") or "")}
        elif kind == "fileChange":
            changes = [{"path": c.get("path", ""), "kind": _change_kind(c)} for c in item.get("changes") or []]
            tool_input = {"path": ", ".join(c["path"] for c in changes), "changes": changes}
        elif kind == "webSearch":
            tool_input = {"query": item.get("query")}
        elif kind == "imageGeneration":
            tool_input = {}  # the prompt Codex used arrives with the result (`revisedPrompt`)
        else:
            tool_input = item.get("arguments") or {}
        name = TOOL_NAMES.get(kind) or f"mcp__{item.get('server')}__{item.get('tool')}"  # type: ignore[arg-type]  # None finds nothing; a list or dict key would raise (see docs/TODO.md)
        return AgentEvent(
            EventType.TOOL_USE,
            {"tool_use_id": item.get("id"), "name": name, "input": tool_input, "parent_tool_use_id": None},
        )

    def _tool_result(self, item: dict[str, Any]) -> AgentEvent:
        kind = item.get("type")
        failed = item.get("status") in ("failed", "declined")
        extra: dict[str, Any] = {}
        if kind == "commandExecution":
            failed = failed or item.get("exitCode") not in (0, None)
            content = item.get("aggregatedOutput") or ""
            extra["exit_code"] = item.get("exitCode")
        elif kind == "fileChange":
            changes = item.get("changes") or []
            content = "\n".join(f"{_change_kind(c)}: {c.get('path')}" for c in changes)
            extra["diffs"] = [_diff(c) for c in changes if isinstance(c.get("path"), str)]
        elif kind == "mcpToolCall":
            failed = failed or bool(item.get("error"))
            if isinstance(item.get("result"), dict) and not item.get("error"):
                # Its images go to the outputs folder (off the event loop: `prepared`); their base64 leaves the item,
                # and so the raw, for a note, and only then is the content written.
                event = AgentEvent(
                    EventType.TOOL_RESULT,
                    {"tool_use_id": item.get("id"), "is_error": failed, "content": "", "parent_tool_use_id": None},
                )

                def save() -> None:
                    keep_images(item["result"].get("content"), str(item.get("tool") or ""), self.outputs)
                    event.data["content"] = json.dumps(item["result"], ensure_ascii=False)

                event.prepare = save
                return event
            content = json.dumps(item.get("error") or item.get("result"), ensure_ascii=False)
        elif kind == "imageGeneration":
            failed, content, extra["image"] = self._image(item)
        else:
            content = ""
        return AgentEvent(
            EventType.TOOL_RESULT,
            {
                "tool_use_id": item.get("id"),
                "is_error": failed,
                "content": content,
                "parent_tool_use_id": None,
                **extra,
            },
        )

    def _image(self, item: dict[str, Any]) -> tuple[bool, str, dict[str, Any]]:
        """A finished `imageGeneration` item: (failed, the result text, the result's `image`). `image.source` is the
        file the orchestrator copies into the session; it is set only for a file inside Codex's images folder."""
        image: dict[str, Any] = {
            "revised_prompt": item.get("revisedPrompt"),
            "transparent": item.get("transparentBackground"),
        }
        failure, saved = item.get("failure"), item.get("savedPath")
        if isinstance(failure, dict):
            image["failure"] = "usage_limit" if failure.get("type") == USAGE_LIMIT else str(failure.get("type"))
            image["resets_at"] = failure.get("resetsAt")
            if image["failure"] == "usage_limit":
                return True, "Codex's image generation limit is reached", image
            return True, f"Codex couldn't make the image ({image['failure']})", image
        if item.get("status") != "completed" or not isinstance(saved, str) or not saved:
            return True, f"Codex couldn't make the image ({item.get('status') or 'no file'})", image
        if not self._in_images_dir(Path(saved)):
            return True, "Codex saved the image outside its images folder, so the hub didn't copy it", image
        image["source"] = saved
        return False, item.get("revisedPrompt") or "", image

    def _in_images_dir(self, path: Path) -> bool:
        if self.images_dir is None:
            return False
        try:
            return path.resolve().is_relative_to(self.images_dir.resolve()) and path.is_file()
        except OSError:
            return False

    def close_open(self) -> list[AgentEvent]:
        """Tool cards the turn left open (an interrupted command or image gets no `item/completed`), closed as
        errors marked `stopped`."""
        events = closed_cards(list(self._open))
        self._open.clear()
        return events

    def usage_event(self) -> AgentEvent:
        """This turn's own tokens (not a running total: `total` restarts with each server)."""
        usage = {
            "input_tokens": self.tokens.get("inputTokens", 0),
            "cached_input_tokens": self.tokens.get("cachedInputTokens", 0),
            "output_tokens": self.tokens.get("outputTokens", 0),
            "reasoning_output_tokens": self.tokens.get("reasoningOutputTokens", 0),
        }
        return AgentEvent(
            EventType.USAGE,
            {"usage": usage, "cumulative": False, "duration_ms": round((time.monotonic() - self._began) * 1000)},
        )

    def _turn_completed(self, turn: dict[str, Any]) -> list[AgentEvent]:
        if turn.get("id") not in (None, self.turn):
            return []
        self.finished, self.status = True, turn.get("status")
        if self.status == "interrupted":
            return []  # the adapter ends it (TurnParser.close_open, then a stop)
        if self.status == "failed":
            usage = [self.usage_event()] if self.tokens else []
            return [*self.close_open(), *usage, *self._failure(turn.get("error") or {"message": "The turn failed"})]
        text = split_plan(self._last_message)[0]
        if self._review_timed_out:
            end = self.reviewer_pause()
        elif text.rstrip().endswith(NEEDS_INPUT_MARKER):
            end = AgentEvent(EventType.QUESTION, {"text": text.replace(NEEDS_INPUT_MARKER, "").rstrip()})
        else:
            end = AgentEvent(EventType.COMPLETED, {"text": text})
        return [*self.close_open(), self.usage_event(), end]

    def _failure(self, error: dict[str, Any]) -> list[AgentEvent]:
        # The same failure arrives as an `error` notification and again as `turn.error`.
        if self._failure_reported:
            return []
        self._failure_reported = True
        return [turn_failure(error, "Codex reported an error", self._limit_reached)]


def _without_image_data(message: dict[str, Any]) -> dict[str, Any]:
    """The message as stored in an event's `raw`: a generated image's base64 `result` (the whole picture) is cut, since
    the hub keeps the file itself."""
    item = (message.get("params") or {}).get("item")
    if not isinstance(item, dict) or item.get("type") != "imageGeneration" or not item.get("result"):
        return message
    result = item["result"]
    kept = f"<{len(result)} base64 characters, not kept>" if isinstance(result, str) else "<not kept>"
    return {**message, "params": {**message["params"], "item": {**item, "result": kept}}}


def _change_kind(change: dict[str, Any]) -> str:
    kind = change.get("kind")
    kind = kind.get("type") if isinstance(kind, dict) else kind
    return kind if kind in ("add", "update", "delete") else "update"


def _diff(change: dict[str, Any]) -> dict[str, Any]:
    """A change's own diff in the hub's shape: Codex gives an update as a hunk, an add as the new content."""
    kind, diff = _change_kind(change), change.get("diff")
    if not isinstance(diff, str):
        return file_diff(change["path"], kind, None)
    if not diff.startswith("@@"):
        if kind == "add":
            diff = hunks("", diff)
        elif kind == "delete":
            diff = hunks(diff, "")
    return file_diff(change["path"], kind, diff.rstrip("\n"))
