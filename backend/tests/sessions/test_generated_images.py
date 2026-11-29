"""Revision 5: images Codex generates on its app server (`imageGeneration` items) become image cards.

Fake Codex's image modes (`support/fake_codex.py`) follow the live probe of 2026-11-29: the item starts
`in_progress`, completes with `revisedPrompt`, a base64 `result` and `savedPath` in
`$CODEX_HOME/generated_images/<thread>/`. The hub copies that file into the session's attachments (read-only), shows
it as a `GenerateImage` tool card, never stores the base64 data, and doesn't show Codex's own copy of it twice.
"""

import hashlib
import json
import stat
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.engine import Engine
from sqlmodel import Session, select

from app.adapters.base import EventType
from app.adapters.codex import IMAGES_NOTE, TurnParser
from app.handoff import recent_images
from app.models import SessionEvent

from support.codex import codex_adapter, run_turns, types
from support.hub import hub_app
from support.sessions import create, events_of, wait_until_idle


@pytest.fixture(autouse=True)
def codex_home(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Fake Codex writes its images under CODEX_HOME, and the adapter takes them only from there: never ~/.codex."""
    home = tmp_path_factory.mktemp("codex-home")
    monkeypatch.setenv("CODEX_HOME", str(home))
    return home


@pytest.fixture
def client(engine: Engine, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TestClient]:
    with hub_app(engine, tmp_path_factory) as client:
        yield client


def run(client: TestClient, path: Path, mode: str, text: str = "make a 512px icon of a teal fox") -> str:
    session_id = create(client, path, mode, agent="codex")
    response = client.post(f"/api/sessions/{session_id}/messages", json={"text": text})
    assert response.status_code == 202, response.text
    wait_until_idle(client, session_id)
    return session_id


def image_card(events: list[dict]) -> tuple[dict, dict]:
    """The GenerateImage tool_use and its tool_result."""
    use = next(e for e in events if e["type"] == "tool_use" and e["payload"]["name"] == "GenerateImage")
    result = next(e for e in events if e["type"] == "tool_result"
                  and e["payload"]["tool_use_id"] == use["payload"]["tool_use_id"])
    return use, result


def test_a_generated_image_becomes_a_read_only_attachment_on_its_card(client: TestClient, tmp_path: Path,
                                                                       codex_home: Path) -> None:
    session_id = run(client, tmp_path, "image")
    events = events_of(client, session_id)
    assert events[-1]["type"] == "completed"
    _, result = image_card(events)
    payload = result["payload"]
    assert payload["is_error"] is False
    assert payload["content"] == "A small teal square icon of a fox"
    image = payload["image"]
    assert image["revised_prompt"] == "A small teal square icon of a fox"
    assert "source" not in image  # Codex's own path isn't kept on the card
    attachment = image["attachment"]
    assert attachment["kind"] == "image" and attachment["mime"] == "image/png"
    assert attachment["name"] == f"image-{attachment['id']}.png"
    # The copy is the hub's own, inside the session's attachments, read-only, with the same bytes as Codex's file.
    copy = Path(attachment["path"])
    originals = list((codex_home / "generated_images").rglob("*.png"))
    assert len(originals) == 1
    assert copy.read_bytes() == originals[0].read_bytes()
    assert not copy.stat().st_mode & stat.S_IWRITE
    assert not copy.is_relative_to(codex_home)
    # The UI loads it like any attachment.
    served = client.get(f"/api/sessions/{session_id}/attachments/{attachment['id']}/file")
    assert served.status_code == 200 and served.content == copy.read_bytes()
    assert served.headers["content-type"] == "image/png"


def test_the_base64_image_is_never_stored(client: TestClient, tmp_path: Path, engine: Engine) -> None:
    session_id = run(client, tmp_path, "image")
    with Session(engine) as db:
        rows = db.exec(select(SessionEvent).where(SessionEvent.session_id == session_id)).all()
    stored = json.dumps([[row.payload, row.raw] for row in rows])
    assert "iVBORw0KGgo" not in stored  # a PNG's start in base64
    assert "base64 characters, not kept" in stored


def test_the_running_card_comes_first(client: TestClient, tmp_path: Path) -> None:
    """item/started gives the card before the image exists (the UI shows it running)."""
    session_id = run(client, tmp_path, "image")
    events = events_of(client, session_id)
    use, result = image_card(events)
    assert use["id"] < result["id"]
    assert use["payload"]["input"] == {}


def test_the_image_usage_limit_is_a_failed_card_not_a_handoff(client: TestClient, tmp_path: Path) -> None:
    session_id = run(client, tmp_path, "imagelimit")
    events = events_of(client, session_id)
    _, result = image_card(events)
    payload = result["payload"]
    assert payload["is_error"] is True
    assert payload["image"]["failure"] == "usage_limit"
    assert payload["image"]["resets_at"] == 1796000000
    assert "attachment" not in payload["image"]
    # The turn itself finished: the image allowance isn't the plan's usage limit.
    assert events[-1]["type"] == "completed"
    assert "limit_reached" not in [e["type"] for e in events]
    assert client.get(f"/api/sessions/{session_id}").json()["status"] == "completed"


def test_an_image_outside_codexs_images_folder_isnt_copied(client: TestClient, tmp_path: Path) -> None:
    session_id = run(client, tmp_path, "imageoutside")
    _, result = image_card(events_of(client, session_id))
    assert result["payload"]["is_error"] is True
    assert "outside" in result["payload"]["content"]
    assert "attachment" not in result["payload"]["image"]


def test_codexs_own_copy_in_the_outputs_folder_is_marked_as_the_image(client: TestClient, tmp_path: Path) -> None:
    """Codex's imagegen skill copies the picture into the outputs folder (the user's black-screen test): the copy's
    output card names the image, so the transcript shows the picture once."""
    session_id = run(client, tmp_path, "imagecopy")
    events = events_of(client, session_id)
    _, result = image_card(events)
    attachment_id = result["payload"]["image"]["attachment"]["id"]
    changes = [c for e in events for c in e["payload"].get("output_files") or []]
    assert [(c["name"], c["change"], c.get("image")) for c in changes] == [("picture.png", "created", attachment_id)]
    # It stays a normal output in the side panel.
    assert [f["name"] for f in client.get(f"/api/sessions/{session_id}/outputs").json()] == ["picture.png"]


def test_other_outputs_are_not_marked(client: TestClient, tmp_path: Path) -> None:
    session_id = run(client, tmp_path, "image")
    events = events_of(client, session_id)
    assert not [c for e in events for c in e["payload"].get("output_files") or [] if c.get("image")]


def test_stop_while_an_image_is_made_marks_its_card_stopped(client: TestClient, tmp_path: Path) -> None:
    session_id = create(client, tmp_path, "imagehang", agent="codex")
    client.post(f"/api/sessions/{session_id}/messages", json={"text": "make an icon"})
    deadline = time.monotonic() + 15
    while not any(e["type"] == "tool_use" for e in events_of(client, session_id)):
        assert time.monotonic() < deadline, "the image card never started"
        time.sleep(0.05)
    assert client.post(f"/api/sessions/{session_id}/stop").status_code == 200
    wait_until_idle(client, session_id)
    events = events_of(client, session_id)
    _, result = image_card(events)
    assert result["payload"]["is_error"] is True and result["payload"]["stopped"] is True
    assert events[-1]["type"] == "error" and events[-1]["payload"]["stopped"] is True


def generated(events: list[dict]) -> list[dict]:
    """The attachments of the session's generated images, oldest first."""
    return [e["payload"]["image"]["attachment"] for e in events
            if e["type"] == "tool_result" and (e["payload"].get("image") or {}).get("attachment")]


def test_a_handoff_shows_the_next_agent_the_generated_images(client: TestClient, tmp_path: Path) -> None:
    """The next agent never saw Codex's pictures: they go with its first message, and the brief lists them."""
    session_id = run(client, tmp_path, "codex:image claude:ok")
    [image] = generated(events_of(client, session_id))
    response = client.post(f"/api/sessions/{session_id}/handoff", json={"agent": "claude", "note": "go on"})
    assert response.status_code == 202, response.text
    body = wait_until_idle(client, session_id)
    assert body["agent"] == "claude" and body["status"] == "completed", body
    sent = json.loads(events_of(client, session_id)[-1]["payload"]["text"])  # fake Claude's echo
    assert [b["type"] for b in sent["blocks"]] == ["text", "image"]
    assert "## Images generated in this session" in sent["prompt"] and image["path"] in sent["prompt"]


def test_a_handoff_sends_only_the_newest_three_generated_images(client: TestClient, tmp_path: Path,
                                                                engine: Engine) -> None:
    session_id = run(client, tmp_path, "image")
    for _ in range(3):
        client.post(f"/api/sessions/{session_id}/messages", json={"text": "another"})
        wait_until_idle(client, session_id)
    images = generated(events_of(client, session_id))
    assert len(images) == 4
    with Session(engine) as db:
        rows = db.exec(select(SessionEvent).where(SessionEvent.session_id == session_id)
                       .order_by(SessionEvent.id)).all()
    assert [a.id for a in recent_images(rows)] == [a["id"] for a in images[1:]]
    # An image deleted from disk is skipped.
    Path(images[3]["path"]).chmod(stat.S_IWRITE)
    Path(images[3]["path"]).unlink()
    assert [a.id for a in recent_images(rows)] == [a["id"] for a in images[:3]]


def test_a_clean_handoff_sends_no_generated_images(client: TestClient, tmp_path: Path) -> None:
    session_id = run(client, tmp_path, "codex:image claude:ok")
    response = client.post(f"/api/sessions/{session_id}/handoff",
                           json={"agent": "claude", "brief": False, "note": "start fresh"})
    assert response.status_code == 202, response.text
    wait_until_idle(client, session_id)
    sent = json.loads(events_of(client, session_id)[-1]["payload"]["text"])
    assert [b["type"] for b in sent["blocks"]] == ["text"]
    assert "Images generated" not in sent["prompt"]


def test_save_as_copies_the_image_where_the_user_chose(client: TestClient, tmp_path: Path) -> None:
    session_id = run(client, tmp_path, "image")
    _, result = image_card(events_of(client, session_id))
    attachment = result["payload"]["image"]["attachment"]
    target = tmp_path / "saved" / "fox.png"
    target.parent.mkdir()
    response = client.post(f"/api/sessions/{session_id}/attachments/{attachment['id']}/save",
                           json={"destination": str(target)})
    assert response.status_code == 200, response.text
    assert Path(response.json()["path"]) == target.resolve()
    assert target.read_bytes() == Path(attachment["path"]).read_bytes()
    assert target.stat().st_mode & stat.S_IWRITE  # the user's copy is writable, unlike the hub's
    # Never into the attachments folder.
    inside = Path(attachment["path"]).parent / "again.png"
    refused = client.post(f"/api/sessions/{session_id}/attachments/{attachment['id']}/save",
                          json={"destination": str(inside)})
    assert refused.status_code == 403


def test_save_to_project_never_replaces_a_file(client: TestClient, tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    session_id = run(client, project, "image")
    _, result = image_card(events_of(client, session_id))
    attachment = result["payload"]["image"]["attachment"]
    name = attachment["name"]
    first = client.post(f"/api/sessions/{session_id}/attachments/{attachment['id']}/save-to-project")
    assert first.status_code == 200, first.text
    assert Path(first.json()["path"]) == (project / name).resolve()
    second = client.post(f"/api/sessions/{session_id}/attachments/{attachment['id']}/save-to-project")
    stem = name.removesuffix(".png")
    assert Path(second.json()["path"]) == (project / f"{stem} (2).png").resolve()
    digest = hashlib.sha256(Path(attachment["path"]).read_bytes()).hexdigest()
    assert {hashlib.sha256(p.read_bytes()).hexdigest() for p in project.glob("image-*.png")} == {digest}


def test_a_chat_has_no_project_to_save_to(client: TestClient) -> None:
    response = client.post("/api/sessions", json={"title": "image", "agent": "codex"})
    assert response.status_code == 201, response.text
    session_id = response.json()["id"]
    client.post(f"/api/sessions/{session_id}/messages", json={"text": "make an icon"})
    wait_until_idle(client, session_id)
    _, result = image_card(events_of(client, session_id))
    attachment = result["payload"]["image"]["attachment"]
    refused = client.post(f"/api/sessions/{session_id}/attachments/{attachment['id']}/save-to-project")
    assert refused.status_code == 400


def test_codex_is_told_not_to_copy_images(tmp_path: Path) -> None:
    """New threads' developer instructions say the hub shows and keeps generated images."""
    adapter = codex_adapter("image", tmp_path)
    [events] = run_turns(adapter, lambda a: a.start_task("make an icon"))
    started = next(e for e in events if e.type is EventType.STARTED)
    assert started  # the turn ran
    assert IMAGES_NOTE in adapter._thread_settings()["developerInstructions"]
    # A summary's own instructions replace the usual ones, with no note.
    assert IMAGES_NOTE not in adapter._thread_settings("read-only", "Summarize.")["developerInstructions"]


def test_the_adapter_reports_the_image_as_a_tool_pair(tmp_path: Path, codex_home: Path) -> None:
    adapter = codex_adapter("image", tmp_path)
    [events] = run_turns(adapter, lambda a: a.start_task("make an icon"))
    kinds = types(events)
    use = events[kinds.index(EventType.TOOL_USE)]
    result = events[kinds.index(EventType.TOOL_RESULT)]
    assert use.data["name"] == "GenerateImage"
    assert result.data["tool_use_id"] == use.data["tool_use_id"]
    source = Path(result.data["image"]["source"])
    assert source.is_relative_to(codex_home / "generated_images") and source.is_file()
    assert "base64 characters, not kept" in json.dumps(result.raw)


def test_the_parser_refuses_a_path_outside_the_images_folder(tmp_path: Path) -> None:
    images = tmp_path / "generated_images"
    images.mkdir()
    elsewhere = tmp_path / "auth.png"
    elsewhere.write_bytes(b"x")
    parser = TurnParser("t", "u", images)
    item = {"type": "imageGeneration", "id": "i1", "status": "completed", "revisedPrompt": "p",
            "savedPath": str(images / ".." / "auth.png"), "result": "AAAA"}
    [use, result] = parser.parse({"method": "item/completed", "params": {"threadId": "t", "turnId": "u", "item": item}})
    assert result.data["is_error"] is True and "source" not in result.data["image"]
    # No folder known: nothing is passed on.
    inside = images / "x.png"
    inside.write_bytes(b"x")
    item = {**item, "savedPath": str(inside)}
    [_, result] = TurnParser("t", "u").parse({"method": "item/completed",
                                              "params": {"threadId": "t", "turnId": "u", "item": item}})
    assert "source" not in result.data["image"]
