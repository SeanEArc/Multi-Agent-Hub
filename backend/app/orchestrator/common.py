"""What every part of the orchestrator shares: its logger, the errors callers catch, the stream message, where a
session's agents run, and small helpers over saved events."""

import logging
import time
from collections.abc import AsyncGenerator
from contextlib import aclosing
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlmodel import Session, col, select

from app.adapters.base import AgentAdapter, AgentEvent, EventType
from app.models import AgentSession, EventRead, SessionEvent, Stint, WorktreeStatus, session_worktree

# The package's logger, named as before the split so log lines read the same.
log = logging.getLogger("app.orchestrator")


class SessionNotFound(LookupError):
    pass


class SessionBusy(RuntimeError):
    pass


class AgentUnavailable(RuntimeError):
    pass


def session_workdir(db: Session, agent_session: AgentSession) -> Path:
    """Where the session's agents run: its worktree, or the project folder when it has none."""
    worktree = session_worktree(db, agent_session.id)
    if worktree is None:
        return Path(agent_session.project_path)
    if worktree.status is WorktreeStatus.REMOVED:
        raise AgentUnavailable(
            f"This session's worktree was removed. Its work is on branch {worktree.branch} in {worktree.repo_path}."
        )
    return Path(worktree.path) / worktree.subdir


@dataclass
class StreamMessage:
    kind: str  # "status", "event" or "ping"
    data: dict[str, Any]
    id: int | None = None


async def _close(adapter: AgentAdapter | None) -> None:
    """The adapter's close hook; a failure is logged, never raised (it runs while deleting or handing off)."""
    if adapter is None:
        return
    try:
        await adapter.close()
    except Exception:
        log.exception("Closing the %s adapter failed", adapter.kind)


def _events(db: Session, session_id: str) -> list[SessionEvent]:
    return list(
        db.exec(select(SessionEvent).where(SessionEvent.session_id == session_id).order_by(col(SessionEvent.id))).all()
    )


async def _simulated_limit(events: AsyncGenerator[AgentEvent]) -> AsyncGenerator[AgentEvent]:
    """HUB_SIMULATE_LIMIT: the turn runs for real, but ends in a usage limit instead of completing."""
    async with aclosing(events):
        async for event in events:
            if event.type in (EventType.COMPLETED, EventType.QUESTION):
                yield AgentEvent(
                    EventType.LIMIT_REACHED,
                    {
                        "message": "Simulated usage limit (HUB_SIMULATE_LIMIT is set).",
                        "simulated": True,
                    },
                )
            else:
                yield event


def _limit_already_reached(db: Session, stint: Stint) -> bool:
    """True if the stint's last usage report says the limit is reached and hasn't reset yet."""
    report = db.exec(
        select(SessionEvent)
        .where(SessionEvent.stint_id == stint.id, SessionEvent.type == EventType.RATE_LIMIT)
        .order_by(col(SessionEvent.id).desc())
    ).first()
    if report is None or report.payload.get("status") != "rejected":
        return False
    resets_at = report.payload.get("resets_at")
    return not (isinstance(resets_at, int | float) and resets_at < time.time())


def _event_message(row: SessionEvent) -> StreamMessage:
    return StreamMessage("event", EventRead.model_validate(row).model_dump(mode="json"), id=row.id)
