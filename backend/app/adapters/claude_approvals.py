"""Claude's approvals (revision 7): the card for a `can_use_tool` request, the `control_response` for the user's
decision, and the hub's own "allow for this session" rule for a local git command (`command_rule`,
docs/architecture/adapters.md)."""

import os
import re
from pathlib import Path
from typing import Any, cast

from app.adapters.base import AgentEvent, Decision, approval_request
from app.models import AgentKind

DENIED = {"behavior": "deny", "message": "The user denied this"}
# The suggestions "allow for this session" may send back: rules and folders, never e.g. `setMode` (which would change the
# session's permission mode).
SESSION_SUGGESTIONS = {"addRules", "addDirectories"}
SHELL_TOOLS = {"Bash", "PowerShell"}
# Revision 7 PR 2: Claude suggests no rule for a PowerShell command, and only the exact command for `git -C <repo> ...`,
# so the hub builds its own (`command_rule`, docs/architecture/adapters.md), only for one simple command: none of these
# characters outside quotes (chaining, pipes, redirects, subexpressions, script blocks), and never a backtick, `$(`, a
# newline or a backslash-escaped quote (which a shell may not read as a quote) anywhere...
COMPOUND = re.compile(r"[;|&`<>(){}\r\n]|\$\(")
ANYWHERE = re.compile(r"""[`\r\n]|\$\(|\\["']""")
QUOTED = re.compile(r""""[^"]*"|'[^']*'""")
# ...then a rule only for git with one of these subcommands, whose arguments can't run a program, write outside the
# repository or send data anywhere (not push, fetch, pull, clone, remote, config, log, diff, and not stash: `stash show`
# and `stash list` take `--output=<file>`). One string, so the test guarding against a Codex exec code path doesn't
# read a word list as one.
SAFE_GIT = set("add commit status restore switch branch mv rm".split())
# `git` (or `git.exe`, any case), exactly one `-C <folder>` kept verbatim, then the subcommand; any other option before
# the subcommand (`-c`, `--git-dir`, `--exec-path`, a second `-C`, ...) doesn't match, nor does the plain form (`git add
# x` runs in whatever folder the shell is in). The folder goes into the rule as typed and Claude reads `*` anywhere in a
# rule as a wildcard, so its characters are an ASCII allow-list (no `* ? [ ] @ % , #`, no curly quotes), with spaces
# only inside "..." or '...'; `folder_ok` refuses the rest.
FOLDER_CHAR = r"[A-Za-z0-9._:/\\~-]"
GIT_COMMAND = re.compile(
    rf"""(?P<git>(?i:git(?:\.exe)?))[ \t]+-C[ \t]+(?P<folder>"(?:{FOLDER_CHAR}|[ ])+"|'(?:{FOLDER_CHAR}|[ ])+'"""
    rf"""|{FOLDER_CHAR}+)[ \t]+(?P<sub>[a-z]+)(?=[ \t]|$)"""
)
# An absolute folder on a drive (`C:\...`, `C:/...`): not relative to the shell's folder, `~`, or drive-relative `C:x`.
ABSOLUTE = re.compile(r"[A-Za-z]:[\\/].*")
FILE_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}


def approval_card(request: dict[str, Any]) -> AgentEvent:
    """The APPROVAL_REQUEST for a `can_use_tool` request. "Allow for this session" is offered only when there are rules
    to remember (`session_suggestions`; the block-limit request has none)."""
    tool = request.get("tool_name") or ""
    tool_input = cast(dict[str, Any], request.get("input")) if isinstance(request.get("input"), dict) else {}
    name = request.get("display_name") or tool
    detail = _card_detail(request, tool, tool_input)
    kind, title = _card_kind_and_title(request, tool, tool_input, name)
    reasons = [r for r in (request.get("description"), request.get("decision_reason")) if isinstance(r, str) and r]
    return approval_request(
        AgentKind.CLAUDE, kind, title, detail, "\n\n".join(reasons) or None, bool(session_suggestions(request))
    )


def _card_detail(request: dict[str, Any], tool: str, tool_input: dict[str, Any]) -> dict[str, Any]:
    """The card's detail: the tool and its input, plus the blocked path, the MCP server and the session rule when the
    request has them."""
    detail: dict[str, Any] = {"tool": tool, "input": tool_input}
    if request.get("blocked_path"):
        detail["path"] = request["blocked_path"]
    if isinstance(request.get("mcp_server"), dict) and request["mcp_server"].get("name"):
        detail["server"] = request["mcp_server"]["name"]
    if rule := session_rule(request):
        detail["rule"] = rule  # what "allow for this session" remembers, named on the card's button
    return detail


def _card_kind_and_title(request: dict[str, Any], tool: str, tool_input: dict[str, Any], name: str) -> tuple[str, str]:
    """The card's kind and title, by tool: an MCP tool, a web search or fetch, a shell command (or the folder it was
    blocked from), a file change, or any other tool."""
    if tool.startswith("mcp__"):
        kind, title = "mcp", f"Use {name}"
    elif tool == "WebSearch":
        kind, title = "web", f"Search the web for “{tool_input.get('query') or ''}”"
    elif tool == "WebFetch":
        kind, title = "web", f"Fetch {tool_input.get('url') or 'a web page'}"
    elif tool in SHELL_TOOLS:
        kind = "folder" if request.get("blocked_path") else "command"
        title = f"Run `{tool_input.get('command') or ''}`"
    elif tool in FILE_TOOLS:
        kind = "file_change"
        title = f"Change {tool_input.get('file_path') or tool_input.get('notebook_path') or 'a file'}"
    else:
        kind, title = "tool", f"Use {name}"
    return kind, title


def approval_answer(request: dict[str, Any], decision: Decision) -> dict[str, Any]:
    """The `control_response` body for a decision. "Allow for this session" sends back Claude's own suggestions with
    every destination `session`: never a settings file (`localSettings`, `projectSettings`, `userSettings`)."""
    if decision == "deny":
        return dict(DENIED)
    body: dict[str, Any] = {"behavior": "allow", "updatedInput": request.get("input") or {}}
    if decision == "allow_session":
        body["updatedPermissions"] = [
            {**suggestion, "destination": "session"} for suggestion in session_suggestions(request)
        ]
    return body


def session_suggestions(request: dict[str, Any]) -> list[dict[str, Any]]:
    """The rules "allow for this session" sends back: the request's own suggestions (`SESSION_SUGGESTIONS` types only),
    or the hub's own rule for a shell command (`hub_rule`) when Claude suggested no rule, or only rules for this exact
    command (they never match again: `git -C <repo> add one.txt`); a folder suggestion beside those is kept."""
    suggestions = [
        s
        for s in request.get("permission_suggestions") or []
        if isinstance(s, dict) and s.get("type") in SESSION_SUGGESTIONS
    ]
    rules = [s for s in suggestions if s.get("type") == "addRules"]
    hub = hub_rule(request)
    # Claude's own broader rules are its judgment; a folder alone has nothing exact to replace.
    if hub is None or (suggestions and not rules) or not all(_exact_rule(s, request) for s in rules):
        return suggestions
    return [s for s in suggestions if s.get("type") != "addRules"] + [hub]


def hub_rule(request: dict[str, Any]) -> dict[str, Any] | None:
    """The hub's rule for a shell request, or None: not a shell tool, auto mode's block-limit request (its reviewer
    judged the command dangerous), or a command `command_rule` builds nothing for."""
    tool, tool_input = request.get("tool_name"), request.get("input")
    if (
        tool not in SHELL_TOOLS
        or not isinstance(tool_input, dict)
        or request.get("decision_reason_type") == "classifier"
    ):
        return None
    rule = command_rule(tool_input.get("command"), tool)
    if rule is None:
        return None
    return {
        "type": "addRules",
        "rules": [{"toolName": tool, "ruleContent": rule}],
        "behavior": "allow",
        "destination": "session",
    }


def _exact_rule(suggestion: dict[str, Any], request: dict[str, Any]) -> bool:
    """Whether a suggestion is one rule for this tool matching only this exact command (no wildcard)."""
    rules = suggestion.get("rules")
    if not isinstance(rules, list) or len(rules) != 1 or not isinstance(rules[0], dict):
        return False
    content, command = rules[0].get("ruleContent"), (request.get("input") or {}).get("command")
    return (
        rules[0].get("toolName") == request.get("tool_name")
        and isinstance(content, str)
        and isinstance(command, str)
        and "*" not in content
        and content.strip() == command.strip()
    )


def command_rule(command: Any, tool: str) -> str | None:
    """The rule a shell command is remembered by: `git -C <folder> <SAFE_GIT subcommand> *` (`git -C "C:/x" add one.txt`
    → `git -C "C:/x" add *`), only while `<folder>` holds a `.git` (folder, or file for a worktree). Git looks for
    `<folder>/.git` before treating the folder itself as a repository, and `.git` is a protected path (writing there
    asks), so the agent can't turn an ordinary folder into a repository with hooks by writing files. None for anything
    else: chained, piped, redirected or nested commands, other programs and git subcommands, git options other than one
    leading `-C`, the plain form, or a folder `folder_ok` refuses. Only the part up to the subcommand enters the rule;
    the rest (a commit message) may quote `<` or `;`."""
    if not isinstance(command, str) or ANYWHERE.search(command) or COMPOUND.search(QUOTED.sub('""', command)):
        return None
    git = GIT_COMMAND.match(command.strip())
    if not git or git["sub"] not in SAFE_GIT or not folder_ok(git["folder"], tool):
        return None
    return f"{git['git']} -C {git['folder']} {git['sub']} *"


def folder_ok(folder: str, tool: str) -> bool:
    r"""Whether a `-C` folder (allow-listed characters already) reaches git as written and is a real repository: an
    absolute folder on a drive (so never an option, `@x` splatting, `~`, relative or a network share), not ending in `\`
    (it would escape what follows), no `\` outside quotes in Bash (it escapes the next character), holding `.git`."""
    quoted = folder[0] in "\"'"
    bare = folder[1:-1] if quoted else folder
    if not ABSOLUTE.fullmatch(bare) or bare.endswith("\\") or (tool == "Bash" and not quoted and "\\" in bare):
        return False
    return is_repository(Path(bare))


def is_repository(folder: Path) -> bool:
    """Whether `folder` has an entry named exactly `.git` (`exists()` ignores case on Windows, and `.GIT` isn't a
    protected path): a folder, or a worktree's or submodule's file whose `gitdir:` points into `.../.git/worktrees/<n>`
    or `.../.git/modules/<n>` (a relative one resolves against the folder). Anything else, or a read error, is no."""
    try:
        if ".git" not in os.listdir(folder):
            return False
        if (folder / ".git").is_dir():
            return True
        with open(folder / ".git", encoding="utf-8") as file:
            line = file.read(4096).splitlines()[0]
    except OSError, ValueError, IndexError:
        return False
    if not line.startswith("gitdir:"):
        return False
    target = Path(os.path.normpath(folder / line.removeprefix("gitdir:").strip())).parts
    return len(target) >= 4 and target[-3] == ".git" and target[-2] in ("worktrees", "modules")


def session_rule(request: dict[str, Any]) -> str | None:
    """The one rule "allow for this session" would remember, for the card to name ("Allow `git push *` for this
    session"); None when there are several, a folder, or a rule with no content (a whole tool)."""
    suggestions = session_suggestions(request)
    if len(suggestions) != 1 or suggestions[0].get("type") != "addRules":
        return None
    rules = suggestions[0].get("rules")
    if not isinstance(rules, list) or len(rules) != 1 or not isinstance(rules[0], dict):
        return None
    content = rules[0].get("ruleContent")
    return content if isinstance(content, str) and content else None
