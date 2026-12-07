"""Written summaries of a session, by an agent in a one-off call, and the hub's own brief for `/compact`."""

import asyncio
from contextlib import aclosing
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from sqlmodel import Session, col, select

from app.adapters.base import AgentAdapter, EventType
from app.handoff import build_brief, git_state, next_in_chain
from app.models import (
    AgentKind,
    AgentSession,
    AgentSummary,
    ChainEntry,
    SessionEvent,
    Stint,
    StintReason,
    current_plan,
    current_stint,
    session_worktree,
)
from app.orchestrator.common import (
    AgentUnavailable,
    SessionBusy,
    SessionNotFound,
    _limit_already_reached,
    _simulated_limit,
    session_workdir,
)
from app.summary import SUMMARY_INSTRUCTIONS, build_summary_prompt, total_tokens

if TYPE_CHECKING:
    from app.orchestrator.base import OrchestratorBase
else:
    OrchestratorBase = object


SUMMARY_TIMEOUT = 300.0


class SummaryFailed(RuntimeError):
    pass


class _SummaryLimit(Exception):
    """The agent asked for a summary is out of usage; the next one in the chain is tried."""


class _Summaries(OrchestratorBase):
    """The orchestrator's summaries (a mixin of `Orchestrator`)."""

    def is_summarizing(self, session_id: str) -> bool:
        return session_id in self._summarizing

    async def summarize(self, session_id: str) -> AgentSummary:
        """Have an agent write a summary of the session, in a one-off call outside its conversation.

        The current agent writes it; if it is out of usage or can't run, the next agent in the chain does.
        It can run during a turn: the call is a separate, read-only process with its own adapter.
        """
        if session_id in self._summarizing:
            raise SessionBusy("A summary is already being written for this session")
        self._summarizing.add(session_id)
        try:
            with Session(self._engine) as db:
                agent_session = db.get(AgentSession, session_id)
                if agent_session is None:
                    raise SessionNotFound(session_id)
                stints = db.exec(select(Stint).where(Stint.session_id == session_id).order_by(col(Stint.seq))).all()
                current = stints[-1]
                events = db.exec(
                    select(SessionEvent).where(SessionEvent.session_id == session_id).order_by(col(SessionEvent.id))
                ).all()
                plan = current_plan(db, cast(int, current.id))  # a saved row's id
                chain = self._chain(db, agent_session)
                limit_known = _limit_already_reached(db, current)
                worktree = session_worktree(db, session_id)
                try:
                    workdir = session_workdir(db, agent_session)
                except AgentUnavailable:
                    workdir = None
            if workdir is None:
                # The worktree was removed: summarize from the events, with the agent in the project folder.
                workdir, git = Path(agent_session.project_path), None
            else:
                git = await git_state(workdir, base=worktree.base_commit if worktree else None)
            prompt = build_summary_prompt(agent_session.title, events, stints, plan, git)

            first = ChainEntry(agent=current.agent, model=current.model)
            candidates = [
                e
                for e in [first, *next_in_chain(chain, current.agent)]
                if not (e.agent == current.agent and limit_known)
            ]
            tried: set[AgentKind] = set()
            for entry in candidates:
                if entry.agent in tried:
                    continue
                tried.add(entry.agent)
                entry = self._with_default_model(entry)
                stint = Stint(
                    session_id=session_id, seq=0, agent=entry.agent, model=entry.model, reason=StintReason.MANUAL
                )
                try:
                    adapter = self._adapter_factory(agent_session, stint, workdir)
                    text, usage = await self._run_summary(adapter, prompt)
                except AgentUnavailable, NotImplementedError, _SummaryLimit:
                    continue
                with Session(self._engine) as db:
                    summary = AgentSummary(
                        session_id=session_id,
                        agent=entry.agent,
                        model=entry.model,
                        text=text,
                        tokens=total_tokens(usage),
                        fallback_from=first.agent if entry.agent != first.agent else None,
                        last_event_id=cast(int, events[-1].id) if events else 0,
                    )
                    db.add(summary)
                    db.commit()
                    db.refresh(summary)
                return summary
            raise AgentUnavailable(
                "No agent in the handoff chain can write the summary: each is out of usage or unavailable."
            )
        finally:
            self._summarizing.discard(session_id)

    async def _run_summary(self, adapter: AgentAdapter, prompt: str) -> tuple[str, dict[str, Any] | None]:
        """The summary text and token usage. Raises _SummaryLimit if the agent is out of usage."""
        events = adapter.summarize(prompt, SUMMARY_INSTRUCTIONS)
        if adapter.kind in self.simulate_limit:
            events = _simulated_limit(events)
        text, usage = "", None
        try:
            async with asyncio.timeout(SUMMARY_TIMEOUT), aclosing(events):
                async for event in events:
                    match event.type:
                        case EventType.MESSAGE | EventType.COMPLETED | EventType.QUESTION:
                            text = event.data.get("text") or text
                        case EventType.USAGE:
                            usage = event.data.get("usage")
                        case EventType.LIMIT_REACHED:
                            raise _SummaryLimit()
                        case EventType.ERROR:
                            raise SummaryFailed(event.data.get("message") or "The agent failed to write the summary")
        except TimeoutError:
            await adapter.stop()
            raise SummaryFailed("The agent took too long to write the summary") from None
        if not text.strip():
            raise SummaryFailed("The agent returned an empty summary")
        return text.strip(), usage

    async def _compact_brief(self, session_id: str, focus: str) -> str:
        """The hub's own summary of the session, for when the local model can't write one for `/compact`."""
        with Session(self._engine) as db:
            agent_session = db.get(AgentSession, session_id)
            stint = current_stint(db, session_id)
            events = db.exec(
                select(SessionEvent).where(SessionEvent.session_id == session_id).order_by(col(SessionEvent.id))
            ).all()
            assert agent_session is not None, "the session is gone"  # the session's running turn asked
            workdir = session_workdir(db, agent_session)
            worktree = session_worktree(db, session_id)
        git = await git_state(workdir, base=worktree.base_commit if worktree else None)
        assert stint is not None, "the session has no stint"
        return build_brief(
            events, cast(int, stint.id), stint.agent, stint.agent, StintReason.MANUAL, git, focus or None, compact=True
        )
