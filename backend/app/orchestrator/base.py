"""The type checker's view of `Orchestrator` as its mixins see it: the state `Orchestrator.__init__` sets and the methods
one mixin calls on another. Only imported under `TYPE_CHECKING`; at runtime each mixin's base is `object`, so this
module is never loaded and the classes' MRO is unchanged.

When a mixin starts using another's method or a new attribute, declare it here: mypy then checks every implementation
against the declaration."""

import asyncio
from collections.abc import AsyncGenerator
from typing import Any, Protocol

from sqlalchemy.engine import Engine
from sqlmodel import Session

from app.adapters.base import AgentAdapter, AgentEvent
from app.files.attachments import AttachmentStore
from app.files.documents import DocumentToolkit
from app.files.outputs import OutputsStore
from app.models import AccessLevel, AgentKind, AgentSession, ChainEntry, SessionStatus, Stint
from app.orchestrator.approvals import _Approval
from app.orchestrator.common import StreamMessage
from app.orchestrator.factory import AdapterFactory
from app.skills import SkillLibrary


class OrchestratorBase(Protocol):
    # Set by Orchestrator.__init__.
    _engine: Engine
    _adapter_factory: AdapterFactory
    attachments: AttachmentStore
    outputs: OutputsStore
    documents: DocumentToolkit
    skills: SkillLibrary
    simulate_limit: set[AgentKind]
    _adapters: dict[str, AgentAdapter]
    _tasks: dict[str, asyncio.Task[None]]
    _handing_off: set[str]
    _summarizing: set[str]
    _checking: set[AgentKind]
    _listeners: dict[str, set[asyncio.Queue[StreamMessage]]]
    _approvals: dict[str, dict[str, _Approval]]
    _paused: dict[str, str]
    _stopped: set[str]

    # core.Orchestrator
    def is_running(self, session_id: str) -> bool: ...

    # turns._Turns
    def _start_turn(
        self, session_id: str, stint: Stint, adapter: AgentAdapter, events: AsyncGenerator[AgentEvent]
    ) -> None: ...
    def _save_event(self, session_id: str, stint: Stint, event: AgentEvent) -> None: ...
    def _set_status(self, session_id: str, status: SessionStatus) -> None: ...

    # approvals._Approvals
    def _hold(self, session_id: str, stint: Stint, card: dict[str, Any]) -> None: ...
    def _take_approvals(self, session_id: str) -> dict[str, _Approval]: ...
    def _resolved(self, session_id: str, stint: Stint, approval_id: str, decision: str, by: str) -> None: ...

    # handoffs._Handoffs
    async def _after_limit(self, session_id: str) -> None: ...
    @staticmethod
    def _chain(db: Session, agent_session: AgentSession) -> list[ChainEntry]: ...
    def _with_default_model(self, entry: ChainEntry) -> ChainEntry: ...

    # summaries._Summaries
    async def _compact_brief(self, session_id: str, focus: str) -> str: ...

    # factory._Adapters
    def _level(self, agent_session: AgentSession, agent: AgentKind) -> AccessLevel: ...
    def _equip(self, session_id: str, adapter: AgentAdapter, level: AccessLevel = AccessLevel.PROJECT) -> None: ...
    def _record_capabilities(self, agent: AgentKind, capabilities: dict[str, Any]) -> None: ...
    def _record_mcp_tools(self, agent: AgentKind, tools: dict[str, Any]) -> None: ...
    def _learn_model(self, stint: Stint, status: SessionStatus, error: str | None) -> None: ...
