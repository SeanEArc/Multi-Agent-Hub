"""The MCP tools each agent's CLI reports, kept for Settings' allow list (revision 7 PR 3).

Where the list comes from (`sub-agents/runs/2026-12-02-rev7-pr3-mcp/probe.md`): a refresh asks the CLI with no model
turn (Claude `control_request mcp_status` after `initialize`; Codex `mcpServerStatus/list`, every page), and every
Claude session's `system/init` (`mcp_servers`, `tools`) updates it for free. Only server names, their status (or
Codex's auth status) and tool names are kept: never a server's `config` (Claude's holds the launch command, arguments
and possibly env with API keys), Codex's URLs or headers, descriptions or schemas.

The allow list itself lives in `HubSettings.mcp_allowed_tools`; these helpers turn it into each CLI's flags, checking
every name again at launch (`mcp_name_ok`), so a name that could change a command line never reaches one.
"""

import re
from collections.abc import Iterable, Sequence
from typing import Any, cast

from app.models import (
    CODEX_BUILT_IN,
    CODEX_BUILT_IN_REASON,
    McpServerRow,
    McpToolList,
    McpToolRow,
    mcp_name_ok,
    mcp_name_problem,
)

# Claude Code's spelling of a server name inside `mcp__<server>__<tool>`: each other character becomes `_`.
CLAUDE_NAME_CHARS = re.compile(r"[^A-Za-z0-9_-]")
MAX_TOOLS = 2000  # tools kept per server (Codex's ChatGPT connectors list ~310)
NAME_LIMIT = 200  # characters kept of a server or tool name


class McpListError(RuntimeError):
    """The CLI couldn't report its MCP servers (it exited, timed out or answered with an error)."""


def tool_list(servers: Iterable[tuple[Any, Any, Iterable[Any]]]) -> McpToolList:
    """The stored list from (server name, status, tool names); a tool can be allowed only when both names are safe
    on a command line (`mcp_name_problem`). A name past NAME_LIMIT is shown cut, and never allowable."""
    rows: list[McpServerRow] = []
    for name, status, tools in servers:
        if not isinstance(name, str) or not name:
            continue
        server_problem = mcp_name_problem(name)
        tool_rows = []
        for tool in list(tools)[:MAX_TOOLS]:
            if not isinstance(tool, str) or not tool:
                continue
            tool_problem = mcp_name_problem(tool)
            reason = (
                f"The server's name can't be allowed: {server_problem}."
                if server_problem
                else f"The tool's name can't be allowed: {tool_problem}."
                if tool_problem
                else None
            )
            tool_rows.append(McpToolRow(name=tool[:NAME_LIMIT], allowable=reason is None, reason=reason))
        rows.append(
            McpServerRow(name=name[:NAME_LIMIT], status=status if isinstance(status, str) else None, tools=tool_rows)
        )
    return McpToolList(servers=rows)


def claude_status_list(response: dict[str, Any]) -> McpToolList:
    """Claude's `mcp_status` answer (`{mcpServers: [{name, status, tools: [{name}], config, ...}]}`)."""
    servers = response.get("mcpServers")
    if not isinstance(servers, list):
        raise McpListError("Claude didn't list its MCP servers")
    return tool_list(
        (s.get("name"), s.get("status"), [t.get("name") for t in s.get("tools") or [] if isinstance(t, dict)])
        for s in servers
        if isinstance(s, dict)
    )


def claude_init_list(init: dict[str, Any]) -> McpToolList | None:
    """The list from a Claude `system/init` line: every server in `mcp_servers`, with the tools of `tools` named
    `mcp__<server>__<tool>` (only connected servers' tools are there). None when the line has no server list."""
    servers = init.get("mcp_servers")
    if not isinstance(servers, list):
        return None
    names = cast(list[str], [s.get("name") for s in servers if isinstance(s, dict) and isinstance(s.get("name"), str)])
    tools = [t for t in init.get("tools") or [] if isinstance(t, str) and t.startswith("mcp__")]
    found: dict[str, list[str]] = {name: [] for name in names}
    # The longest server name first, so `mcp__a_b__x` goes to server `a_b`, not `a`; a name with other characters
    # (`plugin:engineering:slack`) is matched as Claude spells it (`plugin_engineering_slack`), and stays not allowable.
    for tool in tools:
        for name in sorted(names, key=len, reverse=True):
            prefix = f"mcp__{CLAUDE_NAME_CHARS.sub('_', name)}__"
            if tool.startswith(prefix) and len(tool) > len(prefix):
                found[name].append(tool[len(prefix) :])
                break
    return tool_list(
        (s.get("name"), s.get("status"), found.get(s.get("name"), []))  # type: ignore[arg-type]  # None finds nothing; a list or dict key would raise (see docs/TODO.md)
        for s in servers
        if isinstance(s, dict)
    )


def codex_status_list(pages: Sequence[list[Any]]) -> McpToolList:
    """Codex's `mcpServerStatus/list` pages (`data: [{name, authStatus, tools: {<name>: {...}}, ...}]`). Codex's
    built-in servers are listed, but their tools can't be allowed (`CODEX_BUILT_IN`)."""
    servers = [s for page in pages for s in page if isinstance(s, dict)]
    found = tool_list(
        (s.get("name"), s.get("authStatus"), list(s.get("tools") or {}) if isinstance(s.get("tools"), dict) else [])
        for s in servers
    )
    for server in found.servers:
        if server.name in CODEX_BUILT_IN:
            for tool in server.tools:
                tool.allowable, tool.reason = False, CODEX_BUILT_IN_REASON
    return found


def safe_pairs(pairs: Iterable[tuple[str, str]]) -> list[tuple[str, str]]:
    """The allowed (server, tool) pairs that are safe on a command line, once each, in order."""
    seen: list[tuple[str, str]] = []
    for server, tool in pairs:
        if mcp_name_ok(server) and mcp_name_ok(tool) and (server, tool) not in seen:
            seen.append((server, tool))
    return seen


def claude_rules(pairs: Iterable[tuple[str, str]]) -> list[str]:
    """Claude's `--allowedTools` rules: `mcp__<server>__<tool>` each."""
    return [f"mcp__{server}__{tool}" for server, tool in safe_pairs(pairs)]


def override_servers(overrides: Sequence[str]) -> set[str]:
    """The servers a list of Codex `-c mcp_servers.<server>...` overrides names."""
    return {value.split(".")[1] for value in overrides if value.startswith("mcp_servers.") and value.count(".") > 1}


def codex_overrides(pairs: Iterable[tuple[str, str]]) -> list[str]:
    """Codex's launch flags: one `-c mcp_servers.<server>.tools.<tool>.approval_mode="approve"` per tool (never for
    Codex's built-in servers, which an override would break: a second guard behind the Settings check)."""
    args: list[str] = []
    for server, tool in safe_pairs(pairs):
        if server in CODEX_BUILT_IN:
            continue
        args += ["-c", f'mcp_servers.{server}.tools.{tool}.approval_mode="approve"']
    return args
