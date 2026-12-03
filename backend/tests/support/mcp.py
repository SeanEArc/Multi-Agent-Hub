"""Revision 7 PR 3 (MCP tool allow list and images from MCP results): the API the feature must provide, named only here.

Seams (chosen by the acceptance tests; the engineer provides them):
- `HubSettings.mcp_allowed_tools` (`GET`/`PUT /api/settings`): per agent, the exact tools allowed,
  `{"claude": [{"server": "img", "tool": "make_image"}], "codex": [...]}`; both lists empty by default. Only the keys
  `claude` and `codex`, and only server and tool names matching `^[A-Za-z0-9_-]+$` (else 422).
- `HubSettingsRead.mcp_tools` (read-only, like `resolved_access_level`: a PUT carrying it changes nothing): per agent,
  the last tool list, `{"claude": {"servers": [...]} | null, "codex": ...}`. A server is
  `{"name", "status", "tools": [{"name", "allowable", "reason"}]}` (`status`: Claude's status or Codex's auth status);
  `allowable` is false, with a one-line `reason`, when the server or tool name doesn't match the pattern. No other
  keys (`SERVER_KEYS`, `TOOL_KEYS`): nothing from a server's config, headers, URLs, descriptions or schemas.
- `POST /api/settings/mcp-tools/{agent}/refresh` (`claude` | `codex`, behind the token): starts the agent's CLI for a
  moment with no model turn (Claude `initialize` + `mcp_status`; Codex `mcpServerStatus/list`, every page), stores the
  list and returns it as `{"servers": [...]}`. It launches through the agent's adapter and its `Runner` (from the app's
  adapter factory, as `check_models` does), so the tests' fake CLIs stand in. A failure (CLI missing, exits, times
  out) is a 4xx/5xx with a `detail`, and the previous list stays. `ollama` (no MCP) is refused (400/404/422).
- The setting `mcp_refresh_timeout` (`HUB_MCP_REFRESH_TIMEOUT`, seconds) bounds a refresh.
- An image an MCP tool returned is saved in the session's outputs folder before the tool's `tool_result` event is
  saved, so that event's `output_files` (the existing outputs card) names it as `created`. A skipped image leaves a
  note in that `tool_result`'s payload containing one of `SKIP_WORDS`.
"""

import re
from typing import Any

from fastapi.testclient import TestClient

from support.mcp_samples import NAME_PATTERN

ALLOW_KEY = "mcp_allowed_tools"
LIST_KEY = "mcp_tools"
SERVER_KEYS = {"name", "status", "tools"}
TOOL_KEYS = {"name", "allowable", "reason"}
SKIP_WORDS = ("skipped", "not saved", "wasn't saved", "was not saved")


def refresh_path(agent: str) -> str:
    return f"/api/settings/mcp-tools/{agent}/refresh"


def refresh(client: TestClient, agent: str):
    return client.post(refresh_path(agent))


def settings(client: TestClient) -> dict:
    response = client.get("/api/settings")
    assert response.status_code == 200, response.text
    return response.json()


def put_allowed(client: TestClient, **lists: list[tuple[str, str]]):
    """PUT the Settings back with `mcp_allowed_tools` for the agents named (`claude=[("img", "make_image")]`); the
    other agent's list is kept as stored."""
    body = settings(client)
    current = dict(body.get(ALLOW_KEY) or {})
    for agent, pairs in lists.items():
        current[agent] = [{"server": s, "tool": t} for s, t in pairs]
    return client.put("/api/settings", json={**body, ALLOW_KEY: current})


def allow(client: TestClient, **lists: list[tuple[str, str]]) -> None:
    response = put_allowed(client, **lists)
    assert response.status_code == 200, response.text
    stored = response.json().get(ALLOW_KEY) or {}
    for agent, pairs in lists.items():
        assert [(e["server"], e["tool"]) for e in stored.get(agent) or []] == list(pairs), stored


def allowed(client: TestClient, agent: str) -> list[tuple[str, str]]:
    body = settings(client)
    assert ALLOW_KEY in body, f"no `{ALLOW_KEY}` in GET /api/settings yet"
    return [(e["server"], e["tool"]) for e in (body[ALLOW_KEY] or {}).get(agent) or []]


def stored_servers(client: TestClient, agent: str) -> list[dict] | None:
    """The stored tool list's servers for `agent` (None when there is none yet)."""
    body = settings(client)
    assert LIST_KEY in body, f"no `{LIST_KEY}` in GET /api/settings yet"
    entry = (body[LIST_KEY] or {}).get(agent)
    return None if entry is None else entry["servers"]


def tool_rows(servers: list[dict]) -> dict[tuple[str, str], bool]:
    """(server, tool) -> allowable, for every tool listed."""
    return {(s["name"], t["name"]): t["allowable"] for s in servers for t in s.get("tools") or []}


def by_name(servers: list[dict]) -> dict[str, dict]:
    return {s["name"]: s for s in servers}


def allowable_name(name: str) -> bool:
    return re.fullmatch(NAME_PATTERN, name) is not None


def has_skip_note(payload: dict[str, Any]) -> bool:
    import json

    text = json.dumps(payload).lower()
    return any(word in text for word in SKIP_WORDS)


def config_values(argv: list[str]) -> list[str]:
    """Every `-c` / `--config` value on a Codex command line."""
    return [argv[i + 1] for i, a in enumerate(argv) if a in ("-c", "--config") and i + 1 < len(argv)]


def mcp_overrides(argv: list[str]) -> list[str]:
    """The `-c mcp_servers...` values on a Codex command line."""
    return [v for v in config_values(argv) if v.startswith("mcp_servers")]
