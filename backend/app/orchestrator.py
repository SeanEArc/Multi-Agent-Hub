"""Runs agent turns in the background, saves their events and keeps session status current.

One orchestrator serves the whole app. A session's work is a sequence of stints, one
agent each; phase 3 runs one turn per session at a time, always on its latest stint.
When a turn ends in a usage limit, the next agent in the session's chain takes over
with a brief built by the hub (see app.handoff), or the user is asked first.
During a turn an agent may ask for approval (revision 7): the orchestrator keeps each pending request in memory, sets
the session `waiting_for_approval`, passes the user's answer (`answer_approval`) to the adapter, and pauses the
session when a request waits longer than HUB_APPROVAL_TIMEOUT, the user stops the turn or the backend stops.
Listeners (the UI's live stream) subscribe per session and receive every saved
event and status change.
"""

import asyncio
import contextlib
import hashlib
import logging
import time
from collections import defaultdict
from collections.abc import AsyncGenerator, Callable, Sequence
from contextlib import aclosing
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import Any

from sqlalchemy.engine import Engine
from sqlmodel import Session, col, select

from app.adapters.base import AgentAdapter, AgentEvent, Decision, EventType
from app.adapters.claude import ClaudeAdapter, ClaudeCliNotFound
from app.adapters.codex import CodexAdapter, CodexCliNotFound, find_codex
from app.adapters.ollama import OllamaAdapter, OllamaUnavailable, list_models_sync, pick_model
from app.commands import Route, review_prompt, route
from app.config import get_settings
from app.files.attachments import Attachment, AttachmentError, AttachmentStore
from app.files.documents import DocumentToolkit
from app.files.outputs import OutputFile, OutputsStore, changes
from app.handoff import build_brief, git_state, messages_brief, next_in_chain, recent_images, with_brief
from app.model_list import is_unavailable_model_error, record_availability, record_check
from app.models import (
    MCP_AGENTS,
    AccessLevel,
    AgentKind,
    AgentSession,
    AgentSummary,
    ChainEntry,
    EventRead,
    LimitPolicy,
    McpToolList,
    SessionEvent,
    SessionStatus,
    Stint,
    StintReason,
    WorktreeStatus,
    agent_effort,
    allowed_mcp_tools,
    current_plan,
    current_stint,
    default_access_level,
    effective_access_level,
    load_hub_settings,
    load_mcp_tools,
    mcp_list_stamp,
    save_mcp_tools,
    session_worktree,
    stint_effort,
    stint_model,
    utcnow,
)
from app.skills import SkillLibrary, cached_codex_names, expand_command, load_capabilities, record_capabilities
from app.summary import SUMMARY_INSTRUCTIONS, build_summary_prompt, total_tokens

log = logging.getLogger(__name__)

# Builds the adapter for a stint, running in `cwd` (the session's worktree or project folder).
AdapterFactory = Callable[[AgentSession, Stint, Path], AgentAdapter]

# The event that ends a turn decides where the session rests afterwards.
RESTING_STATUS = {
    EventType.QUESTION: SessionStatus.WAITING_FOR_INPUT,
    EventType.COMPLETED: SessionStatus.COMPLETED,
    EventType.LIMIT_REACHED: SessionStatus.FAILED,  # unless the session hands off
    EventType.ERROR: SessionStatus.FAILED,
}
STOP_TIMEOUT = 10.0
DIFF_REPLY_LIMIT = 40_000  # the hub's /diff reply
SUMMARY_TIMEOUT = 300.0
# The model check: the CLI agents whose models it tries, how many at once, and how long each may take.
CHECKABLE_AGENTS = {AgentKind.CLAUDE, AgentKind.CODEX}
MODEL_CHECK_CONCURRENCY = 4
MODEL_CHECK_TIMEOUT = 120.0


class SessionNotFound(LookupError):
    pass


class SummaryFailed(RuntimeError):
    pass


class _SummaryLimit(Exception):
    """The agent asked for a summary is out of usage; the next one in the chain is tried."""


class SessionBusy(RuntimeError):
    pass


class AgentUnavailable(RuntimeError):
    pass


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


def default_adapter_factory(session: AgentSession, stint: Stint, cwd: Path) -> AgentAdapter:
    settings = get_settings()
    # The hub library's skills that are on for this agent (app.skills).
    library = SkillLibrary(settings.skills_dir)
    # The session's attachments: Claude reads them through --add-dir, the local model as a read root. Codex's
    # sandbox already lets it read anywhere, so it only gets the paths.
    try:
        attachments_dir: Path | None = AttachmentStore(settings.attachments_dir).session_dir(session.id)
    except TypeError, ValueError:
        attachments_dir = None
    try:
        match stint.agent:
            case AgentKind.CLAUDE:
                return ClaudeAdapter(
                    cwd,
                    model=stint.model,
                    native_session_id=stint.native_session_id,
                    permission_mode=settings.claude_permission_mode,
                    effort=stint.effort,
                    plugin_dirs=[d for d in [library.claude_plugin_dir()] if d],
                    plugin_source=lambda: [d for d in [library.claude_plugin_dir()] if d],
                    add_dirs=[d for d in [attachments_dir] if d],
                    idle_timeout=settings.claude_idle_timeout,
                )
            case AgentKind.CODEX:
                return CodexAdapter(
                    cwd,
                    model=stint.model,
                    native_session_id=stint.native_session_id,
                    sandbox=settings.codex_sandbox,
                    command=[find_codex(settings.codex_path)],
                    effort=stint.effort,
                    skill_instructions=library.instructions(AgentKind.CODEX),
                    idle_timeout=settings.codex_idle_timeout,
                )
            case AgentKind.OLLAMA:
                # Checking the server here lets the handoff chain skip the local model when Ollama is off.
                models = list_models_sync(settings.ollama_url)
                model = pick_model(models, stint.model, settings.ollama_model)
                capable = next((m["tools"] for m in models if m["name"] == model), None)
                sees = next((m.get("vision") for m in models if m["name"] == model), None)
                return OllamaAdapter(
                    cwd,
                    model=model,
                    native_session_id=stint.native_session_id,
                    history_dir=settings.local_dir,
                    base_url=settings.ollama_url,
                    num_ctx=settings.ollama_num_ctx,
                    think=settings.ollama_think,
                    # Unknown (an older Ollama) is tried with tools; only a model known to lack them chats.
                    tools=capable is not False,
                    max_rounds=settings.ollama_max_rounds,
                    command_timeout=settings.ollama_command_timeout,
                    skill_instructions=library.instructions(AgentKind.OLLAMA),
                    skill_roots=library.read_roots(AgentKind.OLLAMA),
                    vision=sees,
                    attachments_dir=attachments_dir,
                )
    except (ClaudeCliNotFound, CodexCliNotFound, OllamaUnavailable) as exc:
        raise AgentUnavailable(str(exc)) from exc
    raise AgentUnavailable(f"The {stint.agent} agent is not supported yet")


class Orchestrator:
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

    async def send(self, session_id: str, text: str, attachment_ids: Sequence[str] = ()) -> None:
        """Start the task, or reply to it if it already started. Returns once the turn is running.

        A message starting with `/name` may be one of the agent's commands (`app.commands.route`; the hub's own for
        the local model) or a skill (`expand_command`); anything else is sent as typed. `attachment_ids` name files
        uploaded for this message (`app.files.attachments`); AttachmentError if one is unknown or can't go with a command.
        """
        if self.is_running(session_id):
            raise SessionBusy("A turn is already running for this session")
        with Session(self._engine) as db:
            agent_session = db.get(AgentSession, session_id)
            if agent_session is None:
                raise SessionNotFound(session_id)
            files = self.attachments.load(session_id, attachment_ids)
            stint = current_stint(db, session_id)
            command = route(stint.agent, text, load_capabilities(db, stint.agent))
            if files and command is not None and not _takes_attachments(command):
                raise AttachmentError(f"Files can't be attached to /{command.name}; send them in a normal message.")
            # A new agent that waited after a handoff gets the images from the user's last messages again.
            carried = (
                recent_images(_events(db, session_id), exclude=[f.id for f in files])
                if stint.brief and not stint.native_session_id
                else []
            )
            # A command answered without a model request still runs once the limit is reached (/usage then).
            limit_known = _limit_already_reached(db, stint) and not (command is not None and command.local)
            worktree = session_worktree(db, session_id)
            if not limit_known and (command is None or command.action == "agent"):
                adapter = self._adapters.get(session_id) or self._adapter_factory(
                    agent_session, stint, session_workdir(db, agent_session)
                )
                if worktree is not None and hasattr(adapter, "review_base"):
                    adapter.review_base = worktree.base_commit
                self._equip(session_id, adapter, self._level(agent_session, stint.agent))
        if command is not None and command.action == "notice":
            self._notice(session_id, stint, command.message, "command")
            return
        if command is not None and command.action == "hub":
            await self._answer_in_hub(session_id, stint, command, text)
            return
        if command is not None and command.compact and not limit_known and adapter.native_session_id is None:
            self._notice(session_id, stint, "Nothing to compact yet: the conversation hasn't started.", "command")
            return
        if command is not None and command.review and not limit_known:
            prompt, problem = await self._review_request(session_id, command.rest)
            if prompt is None:
                self._notice(session_id, stint, problem, "command")
                return
            command = replace(command, prompt=prompt)
        if command is not None and command.compact and hasattr(adapter, "compact_fallback"):
            adapter.compact_fallback = partial(self._compact_brief, session_id, command.rest)

        message: dict[str, Any] = {"text": text}
        if files:
            message["attachments"] = [f.to_json() for f in files]
        self._save_event(session_id, stint, AgentEvent(EventType.USER_MESSAGE, message))
        # Sent files stay with the session; unsent uploads can still be discarded.
        self.attachments.mark_sent(session_id, files)
        if limit_known:
            # Codex reports a reached limit only after a turn; don't spend a turn finding out again.
            self._save_event(
                session_id,
                stint,
                AgentEvent(
                    EventType.LIMIT_REACHED,
                    {
                        "message": "The usage limit was already reached, so this message was not sent to this agent.",
                    },
                ),
            )
            await self._after_limit(session_id)
            return

        self._adapters[session_id] = adapter
        if command is not None and command.prompt is None:
            events = self._command_events(adapter, stint, command, text, files, carried)
        else:
            # A message starting with /name may name a skill; the agent gets it in a form it can run. A command
            # with the hub's own request (Codex's /init) is sent as that request.
            prompt = (
                command.prompt
                if command is not None and command.prompt
                else (expand_command(stint.agent, text, self.skills, cached_codex_names()))
            )
            if adapter.native_session_id is None:
                # An agent that waited after a handoff (or whose first turn never started) gets its brief first.
                events = adapter.start_task(
                    with_brief(stint.brief, prompt) if stint.brief else prompt, attachments=[*carried, *files]
                )
            else:
                events = adapter.send_reply(prompt, attachments=files)
        self._start_turn(session_id, stint, adapter, events)

    @staticmethod
    def _command_events(
        adapter: AgentAdapter,
        stint: Stint,
        command: Route,
        text: str,
        files: Sequence[Attachment] = (),
        carried: Sequence[Attachment] = (),
    ) -> AsyncGenerator[AgentEvent]:
        """One of the agent's own commands. Codex's run through its app server (`run_command`). Claude's are sent as
        typed: a command must start the prompt, so it never goes behind a brief. Before the conversation starts, a
        command with no model request runs as a one-off, and any other gets the waiting brief after it, as its
        arguments (they stay in the conversation). Attached files go with a command sent as a turn."""
        if command.adapter:
            return adapter.run_command(text)
        if adapter.native_session_id is not None:
            return adapter.send_reply(text, attachments=files)
        if command.local:
            return adapter.run_command(text)
        if stint.brief:
            return adapter.start_task(f"{text}\n\n{stint.brief}", attachments=[*carried, *files])
        return adapter.start_task(text, attachments=files)

    async def _answer_in_hub(self, session_id: str, stint: Stint, command: Route, text: str) -> None:
        """A command the hub answers itself, with no agent turn and no change of status: `/diff` shows the session's
        changes (against the worktree's base commit, so committed work on the branch shows too)."""
        with Session(self._engine) as db:
            agent_session = db.get(AgentSession, session_id)
            worktree = session_worktree(db, session_id)
            problem = ""
            try:
                workdir = session_workdir(db, agent_session)
            except AgentUnavailable as exc:
                workdir, problem = None, str(exc)
        self._save_event(session_id, stint, AgentEvent(EventType.USER_MESSAGE, {"text": text}))
        git = await git_state(workdir, worktree.base_commit if worktree else None) if workdir else None
        if workdir is None:
            reply = f"Can't show the changes: {problem}"
        elif git is None:
            reply = "This folder isn't a git repository, so there are no changes to show."
        elif not git.status.strip() and not git.diff.strip():
            reply = "No changes: the working tree is clean."
        else:
            since = "the branch's starting point" if worktree else "the last commit"
            diff = (
                git.diff
                if len(git.diff) <= DIFF_REPLY_LIMIT
                else (git.diff[:DIFF_REPLY_LIMIT] + f"\n... (cut at {DIFF_REPLY_LIMIT // 1000}k characters)")
            )
            reply = f"## Changes since {since}\n\n```\n{git.status.rstrip()}\n```\n\n" + (
                f"```diff\n{diff.rstrip()}\n```" if diff.strip() else "No changes to tracked files."
            )
        self._save_event(
            session_id,
            stint,
            AgentEvent(EventType.MESSAGE, {"text": reply, "parent_tool_use_id": None, "command": command.name}),
        )

    def _notice(self, session_id: str, stint: Stint, message: str, reason: str) -> None:
        self._save_event(session_id, stint, AgentEvent(EventType.NOTICE, {"message": message, "reason": reason}))

    async def _review_request(self, session_id: str, rest: str) -> tuple[str | None, str]:
        """The local model's `/code-review` request with the session's changes (against the worktree's base
        commit), or `(None, why)` when there is nothing to review."""
        with Session(self._engine) as db:
            agent_session = db.get(AgentSession, session_id)
            worktree = session_worktree(db, session_id)
            try:
                workdir = session_workdir(db, agent_session)
            except AgentUnavailable as exc:
                return None, f"Can't review the changes: {exc}"
        git = await git_state(workdir, worktree.base_commit if worktree else None)
        if git is None:
            return None, "This folder isn't a git repository, so there are no changes to review."
        if not git.status.strip() and not git.diff.strip():
            return None, "No changes to review: the working tree is clean."
        since = "the branch's starting point" if worktree else "the last commit"
        return review_prompt(rest, git, since), ""

    async def _compact_brief(self, session_id: str, focus: str) -> str:
        """The hub's own summary of the session, for when the local model can't write one for `/compact`."""
        with Session(self._engine) as db:
            agent_session = db.get(AgentSession, session_id)
            stint = current_stint(db, session_id)
            events = db.exec(
                select(SessionEvent).where(SessionEvent.session_id == session_id).order_by(col(SessionEvent.id))
            ).all()
            workdir = session_workdir(db, agent_session)
            worktree = session_worktree(db, session_id)
        git = await git_state(workdir, base=worktree.base_commit if worktree else None)
        return build_brief(
            events, stint.id, stint.agent, stint.agent, StintReason.MANUAL, git, focus or None, compact=True
        )

    async def handoff(
        self,
        session_id: str,
        agent: AgentKind,
        model: str | None,
        note: str | None = None,
        *,
        brief: bool = True,
        wait: bool = False,
        effort: str | None = None,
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

    def set_effort(self, session_id: str, effort: str | None) -> None:
        """Use `effort` from the session's next turn on (the stint is saved by the caller); a running turn keeps its own."""
        adapter = self._adapters.get(session_id)
        if adapter is not None and hasattr(adapter, "effort"):
            adapter.effort = effort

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
                plan = current_plan(db, current.id)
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
                        last_event_id=events[-1].id if events else 0,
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
        card = (pending.get(first) or next(iter(pending.values()))).card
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
                last_id = row.id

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

    def _level(self, agent_session: AgentSession, agent: AgentKind) -> AccessLevel:
        """The access level `agent` runs at in the session: its own, else the Settings default, else HUB_ACCESS_LEVEL."""
        with Session(self._engine) as db:
            return effective_access_level(agent_session.access_level, agent, default_access_level(db))

    def _equip(self, session_id: str, adapter: AgentAdapter, level: AccessLevel = AccessLevel.PROJECT) -> None:
        """Before a turn: give the adapter the session's access level (a change made during a turn applies here, from
        the next one), make the session's outputs folder (it must exist when the agent starts: Claude adds only folders
        that exist, Codex's sandbox needs it as a writable root) and give the adapter it and hub-doc."""
        adapter.access_level = level
        with Session(self._engine) as db:
            adapter.mcp_tools = allowed_mcp_tools(db, getattr(adapter, "kind", None))
            adapter.mcp_list_stamp = mcp_list_stamp(db, getattr(adapter, "kind", None))
        try:
            outputs = self.outputs.folder(session_id, create=True)
        except OSError, ValueError:
            log.exception("Couldn't make the outputs folder for session %s", session_id)
            return
        # hub-doc reads only the session's attachments (outputs' parent), its outputs and its working folder.
        workdir = getattr(adapter, "cwd", None)
        roots = (outputs.parent, outputs, *([Path(workdir)] if workdir else []))
        adapter.documents = self.documents.access(outputs, read_roots=roots)

    def _keep_image(self, session_id: str, event: AgentEvent, generated: dict[tuple[int, str], str]) -> None:
        """A generated image's result (`image.source`, a file in the agent's own images folder): copy the file into
        the session's attachments and put the attachment on the event in its place, or make the result an error."""
        image = event.data["image"]
        source = image.pop("source", None)
        if not isinstance(source, str):
            return
        try:
            attachment = self.attachments.import_image(session_id, Path(source))
            path = Path(attachment.path)
            generated[(attachment.size, _sha256(path))] = attachment.id
        except (AttachmentError, OSError, ValueError) as exc:
            log.warning("Couldn't keep the image %s for session %s: %s", source, session_id, exc)
            event.data["is_error"] = True
            event.data["content"] = f"The hub couldn't copy the image: {exc}"
            return
        image["attachment"] = attachment.to_json()

    def _output_files(self, session_id: str) -> dict[str, OutputFile]:
        try:
            return {file.name: file for file in self.outputs.list(session_id)}
        except OSError, ValueError:
            log.exception("Couldn't list the outputs folder for session %s", session_id)
            return {}

    def _start_turn(
        self, session_id: str, stint: Stint, adapter: AgentAdapter, events: AsyncGenerator[AgentEvent]
    ) -> None:
        with Session(self._engine) as db:
            # Claude's id is chosen when the turn starts; Codex's arrives later in its STARTED event.
            row = db.get(Stint, stint.id)
            row.native_session_id = adapter.native_session_id or row.native_session_id
            agent_session = db.get(AgentSession, session_id)
            agent_session.status = SessionStatus.WORKING
            db.add_all([row, agent_session])
            db.commit()
        self._publish(session_id, StreamMessage("status", {"status": SessionStatus.WORKING}))
        if stint.agent in self.simulate_limit:
            events = _simulated_limit(events)
        self._tasks[session_id] = asyncio.create_task(self._consume(session_id, stint, events))

    async def _consume(self, session_id: str, stint: Stint, events: AsyncGenerator[AgentEvent]) -> None:
        status = SessionStatus.FAILED  # if the turn ends without saying how
        limit_reached = False
        hand_off = False
        error: str | None = None
        try:
            # Before the agent starts (it does on the first event), so only this turn's changes are reported.
            known = await asyncio.to_thread(self._output_files, session_id)
            # The images generated this turn, as (size, sha256) → attachment id, to spot the agent's own copy of one.
            generated: dict[tuple[int, str], str] = {}
            async with aclosing(events):
                async for event in events:
                    if session_id in self._paused and _ends_turn(event):
                        continue  # the pause's question ends it instead (below)
                    if event.type is EventType.ERROR and event.data.get("stopped"):
                        status = SessionStatus.READY
                    else:
                        status = RESTING_STATUS.get(event.type, status)
                    if event.type is EventType.ERROR and not is_unavailable_model_error(error):
                        # Keep an unavailable-model error over a later generic one ("exited before finishing").
                        error = event.data.get("message")
                    if event.type is EventType.LIMIT_REACHED:
                        limit_reached = True
                    if event.type is EventType.STARTED:
                        # Codex only reports its thread id once the turn starts; save it so replies resume it.
                        self._save_native_session_id(stint.id, event.data.get("session_id"))
                        # Claude lists what it can use this turn (skills, commands, MCP servers): kept for the
                        # `/` menu, not in the saved event.
                        capabilities = event.data.pop("capabilities", None)
                        if capabilities:
                            self._record_capabilities(stint.agent, capabilities)
                        # Its MCP servers and tools (Claude's `init`): Settings' list, updated for free.
                        if isinstance(mcp := event.data.pop("mcp_tools", None), dict):
                            self._record_mcp_tools(stint.agent, mcp)
                    if event.type is EventType.TOOL_RESULT and isinstance(event.data.get("image"), dict):
                        await asyncio.to_thread(self._keep_image, session_id, event, generated)
                    if event.type is EventType.TOOL_RESULT or event.type in RESTING_STATUS:
                        # Files written to the outputs folder since the last look, for the transcript: by this tool,
                        # or (at the turn's end) by something no result reported, such as a background command.
                        current = await asyncio.to_thread(self._output_files, session_id)
                        if changed := changes(known, current):
                            if generated:
                                await asyncio.to_thread(_mark_image_copies, changed, current, generated)
                            event.data["output_files"] = changed
                        known = current
                    self._save_event(session_id, stint, event)
                    if event.type is EventType.APPROVAL_REQUEST:
                        self._hold(session_id, stint, event.data)
            if (paused := self._paused.pop(session_id, None)) is not None:
                self._save_event(session_id, stint, AgentEvent(EventType.QUESTION, {"text": paused, "paused": True}))
                status = SessionStatus.WAITING_FOR_INPUT
            hand_off = limit_reached and status is SessionStatus.FAILED
        except Exception as exc:
            log.exception("Turn failed for session %s", session_id)
            self._save_event(session_id, stint, AgentEvent(EventType.ERROR, {"message": f"Agent run failed: {exc}"}))
            status = SessionStatus.FAILED
        finally:
            self._tasks.pop(session_id, None)
            self._paused.pop(session_id, None)
            # Requests the agent never got an answer to (its process ended): no longer pending.
            for approval_id, approval in self._take_approvals(session_id).items():
                self._resolved(session_id, approval.stint, approval_id, "deny", "stop")
            if session_id in self._stopped:
                self._stopped.discard(session_id)
                # Denying a request can let the agent finish the turn before the stop arrives.
                if status is not SessionStatus.FAILED:
                    status = SessionStatus.READY
            # Before the status, so whoever sees the turn end also sees what it taught about the model.
            self._learn_model(stint, status, error)
            if not hand_off:
                self._set_status(session_id, status)
        if hand_off:
            await self._after_limit(session_id)

    def _record_capabilities(self, agent: AgentKind, capabilities: dict[str, Any]) -> None:
        try:
            with Session(self._engine) as db:
                record_capabilities(db, agent, capabilities)
        except Exception:
            log.exception("Could not record what %s can use", agent)

    def _record_mcp_tools(self, agent: AgentKind, tools: dict[str, Any]) -> None:
        try:
            with Session(self._engine) as db:
                save_mcp_tools(db, agent, McpToolList.model_validate(tools))
        except Exception:
            log.exception("Could not record the MCP tools of %s", agent)

    async def refresh_mcp_tools(self, agent: AgentKind, cwd: Path, timeout: float) -> McpToolList:
        """Ask the agent's CLI for its MCP servers and tools (no model turn, a short-lived process through the adapter
        factory's adapter and its Runner) and store the list. AgentUnavailable if the CLI can't run (or the agent has
        no MCP), `mcp_tools.McpListError` if it fails; the stored list is then kept."""
        if agent not in MCP_AGENTS:
            raise AgentUnavailable(f"The {agent} agent has no MCP servers")
        session = AgentSession(title="MCP tools", project_path=str(cwd))
        adapter = self._adapter_factory(session, Stint(session_id="", seq=0, agent=agent, reason=StintReason.NEW), cwd)
        tools = await adapter.mcp_tool_list(timeout)
        with Session(self._engine) as db:
            previous = load_mcp_tools(db).get(agent.value)
            if agent is AgentKind.CLAUDE and previous is not None:
                # A refresh runs outside any project, so it sees only user-level servers: a project's servers that a
                # session's `init` reported stay listed (the refresh wins for the servers it lists).
                listed = {s.name for s in tools.servers}
                tools = McpToolList(servers=[*tools.servers, *(s for s in previous.servers if s.name not in listed)])
            save_mcp_tools(db, agent, tools)
        return tools

    def _learn_model(self, stint: Stint, status: SessionStatus, error: str | None) -> None:
        """Remember whether the stint's chosen model worked on the user's plan, for the model pickers."""
        if not stint.model or stint.agent not in CHECKABLE_AGENTS:
            return
        if status is SessionStatus.FAILED and is_unavailable_model_error(error):
            available, note = False, error
        elif status in (SessionStatus.COMPLETED, SessionStatus.WAITING_FOR_INPUT):
            available, note = True, None
        else:
            return
        try:
            with Session(self._engine) as db:
                record_availability(db, stint.agent, stint.model, available, note)
        except Exception:
            log.exception("Could not record whether model %s is available", stint.model)

    def is_checking(self, agent: AgentKind) -> bool:
        return agent in self._checking

    async def check_models(self, agent: AgentKind, models: list[str], cwd: Path) -> None:
        """Send each model a tiny one-off prompt and record whether the user's plan can use it.

        Uses a little of the user's usage, so it runs only when asked. Raises AgentUnavailable if the
        CLI can't run at all, SessionBusy if a check for the agent is already running.
        """
        if agent not in CHECKABLE_AGENTS:
            raise AgentUnavailable(f"Models can't be checked for the {agent} agent")
        if agent in self._checking:
            raise SessionBusy("A model check for this agent is already running")
        self._checking.add(agent)
        try:
            check_session = AgentSession(title="Model check", project_path=str(cwd))
            # Fails fast (AgentUnavailable) when the CLI isn't installed, before any model is tried.
            self._adapter_factory(check_session, Stint(session_id="", seq=0, agent=agent, reason=StintReason.NEW), cwd)
            gate = asyncio.Semaphore(MODEL_CHECK_CONCURRENCY)

            async def check(model: str) -> tuple[str, bool | None, str | None]:
                async with gate:
                    stint = Stint(session_id="", seq=0, agent=agent, model=model, reason=StintReason.NEW)
                    try:
                        adapter = self._adapter_factory(check_session, stint, cwd)
                        return (model, *await self._probe(adapter))
                    except Exception as exc:  # one model's failure must not stop the others
                        log.exception("Model check failed for %s", model)
                        return model, None, str(exc)

            results = await asyncio.gather(*(check(m) for m in models))
            with Session(self._engine) as db:
                for model, available, note in results:
                    record_availability(db, agent, model, available, note)
                record_check(db, agent)
        finally:
            self._checking.discard(agent)

    @staticmethod
    async def _probe(adapter: AgentAdapter) -> tuple[bool | None, str | None]:
        """(True, None) if the model answered, (False, why) if the plan can't use it, (None, why) if unclear."""
        events = adapter.summarize("Reply with the single word OK.", "Reply with the single word OK and nothing else.")
        try:
            async with asyncio.timeout(MODEL_CHECK_TIMEOUT), aclosing(events):
                async for event in events:
                    match event.type:
                        case EventType.COMPLETED | EventType.QUESTION:
                            return True, None
                        case EventType.LIMIT_REACHED:
                            return None, "Out of usage during the check; try again after the limit resets."
                        case EventType.ERROR:
                            message = event.data.get("message") or "The model returned an error"
                            return (False if is_unavailable_model_error(message) else None), message
        except TimeoutError:
            await adapter.stop()
            return None, "The model took too long to answer."
        return None, "The model ended without answering."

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
                effort=stint_effort(db, entry.agent, entry.effort),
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
            with Session(self._engine) as db:
                agent_session = db.get(AgentSession, session_id)
                previous = current_stint(db, session_id)
                events = db.exec(
                    select(SessionEvent).where(SessionEvent.session_id == session_id).order_by(col(SessionEvent.id))
                ).all()
                workdir = session_workdir(db, agent_session)
                worktree = session_worktree(db, session_id)
                # The brief is about the last stint that did anything: switching twice in a row must not
                # describe the idle stint in between (which never ran a turn) instead of the real last agent.
                ran = {e.stint_id for e in events if e.type != EventType.HANDOFF}
                stints = db.exec(
                    select(Stint).where(Stint.session_id == session_id).order_by(col(Stint.seq).desc())
                ).all()
                source = next((s for s in stints if s.id in ran), previous)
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
                        events, source.id, source.agent, target.agent, reason, git, note, wait=wait
                    )
                elif messages:
                    stint.brief = messages_brief(events, target.agent)
                with Session(self._engine) as db:
                    ended = db.get(Stint, previous.id)
                    ended.ended_at = utcnow()
                    db.add_all([ended, stint])
                    db.commit()
                    db.refresh(stint)
                replaced, self._adapters[session_id] = self._adapters.get(session_id), adapter
                if replaced is not adapter:
                    await _close(replaced)  # the previous agent's process (Codex's app server) ends with its stint
                self._save_event(
                    session_id,
                    stint,
                    AgentEvent(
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
                    ),
                )
                if wait:
                    self._set_status(session_id, SessionStatus.READY)
                    return
                if note and note.strip():
                    self._save_event(session_id, stint, AgentEvent(EventType.USER_MESSAGE, {"text": note.strip()}))
                first = stint.brief if stint.brief else (note.strip() if note and note.strip() else "Continue.")
                # With a brief, the images the user showed the previous agent go along again.
                images = recent_images(events) if stint.brief else []
                self._equip(session_id, adapter, self._level(agent_session, stint.agent))
                self._start_turn(session_id, stint, adapter, adapter.start_task(first, attachments=images))
            except Exception as exc:
                log.exception("Handoff failed for session %s", session_id)
                self._save_event(
                    session_id, previous, AgentEvent(EventType.ERROR, {"message": f"Handoff failed: {exc}"})
                )
                self._set_status(session_id, SessionStatus.FAILED)
                raise
        finally:
            self._handing_off.discard(session_id)

    # SQLite writes are small and fast in WAL mode, so they run inline on the event loop.
    def _save_event(self, session_id: str, stint: Stint, event: AgentEvent) -> None:
        with Session(self._engine) as db:
            row = SessionEvent(
                session_id=session_id,
                stint_id=stint.id,
                agent=stint.agent,
                type=event.type,
                payload=event.data,
                raw=event.raw,
            )
            db.add(row)
            db.commit()
            db.refresh(row)
        self._publish(session_id, _event_message(row))

    def _save_native_session_id(self, stint_id: int, native_id: str | None) -> None:
        if not native_id:
            return
        with Session(self._engine) as db:
            stint = db.get(Stint, stint_id)
            if stint is None or stint.native_session_id == native_id:
                return
            stint.native_session_id = native_id
            db.add(stint)
            db.commit()

    def _set_status(self, session_id: str, status: SessionStatus) -> None:
        with Session(self._engine) as db:
            agent_session = db.get(AgentSession, session_id)
            if agent_session is None:
                return
            agent_session.status = status
            db.add(agent_session)
            db.commit()
        self._publish(session_id, StreamMessage("status", {"status": status}))

    def _publish(self, session_id: str, message: StreamMessage) -> None:
        for queue in self._listeners.get(session_id, ()):
            queue.put_nowait(message)


async def _close(adapter: AgentAdapter | None) -> None:
    """The adapter's close hook; a failure is logged, never raised (it runs while deleting or handing off)."""
    if adapter is None:
        return
    try:
        await adapter.close()
    except Exception:
        log.exception("Closing the %s adapter failed", adapter.kind)


def _cancel(timer: asyncio.Task[None] | None) -> None:
    if timer is not None and not timer.done():
        timer.cancel()


def _ends_turn(event: AgentEvent) -> bool:
    """How a turn ends on its own or when stopped (a pause replaces these with its question)."""
    return event.type in (EventType.COMPLETED, EventType.QUESTION) or (
        event.type is EventType.ERROR and bool(event.data.get("stopped"))
    )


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


def _events(db: Session, session_id: str) -> list[SessionEvent]:
    return list(
        db.exec(select(SessionEvent).where(SessionEvent.session_id == session_id).order_by(col(SessionEvent.id))).all()
    )


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as file:
        for chunk in iter(lambda: file.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _mark_image_copies(
    changed: list[dict[str, Any]], files: dict[str, OutputFile], generated: dict[tuple[int, str], str]
) -> None:
    """Mark an output the agent created as a copy of an image it generated this turn (`image`: the attachment id), so
    the transcript shows the picture once. Only files of a generated image's size are read."""
    sizes = {size for size, _ in generated}
    for change in changed:
        file = files.get(change["name"])
        if file is None or change["change"] != "created" or file.size not in sizes:
            continue
        try:
            match = generated.get((file.size, _sha256(Path(file.path))))
        except OSError:
            continue
        if match:
            change["image"] = match


def _takes_attachments(command: Route) -> bool:
    """Files can go with a command only when it is sent to the agent as a turn (Claude's pass-through commands);
    the hub's answers, notes, one-offs and app-server commands have nowhere to put them."""
    return command.action == "agent" and not (command.adapter or command.local or command.compact or command.review)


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
