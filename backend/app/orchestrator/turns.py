"""Running a turn: routing a message (agent commands, the hub's own, skills), starting the agent, consuming its
events, and saving and publishing every event and status change."""

import asyncio
import hashlib
from collections.abc import AsyncGenerator, Sequence
from contextlib import aclosing
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from sqlmodel import Session

from app.adapters.base import AgentAdapter, AgentEvent, EventType
from app.commands import Route, review_prompt, route
from app.files.attachments import Attachment, AttachmentError
from app.files.outputs import OutputFile, changes
from app.handoff import git_state, recent_images, with_brief
from app.model_list import is_unavailable_model_error
from app.models import AgentSession, SessionEvent, SessionStatus, Stint, Worktree, current_stint, session_worktree
from app.orchestrator.common import (
    AgentUnavailable,
    SessionBusy,
    SessionNotFound,
    StreamMessage,
    _event_message,
    _events,
    _limit_already_reached,
    _simulated_limit,
    log,
    session_workdir,
)
from app.skills import cached_codex_names, expand_command, load_capabilities

if TYPE_CHECKING:
    from app.orchestrator.base import OrchestratorBase
else:
    OrchestratorBase = object


# The event that ends a turn decides where the session rests afterwards.
RESTING_STATUS = {
    EventType.QUESTION: SessionStatus.WAITING_FOR_INPUT,
    EventType.COMPLETED: SessionStatus.COMPLETED,
    EventType.LIMIT_REACHED: SessionStatus.FAILED,  # unless the session hands off
    EventType.ERROR: SessionStatus.FAILED,
}
DIFF_REPLY_LIMIT = 40_000  # the hub's /diff reply


class _Turns(OrchestratorBase):
    """The orchestrator's turns (a mixin of `Orchestrator`)."""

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
            assert stint is not None  # every session has a stint
            command, carried, limit_known = self._route_message(db, session_id, stint, text, files)
            worktree = session_worktree(db, session_id)
            if not limit_known and (command is None or command.action == "agent"):
                adapter = self._turn_adapter(db, session_id, agent_session, stint, worktree)
        if await self._answered_without_agent(session_id, stint, command, text):
            return
        if command is not None and command.compact and not limit_known and adapter.native_session_id is None:
            self._notice(session_id, stint, "Nothing to compact yet: the conversation hasn't started.", "command")
            return
        command, answered = await self._with_review(session_id, stint, command, limit_known)
        if answered:
            return
        if command is not None and command.compact and not limit_known and hasattr(adapter, "compact_fallback"):
            adapter.compact_fallback = partial(self._compact_brief, session_id, command.rest)

        message: dict[str, Any] = {"text": text}
        if files:
            message["attachments"] = [f.to_json() for f in files]
        self._save_event(session_id, stint, AgentEvent(EventType.USER_MESSAGE, message))
        # Sent files stay with the session; unsent uploads can still be discarded.
        self.attachments.mark_sent(session_id, files)
        if limit_known:
            await self._limit_already_known(session_id, stint)
            return

        self._adapters[session_id] = adapter
        self._start_turn(session_id, stint, adapter, self._turn_events(adapter, stint, command, text, files, carried))

    @staticmethod
    def _route_message(
        db: Session, session_id: str, stint: Stint, text: str, files: Sequence[Attachment]
    ) -> tuple[Route | None, list[Attachment], bool]:
        """How the message runs (`app.commands.route`; None for a plain message), the images carried over from before
        a handoff, and whether the agent's usage limit is already known to be reached."""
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
        return command, carried, limit_known

    def _turn_adapter(
        self, db: Session, session_id: str, agent_session: AgentSession, stint: Stint, worktree: Worktree | None
    ) -> AgentAdapter:
        """The session's adapter (made for the stint if it has none yet), equipped for the turn."""
        adapter = self._adapters.get(session_id) or self._adapter_factory(
            agent_session, stint, session_workdir(db, agent_session)
        )
        if worktree is not None and hasattr(adapter, "review_base"):
            adapter.review_base = worktree.base_commit
        self._equip(session_id, adapter, self._level(agent_session, stint.agent))
        return adapter

    async def _answered_without_agent(self, session_id: str, stint: Stint, command: Route | None, text: str) -> bool:
        """True if the command is a notice or one the hub answers itself (no agent turn), after answering it."""
        if command is not None and command.action == "notice":
            self._notice(session_id, stint, command.message, "command")
            return True
        if command is not None and command.action == "hub":
            await self._answer_in_hub(session_id, stint, command, text)
            return True
        return False

    async def _with_review(
        self, session_id: str, stint: Stint, command: Route | None, limit_known: bool
    ) -> tuple[Route | None, bool]:
        """The command, with its request for the local model's `/code-review`; True when there is nothing to review
        and a notice said so instead."""
        if not (command is not None and command.review and not limit_known):
            return command, False
        prompt, problem = await self._review_request(session_id, command.rest)
        if prompt is None:
            self._notice(session_id, stint, problem, "command")
            return command, True
        return replace(command, prompt=prompt), False

    async def _limit_already_known(self, session_id: str, stint: Stint) -> None:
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

    def _turn_events(
        self,
        adapter: AgentAdapter,
        stint: Stint,
        command: Route | None,
        text: str,
        files: Sequence[Attachment],
        carried: Sequence[Attachment],
    ) -> AsyncGenerator[AgentEvent]:
        """The turn's events: one of the agent's commands, or the message (a skill expanded) as the conversation's
        start, after the brief, or as a reply."""
        if command is not None and command.prompt is None:
            return self._command_events(adapter, stint, command, text, files, carried)
        # A message starting with /name may name a skill; the agent gets it in a form it can run. A command
        # with the hub's own request (Codex's /init) is sent as that request.
        prompt = (
            command.prompt
            if command is not None and command.prompt
            else (expand_command(stint.agent, text, self.skills, cached_codex_names()))
        )
        if adapter.native_session_id is None:
            # An agent that waited after a handoff (or whose first turn never started) gets its brief first.
            return adapter.start_task(
                with_brief(stint.brief, prompt) if stint.brief else prompt, attachments=[*carried, *files]
            )
        return adapter.send_reply(prompt, attachments=files)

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
            assert agent_session is not None  # send() found it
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
            assert agent_session is not None  # send() found it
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
            assert row is not None
            row.native_session_id = adapter.native_session_id or row.native_session_id
            agent_session = db.get(AgentSession, session_id)
            assert agent_session is not None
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
                    status = _resting_status(event, status)
                    error = _turn_error(event, error)
                    if event.type is EventType.LIMIT_REACHED:
                        limit_reached = True
                    if event.type is EventType.STARTED:
                        self._record_started(stint, event)
                    known = await self._turn_files(session_id, event, known, generated)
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
            self._end_turn(session_id, stint, status, error, hand_off)
        if hand_off:
            await self._after_limit(session_id)

    def _record_started(self, stint: Stint, event: AgentEvent) -> None:
        """A turn's STARTED event: save the agent's session id, and keep what it says it can use (not in the event)."""
        # Codex only reports its thread id once the turn starts; save it so replies resume it.
        self._save_native_session_id(cast(int, stint.id), event.data.get("session_id"))  # a saved row's id
        # Claude lists what it can use this turn (skills, commands, MCP servers): kept for the
        # `/` menu, not in the saved event.
        capabilities = event.data.pop("capabilities", None)
        if capabilities:
            self._record_capabilities(stint.agent, capabilities)
        # Its MCP servers and tools (Claude's `init`): Settings' list, updated for free.
        if isinstance(mcp := event.data.pop("mcp_tools", None), dict):
            self._record_mcp_tools(stint.agent, mcp)

    async def _turn_files(
        self,
        session_id: str,
        event: AgentEvent,
        known: dict[str, OutputFile],
        generated: dict[tuple[int, str], str],
    ) -> dict[str, OutputFile]:
        """Keep a generated image and put the outputs folder's changes on the event; returns the folder as now known."""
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
            return current
        return known

    def _end_turn(
        self, session_id: str, stint: Stint, status: SessionStatus, error: str | None, hand_off: bool
    ) -> None:
        """However a turn ends: forget it, close its pending requests, learn about the model, set where it rests."""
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


def _resting_status(event: AgentEvent, status: SessionStatus) -> SessionStatus:
    """Where the session rests if the turn ends after this event: a stop rests at `ready`."""
    if event.type is EventType.ERROR and event.data.get("stopped"):
        return SessionStatus.READY
    return RESTING_STATUS.get(event.type, status)


def _turn_error(event: AgentEvent, error: str | None) -> str | None:
    """The turn's error so far, after this event."""
    if event.type is EventType.ERROR and not is_unavailable_model_error(error):
        # Keep an unavailable-model error over a later generic one ("exited before finishing").
        return event.data.get("message")
    return error


def _ends_turn(event: AgentEvent) -> bool:
    """How a turn ends on its own or when stopped (a pause replaces these with its question)."""
    return event.type in (EventType.COMPLETED, EventType.QUESTION) or (
        event.type is EventType.ERROR and bool(event.data.get("stopped"))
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
