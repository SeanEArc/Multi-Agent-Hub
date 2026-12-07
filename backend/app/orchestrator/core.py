"""The `Orchestrator`: its state, start-up recovery, stopping and the live stream. The rest of its work is in the
mixins it is built from, one module per job."""

import asyncio
from collections import defaultdict
from collections.abc import AsyncGenerator
from typing import cast

from sqlalchemy.engine import Engine
from sqlmodel import Session, col, select

from app.adapters.base import AgentAdapter, AgentEvent, EventType
from app.config import get_settings
from app.files.attachments import AttachmentStore
from app.files.documents import DocumentToolkit
from app.files.outputs import OutputsStore
from app.models import AgentKind, AgentSession, SessionEvent, SessionStatus, current_stint
from app.orchestrator.approvals import _Approval, _Approvals, _pause_question, _unanswered
from app.orchestrator.common import StreamMessage, _close, _event_message, _events, log
from app.orchestrator.factory import AdapterFactory, _Adapters, default_adapter_factory
from app.orchestrator.handoffs import _Handoffs
from app.orchestrator.summaries import _Summaries
from app.orchestrator.turns import _Turns
from app.skills import SkillLibrary

STOP_TIMEOUT = 10.0


class Orchestrator(_Turns, _Handoffs, _Approvals, _Summaries, _Adapters):
    def __init__(
        self,
        engine: Engine,
        adapter_factory: AdapterFactory = default_adapter_factory,
        simulate_limit: set[AgentKind] | None = None,
        skills: SkillLibrary | None = None,
        attachments: AttachmentStore | None = None,
        documents: DocumentToolkit | None = None,
    ) -> None:
        self._engine = engine
        self._adapter_factory = adapter_factory
        # Files uploaded for a session's messages (app.files.attachments); a message names them by id.
        self.attachments = attachments or AttachmentStore(get_settings().attachments_dir)
        # Files agents write for the user, beside the attachments (app.files.outputs), and the hub-doc toolkit agents get
        # with it (app.files.documents).
        self.outputs = OutputsStore(self.attachments)
        self.documents = documents or DocumentToolkit(get_settings().tools_bin)
        # The skill library, for expanding a `/name` message into the prompt the agent gets.
        self.skills = skills or SkillLibrary(get_settings().skills_dir)
        # HUB_SIMULATE_LIMIT: these agents' turns end in a usage limit (development only).
        self.simulate_limit = set(simulate_limit or ())
        if self.simulate_limit:
            log.warning(
                "HUB_SIMULATE_LIMIT is on: turns by %s end as if the usage limit was reached",
                ", ".join(sorted(self.simulate_limit)),
            )
        # The adapter of each session's current stint; replaced on handoff.
        self._adapters: dict[str, AgentAdapter] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}
        # Sessions between two agents: the brief is being built, no turn is running.
        self._handing_off: set[str] = set()
        self._summarizing: set[str] = set()
        self._checking: set[AgentKind] = set()
        self._listeners: dict[str, set[asyncio.Queue[StreamMessage]]] = defaultdict(set)
        # Approval requests of each session's running turn waiting for an answer, by approval id (memory only: a
        # backend restart treats them as timed out).
        self._approvals: dict[str, dict[str, _Approval]] = {}
        # Sessions whose turn is being paused (an approval timed out): the question the turn ends with.
        self._paused: dict[str, str] = {}
        # Sessions whose turn the user stopped while an approval waited: it rests at `ready` however it ends.
        self._stopped: set[str] = set()

    def is_running(self, session_id: str) -> bool:
        return session_id in self._tasks or session_id in self._handing_off

    def recover_interrupted(self) -> None:
        """Mark turns that were running when the backend last stopped as failed; a turn that waited for an approval
        ends paused instead, its requests timed out."""
        with Session(self._engine) as db:
            stuck = db.exec(
                select(AgentSession).where(
                    col(AgentSession.status).in_(
                        [SessionStatus.WORKING, SessionStatus.HANDING_OFF, SessionStatus.WAITING_FOR_APPROVAL]
                    )
                )
            ).all()
            stints = {s.id: current_stint(db, s.id) for s in stuck}
            waiting = {
                s.id: _unanswered(_events(db, s.id)) for s in stuck if s.status is SessionStatus.WAITING_FOR_APPROVAL
            }
        for session_id, stint in stints.items():
            assert stint is not None  # every session has a stint
            if waiting.get(session_id):
                cards = waiting[session_id]
                for card in cards:
                    self._resolved(session_id, stint, card["approval_id"], "deny", "timeout")
                self._save_event(session_id, stint, _pause_question(cards[0]))
                self._set_status(session_id, SessionStatus.WAITING_FOR_INPUT)
                continue
            self._save_event(
                session_id,
                stint,
                AgentEvent(EventType.ERROR, {"message": "Interrupted: the backend stopped during this turn"}),
            )
            self._set_status(session_id, SessionStatus.FAILED)

    async def stop(self, session_id: str) -> bool:
        """Stop the running turn and wait until its final status is saved. False if none was running. Pending approval
        requests are denied first (`by: stop`)."""
        task = self._tasks.get(session_id)
        if task is None:
            return False
        if pending := self._take_approvals(session_id):
            self._stopped.add(session_id)
            await self._deny(session_id, pending, "stop")
        await self._adapters[session_id].stop()
        try:
            await asyncio.wait_for(asyncio.shield(task), STOP_TIMEOUT)
        except TimeoutError:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        return True

    async def forget(self, session_id: str) -> None:
        """Stop any running turn and drop the session's adapter (before deleting the session)."""
        await self.stop(session_id)
        await _close(self._adapters.pop(session_id, None))

    async def shutdown(self) -> None:
        for session_id in list(self._tasks):
            # A turn waiting for an approval ends paused, as if the request had timed out (it lives in memory only).
            await self._pause(session_id)
            await self.stop(session_id)
        for session_id in list(self._adapters):
            await _close(self._adapters.pop(session_id, None))

    async def follow(
        self, session_id: str, after_id: int = 0, heartbeat: float = 15.0
    ) -> AsyncGenerator[StreamMessage]:
        """Current status, saved events after `after_id`, then live updates until the caller stops."""
        queue: asyncio.Queue[StreamMessage] = asyncio.Queue()
        # Subscribe before reading the backlog so nothing saved in between is missed.
        self._listeners[session_id].add(queue)
        try:
            with Session(self._engine) as db:
                agent_session = db.get(AgentSession, session_id)
                if agent_session is None:
                    return
                backlog = db.exec(
                    select(SessionEvent)
                    .where(SessionEvent.session_id == session_id, col(SessionEvent.id) > after_id)
                    .order_by(col(SessionEvent.id))
                ).all()
                current_status = agent_session.status

            yield StreamMessage("status", {"status": current_status})
            last_id = after_id
            for row in backlog:
                yield _event_message(row)
                last_id = cast(int, row.id)  # a saved row's id

            while True:
                try:
                    message = await asyncio.wait_for(queue.get(), heartbeat)
                except TimeoutError:
                    yield StreamMessage("ping", {})
                    continue
                if message.kind == "event" and message.id is not None and message.id <= last_id:
                    continue  # already sent from the backlog
                yield message
        finally:
            self._listeners[session_id].discard(queue)
            if not self._listeners[session_id]:
                del self._listeners[session_id]
