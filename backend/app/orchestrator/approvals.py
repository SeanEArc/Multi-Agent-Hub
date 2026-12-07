"""Approval requests during a turn (revision 7): holding each until the user answers, timing out, pausing, denying."""

import asyncio
import contextlib
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sqlmodel import Session

from app.adapters.base import AgentEvent, Decision, EventType
from app.config import get_settings
from app.models import SessionEvent, SessionStatus, Stint
from app.orchestrator.common import _events

if TYPE_CHECKING:
    from app.orchestrator.base import OrchestratorBase
else:
    OrchestratorBase = object


class ApprovalNotFound(LookupError):
    """No approval request with this id was ever made in this session."""


class ApprovalNotPending(RuntimeError):
    """The approval request was already answered, timed out, or its turn ended."""


@dataclass
class _Approval:
    """An approval request waiting for the user's answer."""

    card: dict[str, Any]  # the APPROVAL_REQUEST's data
    stint: Stint
    timer: asyncio.Task[None] | None  # pauses the session when the request waits too long


class _Approvals(OrchestratorBase):
    """The orchestrator's approval handling (a mixin of `Orchestrator`)."""

    async def answer_approval(self, session_id: str, approval_id: str, decision: Decision) -> None:
        """Send the user's answer to a pending approval request of the session's running turn. Only this (the user's
        API call), a timeout or a stop answers one; never anything from an agent's output.

        ApprovalNotFound for an id this session never had, ApprovalNotPending for one no longer waiting, ValueError for
        a decision the request doesn't offer."""
        pending = self._approvals.get(session_id, {})
        approval = pending.get(approval_id)
        if approval is None:
            with Session(self._engine) as db:
                known = any(card.get("approval_id") == approval_id for card in _cards(_events(db, session_id)))
            raise (
                ApprovalNotPending("This request is no longer waiting for an answer")
                if known
                else ApprovalNotFound(approval_id)
            )
        if decision not in approval.card.get("choices", ()):
            raise ValueError(f"This request can't be answered {decision}")
        del pending[approval_id]
        _cancel(approval.timer)
        try:
            await self._adapters[session_id].answer_approval(approval_id, decision)
        except KeyError, OSError, RuntimeError:
            self._resolved(session_id, approval.stint, approval_id, "deny", "stop")
            if not pending and session_id in self._tasks:  # nothing else waits: the turn is just running
                self._set_status(session_id, SessionStatus.WORKING)
            raise ApprovalNotPending("The agent is no longer waiting for this answer") from None
        self._resolved(session_id, approval.stint, approval_id, decision, "user")
        if not pending and session_id in self._tasks:
            self._set_status(session_id, SessionStatus.WORKING)

    def _hold(self, session_id: str, stint: Stint, card: dict[str, Any]) -> None:
        """An approval request arrived: wait for the user's answer, at most HUB_APPROVAL_TIMEOUT (0: forever), each
        request on its own clock."""
        timeout = get_settings().approval_timeout
        approval_id = card["approval_id"]
        timer = asyncio.create_task(self._expire(session_id, approval_id, timeout)) if timeout > 0 else None
        self._approvals.setdefault(session_id, {})[approval_id] = _Approval(card, stint, timer)
        self._set_status(session_id, SessionStatus.WAITING_FOR_APPROVAL)

    async def _expire(self, session_id: str, approval_id: str, timeout: float) -> None:
        await asyncio.sleep(timeout)
        await self._pause(session_id, approval_id)

    async def _pause(self, session_id: str, first: str | None = None) -> None:
        """Pause the turn: deny every pending request (`by: timeout`), interrupt the turn as Stop does, and end it with
        a question saying what was waiting (`_consume`). Any message continues the session."""
        pending = self._take_approvals(session_id)
        if not pending:
            return
        card = (pending.get(first) or next(iter(pending.values()))).card  # type: ignore[arg-type]  # None finds nothing; a list or dict key would raise (see docs/TODO.md)
        # Before the answers: the turn may end as soon as the agent has them.
        self._paused[session_id] = _pause_question(card).data["text"]
        await self._deny(session_id, pending, "timeout")
        adapter = self._adapters.get(session_id)
        if adapter is not None:
            await adapter.stop()

    def _take_approvals(self, session_id: str) -> dict[str, _Approval]:
        """The session's pending requests, no longer pending, their clocks stopped (but not the one running this)."""
        pending = self._approvals.pop(session_id, {})
        for approval in pending.values():
            if approval.timer is not asyncio.current_task():
                _cancel(approval.timer)
        return pending

    async def _deny(self, session_id: str, pending: dict[str, _Approval], by: str) -> None:
        adapter = self._adapters.get(session_id)
        for approval_id, approval in pending.items():
            if adapter is not None:
                with contextlib.suppress(KeyError, OSError, RuntimeError):  # the agent may be gone already
                    await adapter.answer_approval(approval_id, "deny")
            self._resolved(session_id, approval.stint, approval_id, "deny", by)

    def _resolved(self, session_id: str, stint: Stint, approval_id: str, decision: str, by: str) -> None:
        self._save_event(
            session_id,
            stint,
            AgentEvent(EventType.APPROVAL_RESOLVED, {"approval_id": approval_id, "decision": decision, "by": by}),
        )


def _cancel(timer: asyncio.Task[None] | None) -> None:
    if timer is not None and not timer.done():
        timer.cancel()


def _pause_question(card: dict[str, Any]) -> AgentEvent:
    """The question a paused turn ends with: what was waiting, from the first request's card."""
    agent = str(card.get("agent") or "the agent").title()
    title = card.get("title") or "do something that needs approval"
    return AgentEvent(
        EventType.QUESTION,
        {
            "text": f"Paused: {agent} asked to {title[:1].lower()}{title[1:]}. Send a message to continue.",
            "paused": True,
        },
    )


def _cards(events: Sequence[SessionEvent]) -> list[dict[str, Any]]:
    return [e.payload for e in events if e.type == EventType.APPROVAL_REQUEST]


def _unanswered(events: Sequence[SessionEvent]) -> list[dict[str, Any]]:
    """Approval requests with no APPROVAL_RESOLVED, oldest first."""
    done = {e.payload.get("approval_id") for e in events if e.type == EventType.APPROVAL_RESOLVED}
    return [card for card in _cards(events) if card.get("approval_id") not in done]
