"""The database tables (SQLModel `table=True`), their enums and the row helpers over them, and the small value types
the rest of the models build on."""

import uuid
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Literal

from sqlalchemy import Enum as SAEnum, UniqueConstraint, false
from sqlmodel import JSON, Column, Field, Session, SQLModel, col, select


def utcnow() -> datetime:
    return datetime.now(UTC)


def enum_column(enum_cls: type[StrEnum], **kwargs) -> Column:
    """Store an enum by its value ("ready"), not its member name ("READY"), as plain text."""
    return Column(
        SAEnum(
            enum_cls,
            native_enum=False,
            # No CHECK constraint, so adding a member never needs a table rebuild.
            create_constraint=False,
            length=32,
            values_callable=lambda members: [m.value for m in members],
        ),
        **kwargs,
    )


class SessionStatus(StrEnum):
    READY = "ready"
    WORKING = "working"
    HANDING_OFF = "handing_off"
    WAITING_FOR_INPUT = "waiting_for_input"
    # A turn is running and waits for the user to answer an approval card (revision 7).
    WAITING_FOR_APPROVAL = "waiting_for_approval"
    COMPLETED = "completed"
    FAILED = "failed"


class AgentKind(StrEnum):
    CLAUDE = "claude"
    CODEX = "codex"
    OLLAMA = "ollama"


class StintReason(StrEnum):
    """Why an agent took over the session."""

    NEW = "new"  # the session's first agent
    LIMIT = "limit"  # the previous agent hit its usage limit
    MANUAL = "manual"  # the user handed the session over
    DELEGATION = "delegation"  # phase 7


class AccessLevel(StrEnum):
    """What a session's agents may do without asking (revision 7; docs/architecture/sessions.md)."""

    PROJECT = "project"  # the project folder and outputs; anything else is refused
    ASK = "ask"  # as Project, and anything else becomes an approval card
    AUTO = "auto"  # the agent's own reviewer decides (Claude's auto mode, Codex's auto_review)
    FULL = "full"  # no sandbox and no approvals (the user's own deny rules still apply)


def effective_access_level(stored: AccessLevel | None, agent: AgentKind, default: AccessLevel) -> AccessLevel:
    """The level `agent` actually runs at: the session's own, or the Settings default; the local model stays at
    Project (its tools never leave the working folder)."""
    if agent is AgentKind.OLLAMA:
        return AccessLevel.PROJECT
    return stored or default


class LimitPolicy(StrEnum):
    AUTO = "auto"  # hand off to the next agent in the chain right away
    ASK = "ask"  # wait until the user confirms the handoff


class WorktreeStatus(StrEnum):
    ACTIVE = "active"
    REMOVED = "removed"  # folder deleted; the branch is kept for the user to merge


class ProgressLayout(StrEnum):
    """Where a session's plan, subagents and changed files are shown."""

    PANEL = "panel"  # a panel above the transcript
    SPLIT = "split"  # a side panel beside the transcript


# Reasoning effort levels the hub passes to the CLIs (Claude's --effort, Codex's model_reasoning_effort).
Effort = Literal["low", "medium", "high", "xhigh", "max"]
EFFORTS: tuple[str, ...] = ("low", "medium", "high", "xhigh", "max")
# Codex offers four: Light (low), Medium, High and Extra high (xhigh). Its cache also lists max and ultra,
# which the hub doesn't offer (decided by the user, 2026-11-16).
CODEX_EFFORTS: tuple[str, ...] = ("low", "medium", "high", "xhigh")


def agent_effort(agent: AgentKind, effort: str | None) -> str | None:
    """The effort `agent` can be sent: none for the local model, and Codex's highest (xhigh) for a higher one."""
    if effort is None or agent is AgentKind.OLLAMA:
        return None
    if agent is AgentKind.CODEX and effort not in CODEX_EFFORTS:
        return "xhigh" if effort == "max" else None
    return effort


class ChainEntry(SQLModel):
    agent: AgentKind
    model: str | None = None
    # None: the CLI's own default for the model.
    effort: Effort | None = None

    def to_json(self) -> dict[str, Any]:
        """As stored in a chain or an offer; the effort only when set, so older rows and payloads look the same."""
        return self.model_dump(mode="json", exclude={"effort"} if self.effort is None else None)


# --- Sessions ---------------------------------------------------------------


class AgentSession(SQLModel, table=True):
    """A task in a project folder, or a chat with no project. The agents working on it are its stints, one after another."""

    __tablename__ = "sessions"

    id: str = Field(default_factory=lambda: uuid.uuid4().hex, primary_key=True)
    title: str
    # Where the agents run. For a chat, an empty folder the hub made for it (see `chat`).
    project_path: str
    # Created without a project folder: the agents run in a folder of the hub's own, deleted with the session.
    chat: bool = Field(default=False, sa_column_kwargs={"server_default": false()})
    status: SessionStatus = Field(default=SessionStatus.READY, sa_column=enum_column(SessionStatus, nullable=False))
    # Handoff order and policy for this session; None means the global default.
    chain: list[dict[str, Any]] | None = Field(default=None, sa_column=Column(JSON))
    limit_policy: LimitPolicy | None = Field(default=None, sa_column=enum_column(LimitPolicy, nullable=True))
    # What its agents may do without asking; None means the Settings default (HUB_ACCESS_LEVEL). Kept on handoff.
    access_level: AccessLevel | None = Field(default=None, sa_column=enum_column(AccessLevel, nullable=True))
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow, sa_column_kwargs={"onupdate": utcnow})


class Stint(SQLModel, table=True):
    """One agent's turn at a session, from when it took over until the next agent did."""

    __tablename__ = "stints"
    __table_args__ = (UniqueConstraint("session_id", "seq"),)

    id: int | None = Field(default=None, primary_key=True)
    session_id: str = Field(foreign_key="sessions.id", ondelete="CASCADE", index=True)
    seq: int  # 1, 2, ... in the order agents took over
    agent: AgentKind = Field(sa_column=enum_column(AgentKind, nullable=False))
    model: str | None = None
    # Reasoning effort for this stint's turns; None: the CLI's default. Can change between turns.
    effort: str | None = None
    # The agent CLI's own session id, used to resume (e.g. `claude --resume`).
    native_session_id: str | None = None
    reason: StintReason = Field(sa_column=enum_column(StintReason, nullable=False))
    # The stint this one returns to when done (delegation, phase 7). Never set in phase 3.
    parent_stint_id: int | None = Field(default=None, foreign_key="stints.id", ondelete="SET NULL")
    # The prompt the agent started from: the handoff brief. None for the first stint.
    brief: str | None = None
    started_at: datetime = Field(default_factory=utcnow)
    ended_at: datetime | None = None


class Worktree(SQLModel, table=True):
    """A git worktree the hub created: its own folder on its own branch, so parallel work never collides."""

    __tablename__ = "worktrees"

    id: int | None = Field(default=None, primary_key=True)
    session_id: str = Field(foreign_key="sessions.id", ondelete="CASCADE", index=True)
    # None: the whole session works here. Set for a stint with its own worktree (parallel split, phase 8).
    stint_id: int | None = Field(default=None, foreign_key="stints.id", ondelete="CASCADE")
    repo_path: str  # top level of the user's repository
    path: str  # the worktree folder
    # The project folder relative to the repository's top level ("" when it is the top level).
    subdir: str = ""
    branch: str
    base_commit: str  # where the branch started; the handoff diff and summaries compare against it
    status: WorktreeStatus = Field(default=WorktreeStatus.ACTIVE, sa_column=enum_column(WorktreeStatus, nullable=False))
    created_at: datetime = Field(default_factory=utcnow)
    removed_at: datetime | None = None


class AgentSummary(SQLModel, table=True):
    """A written summary of the session, by an agent in a one-off call outside the session's conversation."""

    __tablename__ = "summaries"

    id: int | None = Field(default=None, primary_key=True)
    session_id: str = Field(foreign_key="sessions.id", ondelete="CASCADE", index=True)
    agent: AgentKind = Field(sa_column=enum_column(AgentKind, nullable=False))
    model: str | None = None
    text: str
    # Every token the call used (input, cache and output), or None if the agent didn't report usage.
    tokens: int | None = None
    # The agent asked first when it couldn't write it (out of usage or unavailable), so the chain's next one did.
    fallback_from: AgentKind | None = Field(default=None, sa_column=enum_column(AgentKind, nullable=True))
    # The session's latest event when it was written; a turn started after it makes the summary outdated.
    last_event_id: int = 0
    created_at: datetime = Field(default_factory=utcnow)


def session_worktree(db: Session, session_id: str) -> Worktree | None:
    """The worktree the whole session works in, if it has one."""
    return db.exec(
        select(Worktree)
        .where(Worktree.session_id == session_id, col(Worktree.stint_id).is_(None))
        .order_by(col(Worktree.id).desc())
    ).first()


def current_stint(db: Session, session_id: str) -> Stint | None:
    """The agent working on the session now. Phase 3 has one at a time: the latest."""
    return db.exec(select(Stint).where(Stint.session_id == session_id).order_by(col(Stint.seq).desc())).first()


class Setting(SQLModel, table=True):
    """App-wide settings edited in the UI, one JSON value per key."""

    __tablename__ = "settings"

    key: str = Field(primary_key=True)
    value: Any = Field(sa_column=Column(JSON))


class SessionEvent(SQLModel, table=True):
    """One normalized event from an agent run, with the raw payload kept for debugging."""

    __tablename__ = "events"

    id: int | None = Field(default=None, primary_key=True)
    session_id: str = Field(foreign_key="sessions.id", ondelete="CASCADE", index=True)
    stint_id: int | None = Field(default=None, foreign_key="stints.id", ondelete="CASCADE", index=True)
    agent: AgentKind = Field(sa_column=enum_column(AgentKind, nullable=False))
    type: str
    payload: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    # The agent's untouched event, for debugging and re-parsing. Not returned by the API.
    raw: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON))
    created_at: datetime = Field(default_factory=utcnow)
