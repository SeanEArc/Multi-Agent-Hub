"""The interface every agent (Claude, Codex, Ollama) implements.

The orchestrator only talks to this interface, so how an agent is driven
(headless CLI, pseudo-terminal, API) can change without touching handoff,
the UI or history. An adapter instance belongs to one session and is created
with that session's working directory and model.
"""

from abc import ABC, abstractmethod
from collections.abc import AsyncGenerator, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from app.files.attachments import Attachment
from app.files.documents import DocumentAccess
from app.models import AgentKind


class EventType(StrEnum):
    USER_MESSAGE = "user_message"  # recorded by the orchestrator, not emitted by adapters
    HANDOFF = "handoff"  # orchestrator: a new agent took over (divider in the transcript)
    HANDOFF_OFFER = "handoff_offer"  # orchestrator: a limit was hit and the user must confirm the handoff
    STARTED = "started"
    MESSAGE = "message"  # assistant text
    TOOL_USE = "tool_use"
    TOOL_RESULT = "tool_result"
    PLAN = "plan"  # the agent's to-do list, whole each time: {items: [{text, status: pending|in_progress|completed}]}
    PERMISSION_DENIED = "permission_denied"  # a tool call needed approval and was refused
    QUESTION = "question"  # turn ended waiting for user input
    RATE_LIMIT = "rate_limit"  # usage-window status; early warning before a limit
    USAGE = "usage"  # token / cost info for the turn
    MODEL = "model"  # the model the agent used, when only the agent knows it (Codex's thread reply or reroute)
    LIMIT_REACHED = "limit_reached"  # usage limit hit; triggers handoff
    ERROR = "error"
    COMPLETED = "completed"
    # A note from the hub shown in the transcript, such as the local model's conversation being shortened
    # to fit its context: {message, reason}. Doesn't end the turn.
    NOTICE = "notice"


@dataclass
class AgentEvent:
    type: EventType
    data: dict[str, Any] = field(default_factory=dict)
    # Untouched event from the CLI, stored for debugging and later re-parsing.
    raw: dict[str, Any] | None = None


class AgentAdapter(ABC):
    kind: AgentKind
    # Set by the orchestrator before each turn: the session's outputs folder and the hub-doc toolkit
    # (`app.files.documents`). Each adapter hands them over its agent's way: environment, instructions, write access.
    documents: DocumentAccess | None = None

    @abstractmethod
    def start_task(self, prompt: str, attachments: Sequence[Attachment] = ()) -> AsyncGenerator[AgentEvent]:
        """Start a new task and stream its events until the turn ends.

        `attachments` are files the user attached to this message (`app.files.attachments`); each adapter hands them
        over its agent's own way (content blocks, `-i`, Ollama's `images`) and lists the rest by path.
        """

    @abstractmethod
    def send_reply(self, reply: str, attachments: Sequence[Attachment] = ()) -> AsyncGenerator[AgentEvent]:
        """Answer the agent's question (or continue the task) and stream the resulting events."""

    def summarize(self, prompt: str, instructions: str) -> AsyncGenerator[AgentEvent]:
        """A one-off, read-only call outside the session's conversation, which it neither resumes nor joins.

        `instructions` replace the agent's usual headless prompt. Used for the session summary.
        """
        raise NotImplementedError(f"The {self.kind} agent can't write summaries")

    def run_command(self, command: str) -> AsyncGenerator[AgentEvent]:
        """Run one of the agent's own commands that needs no conversation (Claude's `/context`, `/usage`) as a
        one-off that isn't saved, for a session whose conversation hasn't started yet."""
        raise NotImplementedError(f"The {self.kind} agent has no commands of its own to run")

    @abstractmethod
    async def stop(self) -> None:
        """Stop the running turn, including any child processes."""

    async def close(self) -> None:
        """Release what the adapter keeps between turns (Codex's app server). The orchestrator calls it when the
        session is deleted or hands off to another agent, and when the backend stops."""

    @property
    @abstractmethod
    def native_session_id(self) -> str | None:
        """The agent's own session id, once known, so the task can be resumed."""
