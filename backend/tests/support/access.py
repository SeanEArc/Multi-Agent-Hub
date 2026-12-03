"""Revision 7 PR 1 (access levels and live approvals): driving approval cards through the API.

Seams the feature must provide, named only here (see the acceptance tests' docstring):
- `SessionCreate.access_level` / `SessionUpdate.access_level` (`project` | `ask` | `auto` | `full` | null) and, on
  `SessionRead`, `access_level` (as stored, null = the Settings default) and `effective_access_level` (the level the
  current agent actually runs at: the default resolved, and `project` for the local model).
- The settings `access_level` (`HUB_ACCESS_LEVEL`, default "ask" since PR 2, "project" in PR 1) and `approval_timeout` (`HUB_APPROVAL_TIMEOUT`,
  seconds, default 600, 0 = wait forever), read from `get_settings()` when an app is built or later.
- Events `approval_request` / `approval_resolved` and the status `waiting_for_approval`.
- `POST /api/sessions/{id}/approvals/{approval_id}` with `{decision: allow | allow_session | deny}`.
"""

import time
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.config import get_settings

LEVELS = ("project", "ask", "auto", "full")
BUSY = ("working", "handing_off", "waiting_for_approval")


def set_setting(monkeypatch: pytest.MonkeyPatch, name: str, value: Any) -> None:
    """Set a hub setting for this test; a clear failure (not an AttributeError) while the setting doesn't exist."""
    settings = get_settings()
    if name not in type(settings).model_fields:
        pytest.fail(f"no `{name}` setting (HUB_{name.upper()}) yet")
    monkeypatch.setattr(settings, name, value)


def new_session(client: TestClient, agent: str, level: str | None = None, **extra: Any) -> str:
    """A chat for `agent` at `level` (None: no access_level sent)."""
    body = {"title": f"access {agent}", "agent": agent, **extra}
    if level is not None:
        body["access_level"] = level
    response = client.post("/api/sessions", json=body)
    assert response.status_code == 201, response.text
    return response.json()["id"]


def events(client: TestClient, session_id: str) -> list[dict]:
    return client.get(f"/api/sessions/{session_id}/events").json()


def of_type(client: TestClient, session_id: str, kind: str) -> list[dict]:
    return [e["payload"] for e in events(client, session_id) if e["type"] == kind]


def requests(client: TestClient, session_id: str) -> list[dict]:
    return of_type(client, session_id, "approval_request")


def resolutions(client: TestClient, session_id: str) -> list[dict]:
    return of_type(client, session_id, "approval_resolved")


def pending(client: TestClient, session_id: str) -> list[dict]:
    """Approval requests with no `approval_resolved` yet."""
    done = {r.get("approval_id") for r in resolutions(client, session_id)}
    return [r for r in requests(client, session_id) if r.get("approval_id") not in done]


def status(client: TestClient, session_id: str) -> str:
    return client.get(f"/api/sessions/{session_id}").json()["status"]


def wait_cards(client: TestClient, session_id: str, count: int = 1, timeout: float = 20) -> list[dict]:
    """Until `count` approval requests are pending and the session says it waits for approval."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        cards = pending(client, session_id)
        body = client.get(f"/api/sessions/{session_id}").json()
        if len(cards) >= count and body["status"] == "waiting_for_approval":
            return cards
        if body["status"] not in BUSY:
            break
        time.sleep(0.05)
    trail = [(e["type"], e["payload"]) for e in events(client, session_id)]
    raise AssertionError(f"no {count} pending approval card(s); status {status(client, session_id)}; events {trail}")


def wait_rest(client: TestClient, session_id: str, timeout: float = 20) -> dict:
    """Until the session neither works nor waits for an approval."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        body = client.get(f"/api/sessions/{session_id}").json()
        if body["status"] not in BUSY:
            return body
        time.sleep(0.05)
    trail = [(e["type"], e["payload"]) for e in events(client, session_id)]
    raise AssertionError(f"session still {status(client, session_id)} after {timeout} s; events {trail}")


def answer(client: TestClient, session_id: str, approval_id: str, decision: str):
    return client.post(f"/api/sessions/{session_id}/approvals/{approval_id}", json={"decision": decision})


def send(client: TestClient, session_id: str, text: str) -> None:
    response = client.post(f"/api/sessions/{session_id}/messages", json={"text": text})
    assert response.status_code == 202, response.text


def send_and_rest(client: TestClient, session_id: str, text: str) -> dict:
    """Send a message and wait until the turn ends (the session as it then rests)."""
    send(client, session_id, text)
    return wait_rest(client, session_id)


def claude_card(client: TestClient) -> tuple[str, dict]:
    """A Claude Ask session with one approval card pending (`!ask bash`): its id and the card."""
    session_id = new_session(client, "claude", "ask")
    send(client, session_id, "!ask bash")
    [card] = wait_cards(client, session_id)
    return session_id, card


def last_question(client: TestClient, session_id: str) -> str:
    questions = of_type(client, session_id, "question")
    assert questions, [(e["type"], e["payload"]) for e in events(client, session_id)]
    return questions[-1].get("text") or ""


def no_violations(claude_log: Any = None, codex_log: Any = None) -> None:
    """Neither fake received anything the real CLI would refuse (their `violations()` logs)."""
    if claude_log is not None:
        assert claude_log.violations() == []
    if codex_log is not None:
        assert codex_log.violations() == []
