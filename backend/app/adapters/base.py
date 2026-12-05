"""The interface every agent (Claude, Codex, Ollama) implements.

The orchestrator only talks to this interface, so how an agent is driven
(headless CLI, pseudo-terminal, API) can change without touching handoff,
the UI or history. An adapter instance belongs to one session and is created
with that session's working directory and model.
"""

import asyncio
import uuid
from abc import ABC, abstractmethod
from collections.abc import AsyncGenerator, Callable, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Literal

from app.files.attachments import Attachment
from app.files.documents import DocumentAccess
from app.models import AccessLevel, AgentKind, McpToolList

# The answers an approval card can get. `allow_session` is offered only where the agent remembers it for the session.
Decision = Literal["allow", "allow_session", "deny"]
CLIP = 2000  # characters kept of each text in a card's detail (the agent gets the whole request back)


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
    # Revision 7. The agent asks the user during a turn and waits (the turn goes on streaming):
    # {approval_id, agent, kind: command|file_change|tool|mcp|folder|web, title, detail, reason, choices}, where
    # `choices` are the decisions `answer_approval` takes for it. Built with `approval_request`.
    APPROVAL_REQUEST = "approval_request"
    # A request was answered: {approval_id, decision, by: user|timeout|stop|reviewer}. The orchestrator saves it for the
    # user's answers, timeouts and stops; an adapter emits it only for its agent's own reviewer (Codex's auto_review,
    # with no card before it), adding {risk, authorization, rationale, command}.
    APPROVAL_RESOLVED = "approval_resolved"


@dataclass
class AgentEvent:
    type: EventType
    data: dict[str, Any] = field(default_factory=dict)
    # Untouched event from the CLI, stored for debugging and later re-parsing.
    raw: dict[str, Any] | None = None
    # Work its adapter runs off the event loop before yielding it (`prepared`): saving an MCP result's images, which
    # also completes `data` and strips the base64 from `raw`.
    prepare: Callable[[], None] | None = field(default=None, repr=False, compare=False)


async def prepared(event: AgentEvent) -> AgentEvent:
    """The event with its `prepare` work done in a thread (decoding and writing images stays off the event loop)."""
    if event.prepare is not None:
        work, event.prepare = event.prepare, None
        await asyncio.to_thread(work)
    return event


class AgentAdapter(ABC):
    kind: AgentKind
    # Set by the orchestrator before each turn: the session's outputs folder and the hub-doc toolkit
    # (`app.files.documents`). Each adapter hands them over its agent's way: environment, instructions, write access.
    documents: DocumentAccess | None = None
    # Set by the orchestrator before each turn (revision 7): what the agent may do without asking. Each adapter maps it
    # to its CLI's flags or parameters; a change applies from the next turn. The local model ignores it (always Project).
    access_level: AccessLevel = AccessLevel.PROJECT
    # Set by the orchestrator before each chat turn (revision 7 PR 3): the (server, tool) MCP tools the agent may run
    # without asking, from Settings. Claude and Codex add them to their launch below Full access (a change restarts the
    # process from the next turn). Summaries, Claude's one-off commands and Codex's `/review` never get them; a command
    # Claude runs on the session's open process (its `/review` included) shares that process's tools. The local model
    # has no MCP.
    mcp_tools: Sequence[tuple[str, str]] = ()
    # A fingerprint of the agent's stored MCP tool list, set with `mcp_tools`: Codex tries an allow list it refused
    # again once a Refresh has stored a different list.
    mcp_list_stamp: str | None = None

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

    async def mcp_tool_list(self, timeout: float) -> McpToolList:
        """The MCP servers and tools the agent's CLI has, asked with no model turn on a short-lived process that is gone
        when this returns. `app.mcp_tools.McpListError` if the CLI fails or takes longer than
        `timeout` seconds."""
        raise NotImplementedError(f"The {self.kind} agent has no MCP servers")

    async def answer_approval(self, approval_id: str, decision: Decision) -> None:  # noqa: ARG002 (the interface)
        """Send the user's answer to a pending APPROVAL_REQUEST of the running turn, in the agent's own form; the turn's
        events keep streaming meanwhile. Only the orchestrator calls it, for the user's API call, a timeout or a stop
        (never for anything parsed from the agent's output). KeyError if the request isn't pending."""
        raise KeyError(approval_id)

    @abstractmethod
    async def stop(self) -> None:
        """Stop the running turn, including any child processes."""

    async def close(self) -> None:  # noqa: B027 (optional hook: most adapters keep nothing)
        """Release what the adapter keeps between turns (Codex's app server). The orchestrator calls it when the
        session is deleted or hands off to another agent, and when the backend stops."""

    @property
    @abstractmethod
    def native_session_id(self) -> str | None:
        """The agent's own session id, once known, so the task can be resumed."""


def approval_request(
    agent: AgentKind, kind: str, title: str, detail: dict[str, Any], reason: str | None, remembered: bool
) -> AgentEvent:
    """An APPROVAL_REQUEST with a new id. `remembered`: the agent keeps "allow for this session", so it is offered."""
    choices = ["allow", "allow_session", "deny"] if remembered else ["allow", "deny"]
    return AgentEvent(
        EventType.APPROVAL_REQUEST,
        {
            "approval_id": uuid.uuid4().hex,
            "agent": agent,
            "kind": kind,
            "title": clip(title, 200),
            "detail": clip(detail),
            "reason": clip(reason) if reason else None,
            "choices": choices,
        },
    )


def clip(value: Any, limit: int = CLIP) -> Any:
    """`value` with every text cut to `limit` characters, for a card (a command or file can be huge)."""
    if isinstance(value, str):
        return value if len(value) <= limit else value[:limit] + " …"
    if isinstance(value, dict):
        return {key: clip(item, limit) for key, item in value.items()}
    if isinstance(value, list):
        return [clip(item, limit) for item in value]
    return value


def _report(text: str) -> list[AgentEvent]:
    """A command's answer: a message row, then the end of the turn."""
    return [
        AgentEvent(EventType.MESSAGE, {"text": text, "parent_tool_use_id": None}),
        AgentEvent(EventType.COMPLETED, {"text": text}),
    ]


def _tokens(count: int) -> str:
    return f"{count / 1000:.1f}k" if count >= 1000 else str(count)
