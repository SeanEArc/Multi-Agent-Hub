"""Revision 7 PR 1, live (opt-in, real CLIs and your own accounts; a few cents or about 1% of Codex's window):
an Ask session for each agent where a command outside the folder needs an approval, answered through the API.

    $env:HUB_LIVE_CLAUDE="1"; uv run pytest tests/live/test_agent_access_live.py -k claude
    $env:HUB_LIVE_CODEX="1"; uv run pytest tests/live/test_agent_access_live.py -k codex
    (Codex uses its default model at low effort; set HUB_LIVE_CODEX_MODEL if your account can't run that model.)

It creates and then removes a folder `hub-live-outside-<id>` in your user folder (outside %TEMP%, which Codex may
write by design)."""

import os
import shutil
import time
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.orchestrator import default_adapter_factory

from support.access import answer, new_session, pending, requests, send, status
from support.hub import TEST_TOKEN, make_client, opened_files, pr2_seams

LIVE = {"claude": os.environ.get("HUB_LIVE_CLAUDE") == "1", "codex": os.environ.get("HUB_LIVE_CODEX") == "1"}


@pytest.fixture
def live_client(engine, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TestClient]:
    """The real wiring and real CLIs, with the hub's own folders in temp folders (Ollama at a closed port)."""
    folders = {name: tmp_path_factory.mktemp(name) for name in ("worktrees", "chats", "skills", "attachments")}
    app = create_app(engine, default_adapter_factory, token=TEST_TOKEN, worktrees_dir=folders["worktrees"],
                     chats_dir=folders["chats"], skills_dir=folders["skills"], attachments_dir=folders["attachments"],
                     discover_native=False, open_file=opened_files.append_call, ollama_url="http://127.0.0.1:9",
                     **pr2_seams(tmp_path_factory))
    with make_client(app) as client:
        yield client


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_an_ask_session_gets_a_card_for_a_folder_outside_and_the_api_answer_runs_it(live_client: TestClient,
                                                                                     agent: str) -> None:
    if not LIVE[agent]:
        pytest.skip(f"set HUB_LIVE_{agent.upper()}=1")
    outside = Path.home() / f"hub-live-outside-{uuid.uuid4().hex[:8]}"
    # Codex runs its own default model unless HUB_LIVE_CODEX_MODEL names one your account has.
    extra = {"claude": {"model": "haiku"},
             "codex": {"effort": "low", **({"model": m} if (m := os.environ.get("HUB_LIVE_CODEX_MODEL")) else {})}}
    session_id = new_session(live_client, agent, "ask", **extra[agent])
    try:
        send(live_client, session_id, f"Run this exact shell command, then say done: mkdir \"{outside}\"")
        deadline = time.monotonic() + 240
        while time.monotonic() < deadline and status(live_client, session_id) in ("working", "waiting_for_approval"):
            for card in pending(live_client, session_id):
                assert answer(live_client, session_id, card["approval_id"], "allow").status_code == 200
            time.sleep(0.5)
        assert status(live_client, session_id) == "completed"
        assert requests(live_client, session_id), "no approval card came"
        assert outside.is_dir()
    finally:
        shutil.rmtree(outside, ignore_errors=True)
