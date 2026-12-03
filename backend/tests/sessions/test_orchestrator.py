import asyncio
import json
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy.engine import Engine
from sqlmodel import Session

from app.config import get_settings
from app.db import init_db
from app.main import create_app
from app.models import AgentKind, AgentSession, SessionEvent, SessionStatus, Stint, StintReason
from app.orchestrator import Orchestrator

from support.hub import TEST_TOKEN, fake_adapter_factory, make_client
from support.sessions import create, event_types, wait_until_idle


def test_turn_runs_and_completes(client: TestClient, tmp_path: Path) -> None:
    session_id = create(client, tmp_path, "ok")

    response = client.post(f"/api/sessions/{session_id}/messages", json={"text": "do the thing"})
    assert response.status_code == 202
    assert response.json()["status"] == "working"
    assert response.json()["native_session_id"]

    assert wait_until_idle(client, session_id)["status"] == "completed"
    assert event_types(client, session_id) == ["user_message", "started", "message", "usage", "completed"]


def test_session_reports_last_activity(client: TestClient, tmp_path: Path) -> None:
    session_id = create(client, tmp_path, "question")
    assert client.get(f"/api/sessions/{session_id}").json()["last_event"] is None

    client.post(f"/api/sessions/{session_id}/messages", json={"text": "do the thing"})
    body = wait_until_idle(client, session_id)
    # Usage reports don't count as activity; the question that ended the turn does.
    assert body["last_event"]["type"] == "question"
    assert client.get("/api/sessions").json()[0]["last_event"]["id"] == body["last_event"]["id"]


def test_question_then_reply_resumes_same_session(client: TestClient, tmp_path: Path) -> None:
    session_id = create(client, tmp_path, "question")
    client.post(f"/api/sessions/{session_id}/messages", json={"text": "start"})
    first = wait_until_idle(client, session_id)
    assert first["status"] == "waiting_for_input"

    client.post(f"/api/sessions/{session_id}/messages", json={"text": "blue"})
    wait_until_idle(client, session_id)

    final = client.get(f"/api/sessions/{session_id}/events").json()[-1]
    sent = json.loads(final["payload"]["text"])
    assert sent["prompt"] == "blue"
    # Revision 11 part B: the reply goes to the same kept-open process, started with the session's id.
    assert sent["args"][sent["args"].index("--session-id") + 1] == first["native_session_id"]


def test_codex_session_saves_reported_thread_and_resumes_it(client: TestClient, tmp_path: Path) -> None:
    session_id = create(client, tmp_path, "question", agent="codex")
    response = client.post(f"/api/sessions/{session_id}/messages", json={"text": "start"})
    assert response.json()["native_session_id"] is None  # Codex picks the id once the turn starts
    first = wait_until_idle(client, session_id)
    assert first["status"] == "waiting_for_input"
    assert first["native_session_id"]

    client.post(f"/api/sessions/{session_id}/messages", json={"text": "blue"})
    wait_until_idle(client, session_id)
    sent = json.loads(client.get(f"/api/sessions/{session_id}/events").json()[-1]["payload"]["text"])
    assert sent["prompt"] == "blue"
    assert sent["turn"]["threadId"] == first["native_session_id"]  # turn/start on the saved thread


def test_codex_limit_fails_when_chain_has_no_agent_left(client: TestClient, tmp_path: Path) -> None:
    # The default chain is Claude, Codex, local model, and the local model isn't available yet.
    session_id = create(client, tmp_path, "limit", agent="codex")
    client.post(f"/api/sessions/{session_id}/messages", json={"text": "start"})
    assert wait_until_idle(client, session_id)["status"] == "failed"
    assert event_types(client, session_id)[-2:] == ["limit_reached", "error"]


def test_busy_session_rejects_second_message_and_can_stop(client: TestClient, tmp_path: Path) -> None:
    session_id = create(client, tmp_path, "hang")
    client.post(f"/api/sessions/{session_id}/messages", json={"text": "start"})

    assert client.post(f"/api/sessions/{session_id}/messages", json={"text": "again"}).status_code == 409

    stopped = client.post(f"/api/sessions/{session_id}/stop")
    assert stopped.status_code == 200
    assert stopped.json()["status"] == "ready"
    assert event_types(client, session_id)[-1] == "error"
    assert client.post(f"/api/sessions/{session_id}/stop").status_code == 409


def test_failed_turn_marks_session_failed(client: TestClient, tmp_path: Path) -> None:
    session_id = create(client, tmp_path, "crash")
    client.post(f"/api/sessions/{session_id}/messages", json={"text": "start"})
    assert wait_until_idle(client, session_id)["status"] == "failed"


def test_delete_stops_running_turn(client: TestClient, tmp_path: Path) -> None:
    session_id = create(client, tmp_path, "hang")
    client.post(f"/api/sessions/{session_id}/messages", json={"text": "start"})
    assert client.delete(f"/api/sessions/{session_id}").status_code == 204
    assert client.get(f"/api/sessions/{session_id}").status_code == 404


def test_local_model_unavailable_when_ollama_is_off(engine: Engine, tmp_path: Path, monkeypatch) -> None:
    # Nothing listens on port 9, so the real factory finds no Ollama server (and never the user's real one).
    monkeypatch.setattr(get_settings(), "ollama_url", "http://127.0.0.1:9")
    with make_client(create_app(engine, token=TEST_TOKEN)) as client:  # real factory
        session_id = create(client, tmp_path, "ok", agent="ollama")
        response = client.post(f"/api/sessions/{session_id}/messages", json={"text": "hi"})
        assert response.status_code == 400
        assert "Ollama isn't running" in response.json()["detail"]


def test_interrupted_turns_fail_on_startup(engine: Engine, tmp_path: Path) -> None:
    init_db(engine)
    with Session(engine) as db:
        db.add(AgentSession(id="s1", title="x", project_path=str(tmp_path), status=SessionStatus.WORKING))
        db.add(Stint(session_id="s1", seq=1, agent=AgentKind.CLAUDE, reason=StintReason.NEW))
        db.commit()

    with make_client(create_app(engine, fake_adapter_factory, token=TEST_TOKEN)) as client:
        assert client.get("/api/sessions/s1").json()["status"] == "failed"
        assert event_types(client, "s1") == ["error"]


def test_a_turn_waiting_for_approval_ends_paused_after_a_crash(engine: Engine, tmp_path: Path) -> None:
    """Revision 7: the backend died (no clean shutdown) while a card waited; the next start times out the requests
    still unanswered and ends the turn paused, naming the first one."""
    init_db(engine)
    with Session(engine) as db:
        db.add(AgentSession(id="s1", title="x", project_path=str(tmp_path), status=SessionStatus.WAITING_FOR_APPROVAL))
        stint = Stint(session_id="s1", seq=1, agent=AgentKind.CODEX, reason=StintReason.NEW)
        db.add(stint)
        db.commit()
        cards = [
            {
                "approval_id": aid,
                "agent": "codex",
                "kind": "command",
                "title": f"Run `{command}`",
                "choices": ["allow", "deny"],
            }
            for aid, command in (("a1", "git push"), ("a2", "git tag"), ("a3", "x"))
        ]
        db.add_all(
            [
                SessionEvent(
                    session_id="s1", stint_id=stint.id, agent=AgentKind.CODEX, type="approval_request", payload=card
                )
                for card in cards
            ]
        )
        db.add(
            SessionEvent(
                session_id="s1",
                stint_id=stint.id,
                agent=AgentKind.CODEX,
                type="approval_resolved",
                payload={"approval_id": "a1", "decision": "allow", "by": "user"},
            )
        )
        db.commit()

    with make_client(create_app(engine, fake_adapter_factory, token=TEST_TOKEN)) as client:
        assert client.get("/api/sessions/s1").json()["status"] == "waiting_for_input"
        events = client.get("/api/sessions/s1/events").json()
        resolved = [e["payload"] for e in events if e["type"] == "approval_resolved"][1:]
        assert [(r["approval_id"], r["decision"], r["by"]) for r in resolved] == [
            ("a2", "deny", "timeout"),
            ("a3", "deny", "timeout"),
        ]
        assert events[-1]["type"] == "question"
        assert events[-1]["payload"]["text"] == "Paused: Codex asked to run `git tag`. Send a message to continue."
        assert client.post("/api/sessions/s1/approvals/a2", json={"decision": "allow"}).status_code == 409


def test_follow_sends_backlog_then_live_events(engine: Engine, tmp_path: Path) -> None:
    init_db(engine)
    with Session(engine) as db:
        db.add(AgentSession(id="s1", title="ok", project_path=str(tmp_path)))
        db.add(Stint(session_id="s1", seq=1, agent=AgentKind.CLAUDE, reason=StintReason.NEW))
        db.commit()

    async def run() -> list[tuple[str, object]]:
        orchestrator = Orchestrator(engine, fake_adapter_factory)
        seen = []
        async for message in orchestrator.follow("s1"):
            seen.append((message.kind, message.data.get("status") or message.data.get("type")))
            if message.kind == "status" and message.data["status"] == SessionStatus.READY:
                await orchestrator.send("s1", "hello")  # start the turn once subscribed
            if message.kind == "status" and message.data["status"] == SessionStatus.COMPLETED:
                break
        return seen

    seen = asyncio.run(asyncio.wait_for(run(), timeout=15))
    assert seen == [
        ("status", "ready"),
        ("event", "user_message"),
        ("status", "working"),
        ("event", "started"),
        ("event", "message"),
        ("event", "usage"),
        ("event", "completed"),
        ("status", "completed"),
    ]


def test_stream_endpoint_replays_saved_events(client: TestClient, tmp_path: Path) -> None:
    session_id = create(client, tmp_path, "ok")
    client.post(f"/api/sessions/{session_id}/messages", json={"text": "hi"})
    wait_until_idle(client, session_id)
    last_id = client.get(f"/api/sessions/{session_id}/events").json()[1]["id"]

    # The stream never ends on its own, so read just the first few SSE frames.
    with client.stream(
        "GET", f"/api/sessions/{session_id}/stream", headers={"Last-Event-ID": str(last_id)}
    ) as response:
        assert response.headers["content-type"].startswith("text/event-stream")
        frames = []
        for line in response.iter_lines():
            if line.startswith("event:"):
                frames.append(line.removeprefix("event: "))
            if len(frames) == 4:
                break
    assert frames == ["status", "event", "event", "event"]  # status, then events after last_id
