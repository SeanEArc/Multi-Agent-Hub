"""The settings store: app-wide settings edited in the UI (one `Setting` row per key), loading and saving them, and
the defaults a new stint or session takes from them."""

from typing import Any

from sqlmodel import Field, Session, SQLModel, select

from app.models.mcp import (
    CODEX_BUILT_IN,
    MCP_AGENTS,
    MCP_ALLOW_LIMIT,
    McpAllowList,
    McpToolList,
    load_mcp_tools,
    mcp_name_ok,
)
from app.models.tables import (
    AccessLevel,
    AgentKind,
    ChainEntry,
    Effort,
    LimitPolicy,
    ProgressLayout,
    Setting,
    agent_effort,
)

DEFAULT_CHAIN = [
    ChainEntry(agent=AgentKind.CLAUDE),
    ChainEntry(agent=AgentKind.CODEX),
    ChainEntry(agent=AgentKind.OLLAMA),
]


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
    # The MCP tools each agent may run without asking (revision 7 PR 3): Claude gets `--allowedTools
    # mcp__<server>__<tool>`, Codex `-c mcp_servers.<server>.tools.<tool>.approval_mode="approve"`, in chat turns below
    # Full access. Empty by default.
    mcp_allowed_tools: McpAllowList = Field(default_factory=McpAllowList)


class HubSettingsRead(HubSettings):
    """`GET`/`PUT /settings`: the settings plus, read-only, the access level a session without its own gets now
    (`default_access_level`, else HUB_ACCESS_LEVEL, which the UI can't see otherwise). A PUT body may carry it back; it
    is ignored, like any unknown key."""

    resolved_access_level: AccessLevel
    # Read-only, like `resolved_access_level`: each agent's last MCP tool list (None until one was seen), written only
    # by a refresh (`POST /settings/mcp-tools/{agent}/refresh`) and Claude's session `init`.
    mcp_tools: dict[str, McpToolList | None] = Field(default_factory=dict)


def load_hub_settings(db: Session) -> HubSettings:
    stored = {row.key: row.value for row in db.exec(select(Setting))}
    if "mcp_allowed_tools" in stored:
        stored["mcp_allowed_tools"] = _usable_allow_list(stored["mcp_allowed_tools"])
    return HubSettings.model_validate(stored)


def _usable_allow_list(value: Any) -> dict[str, list[dict[str, str]]]:
    """A stored allow list without any entry the API would refuse (an older or edited database): never a 500, and
    such a name never reaches a command line."""
    value = value if isinstance(value, dict) else {}
    return {
        agent.value: [
            {"server": e["server"], "tool": e["tool"]}
            for e in value.get(agent.value) or []
            if isinstance(e, dict)
            and mcp_name_ok(e.get("server"))
            and mcp_name_ok(e.get("tool"))
            and not (agent is AgentKind.CODEX and e.get("server") in CODEX_BUILT_IN)
        ][:MCP_ALLOW_LIMIT]
        for agent in MCP_AGENTS
    }


def allowed_mcp_tools(db: Session, agent: AgentKind | None) -> list[tuple[str, str]]:
    """The (server, tool) pairs `agent` may run without asking (empty for the local model). For Codex, once a tool
    list is stored, only servers it shows: an override for a server since removed from config.toml would stop Codex
    from starting."""
    if agent not in MCP_AGENTS:
        return []
    pairs = [(e.server, e.tool) for e in getattr(load_hub_settings(db).mcp_allowed_tools, agent.value)]
    listed = load_mcp_tools(db).get(agent.value) if agent is AgentKind.CODEX else None
    if listed is not None:
        servers = {s.name for s in listed.servers}
        pairs = [(server, tool) for server, tool in pairs if server in servers]
    return pairs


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
