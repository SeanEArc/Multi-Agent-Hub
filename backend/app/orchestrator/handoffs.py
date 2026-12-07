"""Handing a session to another agent: after a usage limit (the chain, or an offer), or when the user switches."""

from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, cast

from sqlmodel import Session, col, select

from app.adapters.base import AgentAdapter, AgentEvent, EventType
from app.handoff import build_brief, git_state, messages_brief, next_in_chain, recent_images
from app.models import (
    AgentKind,
    AgentSession,
    ChainEntry,
    Effort,
    LimitPolicy,
    SessionEvent,
    SessionStatus,
    Stint,
    StintReason,
    Worktree,
    agent_effort,
    current_stint,
    load_hub_settings,
    session_worktree,
    stint_effort,
    stint_model,
    utcnow,
)
from app.orchestrator.common import AgentUnavailable, SessionBusy, SessionNotFound, _close, log, session_workdir

if TYPE_CHECKING:
    from app.orchestrator.base import OrchestratorBase
else:
    OrchestratorBase = object


class _Handoffs(OrchestratorBase):
    """The orchestrator's handoffs (a mixin of `Orchestrator`)."""

    async def handoff(
        self,
        session_id: str,
        agent: AgentKind,
        model: str | None,
        note: str | None = None,
        *,
        brief: bool = True,
        wait: bool = False,
        effort: Effort | None = None,
        messages: bool = False,
    ) -> None:
        """Move the session to another agent now (the model picker, or accepting an offer).

        Returns once its turn is running, or with `wait` once the new agent is ready for the user's next message.
        Without `brief` the new agent starts clean, or with `messages` gets only the user's earlier messages.
        """
        if self.is_running(session_id):
            raise SessionBusy("A turn is running for this session; stop it before handing off")
        with Session(self._engine) as db:
            if db.get(AgentSession, session_id) is None:
                raise SessionNotFound(session_id)
        await self._handoff(
            session_id,
            ChainEntry(agent=agent, model=model, effort=effort),
            StintReason.MANUAL,
            note,
            brief=brief,
            wait=wait,
            messages=messages,
        )

    async def _after_limit(self, session_id: str) -> None:
        """The current agent is out of usage: hand off to the next agent in the chain, or ask first."""
        with Session(self._engine) as db:
            agent_session = db.get(AgentSession, session_id)
            if agent_session is None:
                return
            stint = current_stint(db, session_id)
            hub = load_hub_settings(db)
            chain = self._chain(db, agent_session)
            policy = agent_session.limit_policy or hub.limit_policy
            limited = _limited_agents(db, session_id)
            assert stint is not None  # _limited_agents already failed if the session had none

        if not hub.chaining_enabled:
            # No other agent takes over; the session waits for the limit to reset or for the user to switch.
            self._save_event(
                session_id,
                stint,
                AgentEvent(
                    EventType.NOTICE,
                    {
                        "message": "Usage limit reached. Chaining is off in Settings, so no other agent takes over. "
                        "Wait for the limit to reset, or switch to another model below.",
                        "reason": "chaining_off",
                    },
                ),
            )
            self._set_status(session_id, SessionStatus.WAITING_FOR_INPUT)
            return

        with Session(self._engine) as db:
            agent_session = db.get(AgentSession, session_id)
            if agent_session is None:
                return
            candidate = next(
                (
                    e
                    for e in next_in_chain(chain, stint.agent)
                    if e.agent not in limited and self._can_run(agent_session, e)
                ),
                None,
            )

        if candidate is None:
            self._save_event(
                session_id,
                stint,
                AgentEvent(
                    EventType.ERROR,
                    {
                        "message": "Usage limit reached and no other agent in the handoff chain is available.",
                    },
                ),
            )
            self._set_status(session_id, SessionStatus.FAILED)
        elif policy is LimitPolicy.ASK:
            self._save_event(session_id, stint, AgentEvent(EventType.HANDOFF_OFFER, candidate.to_json()))
            self._set_status(session_id, SessionStatus.WAITING_FOR_INPUT)
        else:
            try:
                await self._handoff(session_id, candidate, StintReason.LIMIT)
            except Exception:
                log.exception("Automatic handoff failed for session %s", session_id)  # _handoff saved the error

    @staticmethod
    def _chain(db: Session, agent_session: AgentSession) -> list[ChainEntry]:
        if agent_session.chain:
            return [ChainEntry.model_validate(e) for e in agent_session.chain]
        return load_hub_settings(db).default_chain

    def _with_default_model(self, entry: ChainEntry) -> ChainEntry:
        """The entry with the model a new stint for it records (the default local model from Settings)."""
        with Session(self._engine) as db:
            return ChainEntry(
                agent=entry.agent,
                model=stint_model(db, entry.agent, entry.model),
                # One of the Effort values: the entry's, the Settings default, or Codex's xhigh in place of max.
                effort=cast(Effort | None, stint_effort(db, entry.agent, entry.effort)),
            )

    def _can_run(self, agent_session: AgentSession, entry: ChainEntry) -> bool:
        entry = self._with_default_model(entry)
        try:
            stint = Stint(
                session_id=agent_session.id, seq=0, agent=entry.agent, model=entry.model, reason=StintReason.LIMIT
            )
            self._adapter_factory(agent_session, stint, Path(agent_session.project_path))
        except AgentUnavailable:
            return False
        return True

    async def _handoff(
        self,
        session_id: str,
        target: ChainEntry,
        reason: StintReason,
        note: str | None = None,
        *,
        brief: bool = True,
        wait: bool = False,
        messages: bool = False,
    ) -> None:
        """End the current stint, start one for `target` and run its first turn on the brief.

        With `wait` no turn starts (the brief goes with the user's next message); without `brief` there is none.
        """
        if wait:
            note = None
        target = self._with_default_model(target)
        self._handing_off.add(session_id)
        try:
            agent_session, previous, events, workdir, worktree, source = self._handoff_sources(session_id)
            # Nothing to brief before the first message.
            brief = brief and any(e.type == EventType.USER_MESSAGE for e in events)
            stint = Stint(
                session_id=session_id,
                seq=previous.seq + 1,
                agent=target.agent,
                model=target.model,
                effort=agent_effort(target.agent, target.effort),
                reason=reason,
            )
            adapter = self._adapter_factory(agent_session, stint, workdir)  # AgentUnavailable before anything changes

            self._set_status(session_id, SessionStatus.HANDING_OFF)
            try:
                if brief:
                    git = await git_state(workdir, base=worktree.base_commit if worktree else None)
                    stint.brief = build_brief(
                        events, cast(int, source.id), source.agent, target.agent, reason, git, note, wait=wait
                    )
                elif messages:
                    stint.brief = messages_brief(events, target.agent)
                self._begin_stint(previous, stint)
                replaced, self._adapters[session_id] = self._adapters.get(session_id), adapter
                if replaced is not adapter:
                    await _close(replaced)  # the previous agent's process (Codex's app server) ends with its stint
                self._save_event(session_id, stint, _handoff_event(previous, stint, target, reason, brief, wait))
                if wait:
                    self._set_status(session_id, SessionStatus.READY)
                    return
                self._first_turn(session_id, agent_session, stint, adapter, events, note)
            except Exception as exc:
                log.exception("Handoff failed for session %s", session_id)
                self._save_event(
                    session_id, previous, AgentEvent(EventType.ERROR, {"message": f"Handoff failed: {exc}"})
                )
                self._set_status(session_id, SessionStatus.FAILED)
                raise
        finally:
            self._handing_off.discard(session_id)

    def _handoff_sources(
        self, session_id: str
    ) -> tuple[AgentSession, Stint, Sequence[SessionEvent], Path, Worktree | None, Stint]:
        """What a handoff starts from: the session, its current stint, its events, where its agents run, its
        worktree, and the stint the brief is about."""
        with Session(self._engine) as db:
            agent_session = db.get(AgentSession, session_id)
            previous = current_stint(db, session_id)
            events = db.exec(
                select(SessionEvent).where(SessionEvent.session_id == session_id).order_by(col(SessionEvent.id))
            ).all()
            assert agent_session is not None  # handoff() and _after_limit found it
            workdir = session_workdir(db, agent_session)
            worktree = session_worktree(db, session_id)
            # The brief is about the last stint that did anything: switching twice in a row must not
            # describe the idle stint in between (which never ran a turn) instead of the real last agent.
            ran = {e.stint_id for e in events if e.type != EventType.HANDOFF}
            stints = db.exec(select(Stint).where(Stint.session_id == session_id).order_by(col(Stint.seq).desc())).all()
            source = next((s for s in stints if s.id in ran), previous)
        assert previous is not None and source is not None  # the caller reads previous.seq first
        return agent_session, previous, events, workdir, worktree, source

    def _begin_stint(self, previous: Stint, stint: Stint) -> None:
        """End the previous stint and save the new one."""
        with Session(self._engine) as db:
            ended = db.get(Stint, previous.id)
            assert ended is not None, "the previous stint is gone"
            ended.ended_at = utcnow()
            db.add_all([ended, stint])
            db.commit()
            db.refresh(stint)

    def _first_turn(
        self,
        session_id: str,
        agent_session: AgentSession,
        stint: Stint,
        adapter: AgentAdapter,
        events: Sequence[SessionEvent],
        note: str | None,
    ) -> None:
        """The new agent's first turn: on the brief, else the user's note, else "Continue."."""
        if note and note.strip():
            self._save_event(session_id, stint, AgentEvent(EventType.USER_MESSAGE, {"text": note.strip()}))
        first = stint.brief if stint.brief else (note.strip() if note and note.strip() else "Continue.")
        # With a brief, the images the user showed the previous agent go along again.
        images = recent_images(events) if stint.brief else []
        self._equip(session_id, adapter, self._level(agent_session, stint.agent))
        self._start_turn(session_id, stint, adapter, adapter.start_task(first, attachments=images))


def _limited_agents(db: Session, session_id: str) -> set[AgentKind]:
    """Agents out of usage in the current run of automatic handoffs, which must not be tried again.

    Walks back from the current stint (which just hit its limit) through stints that took over
    because of a limit and never finished a turn: the agent before each of those hit its limit
    too. A stint that finished a turn made progress, so agents before it may have reset since.
    Without this, a chain like Claude, Codex, Claude could hand off back and forth forever.
    """
    stints = db.exec(select(Stint).where(Stint.session_id == session_id).order_by(col(Stint.seq).desc())).all()
    limited = {stints[0].agent}
    for stint, before in zip(stints, stints[1:], strict=False):
        finished = db.exec(
            select(SessionEvent.id).where(
                SessionEvent.stint_id == stint.id,
                col(SessionEvent.type).in_([EventType.COMPLETED, EventType.QUESTION]),
            )
        ).first()
        if stint.reason is not StintReason.LIMIT or finished is not None:
            break
        limited.add(before.agent)
    return limited


def _handoff_event(
    previous: Stint, stint: Stint, target: ChainEntry, reason: StintReason, brief: bool, wait: bool
) -> AgentEvent:
    """The HANDOFF event the new stint's transcript starts with."""
    return AgentEvent(
        EventType.HANDOFF,
        {
            "from_agent": previous.agent,
            "to_agent": target.agent,
            "model": target.model,
            "reason": reason,
            "from_stint_id": previous.id,
            "brief": brief,
            "messages": not brief and stint.brief is not None,
            "waiting": wait,
        },
    )
