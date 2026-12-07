"""MCP rules (revision 7 PR 3): which server and tool names can be allowed, the allow list and tool list shapes, and
each agent's stored tool list."""

import hashlib
import re
from typing import Any

from pydantic import ConfigDict, field_validator
from sqlmodel import Field, Session, SQLModel

from app.models.tables import AgentKind, Setting

# Revision 7 PR 3: MCP server and tool names go onto a command line (`--allowedTools mcp__<server>__<tool>`, Codex's
# `-c mcp_servers.<server>.tools.<tool>...`), so only these can be allowed; others are listed but can't be.
MCP_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_-]*")
MCP_NAME_LIMIT = 64  # characters (Claude's own limit for a whole MCP tool name is 64)
MCP_ALLOW_LIMIT = 100  # allowed tools per agent: keeps Claude's command line far under Windows' 32,767 characters
MCP_AGENTS = (AgentKind.CLAUDE, AgentKind.CODEX)  # the local model has no MCP
MCP_TOOLS_KEY = "mcp_tools"  # the Setting row holding each agent's last tool list (written only by the hub)
# Codex's own servers. codex-cli 0.164 refuses to start with an override for a server that isn't in the user's
# config.toml ("invalid transport in `mcp_servers.codex_apps`", checked 2026-12-03), so their tools can't be allowed.
CODEX_BUILT_IN = frozenset({"codex_apps", "codex_app", "cua_repl", "node_repl"})
CODEX_BUILT_IN_REASON = "Codex's built-in server can't be pre-approved."


def mcp_name_problem(name: Any) -> str | None:
    """Why a server or tool name can't be allowed (one line), or None. Claude joins them as `mcp__<server>__<tool>`,
    so `__` inside a name or `_` at its end could make two different tools one rule; a leading `-` reads as an
    option on Codex's command line."""
    if not isinstance(name, str) or not name:
        return "it is empty"
    if len(name) > MCP_NAME_LIMIT:
        return f"it is longer than {MCP_NAME_LIMIT} characters"
    if MCP_NAME.fullmatch(name) is None:
        return "it has characters other than letters, digits, '_' and '-', or starts with '-'"
    if "__" in name or name.endswith("_"):
        return "it has '__' or ends in '_', which Claude's mcp__server__tool names can't tell apart"
    return None


def mcp_name_ok(name: Any) -> bool:
    return mcp_name_problem(name) is None


class McpToolRef(SQLModel):
    """One allowed MCP tool: its server's name and its own, exactly as the agent lists them."""

    model_config = ConfigDict(extra="forbid")  # type: ignore[assignment]  # SQLModelConfig is a ConfigDict with table keys

    server: str
    tool: str

    @field_validator("server", "tool")
    @classmethod
    def _command_line_safe(cls, value: str) -> str:
        if problem := mcp_name_problem(value):
            raise ValueError(f"{value!r} can't be allowed: {problem}")
        return value


class McpAllowList(SQLModel):
    """The MCP tools each agent may run without asking (revision 7 PR 3), empty by default."""

    model_config = ConfigDict(extra="forbid")  # type: ignore[assignment]  # SQLModelConfig is a ConfigDict with table keys

    claude: list[McpToolRef] = Field(default_factory=list)
    codex: list[McpToolRef] = Field(default_factory=list)

    @field_validator("claude", "codex")
    @classmethod
    def _at_most(cls, value: list[McpToolRef]) -> list[McpToolRef]:
        if len(value) > MCP_ALLOW_LIMIT:
            raise ValueError(f"At most {MCP_ALLOW_LIMIT} MCP tools can be allowed per agent; untick some first.")
        return value

    @field_validator("codex")
    @classmethod
    def _not_built_in(cls, value: list[McpToolRef]) -> list[McpToolRef]:
        if any(entry.server in CODEX_BUILT_IN for entry in value):
            raise ValueError(CODEX_BUILT_IN_REASON)
        return value


class McpToolRow(SQLModel):
    name: str
    allowable: bool
    reason: str | None = None  # why it can't be allowed (one line), when it can't


class McpServerRow(SQLModel):
    name: str
    status: str | None = None  # Claude's status (connected, failed, needs-auth) or Codex's auth status
    tools: list[McpToolRow] = Field(default_factory=list)


class McpToolList(SQLModel):
    """What an agent's CLI last reported: server names, statuses and tool names only (never a server's config, URL,
    headers, descriptions or schemas)."""

    servers: list[McpServerRow] = Field(default_factory=list)


def load_mcp_tools(db: Session) -> dict[str, McpToolList | None]:
    row = db.get(Setting, MCP_TOOLS_KEY)
    stored = row.value if row is not None and isinstance(row.value, dict) else {}
    lists: dict[str, McpToolList | None] = {}
    for agent in MCP_AGENTS:
        try:
            lists[agent.value] = McpToolList.model_validate(stored[agent.value]) if stored.get(agent.value) else None
        except ValueError:
            lists[agent.value] = None
    return lists


def mcp_list_stamp(db: Session, agent: AgentKind | None) -> str | None:
    """A fingerprint of `agent`'s stored tool list (None when there is none)."""
    listed = load_mcp_tools(db).get(agent.value) if agent in MCP_AGENTS else None
    return None if listed is None else hashlib.sha256(listed.model_dump_json().encode()).hexdigest()[:16]


def save_mcp_tools(db: Session, agent: AgentKind, tools: McpToolList) -> None:
    """Remember an agent's tool list (skipped when nothing changed, as Claude's `init` comes every turn)."""
    row = db.get(Setting, MCP_TOOLS_KEY)
    stored = dict(row.value) if row is not None and isinstance(row.value, dict) else {}
    value = tools.model_dump(mode="json")
    if stored.get(agent.value) == value:
        return
    stored[agent.value] = value
    db.merge(Setting(key=MCP_TOOLS_KEY, value=stored))
    db.commit()
