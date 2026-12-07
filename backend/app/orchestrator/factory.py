"""Building and equipping agent adapters: the default factory, access levels, outputs and hub-doc, what the agents
report they can use (capabilities, MCP tools), and the model checks."""

import asyncio
from collections.abc import Callable
from contextlib import aclosing
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlmodel import Session

from app.adapters.base import AgentAdapter, EventType
from app.adapters.claude import ClaudeAdapter, ClaudeCliNotFound
from app.adapters.codex import CodexAdapter, CodexCliNotFound, find_codex
from app.adapters.ollama import OllamaAdapter, OllamaUnavailable, list_models_sync, pick_model
from app.config import get_settings
from app.files.attachments import AttachmentStore
from app.model_list import is_unavailable_model_error, record_availability, record_check
from app.models import (
    MCP_AGENTS,
    AccessLevel,
    AgentKind,
    AgentSession,
    McpToolList,
    SessionStatus,
    Stint,
    StintReason,
    allowed_mcp_tools,
    default_access_level,
    effective_access_level,
    load_mcp_tools,
    mcp_list_stamp,
    save_mcp_tools,
)
from app.orchestrator.common import AgentUnavailable, SessionBusy, log
from app.skills import SkillLibrary, record_capabilities

if TYPE_CHECKING:
    from app.orchestrator.base import OrchestratorBase
else:
    OrchestratorBase = object


# Builds the adapter for a stint, running in `cwd` (the session's worktree or project folder).
AdapterFactory = Callable[[AgentSession, Stint, Path], AgentAdapter]
# The model check: the CLI agents whose models it tries, how many at once, and how long each may take.
CHECKABLE_AGENTS = {AgentKind.CLAUDE, AgentKind.CODEX}
MODEL_CHECK_CONCURRENCY = 4
MODEL_CHECK_TIMEOUT = 120.0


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


class _Adapters(OrchestratorBase):
    """The orchestrator's adapter set-up and model checks (a mixin of `Orchestrator`)."""

    def set_effort(self, session_id: str, effort: str | None) -> None:
        """Use `effort` from the session's next turn on (the stint is saved by the caller); a running turn keeps its own."""
        adapter = self._adapters.get(session_id)
        if adapter is not None and hasattr(adapter, "effort"):
            adapter.effort = effort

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
