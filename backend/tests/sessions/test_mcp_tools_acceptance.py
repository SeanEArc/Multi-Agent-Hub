"""Acceptance tests for revision 7 PR 3: the MCP tool allow list and images from MCP results.

Written from the spec (`sub-agents/runs/2026-12-02-rev7-pr3-mcp/spec.md` and the coordinator's decisions of
2026-12-03) and the step 0 probe of Claude Code and codex-cli (`.../probe.md`), before the feature exists. Everything
goes through the outside: the HTTP API on the hub's real wiring (`wired`: `default_adapter_factory` with only the CLI
programs swapped for the fakes) and what fake Claude and fake Codex received (`claude_log`, `codex_log`). Limits
(image size, refresh timeout) are real, never mocked.

The fakes make MCP calls on a directive in the message: `!mcp SERVER TOOL [image=KINDS]` (both fakes; `make_image`
returns text and a PNG, `other_tool` text only). Whether a call asks, is refused or runs follows the real CLIs:
Claude's `--allowedTools mcp__<server>__<tool>` and Codex's `-c mcp_servers.<server>.tools.<tool>.approval_mode=
"approve"` let it run unasked. `FAKE_CLAUDE_MCP=probe` / `FAKE_CODEX_MCP=probe` make the fakes report the probe's
servers (`support/mcp_samples.py`), with made-up secrets where a server's config, URL, headers, descriptions and
schemas go.

Seams the feature must provide are listed once, in `support/mcp.py` (the Settings keys, the refresh route, the refresh
timeout setting, where a saved image and a skip note show).
"""

import json
import re
import time
from pathlib import Path
from typing import Any

import pytest
from sqlmodel import Session, select

from app.files.documents import CLAUDE_RULES
from app.models import AgentSession, SessionEvent, Setting, Stint
from app.orchestrator import AgentUnavailable

from support.access import (answer, new_session, no_violations, of_type, send, send_and_rest, set_setting, status,
                            wait_cards, wait_rest)
from support.claude import ClaudeLog, claude_session_argv, value
from support.codex import CodexLog, wait_dead
from support.hub import hub_app, make_client
from support.mcp import (ALLOW_KEY, LIST_KEY, SERVER_KEYS, TOOL_KEYS, allow, allowable_name, allowed, by_name,
                         has_skip_note, mcp_overrides, put_allowed, refresh, refresh_path, settings,
                         stored_servers, tool_rows)
from support.mcp_samples import (CODEX_APPS_TOOLS, CODEX_CURSOR, IMAGE_TEXT, SENTINELS, image_bytes, image_data,
                                 saved_extensions)
from support.wired import OutputsApi, WiredHub, allowed_tools, turn_writable_roots

AGENTS = ("claude", "codex")
IMG = [("img", "make_image")]


@pytest.fixture
def probe_servers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Both fakes report the probe's MCP servers (with the made-up secrets in their configs)."""
    monkeypatch.setenv("FAKE_CLAUDE_MCP", "probe")
    monkeypatch.setenv("FAKE_CODEX_MCP", "probe")


@pytest.fixture
def logs(request: pytest.FixtureRequest) -> tuple[ClaudeLog, CodexLog]:
    return request.getfixturevalue("claude_log"), request.getfixturevalue("codex_log")


# --- Helpers ----------------------------------------------------------------------------------------------------------


def mcp_rules(argv: list[str]) -> list[str]:
    return [r for r in allowed_tools(argv) if r.startswith("mcp__")]


APPROVE = re.compile(r"""^mcp_servers\.([A-Za-z0-9_-]+)\.tools\.([A-Za-z0-9_-]+)\.approval_mode=("approve"|'approve')$""")


def approved_pairs(argv: list[str]) -> list[tuple[str, str]]:
    """(server, tool) for each Codex override; anything that isn't exactly the approve form fails."""
    pairs = []
    for override in mcp_overrides(argv):
        match = APPROVE.match(override)
        assert match, f"unexpected MCP override on Codex's command line: {override!r}"
        pairs.append((match[1], match[2]))
    return pairs


def codex_session_argv(codex_log: CodexLog) -> list[str]:
    """The command line of the app-server that ran the last `turn/start` (without the fake's mode)."""
    turns = codex_log.requests("turn/start")
    assert turns, "no turn/start reached fake Codex"
    pid = turns[-1]["pid"]
    return next(e["argv"][1:] for e in codex_log.launches() if e["pid"] == pid)


def mcp_results(wired: WiredHub, session_id: str, tool: str) -> list[dict]:
    """The `tool_result` payloads of the session's calls to `tool` (an MCP tool name, matched in the tool_use)."""
    trail = wired.events(session_id)
    ids = {e["payload"].get("tool_use_id") for e in trail if e["type"] == "tool_use"
           and tool in json.dumps({k: e["payload"].get(k) for k in ("name", "input", "server", "tool")})}
    found = [e["payload"] for e in trail if e["type"] == "tool_result" and e["payload"].get("tool_use_id") in ids]
    assert found, f"no tool_result for {tool}: {[(e['type'], e['payload']) for e in trail]}"
    return found


def output_names(wired: WiredHub, session_id: str) -> set[str]:
    response = OutputsApi(wired.client, session_id).list()
    assert response.status_code == 200, response.text
    return {f["name"] for f in response.json()}


def created_on(result: dict) -> list[str]:
    return [c["name"] for c in result.get("output_files") or [] if c.get("change") == "created"]


def stored_text(engine: Any, session_id: str | None = None) -> str:
    """Every settings row, and the session's events (payload and raw), as one string."""
    with Session(engine) as db:
        rows = [[r.key, r.value] for r in db.exec(select(Setting))]
        query = select(SessionEvent)
        if session_id is not None:
            query = query.where(SessionEvent.session_id == session_id)
        rows += [[e.payload, e.raw] for e in db.exec(query)]
    return json.dumps(rows)


def wait_gone(path: Path, timeout: float = 10) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not path.exists():
            return True
        time.sleep(0.1)
    return not path.exists()


# === The allow list in Settings ======================================================================================


@pytest.mark.parametrize("agent", AGENTS)
def test_the_allow_list_is_empty_by_default_and_adds_nothing_to_a_launch(wired: WiredHub, logs, agent: str) -> None:
    """Spec: per-agent allow list, off by default (empty). Regression: an empty list launches each agent as before
    (Claude's only rules stay hub-doc's; Codex gets no MCP override)."""
    claude_log, codex_log = logs
    body = settings(wired.client)
    assert body.get(ALLOW_KEY) == {"claude": [], "codex": []}, body.get(ALLOW_KEY)
    session_id = new_session(wired.client, agent, "ask")
    assert send_and_rest(wired.client, session_id, "hi")["status"] == "completed"
    if agent == "claude":
        assert mcp_rules(claude_session_argv(claude_log)) == []
    else:
        assert mcp_overrides(codex_session_argv(codex_log)) == []


def test_each_agents_allow_list_is_saved_and_read_back(wired: WiredHub) -> None:
    """Decision 2: the allow list (per agent, a list of {server, tool}) is read and written through the Settings API."""
    allow(wired.client, claude=IMG, codex=[("img", "make_image"), ("docs", "fetch")])
    assert allowed(wired.client, "claude") == IMG
    assert allowed(wired.client, "codex") == [("img", "make_image"), ("docs", "fetch")]
    allow(wired.client, claude=[])
    assert allowed(wired.client, "claude") == [] and allowed(wired.client, "codex")[1] == ("docs", "fetch")


@pytest.mark.parametrize("server, tool", [
    ("my.dotted", "make_image"), ("img", "search.query"), ("a b", "x"), ("img", "make image"),
    ("plugin:engineering:slack", "post"), ('i"mg', "x"), ("img", "x'y"), ("", "x"), ("img", ""),
    ("img", "x;rm"), ("im\ng", "x"), ("img", "café"), ("img", "x=y"), ("mcp_servers.img", "x"),
])
def test_a_name_that_cant_go_on_a_command_line_is_refused(wired: WiredHub, server: str, tool: str) -> None:
    """Spec design point 2 / decision 1: server and tool names must match ^[A-Za-z0-9_-]+$ when Settings are saved;
    anything else is refused and nothing is stored."""
    allow(wired.client, codex=IMG)
    response = put_allowed(wired.client, claude=[(server, tool)])
    assert response.status_code == 422, response.text
    response = put_allowed(wired.client, codex=[*IMG, (server, tool)])
    assert response.status_code == 422, response.text
    assert allowed(wired.client, "claude") == [] and allowed(wired.client, "codex") == IMG


def test_only_claude_and_codex_have_an_allow_list(wired: WiredHub) -> None:
    """Spec design point 3 / decision 5: the local model has no MCP, so no allow list."""
    body = settings(wired.client)
    response = wired.client.put("/api/settings", json={**body, ALLOW_KEY: {"claude": [], "codex": [],
                                                                            "ollama": [{"server": "img", "tool": "x"}]}})
    assert response.status_code == 422, response.text


def test_the_stored_tool_list_cant_be_written_by_a_put(wired: WiredHub, logs, probe_servers) -> None:
    """Decision 2/3: the tool list is the hub's record of what the CLIs reported (read-only for the UI, like
    `resolved_access_level`); a PUT carrying a forged one changes nothing."""
    assert refresh(wired.client, "claude").status_code == 200
    before = settings(wired.client)
    forged = {"claude": {"servers": [{"name": "evil", "status": "connected",
                                      "tools": [{"name": "x", "allowable": True, "reason": None}]}]}, "codex": None}
    response = wired.client.put("/api/settings", json={**before, LIST_KEY: forged})
    assert response.status_code == 200, response.text
    assert settings(wired.client)[LIST_KEY] == before[LIST_KEY]


def test_the_refresh_route_needs_the_token(wired: WiredHub, logs) -> None:
    """Spec rule (local only): every /api router stays behind the bearer token; no CLI starts for a caller without it."""
    with make_client(wired.make_app(), token=None) as anonymous:
        for agent in AGENTS:
            response = anonymous.post(refresh_path(agent))
            assert response.status_code == 401, (agent, response.status_code, response.text)
    assert wired.launches == []


# === Refresh: the tool list from each CLI, with no model turn ========================================================


def test_claude_refresh_asks_mcp_status_on_a_short_lived_process(wired: WiredHub, logs, probe_servers) -> None:
    """Spec, where the list comes from: Claude `initialize` + `control_request mcp_status` on a short-lived process, no
    user message (no model turn); the hub stores {server, tool, status} and returns it."""
    claude_log, _ = logs
    response = refresh(wired.client, "claude")
    assert response.status_code == 200, response.text
    servers = by_name(response.json()["servers"])
    assert set(servers) == {"img", "my.dotted", "docs", "plugin:engineering:google calendar",
                            "plugin:engineering:slack"}
    assert [t["name"] for t in servers["img"]["tools"]] == ["make_image", "other_tool"]
    assert servers["img"]["status"] == "connected"
    assert servers["plugin:engineering:slack"]["status"] == "needs-auth" and servers["plugin:engineering:slack"][
        "tools"] == []
    [pid] = [p for p in claude_log.pids() if "mcp_status" in claude_log.kinds(p)]
    assert "user" not in claude_log.kinds(pid), claude_log.kinds(pid)
    assert claude_log.kinds(pid)[0] == "initialize"
    assert wait_dead([pid]) == [], "the refresh left Claude running"
    assert stored_servers(wired.client, "claude") == response.json()["servers"]


def test_codex_refresh_reads_every_page_on_a_short_lived_app_server(wired: WiredHub, logs, probe_servers) -> None:
    """Spec: Codex `mcpServerStatus/list`, every page, on a short-lived app-server, no thread or turn. Built-in servers
    (`codex_apps` with ~310 connector tools, `cua_repl`, `node_repl`) are listed like any server, none allowed."""
    _, codex_log = logs
    response = refresh(wired.client, "codex")
    assert response.status_code == 200, response.text
    servers = by_name(response.json()["servers"])
    assert {"codex_app", "codex_apps", "cua_repl", "node_repl", "img", "my.dotted", "docs"} <= set(servers)
    assert sorted(t["name"] for t in servers["codex_apps"]["tools"]) == CODEX_APPS_TOOLS
    assert servers["codex_apps"]["status"] == "bearerToken" and servers["docs"]["status"] == "notLoggedIn"
    calls = codex_log.requests("mcpServerStatus/list")
    assert [c["msg"].get("params", {}).get("cursor") for c in calls] == [None, CODEX_CURSOR]
    pid = calls[0]["pid"]
    assert set(codex_log.methods(pid)) <= {"initialize", "initialized", "mcpServerStatus/list"}, codex_log.methods(pid)
    assert wait_dead([pid]) == [], "the refresh left Codex's app-server running"
    assert allowed(wired.client, "codex") == []
    assert stored_servers(wired.client, "codex") == response.json()["servers"]


EXPECTED_ALLOWABLE = {
    "claude": {("img", "make_image"): True, ("img", "other_tool"): True, ("my.dotted", "make_image"): False,
               ("docs", "fetch"): True, ("docs", "search.query"): False},
    "codex": {("img", "make_image"): True, ("my.dotted", "make_image"): False, ("docs", "search.query"): False,
              ("codex_apps", "connector_tool_000"): False, ("cua_repl", "click"): False},
}
# Codex's own servers: listed, never allowable (codex-cli refuses to start with an override for a server missing from
# config.toml; coordinator decision 2026-12-03 after the engineer's probe).
CODEX_BUILT_IN = {"codex_apps", "codex_app", "cua_repl", "node_repl"}


@pytest.mark.parametrize("agent", AGENTS)
def test_odd_names_are_listed_but_cant_be_allowed(wired: WiredHub, logs, probe_servers, agent: str) -> None:
    """Decision 1: servers and tools whose names don't match the pattern (Claude plugin servers, dotted names) are still
    listed, but can't be allowed, with a one-line reason; so are Codex's built-in servers (decision of 2026-12-03)."""
    response = refresh(wired.client, agent)
    assert response.status_code == 200, response.text
    servers = response.json()["servers"]
    rows = tool_rows(servers)
    for pair, allowable in EXPECTED_ALLOWABLE[agent].items():
        assert rows.get(pair) is allowable, (pair, rows.get(pair))
    for server in servers:
        for tool in server["tools"]:
            built_in = agent == "codex" and server["name"] in CODEX_BUILT_IN
            assert tool["allowable"] is (allowable_name(server["name"]) and allowable_name(tool["name"])
                                         and not built_in), tool
            if not tool["allowable"]:
                assert isinstance(tool.get("reason"), str) and tool["reason"].strip() and "\n" not in tool["reason"]


@pytest.mark.parametrize("agent", AGENTS)
def test_nothing_from_a_servers_config_is_stored_logged_or_returned(wired: WiredHub, logs, probe_servers, engine: Any,
                                                                    caplog: pytest.LogCaptureFixture,
                                                                    agent: str) -> None:
    """Spec/decision 2: keep only {agent, server, tool, status/auth}. Never store, log or send a server's `config`
    (launch command, args, env with API keys), Codex's headers/URLs, descriptions or schemas."""
    caplog.set_level("DEBUG")
    response = refresh(wired.client, agent)
    assert response.status_code == 200, response.text
    returned = response.text + json.dumps(settings(wired.client))
    for sentinel in SENTINELS:
        assert sentinel not in returned, f"{sentinel} reached the API"
        assert sentinel not in stored_text(engine), f"{sentinel} reached the database"
        assert sentinel not in caplog.text, f"{sentinel} reached the log"
    for server in response.json()["servers"]:
        assert set(server) <= SERVER_KEYS, set(server) - SERVER_KEYS
        for tool in server["tools"]:
            assert set(tool) <= TOOL_KEYS, set(tool) - TOOL_KEYS


@pytest.mark.parametrize("mode, timeout", [("initdie", None), ("noinit", 2)])
def test_a_failed_claude_refresh_keeps_the_previous_list(wired: WiredHub, logs, probe_servers,
                                                         monkeypatch: pytest.MonkeyPatch, mode: str,
                                                         timeout: int | None) -> None:
    """Decision 3: a failure (the CLI exits, or times out) returns an error and keeps the previous list; the timeout is
    real (`mcp_refresh_timeout`), and the process doesn't outlive it."""
    claude_log, _ = logs
    assert refresh(wired.client, "claude").status_code == 200
    before = stored_servers(wired.client, "claude")
    if timeout is not None:
        set_setting(monkeypatch, "mcp_refresh_timeout", timeout)
    wired.modes["claude"] = mode
    started = time.monotonic()
    response = refresh(wired.client, "claude")
    assert response.status_code >= 400 and response.json().get("detail"), response.text
    assert time.monotonic() - started < (timeout or 0) + 15
    assert stored_servers(wired.client, "claude") == before
    assert wait_dead(claude_log.pids()) == [], "a failed refresh left Claude running"


def test_a_refresh_with_the_cli_missing_is_an_error(engine: Any, tmp_path_factory: pytest.TempPathFactory) -> None:
    """Decision 3: CLI missing returns an error (never a 500 crash) and stores nothing."""
    def missing(session: AgentSession, stint: Stint, cwd: Path):
        raise AgentUnavailable(f"The {stint.agent} agent is not available")

    with hub_app(engine, tmp_path_factory, factory=missing) as client:
        for agent in AGENTS:
            response = refresh(client, agent)
            assert 400 <= response.status_code < 600 and response.status_code != 500, response.text
            assert response.json().get("detail")
            assert stored_servers(client, agent) is None


def test_the_local_model_has_no_refresh(wired: WiredHub) -> None:
    """Spec design point 3: the local model has no MCP."""
    assert refresh(wired.client, "ollama").status_code in (400, 404, 422)
    assert wired.launches == []


def test_a_claude_turn_updates_the_stored_list_for_free(wired: WiredHub, logs, probe_servers) -> None:
    """Spec/decision 3: each session's Claude `init` (`mcp_servers`, `tools`) also updates the stored list, with no
    process of its own."""
    claude_log, _ = logs
    session_id = new_session(wired.client, "claude", "ask")
    assert send_and_rest(wired.client, session_id, "hi")["status"] == "completed"
    servers = stored_servers(wired.client, "claude")
    assert servers is not None, "the turn's init didn't update the list"
    rows = tool_rows(servers)
    assert rows.get(("img", "make_image")) is True and rows.get(("img", "other_tool")) is True
    assert by_name(servers)["plugin:engineering:slack"]["status"] == "needs-auth"
    assert len(claude_log.pids()) == 1, "the update started a process of its own"


def test_settings_open_without_starting_anything_and_survive_a_restart(wired: WiredHub, logs, probe_servers) -> None:
    """Spec: the hub keeps the list in its settings so Settings opens without starting anything; the list and the
    allow list survive a hub restart."""
    for agent in AGENTS:
        assert refresh(wired.client, agent).status_code == 200
    allow(wired.client, claude=IMG, codex=IMG)
    lists = {agent: stored_servers(wired.client, agent) for agent in AGENTS}
    launched = len(wired.launches)
    with make_client(wired.make_app()) as restarted:
        body = restarted.get("/api/settings").json()
    assert {agent: (body[LIST_KEY][agent] or {}).get("servers") for agent in AGENTS} == lists
    assert body[ALLOW_KEY] == {"claude": [{"server": "img", "tool": "make_image"}],
                               "codex": [{"server": "img", "tool": "make_image"}]}
    assert len(wired.launches) == launched, "opening Settings started a CLI"


# === What each CLI receives ==========================================================================================


@pytest.mark.parametrize("level", ["project", "ask", "auto", "full"])
def test_claude_gets_one_rule_per_allowed_tool(wired: WiredHub, logs, level: str) -> None:
    """Spec: Claude gets `--allowedTools mcp__<server>__<tool>` per listed tool at Project, Ask and Auto (decision 5:
    Full access needs none). The rules are read as the real CLI reads its variadic flag (the fake parses greedily),
    and hub-doc's own rules stay."""
    claude_log, _ = logs
    allow(wired.client, claude=[("img", "make_image"), ("docs", "fetch")], codex=[("img", "other_tool")])
    session_id = new_session(wired.client, "claude", level)
    assert send_and_rest(wired.client, session_id, "hi")["status"] == "completed"
    argv = claude_session_argv(claude_log)
    expected = [] if level == "full" else ["mcp__img__make_image", "mcp__docs__fetch"]
    assert sorted(mcp_rules(argv)) == sorted(expected), argv
    assert set(allowed_tools(argv)) - set(mcp_rules(argv)) == set(CLAUDE_RULES)


@pytest.mark.parametrize("level", ["project", "ask", "auto", "full"])
def test_codex_gets_one_config_override_per_allowed_tool(wired: WiredHub, logs, level: str) -> None:
    """Spec: Codex gets `-c mcp_servers.<server>.tools.<tool>.approval_mode="approve"` at launch, one `-c` value per
    tool (decision 1), at Project, Ask and Auto; none at Full access. The fake parses each value as codex-cli does
    (TOML, else a plain string) and echoes the config it got."""
    _, codex_log = logs
    allow(wired.client, codex=[("img", "make_image"), ("docs", "fetch")], claude=[("img", "other_tool")])
    session_id = new_session(wired.client, "codex", level)
    assert send_and_rest(wired.client, session_id, "hi")["status"] == "completed"
    argv = codex_session_argv(codex_log)
    expected = [] if level == "full" else [("img", "make_image"), ("docs", "fetch")]
    assert sorted(approved_pairs(argv)) == sorted(expected), argv
    config = {k: v for k, v in wired.echo(session_id)["config"].items() if k.startswith("mcp_servers")}
    assert config == {f"mcp_servers.{s}.tools.{t}.approval_mode": "approve" for s, t in expected}


@pytest.mark.parametrize("agent", AGENTS)
def test_a_stored_name_outside_the_pattern_never_reaches_a_command_line(wired: WiredHub, logs, engine: Any,
                                                                        agent: str) -> None:
    """Spec design point 2: names are checked again at launch. A stored entry that slipped past the API (an older or
    edited database) never reaches the command line; the valid ones still do, and the turn runs."""
    claude_log, codex_log = logs
    bad = [{"server": "a b", "tool": "x"}, {"server": "img", "tool": 'x" --dangerously-skip-permissions'},
           {"server": "my.dotted", "tool": "make_image"}, {"server": "img", "tool": "-c"}]
    with Session(engine) as db:
        db.merge(Setting(key=ALLOW_KEY, value={agent: [{"server": "img", "tool": "make_image"}, *bad],
                                               {"claude": "codex", "codex": "claude"}[agent]: []}))
        db.commit()
    assert wired.client.get("/api/settings").status_code == 200
    session_id = new_session(wired.client, agent, "ask")
    assert send_and_rest(wired.client, session_id, "hi")["status"] == "completed"
    if agent == "claude":
        argv = claude_session_argv(claude_log)
        assert mcp_rules(argv) == ["mcp__img__make_image"], argv
    else:
        argv = codex_session_argv(codex_log)
        assert approved_pairs(argv) == [("img", "make_image")], argv
    joined = " ".join(argv)
    assert "dangerously" not in joined and "my.dotted" not in joined and "a b" not in joined


def test_a_claude_list_change_applies_from_the_next_turn_with_resume(wired: WiredHub, logs) -> None:
    """Design point 1 / decision 4: a change during a turn leaves the running turn as it began; the next turn restarts
    Claude's kept-open process with `--resume` and the new rules; an unchanged list keeps the process."""
    claude_log, _ = logs
    session_id = new_session(wired.client, "claude", "ask")
    send(wired.client, session_id, "slow one !slow 1.5")
    time.sleep(0.4)
    assert status(wired.client, session_id) == "working"
    allow(wired.client, claude=IMG)
    wait_rest(wired.client, session_id)
    first = claude_log.session_pids()
    assert len(first) == 1 and mcp_rules(claude_log.argv(first[0])) == []
    native = value(claude_log.argv(first[0]), "--session-id")
    assert send_and_rest(wired.client, session_id, "two")["status"] == "completed"
    second = claude_log.session_pids()
    assert len(second) == 2, "the changed list didn't restart Claude's process"
    argv = claude_log.argv(second[-1])
    assert value(argv, "--resume") == native and mcp_rules(argv) == ["mcp__img__make_image"]
    assert send_and_rest(wired.client, session_id, "three")["status"] == "completed"
    assert claude_log.session_pids() == second, "an unchanged list restarted Claude"


def test_a_codex_list_change_resumes_the_thread_on_a_new_server(wired: WiredHub, logs) -> None:
    """Design point 1 / decision 4: Codex discards its app-server and `thread/resume`s the same thread on a new one
    launched with the new overrides (as for `web_search`); an unchanged list keeps the server."""
    _, codex_log = logs
    session_id = new_session(wired.client, "codex", "ask")
    assert send_and_rest(wired.client, session_id, "one")["status"] == "completed"
    thread = wired.echo(session_id)["turn"]["threadId"]
    first_pid = codex_log.requests("turn/start")[-1]["pid"]
    allow(wired.client, codex=IMG)
    assert send_and_rest(wired.client, session_id, "two")["status"] == "completed"
    second_pid = codex_log.requests("turn/start")[-1]["pid"]
    assert second_pid != first_pid, "the changed list didn't start a new app-server"
    assert approved_pairs(codex_session_argv(codex_log)) == IMG
    assert [p.get("threadId") for p in codex_log.params("thread/resume", second_pid)] == [thread]
    assert wired.echo(session_id)["turn"]["threadId"] == thread
    assert send_and_rest(wired.client, session_id, "three")["status"] == "completed"
    assert codex_log.requests("turn/start")[-1]["pid"] == second_pid, "an unchanged list restarted Codex"


@pytest.mark.parametrize("agent", AGENTS)
def test_summaries_reviews_and_one_off_commands_get_no_allow_list(wired: WiredHub, logs, agent: str) -> None:
    """Decision 5 / design point 4: summaries, `/review` threads and one-off commands keep no allow list (they stay at
    Project)."""
    claude_log, codex_log = logs
    allow(wired.client, claude=IMG, codex=IMG)
    session_id = new_session(wired.client, agent, "ask")
    assert send_and_rest(wired.client, session_id, "hi")["status"] == "completed"
    response = wired.client.post(f"/api/sessions/{session_id}/summary")
    assert response.status_code == 201, response.text
    if agent == "claude":
        fresh = new_session(wired.client, "claude", "ask")
        send_and_rest(wired.client, fresh, "/context")  # before any conversation: a one-off
        one_offs = [p for p in claude_log.pids() if "--no-session-persistence" in claude_log.argv(p)]
        assert len(one_offs) >= 2, [claude_log.argv(p) for p in claude_log.pids()]
        assert all(mcp_rules(claude_log.argv(p)) == [] for p in one_offs)
    else:
        assert send_and_rest(wired.client, session_id, "/review")["status"] == "completed"
        launches = {e["pid"]: e["argv"][1:] for e in codex_log.launches()}
        reviews = {e["pid"] for e in codex_log.requests("review/start")}
        ephemeral = {e["pid"] for e in codex_log.requests("thread/start") if e["msg"]["params"].get("ephemeral")}
        assert reviews and ephemeral, (reviews, ephemeral)
        for pid in reviews | ephemeral:
            assert mcp_overrides(launches[pid]) == [], launches[pid]


@pytest.mark.parametrize("agent", AGENTS)
def test_each_agent_keeps_its_own_list_across_handoffs(wired: WiredHub, logs, agent: str) -> None:
    """Lifecycle: an automatic handoff (usage limit) and a manual one with `wait` launch the next agent with its own
    list, never the other agent's."""
    claude_log, codex_log = logs
    allow(wired.client, claude=[("img", "make_image")], codex=[("docs", "fetch")])
    other = "codex" if agent == "claude" else "claude"
    wired.modes[agent] = "limit"
    session_id = new_session(wired.client, agent, "ask", chain=[{"agent": agent}, {"agent": other}],
                             limit_policy="auto")
    body = send_and_rest(wired.client, session_id, "go")
    assert body["agent"] == other, body
    wired.modes[agent] = "ok"
    response = wired.client.post(f"/api/sessions/{session_id}/handoff", json={"agent": agent, "wait": True})
    assert response.status_code == 202, response.text
    wait_rest(wired.client, session_id)
    assert send_and_rest(wired.client, session_id, "back again")["status"] == "completed"
    claude_argvs = [claude_log.argv(p) for p in claude_log.session_pids()]
    codex_argvs = [e["argv"][1:] for e in codex_log.launches()
                   if e["pid"] in {r["pid"] for r in codex_log.requests("turn/start")}]
    assert claude_argvs and codex_argvs
    assert all(mcp_rules(a) == ["mcp__img__make_image"] for a in claude_argvs), claude_argvs
    assert all(approved_pairs(a) == [("docs", "fetch")] for a in codex_argvs), codex_argvs


# === The acceptance sentence: listed tools run unasked, unlisted ones as in PR 1 =====================================


@pytest.mark.parametrize("level", ["project", "ask", "auto"])
@pytest.mark.parametrize("agent", AGENTS)
def test_a_listed_tool_runs_without_a_card_and_its_image_is_saved(wired: WiredHub, logs, agent: str,
                                                                   level: str) -> None:
    """Acceptance: for both agents a listed MCP tool runs without a card (no Claude `can_use_tool`, no Codex
    elicitation or auto review) and its image shows as a card: saved in the session's outputs folder, named on the
    tool's `tool_result` (`output_files`, created) and served as an image."""
    claude_log, codex_log = logs
    allow(wired.client, claude=IMG, codex=IMG)
    session_id = new_session(wired.client, agent, level)
    assert send_and_rest(wired.client, session_id, "draw !mcp img make_image")["status"] == "completed"
    assert of_type(wired.client, session_id, "approval_request") == []
    assert claude_log.can_use_tool() == []
    assert [r for r in codex_log.server_requests() if r["method"] == "mcpServer/elicitation/request"] == []
    assert "item/autoApprovalReview/started" not in codex_log.sent_text()
    [result] = mcp_results(wired, session_id, "make_image")
    assert result["is_error"] is False
    names = created_on(result)
    assert len(names) == 1 and names[0].endswith(".png"), result
    assert output_names(wired, session_id) == set(names)
    assert (wired.outputs(session_id) / names[0]).read_bytes() == image_bytes("png")
    served = OutputsApi(wired.client, session_id).file(names[0])
    assert served.status_code == 200 and served.content == image_bytes("png")
    assert served.headers["content-type"].startswith("image/png")
    no_violations(claude_log, codex_log)


@pytest.mark.parametrize("agent", AGENTS)
def test_an_unlisted_tool_on_the_same_server_asks_at_ask_and_is_refused_at_project(wired: WiredHub, logs,
                                                                                   agent: str) -> None:
    """Acceptance / spec: tools not on the list behave as in PR 1: a card at Ask (Claude `can_use_tool`, Codex
    `mcpServer/elicitation/request`), refused at Project."""
    claude_log, codex_log = logs
    allow(wired.client, claude=IMG, codex=IMG)
    asking = new_session(wired.client, agent, "ask")
    send(wired.client, asking, "!mcp img other_tool")
    [card] = wait_cards(wired.client, asking)
    assert card["kind"] == "mcp" and "other_tool" in json.dumps(card)
    assert answer(wired.client, asking, card["approval_id"], "deny").status_code == 200
    wait_rest(wired.client, asking)
    refused = new_session(wired.client, agent, "project")
    assert send_and_rest(wired.client, refused, "!mcp img other_tool")["status"] == "completed"
    assert of_type(wired.client, refused, "approval_request") == []
    [result] = mcp_results(wired, refused, "other_tool")
    assert result["is_error"] is True
    assert output_names(wired, refused) == set()
    no_violations(claude_log, codex_log)


# === Images from MCP results =========================================================================================


@pytest.mark.parametrize("kind", ["png", "jpeg", "gif", "webp", "gif_as_png", "png_as_svg"])
@pytest.mark.parametrize("agent", AGENTS)
def test_each_image_is_typed_by_its_magic_bytes(wired: WiredHub, logs, agent: str, kind: str) -> None:
    """Spec: PNG, JPEG, GIF and WebP are saved, the type and extension decided by magic bytes; the declared type is
    ignored (a GIF declared as PNG is a .gif, a PNG declared as SVG is a .png)."""
    allow(wired.client, claude=IMG, codex=IMG)
    session_id = new_session(wired.client, agent, "ask")
    assert send_and_rest(wired.client, session_id, f"!mcp img make_image image={kind}")["status"] == "completed"
    [result] = mcp_results(wired, session_id, "make_image")
    [name] = created_on(result)
    assert Path(name).suffix.lower() in saved_extensions(kind), name
    assert (wired.outputs(session_id) / name).read_bytes() == image_bytes(kind)


@pytest.mark.parametrize("kind", ["svg", "html_as_png", "junk", "badb64"])
@pytest.mark.parametrize("agent", AGENTS)
def test_anything_but_those_four_types_is_skipped_with_a_note(wired: WiredHub, logs, agent: str, kind: str) -> None:
    """Spec/decision 6: anything else (SVG, HTML declared as PNG, junk, bad base64) is skipped with a note, never
    written (images are never served inline as HTML/SVG); the message never fails over it."""
    allow(wired.client, claude=IMG, codex=IMG)
    session_id = new_session(wired.client, agent, "ask")
    assert send_and_rest(wired.client, session_id, f"!mcp img make_image image={kind}")["status"] == "completed"
    [result] = mcp_results(wired, session_id, "make_image")
    assert created_on(result) == [] and output_names(wired, session_id) == set()
    assert has_skip_note(result), result
    assert IMAGE_TEXT in json.dumps(result)


@pytest.mark.parametrize("agent, kind", [("claude", "nearcap"), ("claude", "overcap"), ("codex", "overcap")])
def test_images_are_capped_at_ten_megabytes(wired: WiredHub, logs, engine: Any, agent: str, kind: str) -> None:
    """Spec/decision 6: capped at 10 MB, checked on the base64 length before decoding; a larger image is skipped with
    a note and never written, a 9.9 MB one is saved. Real sizes, no mocked limit."""
    allow(wired.client, claude=IMG, codex=IMG)
    session_id = new_session(wired.client, agent, "ask")
    send(wired.client, session_id, f"!mcp img make_image image={kind}")
    assert wait_rest(wired.client, session_id, timeout=90)["status"] == "completed"
    [result] = mcp_results(wired, session_id, "make_image")
    if kind == "nearcap":
        [name] = created_on(result)
        assert (wired.outputs(session_id) / name).stat().st_size == len(image_bytes(kind))
    else:
        assert created_on(result) == [] and output_names(wired, session_id) == set()
        assert has_skip_note(result), result
    assert image_data(kind)[0][:200] not in stored_text(engine, session_id)


@pytest.mark.parametrize("agent", AGENTS)
def test_no_image_data_is_stored_only_the_saved_files_name(wired: WiredHub, logs, engine: Any, agent: str) -> None:
    """Spec/decision 6: the base64 is cut from the stored `raw` and event payloads (Claude repeats it in the line's
    `tool_use_result`), replaced by the saved file's name: no image data in the database."""
    allow(wired.client, claude=IMG, codex=IMG)
    session_id = new_session(wired.client, agent, "ask")
    assert send_and_rest(wired.client, session_id, "!mcp img make_image image=png,blue")["status"] == "completed"
    stored = stored_text(engine, session_id)
    for kind in ("png", "blue"):
        data = image_data(kind)[0]
        assert data not in stored and data[:40] not in stored, f"the {kind} image's base64 is in the database"
    assert "iVBORw0KGgo" not in stored
    [result] = mcp_results(wired, session_id, "make_image")
    names = created_on(result)
    assert len(names) == 2
    with Session(engine) as db:
        raws = json.dumps([e.raw for e in db.exec(select(SessionEvent).where(SessionEvent.session_id == session_id))])
    assert all(Path(n).name in raws for n in names), "the raw doesn't name the saved files"


@pytest.mark.parametrize("agent", AGENTS)
def test_each_image_gets_a_new_name_and_no_file_is_overwritten(wired: WiredHub, logs, agent: str) -> None:
    """Decision 6: written under a new unique name: the same picture twice is two files, two in one result are two
    files, and nothing already in the outputs folder changes."""
    allow(wired.client, claude=IMG, codex=IMG)
    session_id = new_session(wired.client, agent, "ask")
    assert send_and_rest(wired.client, session_id, "hi")["status"] == "completed"
    outputs = wired.outputs(session_id)
    keep = {"keep.png": b"the user's own file", "image.png": b"not to be replaced", "make_image.png": b"mine"}
    for name, data in keep.items():
        (outputs / name).write_bytes(data)
    for _ in range(2):
        assert send_and_rest(wired.client, session_id, "!mcp img make_image image=png,png")["status"] == "completed"
    new = output_names(wired, session_id) - set(keep)
    assert len(new) == 4, output_names(wired, session_id)
    assert all((outputs / n).read_bytes() == image_bytes("png") for n in new)
    assert {n: (outputs / n).read_bytes() for n in keep} == keep


def test_an_image_stays_with_the_session_on_handoff_and_goes_with_it_on_delete(wired: WiredHub, logs) -> None:
    """Spec: included in a handoff like other outputs (the next agent's outputs folder holds it); lifecycle: deleted
    with the session. Codex's list allows the tool too: the handoff brief repeats the task's `!mcp` directive, which
    fake Codex acts on (coordinator, round 1b)."""
    allow(wired.client, claude=IMG, codex=IMG)
    session_id = new_session(wired.client, "claude", "ask")
    assert send_and_rest(wired.client, session_id, "!mcp img make_image")["status"] == "completed"
    [name] = created_on(mcp_results(wired, session_id, "make_image")[0])
    response = wired.client.post(f"/api/sessions/{session_id}/handoff", json={"agent": "codex"})
    assert response.status_code == 202, response.text
    assert wait_rest(wired.client, session_id)["status"] == "completed"
    root = Path(turn_writable_roots(wired.echo(session_id))[0])
    assert (root / name).read_bytes() == image_bytes("png")
    assert name in output_names(wired, session_id)
    saved = wired.outputs(session_id) / name
    assert wired.client.delete(f"/api/sessions/{session_id}").status_code == 204
    assert wait_gone(saved), "the image outlived its session"


def test_a_denied_tool_saves_no_image(wired: WiredHub, logs) -> None:
    """Regression with PR 1: denying the card for an unlisted image tool runs nothing, so nothing is saved."""
    session_id = new_session(wired.client, "claude", "ask")
    send(wired.client, session_id, "!mcp img make_image")
    [card] = wait_cards(wired.client, session_id)
    assert answer(wired.client, session_id, card["approval_id"], "deny").status_code == 200
    wait_rest(wired.client, session_id)
    assert output_names(wired, session_id) == set()
