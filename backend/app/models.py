import uuid
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal

from pydantic import field_validator, model_validator
from sqlalchemy import Enum as SAEnum
from sqlalchemy import UniqueConstraint, false, func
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


def effective_access_level(stored: AccessLevel | None, agent: "AgentKind", default: AccessLevel) -> AccessLevel:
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


def agent_effort(agent: "AgentKind", effort: str | None) -> str | None:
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
    status: SessionStatus = Field(
        default=SessionStatus.READY, sa_column=enum_column(SessionStatus, nullable=False)
    )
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
    status: WorktreeStatus = Field(
        default=WorktreeStatus.ACTIVE, sa_column=enum_column(WorktreeStatus, nullable=False)
    )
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


class SessionCreate(SQLModel):
    title: str
    # None for a chat: the hub makes an empty folder for the agents to run in.
    project_path: str | None = None
    agent: AgentKind = AgentKind.CLAUDE
    model: str | None = None
    effort: Effort | None = None
    chain: list[ChainEntry] | None = None
    limit_policy: LimitPolicy | None = None
    # None: the Settings default (HUB_ACCESS_LEVEL).
    access_level: AccessLevel | None = None
    # Work in a new git worktree on its own branch. Ignored for folders that aren't in a git repository.
    use_worktree: bool = True

    @field_validator("project_path")
    @classmethod
    def project_path_must_exist(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        path = Path(value).expanduser()
        if not path.is_dir():
            raise ValueError("must be an existing directory")
        return str(path.resolve())


class MessageCreate(SQLModel):
    # May be empty when files are attached.
    text: str = ""
    # Ids of files uploaded for this message (POST /sessions/{id}/attachments), in the order shown.
    attachments: list[str] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def _not_empty(self) -> "MessageCreate":
        if not self.text.strip() and not self.attachments:
            raise ValueError("A message needs text or an attached file")
        return self


class HandoffCreate(SQLModel):
    agent: AgentKind
    model: str | None = None
    effort: Effort | None = None
    # Sent to the new agent after the brief, and shown as a user message. Ignored with `wait`.
    note: str | None = None
    # False: the new agent starts clean, with no brief of the session so far.
    brief: bool = True
    # With brief false: still pass the user's own earlier messages (not the agents' replies).
    messages: bool = False
    # True: no turn starts; the new agent gets the brief (if any) with the user's next message.
    wait: bool = False


class SessionUpdate(SQLModel):
    """Fields of a session that can change after it is created. Only the keys sent are changed."""

    title: str | None = Field(default=None, min_length=1)
    # None means the default from Settings.
    limit_policy: LimitPolicy | None = None
    chain: list[ChainEntry] | None = None
    # The current agent's reasoning effort, used from its next turn on (None: the CLI's default).
    effort: Effort | None = None
    # The access level, used from the next turn on (None: the Settings default).
    access_level: AccessLevel | None = None


class ApprovalAnswer(SQLModel):
    """The user's answer to an approval card (POST /sessions/{id}/approvals/{approval_id})."""

    decision: Literal["allow", "allow_session", "deny"]


class StintRead(SQLModel):
    id: int
    seq: int
    agent: AgentKind
    model: str | None
    effort: str | None = None
    native_session_id: str | None
    reason: StintReason
    parent_stint_id: int | None
    started_at: datetime
    ended_at: datetime | None


class StintDetail(StintRead):
    brief: str | None


class WorktreeRead(SQLModel):
    id: int
    stint_id: int | None
    repo_path: str
    path: str
    subdir: str
    branch: str
    base_commit: str
    status: WorktreeStatus
    created_at: datetime
    removed_at: datetime | None


class WorktreeRemove(SQLModel):
    # What to do with uncommitted changes: commit them to the branch first, or throw them away.
    # With neither, removing a worktree that has changes is refused.
    commit: bool = False
    discard: bool = False


class SessionRead(SQLModel):
    id: str
    title: str
    project_path: str
    chat: bool
    status: SessionStatus
    # The current stint's agent, model and native session id.
    agent: AgentKind
    model: str | None
    effort: str | None = None
    native_session_id: str | None
    # The model the current agent said it used, which names a default model (`model` is None).
    reported_model: str | None
    chain: list[ChainEntry] | None
    limit_policy: LimitPolicy | None
    # As stored (None: the Settings default), and the level the current agent actually runs at.
    access_level: AccessLevel | None = None
    effective_access_level: AccessLevel = AccessLevel.PROJECT
    stints: list[StintRead]
    # The session's worktree (None when it runs in the project folder itself).
    worktree: WorktreeRead | None
    # The latest thing that happened in the main conversation, for the dashboard.
    last_event: "EventRead | None" = None
    # Subagents started in the current turn that haven't reported back, while the session is working.
    running_subagents: list["SubagentRead"] = []
    # The current stint's latest plan (None until its agent writes one).
    plan: list["PlanItemRead"] | None = None
    # The user's first message, which says what the session is for (clipped).
    task: str | None = None
    # The latest agent-written summary.
    summary: "SummaryRead | None" = None
    created_at: datetime
    updated_at: datetime


class SummaryRead(SQLModel):
    id: int
    agent: AgentKind
    model: str | None
    text: str
    # The summary's first line, for the dashboard.
    headline: str
    tokens: int | None
    fallback_from: AgentKind | None
    created_at: datetime
    # A turn started after it was written.
    outdated: bool


class GitSummary(SQLModel):
    status: str  # `git status --short`
    diff_stat: str  # `git diff --stat` against the branch's base (or HEAD)


class SessionSummary(SQLModel):
    """What the summary panel shows besides the events: git, the latest written summary, and whether one is being written."""

    git: GitSummary | None
    summary: SummaryRead | None
    summarizing: bool


class PlanItemRead(SQLModel):
    text: str
    # pending, in_progress or completed
    status: str


class SubagentRead(SQLModel):
    tool_use_id: str
    kind: str
    description: str
    started_at: datetime
    # How many messages and tool calls it has made, and the latest one.
    steps: int
    last_step: "EventRead | None" = None


# Event types that say what a session is doing. Usage, rate limits and subagent steps don't, and the
# turn's last message says more than its `completed` event.
ACTIVITY_TYPES = ("user_message", "message", "tool_use", "question", "error", "handoff", "handoff_offer",
                  "limit_reached", "approval_request")


def last_activity(db: Session, session_id: str) -> "SessionEvent | None":
    """The session's latest activity event outside subagents (searches the last 50 events)."""
    recent = db.exec(
        select(SessionEvent)
        .where(SessionEvent.session_id == session_id, col(SessionEvent.type).in_(ACTIVITY_TYPES))
        .order_by(col(SessionEvent.id).desc())
        .limit(50)
    )
    return next((e for e in recent if not (e.payload or {}).get("parent_tool_use_id")), None)


# Claude Code's subagent tool was renamed from Task to Agent; both are recognized.
SUBAGENT_TOOLS = ("Task", "Agent")


def payload_field(name: str) -> Any:
    return func.json_extract(col(SessionEvent.payload), f"$.{name}")


def running_subagents(db: Session, stint_id: int) -> list[SubagentRead]:
    """The stint's subagents started since the user's last message that have no result yet."""
    turn_start = db.exec(
        select(func.max(SessionEvent.id)).where(SessionEvent.stint_id == stint_id, SessionEvent.type == "user_message")
    ).one() or 0
    started = [
        e for e in db.exec(
            select(SessionEvent)
            .where(SessionEvent.stint_id == stint_id, SessionEvent.type == "tool_use", col(SessionEvent.id) > turn_start,
                   payload_field("name").in_(SUBAGENT_TOOLS))
            .order_by(col(SessionEvent.id))
        )
        if not e.payload.get("parent_tool_use_id")
    ]
    if not started:
        return []
    finished = set(db.exec(
        select(payload_field("tool_use_id")).where(
            SessionEvent.stint_id == stint_id, SessionEvent.type == "tool_result",
            payload_field("tool_use_id").in_([e.payload["tool_use_id"] for e in started]))
    ))
    running = []
    for event in started:
        tool_use_id = event.payload["tool_use_id"]
        if tool_use_id in finished:
            continue
        steps = db.exec(
            select(SessionEvent)
            .where(SessionEvent.stint_id == stint_id, col(SessionEvent.type).in_(["tool_use", "message"]),
                   payload_field("parent_tool_use_id") == tool_use_id)
            .order_by(col(SessionEvent.id).desc())
        ).all()
        tool_input = event.payload.get("input") or {}
        running.append(SubagentRead(
            tool_use_id=tool_use_id,
            kind=tool_input.get("subagent_type") or "Subagent",
            description=tool_input.get("description") or "",
            started_at=event.created_at,
            steps=len(steps),
            last_step=steps[0] if steps else None,
        ))
    return running


def current_plan(db: Session, stint_id: int) -> list[PlanItemRead] | None:
    """The stint's latest plan event, so a handoff starts with no plan rather than the previous agent's."""
    event = db.exec(
        select(SessionEvent)
        .where(SessionEvent.stint_id == stint_id, SessionEvent.type == "plan")
        .order_by(col(SessionEvent.id).desc())
    ).first()
    items = (event.payload or {}).get("items") if event else None
    return [PlanItemRead.model_validate(item) for item in items] if items else None


TASK_PREVIEW = 300


def session_task(db: Session, session_id: str) -> str | None:
    """The user's first message, clipped."""
    first = db.exec(
        select(SessionEvent)
        .where(SessionEvent.session_id == session_id, SessionEvent.type == "user_message")
        .order_by(col(SessionEvent.id))
    ).first()
    text = ((first.payload or {}).get("text") or "").strip() if first else ""
    return (text[:TASK_PREVIEW] + "…" if len(text) > TASK_PREVIEW else text) or None


def summary_read(db: Session, summary: AgentSummary) -> SummaryRead:
    # A turn starts with a user message or a handoff.
    later_turn = db.exec(
        select(SessionEvent.id).where(
            SessionEvent.session_id == summary.session_id,
            col(SessionEvent.id) > summary.last_event_id,
            col(SessionEvent.type).in_(["user_message", "handoff"]),
        )
    ).first()
    return SummaryRead(**summary.model_dump(), headline=summary_headline(summary.text), outdated=later_turn is not None)


def summary_headline(text: str) -> str:
    """The first line with text, without markdown heading or emphasis marks."""
    for line in text.splitlines():
        line = line.replace("**", "").strip().lstrip("#>-* ").strip()
        if line:
            return line
    return ""


def latest_summary(db: Session, session_id: str) -> SummaryRead | None:
    summary = db.exec(
        select(AgentSummary).where(AgentSummary.session_id == session_id).order_by(col(AgentSummary.id).desc())
    ).first()
    return summary_read(db, summary) if summary else None


def session_read(db: Session, agent_session: AgentSession, default_level: AccessLevel | None = None) -> SessionRead:
    """The API's view of a session. `default_level`: the default access level when the caller already has it (the
    session list loads it once); else it is read here."""
    stints = db.exec(select(Stint).where(Stint.session_id == agent_session.id).order_by(col(Stint.seq))).all()
    current = stints[-1]
    reported = db.exec(
        select(SessionEvent)
        .where(SessionEvent.stint_id == current.id, col(SessionEvent.type).in_(["started", "model"]))
        .order_by(col(SessionEvent.id).desc())
    ).first()
    return SessionRead(
        **agent_session.model_dump(),
        agent=current.agent,
        model=current.model,
        effort=current.effort,
        effective_access_level=effective_access_level(agent_session.access_level, current.agent,
                                                      default_level or default_access_level(db)),
        native_session_id=current.native_session_id,
        reported_model=(reported.payload or {}).get("model") if reported else None,
        stints=[StintRead.model_validate(s) for s in stints],
        worktree=session_worktree(db, agent_session.id),
        last_event=last_activity(db, agent_session.id),
        running_subagents=(
            running_subagents(db, current.id) if agent_session.status == SessionStatus.WORKING else []
        ),
        plan=current_plan(db, current.id),
        task=session_task(db, agent_session.id),
        summary=latest_summary(db, agent_session.id),
    )


# --- Settings ---------------------------------------------------------------


class Setting(SQLModel, table=True):
    """App-wide settings edited in the UI, one JSON value per key."""

    __tablename__ = "settings"

    key: str = Field(primary_key=True)
    value: Any = Field(sa_column=Column(JSON))


DEFAULT_CHAIN = [ChainEntry(agent=AgentKind.CLAUDE), ChainEntry(agent=AgentKind.CODEX), ChainEntry(agent=AgentKind.OLLAMA)]


class HubSettings(SQLModel):
    # Off: a usage limit stops the session and waits for the user; no other agent takes over.
    chaining_enabled: bool = True
    default_chain: list[ChainEntry] = Field(default_factory=lambda: list(DEFAULT_CHAIN), min_length=1)
    # The default for each chat's Auto handoff switch.
    limit_policy: LimitPolicy = LimitPolicy.AUTO
    # What a new chat starts with (the UI's pickers); None is the CLI's default model.
    default_agent: AgentKind = AgentKind.CLAUDE
    default_model: str | None = None
    # The reasoning effort new Claude and Codex stints start with (sessions, and handoffs that don't name one).
    default_effort: Effort = "medium"
    progress_layout: ProgressLayout = ProgressLayout.PANEL
    # The Ollama model a local stint gets when neither the session nor the chain names one. None: the
    # HUB_OLLAMA_MODEL env setting, else the first installed model that supports tools.
    local_model: str | None = None
    # The access level of a session that doesn't choose one (revision 7 PR 2). None: HUB_ACCESS_LEVEL.
    default_access_level: AccessLevel | None = None


class HubSettingsRead(HubSettings):
    """`GET`/`PUT /settings`: the settings plus, read-only, the access level a session without its own gets now
    (`default_access_level`, else HUB_ACCESS_LEVEL, which the UI can't see otherwise). A PUT body may carry it back; it
    is ignored, like any unknown key."""

    resolved_access_level: AccessLevel


def load_hub_settings(db: Session) -> HubSettings:
    stored = {row.key: row.value for row in db.exec(select(Setting))}
    return HubSettings.model_validate(stored)


def default_access_level(db: Session) -> AccessLevel:
    """The level a session without its own runs at: the Settings default, else HUB_ACCESS_LEVEL."""
    from app.config import get_settings  # app.config imports this module

    return load_hub_settings(db).default_access_level or get_settings().access_level


def stint_model(db: Session, agent: AgentKind, model: str | None) -> str | None:
    """The model a new stint records: the one asked for, or for the local model the default from Settings.

    Applied when the stint is created, so the stint keeps the model it started with even if the
    default changes later (its saved conversation came from that model).
    """
    if model or agent is not AgentKind.OLLAMA:
        return model
    return load_hub_settings(db).local_model


def stint_effort(db: Session, agent: AgentKind, effort: str | None) -> str | None:
    """The effort a new stint records: the one asked for, else the default from Settings, fitted to the agent."""
    return agent_effort(agent, effort or load_hub_settings(db).default_effort)


def save_hub_settings(db: Session, settings: HubSettings) -> None:
    for key, value in settings.model_dump(mode="json").items():
        db.merge(Setting(key=key, value=value))
    db.commit()


# --- Events -----------------------------------------------------------------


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


class EventRead(SQLModel):
    id: int
    session_id: str
    stint_id: int | None
    agent: AgentKind
    type: str
    payload: dict[str, Any]
    created_at: datetime


# last_event and last_step refer to EventRead, defined after them (and summary to SummaryRead).
SessionRead.model_rebuild()
SubagentRead.model_rebuild()
