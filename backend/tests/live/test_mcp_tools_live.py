"""Revision 7 PR 3, live (opt-in, real CLIs and your own accounts; a few cents or about 1% of Codex's window): the
acceptance sentence for each agent. A listed MCP tool (`make_image` of the test server `support/mcp_img_server.py`)
runs at Ask without a card and its image is saved as an output; an unlisted tool on the same server (`other_tool`)
asks at Ask and is refused at Project.

    $env:HUB_LIVE_CLAUDE="1"; uv run pytest tests/live/test_mcp_tools_live.py -k claude
    $env:HUB_LIVE_CODEX="1"; uv run pytest tests/live/test_mcp_tools_live.py -k codex
    (Codex uses its default model at low effort; set HUB_LIVE_CODEX_MODEL if your account can't run that model.)

The test server reaches each CLI without touching your own files: a test-only runner appends it to the hub's own
command (Claude `--strict-mcp-config --mcp-config <temp file>`; Codex `-c mcp_servers.img.command=... -c
mcp_servers.img.args=[...]`). Nothing else of the hub's launch changes."""

import json
import os
import sys
import time
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.adapters.runner import HostRunner, RunningProcess
from app.main import create_app
from app.orchestrator import default_adapter_factory

from support.access import answer, new_session, pending, requests, send, status
from support.hub import TEST_TOKEN, make_client, opened_files, pr2_seams
from support.mcp import allow
from support.mcp_samples import png
from support.paths import SUPPORT

LIVE = {"claude": os.environ.get("HUB_LIVE_CLAUDE") == "1", "codex": os.environ.get("HUB_LIVE_CODEX") == "1"}
SERVER = SUPPORT / "mcp_img_server.py"


class WithTestServer(HostRunner):
    """The real CLI with the test MCP server added at the end of the hub's own command."""

    def __init__(self, extra: list[str]) -> None:
        self.extra = extra

    async def start(self, command: Sequence[str], cwd: Path, env: Mapping[str, str]) -> RunningProcess:
        return await super().start([*command, *self.extra], cwd, env)


@pytest.fixture
def live_client(engine, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TestClient]:
    folders = {name: tmp_path_factory.mktemp(name) for name in ("worktrees", "chats", "skills", "attachments", "mcp")}
    config = folders["mcp"] / "mcp.json"
    config.write_text(
        json.dumps({"mcpServers": {"img": {"command": sys.executable, "args": ["-I", str(SERVER)]}}}), encoding="utf-8"
    )
    extras = {
        "claude": ["--strict-mcp-config", "--mcp-config", str(config)],
        "codex": [
            "-c",
            f"mcp_servers.img.command={json.dumps(sys.executable)}",
            "-c",
            f"mcp_servers.img.args={json.dumps(['-I', str(SERVER)])}",
        ],
    }

    def factory(*args, **kwargs):
        adapter = default_adapter_factory(*args, **kwargs)
        name = getattr(getattr(adapter, "kind", None), "value", "")
        if name in extras:
            adapter.runner = WithTestServer(extras[name])
        return adapter

    app = create_app(
        engine,
        factory,
        token=TEST_TOKEN,
        worktrees_dir=folders["worktrees"],
        chats_dir=folders["chats"],
        skills_dir=folders["skills"],
        attachments_dir=folders["attachments"],
        discover_native=False,
        open_file=opened_files.append_call,
        ollama_url="http://127.0.0.1:9",
        **pr2_seams(tmp_path_factory),
    )
    with make_client(app) as client:
        yield client


def run_turn(client: TestClient, session_id: str, text: str, deny: bool = False, timeout: float = 240) -> None:
    send(client, session_id, text)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and status(client, session_id) in ("working", "waiting_for_approval"):
        for card in pending(client, session_id):
            assert deny, f"an unexpected approval card: {card}"
            assert answer(client, session_id, card["approval_id"], "deny").status_code == 200
        time.sleep(0.5)
    assert status(client, session_id) not in ("working", "waiting_for_approval")


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_a_listed_mcp_tool_runs_unasked_and_an_unlisted_one_asks_or_is_refused(
    live_client: TestClient, agent: str
) -> None:
    if not LIVE[agent]:
        pytest.skip(f"set HUB_LIVE_{agent.upper()}=1")
    extra = {
        "claude": {"model": "haiku"},
        "codex": {"effort": "low", **({"model": m} if (m := os.environ.get("HUB_LIVE_CODEX_MODEL")) else {})},
    }
    allow(live_client, **{agent: [("img", "make_image")]})
    asking = new_session(live_client, agent, "ask", **extra[agent])
    run_turn(live_client, asking, "Call the make_image tool of the img MCP server with subject cat, then say done.")
    assert requests(live_client, asking) == [], "the listed tool asked"
    outputs = live_client.get(f"/api/sessions/{asking}/outputs").json()
    pictures = [f for f in outputs if f["name"].endswith(".png")]
    assert pictures, f"no image saved: {outputs}"
    served = live_client.get(f"/api/sessions/{asking}/outputs/file", params={"name": pictures[0]["name"]})
    assert served.content == png()
    run_turn(live_client, asking, "Now call the other_tool tool of the img MCP server, then say done.", deny=True)
    assert requests(live_client, asking), "the unlisted tool didn't ask at Ask"
    refused = new_session(live_client, agent, "project", **extra[agent])
    run_turn(live_client, refused, "Call the other_tool tool of the img MCP server, then say what happened.")
    assert requests(live_client, refused) == [], "Project showed a card"


@pytest.mark.parametrize("level", ["project", "auto"])
@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_a_listed_mcp_tool_runs_unasked_at_project_and_auto(live_client: TestClient, agent: str, level: str) -> None:
    """The probe checked a pre-approved tool only at Ask; Project (refuses what isn't allowed) and Auto (the agent's
    reviewer) must run it too, with its image saved."""
    if not LIVE[agent]:
        pytest.skip(f"set HUB_LIVE_{agent.upper()}=1")
    extra = {
        "claude": {"model": "haiku"},
        "codex": {"effort": "low", **({"model": m} if (m := os.environ.get("HUB_LIVE_CODEX_MODEL")) else {})},
    }
    allow(live_client, **{agent: [("img", "make_image")]})
    session = new_session(live_client, agent, level, **extra[agent])
    run_turn(live_client, session, "Call the make_image tool of the img MCP server with subject cat, then say done.")
    assert requests(live_client, session) == [], "the listed tool asked"
    outputs = live_client.get(f"/api/sessions/{session}/outputs").json()
    assert [f for f in outputs if f["name"].endswith(".png")], f"the listed tool didn't run at {level}: {outputs}"
