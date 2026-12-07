"""Codex's approvals (revision 7): who approves at each access level (`_approvals`), the card for an app-server
approval request and the answer for each decision."""

import re
from typing import Any, cast

from app.adapters.base import AgentEvent, approval_request
from app.models import AccessLevel, AgentKind

# Codex runs commands through PowerShell; show the command itself, not the wrapper. The command
# is double-quoted, or single-quoted with each ' inside written as ''.
POWERSHELL_WRAPPER = re.compile(
    r"""^"?[^"]*powershell(?:\.exe)?"? -Command (?:"(?P<double>.*)"|'(?P<single>.*)')$""", re.IGNORECASE | re.DOTALL
)
# Approvals (revision 7): each request's answer, by method and decision. Never an exec-policy or network-rule
# amendment, and never an MCP `persist: "always"` (both write the user's Codex config).
DECISIONS = {"allow": "accept", "allow_session": "acceptForSession", "deny": "decline"}
MCP_ANSWERS: dict[str, dict[str, Any]] = {
    "allow": {"action": "accept", "content": {}},
    "allow_session": {"action": "accept", "content": {}, "_meta": {"persist": "session"}},
    "deny": {"action": "decline"},
}


def _approvals(level: AccessLevel) -> dict[str, Any]:
    """Who approves an escalation at `level`: nobody (Project, Full access), the user (Ask) or Codex's reviewer (Auto)."""
    if level is AccessLevel.ASK:
        return {"approvalPolicy": "on-request"}
    if level is AccessLevel.AUTO:
        return {"approvalPolicy": "on-request", "approvalsReviewer": "auto_review"}
    return {"approvalPolicy": "never"}


def approval_card(method: str, params: dict[str, Any], item: dict[str, Any] | None) -> AgentEvent:
    """The APPROVAL_REQUEST for one of Codex's approval requests; `item` is the item it is about, when started."""
    reason = params.get("reason") or params.get("message")
    if method == "item/commandExecution/requestApproval":
        return _command_card(params, item, reason)
    if method == "item/fileChange/requestApproval":
        return _file_change_card(params, item, reason)
    return _mcp_card(params, item, reason)


def _command_card(params: dict[str, Any], item: dict[str, Any] | None, reason: Any) -> AgentEvent:
    """A command's card, the command shown without Codex's PowerShell wrapper."""
    command = _unwrap_shell(params.get("command") or (item or {}).get("command") or "")
    return approval_request(
        AgentKind.CODEX, "command", f"Run `{command}`", {"command": command, "cwd": params.get("cwd")}, reason, True
    )


def _file_change_card(params: dict[str, Any], item: dict[str, Any] | None, reason: Any) -> AgentEvent:
    """A file change's card: the paths are on the `fileChange` item, not the request."""
    paths = [c.get("path") for c in (item or {}).get("changes") or [] if isinstance(c, dict) and c.get("path")]
    title = f"Change {', '.join(paths)}" if paths else "Change files"  # type: ignore[arg-type]  # a non-string path would raise (see docs/TODO.md)
    return approval_request(
        AgentKind.CODEX, "file_change", title, {"paths": paths, "grant_root": params.get("grantRoot")}, reason, True
    )


def _mcp_card(params: dict[str, Any], item: dict[str, Any] | None, reason: Any) -> AgentEvent:
    """An MCP elicitation's card; "for this session" is offered only when the request's `_meta.persist` offers it."""
    meta = cast(dict[str, Any], params.get("_meta")) if isinstance(params.get("_meta"), dict) else {}
    tool = (item or {}).get("tool") or ""
    persist = meta.get("persist")
    remembered = persist == "session" or (isinstance(persist, list) and "session" in persist)
    return approval_request(
        AgentKind.CODEX,
        "mcp",
        f"Use {tool or 'a tool'} from {params.get('serverName')}",
        {
            "server": params.get("serverName"),
            "tool": tool,
            "input": meta.get("tool_params") or (item or {}).get("arguments"),
        },
        reason,
        remembered,
    )


def _unwrap_shell(command: str) -> str:
    match = POWERSHELL_WRAPPER.match(command)
    if not match:
        return command
    return match["double"] if match["double"] is not None else match["single"].replace("''", "'")
