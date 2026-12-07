"""The API's schemas: request bodies (`*Create`, `*Update`), responses (`*Read`) and the builders that read a
session's rows into them (`session_read` and its parts)."""

from datetime import datetime
from pathlib import Path
from typing import Any, Literal, cast

from pydantic import field_validator, model_validator
from sqlalchemy import func
from sqlmodel import Field, Session, SQLModel, col, select

from app.models.settings import default_access_level
from app.models.tables import (
    AccessLevel,
    AgentKind,
    AgentSession,
    AgentSummary,
    ChainEntry,
    Effort,
    LimitPolicy,
    SessionEvent,
    SessionStatus,
    Stint,
    StintReason,
    WorktreeStatus,
    effective_access_level,
    session_worktree,
)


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
    def _not_empty(self) -> MessageCreate:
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
    last_event: EventRead | None = None
    # Subagents started in the current turn that haven't reported back, while the session is working.
    running_subagents: list[SubagentRead] = []
    # The current stint's latest plan (None until its agent writes one).
    plan: list[PlanItemRead] | None = None
    # The user's first message, which says what the session is for (clipped).
    task: str | None = None
    # The latest agent-written summary.
    summary: SummaryRead | None = None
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
    last_step: EventRead | None = None


# Event types that say what a session is doing. Usage, rate limits and subagent steps don't, and the
# turn's last message says more than its `completed` event.
ACTIVITY_TYPES = (
    "user_message",
    "message",
    "tool_use",
    "question",
    "error",
    "handoff",
    "handoff_offer",
    "limit_reached",
    "approval_request",
)


def last_activity(db: Session, session_id: str) -> SessionEvent | None:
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
    turn_start = (
        db.exec(
            select(func.max(SessionEvent.id)).where(
                SessionEvent.stint_id == stint_id, SessionEvent.type == "user_message"
            )
        ).one()
        or 0
    )
    started = [
        e
        for e in db.exec(
            select(SessionEvent)
            .where(
                SessionEvent.stint_id == stint_id,
                SessionEvent.type == "tool_use",
                col(SessionEvent.id) > turn_start,
                payload_field("name").in_(SUBAGENT_TOOLS),
            )
            .order_by(col(SessionEvent.id))
        )
        if not e.payload.get("parent_tool_use_id")
    ]
    if not started:
        return []
    finished = set(
        db.exec(
            select(payload_field("tool_use_id")).where(
                SessionEvent.stint_id == stint_id,
                SessionEvent.type == "tool_result",
                payload_field("tool_use_id").in_([e.payload["tool_use_id"] for e in started]),
            )
        )
    )
    running = []
    for event in started:
        tool_use_id = event.payload["tool_use_id"]
        if tool_use_id in finished:
            continue
        steps = db.exec(
            select(SessionEvent)
            .where(
                SessionEvent.stint_id == stint_id,
                col(SessionEvent.type).in_(["tool_use", "message"]),
                payload_field("parent_tool_use_id") == tool_use_id,
            )
            .order_by(col(SessionEvent.id).desc())
        ).all()
        tool_input = event.payload.get("input") or {}
        running.append(
            SubagentRead(
                tool_use_id=tool_use_id,
                kind=tool_input.get("subagent_type") or "Subagent",
                description=tool_input.get("description") or "",
                started_at=event.created_at,
                steps=len(steps),
                last_step=steps[0] if steps else None,  # type: ignore[arg-type]  # SQLModel validates the row into the read model
            )
        )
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
        effective_access_level=effective_access_level(
            agent_session.access_level, current.agent, default_level or default_access_level(db)
        ),
        native_session_id=current.native_session_id,
        reported_model=(reported.payload or {}).get("model") if reported else None,
        stints=[StintRead.model_validate(s) for s in stints],
        worktree=session_worktree(db, agent_session.id),  # type: ignore[arg-type]  # SQLModel validates the row into the read model
        last_event=last_activity(db, agent_session.id),  # type: ignore[arg-type]  # SQLModel validates the row into the read model
        running_subagents=(
            running_subagents(db, cast(int, current.id)) if agent_session.status == SessionStatus.WORKING else []
        ),
        plan=current_plan(db, cast(int, current.id)),  # a saved row's id
        task=session_task(db, agent_session.id),
        summary=latest_summary(db, agent_session.id),
    )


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
