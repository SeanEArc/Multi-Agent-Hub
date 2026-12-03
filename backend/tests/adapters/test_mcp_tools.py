"""Tests for revision 7 PR 3 where the acceptance tests leave a gap: names that start like an option, Claude's tool
names matched to the longest server name (and as Claude respells them), the second copy of an image in Claude's
`tool_use_result`, and (round 1b) Codex's built-in servers and an allowed server Codex no longer has, which must never
stop Codex from starting."""

import base64
import tempfile
import threading
import time
from pathlib import Path

import pytest
from pydantic import ValidationError
from sqlmodel import Session

from app.files import mcp_images
from app.files.mcp_images import BASE64_CAP, IMAGE_CAP, image_blocks, keep_images, replace_images
from app.mcp_tools import claude_init_list, claude_rules, codex_overrides
from app.models import McpAllowList, Setting

from support.access import new_session, send_and_rest
from support.access import send, set_setting, wait_rest
from support.codex import CodexLog, wait_dead
from support.mcp import allow, allowed, mcp_overrides, put_allowed, refresh
from support.mcp_samples import png
from support.wired import WiredHub

IMG = [("img", "make_image")]


@pytest.mark.parametrize("name", ["-c", "--dangerously-skip-permissions", "-"])
def test_a_name_that_starts_like_an_option_is_refused(name: str) -> None:
    """Such a name matches ^[A-Za-z0-9_-]+$ but would read as a flag in Codex's argv: refused on save and at launch."""
    with pytest.raises(ValidationError):
        McpAllowList.model_validate({"codex": [{"server": "img", "tool": name}]})
    assert codex_overrides([("img", name), (name, "x")]) == []
    assert claude_rules([("img", name)]) == []


def test_claude_init_tools_go_to_the_longest_matching_server() -> None:
    init = {
        "mcp_servers": [
            {"name": "a", "status": "connected"},
            {"name": "a__b", "status": "connected"},
            {"name": "odd server", "status": "failed"},
        ],
        "tools": ["Read", "mcp__a__x", "mcp__a__b__y", "mcp__odd_server__z"],
    }
    servers = {s.name: [t.name for t in s.tools] for s in claude_init_list(init).servers}
    assert servers == {"a": ["x"], "a__b": ["y"], "odd server": ["z"]}  # matched as Claude spells it (round 2)
    assert claude_init_list({"tools": ["mcp__a__x"]}) is None
    # Claude spells `plugin:engineering:slack` as `plugin_engineering_slack` in tool names: listed, not allowable.
    init = {
        "mcp_servers": [{"name": "plugin:engineering:slack", "status": "connected"}],
        "tools": ["mcp__plugin_engineering_slack__post"],
    }
    [server] = claude_init_list(init).servers
    assert [(t.name, t.allowable) for t in server.tools] == [("post", False)]


def test_the_base64_length_cap_admits_the_largest_image() -> None:
    assert len(base64.b64encode(b"\0" * IMAGE_CAP)) <= BASE64_CAP


def test_without_an_outputs_folder_nothing_is_written_but_the_data_is_cut() -> None:
    content = [{"type": "image", "data": base64.b64encode(png()).decode("ascii"), "mimeType": "image/png"}]
    [note] = keep_images(content, "make_image", None)
    assert "not saved" in note and content[0]["data"] == note


def test_codex_built_in_servers_never_get_an_override() -> None:
    """Live 2026-12-03: an override for a server missing from config.toml (Codex's built-in ones) stops codex-cli from
    starting, so allowing one of their tools must not reach the command line."""
    assert codex_overrides([("codex_apps", "connector_tool_000"), ("cua_repl", "click"), ("img", "make_image")]) == [
        "-c",
        'mcp_servers.img.tools.make_image.approval_mode="approve"',
    ]


def test_a_codex_built_in_server_cant_be_allowed(wired: WiredHub, engine) -> None:
    """Coordinator decision 2026-12-03: PUT refuses Codex's built-in servers like a bad name, and one already stored
    is dropped when read; Claude may have its own server of that name."""
    assert put_allowed(wired.client, codex=[("codex_apps", "connector_tool_000")]).status_code == 422
    allow(wired.client, claude=[("codex_apps", "x")])
    with Session(engine) as db:
        db.merge(
            Setting(
                key="mcp_allowed_tools",
                value={
                    "claude": [],
                    "codex": [{"server": "cua_repl", "tool": "click"}, {"server": "img", "tool": "make_image"}],
                },
            )
        )
        db.commit()
    assert allowed(wired.client, "codex") == [("img", "make_image")]


def test_codex_gets_overrides_only_for_servers_its_last_list_shows(wired: WiredHub, codex_log: CodexLog) -> None:
    """Round 1b: an allowed server missing from the stored list (removed from config.toml since) gets no override."""
    assert refresh(wired.client, "codex").status_code == 200  # the fake's default list: the `docs` server only
    allow(wired.client, codex=[("img", "make_image"), ("docs", "fetch")])
    session_id = new_session(wired.client, "codex", "ask")
    assert send_and_rest(wired.client, session_id, "hi")["status"] == "completed"
    pid = codex_log.requests("turn/start")[-1]["pid"]
    argv = next(e["argv"] for e in codex_log.launches() if e["pid"] == pid)
    assert mcp_overrides(argv) == ['mcp_servers.docs.tools.fetch.approval_mode="approve"']


def test_codex_refusing_the_allow_list_still_runs_the_turn_with_a_note(
    wired: WiredHub, codex_log: CodexLog, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 1b: when the app server exits at startup naming an `mcp_servers` override, the hub starts it once more
    without the allow list, says so in the turn, and doesn't try the refused list again on the next turn."""
    monkeypatch.setenv("FAKE_CODEX_MCP_SERVERS", "docs")  # config.toml has no `img` (and there's no stored list)
    allow(wired.client, codex=[("img", "make_image")])
    session_id = new_session(wired.client, "codex", "ask")
    assert send_and_rest(wired.client, session_id, "one")["status"] == "completed"
    launches = [mcp_overrides(e["argv"]) for e in codex_log.launches()]
    assert launches == [['mcp_servers.img.tools.make_image.approval_mode="approve"'], []]
    events = wired.events(session_id)
    notes = [
        e["payload"] for e in events if e["type"] == "notice" and e["payload"].get("reason") == "mcp_allow_list_skipped"
    ]
    assert len(notes) == 1 and "Refresh" in notes[0]["message"]
    assert send_and_rest(wired.client, session_id, "two")["status"] == "completed"
    assert len(codex_log.launches()) == 2
    assert len([e for e in wired.events(session_id) if e["payload"].get("reason") == "mcp_allow_list_skipped"]) == 1


# === Round 1 hardening (DevOps) =====================================================================================


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


@pytest.mark.parametrize(
    "data, why",
    [
        (None, "no image data"),
        ("", "no image data"),
        (12345, "no image data"),
        (["x"], "no image data"),
        ("not base64 !!", "valid base64"),
        (b64(png())[:-1], "valid base64"),
        (b64(png())[:30] + "\n" + b64(png())[30:], "valid base64"),
        (b64(b"<svg xmlns='http://www.w3.org/2000/svg'><script>1</script></svg>"), "isn't a PNG"),
        (b64(b"<html>hi</html>"), "isn't a PNG"),
        (b64(b"RIFF\0\0\0\0WAVE"), "isn't a PNG"),
        (b64(b"RIFF"), "isn't a PNG"),
        (b64(b""), "no image data"),
        (b64(b"\xff\xd8"), "isn't a PNG"),
        (b64(png()[:7]), "isn't a PNG"),
        ("A" * (BASE64_CAP + 4), "10 MB"),
    ],
)
def test_a_bad_image_is_skipped_with_a_reason_and_leaves_no_file(tmp_path: Path, data, why: str) -> None:
    """Whatever an MCP server sends in an image block: a note with the reason, no file, no exception, no base64 left."""
    content = [{"type": "image", "source": {"type": "base64", "data": data}}]
    [note] = keep_images(content, "make_image", tmp_path)
    assert note.startswith("[Image skipped, not saved") and why in note, note
    assert content[0]["source"]["data"] == note and list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    "tool",
    [
        "../../evil",
        "..\\..\\evil",
        "C:\\Windows\\x",
        "a/b",
        "CON",
        "NUL.txt",
        "aux",
        "com1",
        "con.png",
        "tool name\x00x",
        "t\u00e9st \u202e",
        "..",
        ".",
        "",
        "-",
        "x" * 500,
        "\u4e2d\u6587",
        "tool:stream",
        "a|b<c>d?*",
    ],
)
def test_a_tool_name_never_leaves_the_outputs_folder_or_names_a_reserved_device(tmp_path: Path, tool: str) -> None:
    """The file name's stem comes from the tool name: only [A-Za-z0-9_-], at most 40 characters, a file under outputs."""
    outputs = tmp_path / "outputs"
    [note] = keep_images([{"type": "image", "data": b64(png())}], tool, outputs)
    [saved] = list(outputs.iterdir())
    assert saved.parent == outputs and note.endswith(f"{saved.name}]"), note
    assert saved.stem.rsplit("-", 1)[0].upper() not in {"CON", "NUL", "AUX", "COM1", "PRN", "LPT1"} or "-" in saved.stem
    assert len(saved.name) <= 40 + 1 + 8 + 5 and set(saved.stem) <= set(
        "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-"
    )
    assert [p for p in tmp_path.rglob("*") if p.is_file()] == [saved]


def test_an_outputs_path_that_is_a_file_skips_the_image_without_raising(tmp_path: Path) -> None:
    blocker = tmp_path / "outputs"
    blocker.write_bytes(b"i am a file")
    content = [{"type": "image", "data": b64(png())}]
    [note] = keep_images(content, "t", blocker)
    assert "couldn't write" in note and content[0]["data"] == note and blocker.read_bytes() == b"i am a file"


def test_a_read_only_destination_skips_the_image_without_raising(tmp_path: Path, monkeypatch) -> None:
    """A disk full / locked / permission failure at open time (Windows file locks surface as OSError)."""

    def refuse(*args, **kwargs):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr("builtins.open", refuse)
    content = [{"type": "image", "data": b64(png())}]
    [note] = keep_images(content, "t", tmp_path)
    assert "couldn't write" in note and content[0]["data"] == note


def test_a_name_clash_is_retried_and_never_overwrites(tmp_path: Path, monkeypatch) -> None:
    tokens = iter(["aaaaaaaa", "aaaaaaaa", "bbbbbbbb"])
    monkeypatch.setattr(mcp_images.secrets, "token_hex", lambda n: next(tokens))
    (tmp_path / "t-aaaaaaaa.png").write_bytes(b"existing")
    [note] = keep_images([{"type": "image", "data": b64(png())}], "t", tmp_path)
    assert (tmp_path / "t-aaaaaaaa.png").read_bytes() == b"existing"
    assert (tmp_path / "t-bbbbbbbb.png").read_bytes() == png() and "t-bbbbbbbb.png" in note


def test_a_clash_on_every_try_gives_up_with_a_note(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(mcp_images.secrets, "token_hex", lambda n: "same")
    (tmp_path / "t-same.png").write_bytes(b"existing")
    [note] = keep_images([{"type": "image", "data": b64(png())}], "t", tmp_path)
    assert "no free file name" in note and (tmp_path / "t-same.png").read_bytes() == b"existing"


def test_images_saved_at_the_same_time_all_get_their_own_file(tmp_path: Path) -> None:
    """Concurrent turns (two sessions' parsers run in threads or tasks) writing one folder: no name is reused."""
    errors: list[BaseException] = []
    notes: list[str] = []
    gate = threading.Barrier(16)

    def work() -> None:
        try:
            gate.wait()
            for _ in range(10):
                notes.extend(keep_images([{"type": "image", "data": b64(png())}], "same_tool", tmp_path))
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=work) for _ in range(16)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert errors == [] and len(notes) == 160 and len(set(notes)) == 160
    assert len(list(tmp_path.iterdir())) == 160 and all(p.read_bytes() == png() for p in tmp_path.iterdir())


def test_the_outputs_folder_is_made_again_if_it_was_removed(tmp_path: Path) -> None:
    """Documents the lifecycle edge: a turn still running after its session's folder went gets the folder back for the
    image (the session delete stops its agent first, tests/sessions)."""
    outputs = tmp_path / "gone" / "outputs"
    [note] = keep_images([{"type": "image", "data": b64(png())}], "t", outputs)
    assert "saved" in note and len(list(outputs.iterdir())) == 1


def test_a_mixed_and_odd_result_is_handled_block_by_block(tmp_path: Path) -> None:
    good = b64(png())
    content = [
        {"type": "text", "text": good},
        {"type": "image", "source": "oops"},
        {"type": "image"},
        {"type": "image", "source": {"type": "url", "url": "http://x"}},
        {"type": "image", "source": {"data": good}},
        {"type": "image", "data": good},
        "bare string",
        None,
        7,
    ]
    notes = keep_images(content, "t", tmp_path)
    assert len(notes) == 2 and all("saved" in n for n in notes) and len(list(tmp_path.iterdir())) == 2
    assert content[0]["text"] == good  # text is never touched, even if it looks like base64
    assert keep_images("a string", "t", tmp_path) == [] and keep_images(None, "t", tmp_path) == []


def test_a_second_copy_with_more_images_than_the_first_loses_its_extra_data() -> None:
    duplicate = [{"type": "image", "source": {"data": "AAAA"}}, {"type": "image", "source": {"data": "BBBB"}}]
    replace_images(duplicate, ["[Image saved in the outputs folder as x.png]"])
    assert "AAAA" not in repr(duplicate) and "BBBB" not in repr(duplicate)
    replace_images(None, ["x"])  # no second copy: nothing to do


def test_very_deep_nesting_in_a_result_doesnt_crash_the_search(tmp_path: Path) -> None:
    """json.loads accepts nesting a recursive walk can't: it must not take the turn down (RecursionError)."""
    value: object = [{"type": "image", "data": b64(png())}]
    for _ in range(400):
        value = [value]
    assert len(list(image_blocks(value))) == 1
    deep: object = "x"
    for _ in range(5000):
        deep = {"k": deep}
    try:
        list(image_blocks(deep))
    except RecursionError:  # pragma: no cover - the finding, reported
        pytest.fail("a result nested 5000 deep raises RecursionError out of image_blocks")


def test_a_refresh_leaves_no_temp_folder_behind(wired: WiredHub) -> None:
    before = set(Path(tempfile.gettempdir()).glob("hub-mcp-tools-*"))
    for agent in ("claude", "codex"):
        assert refresh(wired.client, agent).status_code == 200
    wired.modes["claude"] = "initdie"
    assert refresh(wired.client, "claude").status_code >= 400
    assert set(Path(tempfile.gettempdir()).glob("hub-mcp-tools-*")) == before


def test_an_unknown_agent_in_the_refresh_route_is_a_422(wired: WiredHub) -> None:
    assert wired.client.post("/api/settings/mcp-tools/gemini/refresh").status_code == 422
    assert wired.client.post("/api/settings/mcp-tools/..%2f..%2fetc/refresh").status_code in (404, 422)
    assert wired.client.get("/api/settings/mcp-tools/claude/refresh").status_code == 405


@pytest.mark.parametrize("fault, status", [("hang", 502), ("error", 502)])
def test_a_failed_codex_refresh_keeps_the_previous_list_and_kills_its_server(
    wired: WiredHub, codex_log: CodexLog, monkeypatch: pytest.MonkeyPatch, fault: str, status: int
) -> None:
    """The Codex twin of the Claude failure test: a hung or erroring `mcpServerStatus/list` ends within the timeout,
    keeps the stored list, and leaves no app-server running."""
    monkeypatch.setenv("FAKE_CODEX_MCP", "probe")
    assert refresh(wired.client, "codex").status_code == 200
    before = wired.client.get("/api/settings").json()["mcp_tools"]["codex"]
    set_setting(monkeypatch, "mcp_refresh_timeout", 2)
    monkeypatch.setenv("FAKE_CODEX_MCP", fault)
    started = time.monotonic()
    response = refresh(wired.client, "codex")
    assert response.status_code == status and response.json()["detail"], response.text
    assert time.monotonic() - started < 15
    assert wired.client.get("/api/settings").json()["mcp_tools"]["codex"] == before
    assert wait_dead(codex_log.pids()) == [], "a failed refresh left a Codex app-server running"


def test_codex_pages_that_never_end_are_cut_off(
    wired: WiredHub, codex_log: CodexLog, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A server that always offers another page can't hold the refresh: the page cap or the timeout ends it, and the
    process is gone either way."""
    set_setting(monkeypatch, "mcp_refresh_timeout", 20)
    monkeypatch.setenv("FAKE_CODEX_MCP", "loop")
    response = refresh(wired.client, "codex")
    assert response.status_code in (200, 502), response.text
    assert wait_dead(codex_log.pids()) == []


def test_refreshes_started_together_each_finish_and_clean_up(wired: WiredHub, claude_log, codex_log: CodexLog) -> None:
    results: list[int] = []

    def go(agent: str) -> None:
        results.append(refresh(wired.client, agent).status_code)

    threads = [threading.Thread(target=go, args=(a,)) for a in ("claude", "codex") * 3]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert results == [200] * 6
    assert wait_dead([*claude_log.pids(), *codex_log.pids()]) == []


def test_a_codex_list_change_during_a_running_turn_leaves_that_turn_alone(wired: WiredHub, codex_log: CodexLog) -> None:
    """Race: the allow list changes while Codex's turn runs. The running turn keeps its server (no restart under it);
    after the stop, the next turn is on a new server with the new overrides."""
    wired.modes["codex"] = "slow"  # the turn never ends on its own
    session_id = new_session(wired.client, "codex", "ask")
    send(wired.client, session_id, "long one")
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and not codex_log.requests("turn/start"):
        time.sleep(0.1)
    running = codex_log.requests("turn/start")[-1]["pid"]
    allow(wired.client, codex=IMG)
    time.sleep(0.5)
    assert wired.client.get(f"/api/sessions/{session_id}").json()["status"] == "working"
    assert codex_log.pids() == [running], "a list change started another app-server under a running turn"
    assert wired.client.post(f"/api/sessions/{session_id}/stop").status_code in (200, 202, 204)
    wait_rest(wired.client, session_id)
    send(wired.client, session_id, "next")  # the adapter keeps its mode, so this turn is slow too: stop it again
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and codex_log.requests("turn/start")[-1]["pid"] == running:
        time.sleep(0.1)
    last = codex_log.requests("turn/start")[-1]["pid"]
    assert last != running
    assert mcp_overrides(next(e["argv"] for e in codex_log.launches() if e["pid"] == last)) == [
        'mcp_servers.img.tools.make_image.approval_mode="approve"'
    ]
    assert wired.client.post(f"/api/sessions/{session_id}/stop").status_code in (200, 202, 204)
    wait_rest(wired.client, session_id)
    assert wait_dead([running]) == []


def test_deleting_a_session_while_its_image_turn_runs_leaves_nothing_behind(wired: WiredHub, claude_log) -> None:
    """Lifecycle race: delete during a Claude turn that will return an image. The agent is stopped, the outputs folder
    is gone and no process is left."""
    allow(wired.client, claude=IMG)
    session_id = new_session(wired.client, "claude", "ask")
    send(wired.client, session_id, "!slow 3 !mcp img make_image")
    time.sleep(0.6)
    outputs = wired.outputs(session_id)
    assert wired.client.delete(f"/api/sessions/{session_id}").status_code == 204
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and outputs.exists():
        time.sleep(0.1)
    time.sleep(3.5)  # past the fake's slow turn: a late image must not bring the folder back
    assert not outputs.exists(), list(outputs.iterdir()) if outputs.exists() else None
    assert wait_dead(claude_log.pids()) == []
    assert wired.client.get(f"/api/sessions/{session_id}").status_code == 404


# === Round 2 (/code-review high findings) ===========================================================================


def test_a_startup_failure_that_names_no_overridden_server_is_not_retried(
    wired: WiredHub, codex_log: CodexLog, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding 1: only stderr naming a server the hub overrode counts as a refused allow list; anything else (here a
    config error about another server) fails the turn as before, with no second launch and no note."""
    monkeypatch.setenv("FAKE_CODEX_STARTUP_FAIL", "Error: invalid transport\nin `mcp_servers.other`")
    allow(wired.client, codex=[("img", "make_image")])
    session_id = new_session(wired.client, "codex", "ask")
    assert send_and_rest(wired.client, session_id, "one")["status"] == "failed"
    assert len(codex_log.launches()) == 1
    assert not [e for e in wired.events(session_id) if e["payload"].get("reason") == "mcp_allow_list_skipped"]


def test_a_refused_allow_list_is_tried_again_after_a_refresh_stores_a_new_list(
    wired: WiredHub, codex_log: CodexLog, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding 1: the refused set isn't kept forever: once a Refresh stores a different Codex list, the next turn
    launches with the allow list again."""
    monkeypatch.setenv("FAKE_CODEX_MCP_SERVERS", "docs")
    allow(wired.client, codex=[("img", "make_image")])
    session_id = new_session(wired.client, "codex", "ask")
    assert send_and_rest(wired.client, session_id, "one")["status"] == "completed"
    assert send_and_rest(wired.client, session_id, "two")["status"] == "completed"
    assert len(codex_log.launches()) == 2  # refused once, then not tried again
    monkeypatch.setenv("FAKE_CODEX_MCP", "probe")  # this list shows `img`
    assert refresh(wired.client, "codex").status_code == 200
    monkeypatch.delenv("FAKE_CODEX_MCP_SERVERS")  # config.toml has `img` now
    assert send_and_rest(wired.client, session_id, "three")["status"] == "completed"
    pid = codex_log.requests("turn/start")[-1]["pid"]
    argv = next(e["argv"] for e in codex_log.launches() if e["pid"] == pid)
    assert mcp_overrides(argv) == ['mcp_servers.img.tools.make_image.approval_mode="approve"']


def test_an_oserror_starting_codex_with_overrides_falls_back_without_them(tmp_path: Path) -> None:
    """Finding 2: a launch that fails with OSError (such as a command line too long) is tried once without the allow
    list, with the note; the turn completes."""
    from app.adapters.base import EventType
    from app.adapters.runner import HostRunner
    from support.codex import codex_adapter, run_turns

    class LongLineRunner(HostRunner):
        async def start(self, command, cwd, env):
            if "-c" in command:
                raise OSError(206, "The filename or extension is too long")
            return await super().start(command, cwd, env)

    adapter = codex_adapter("ok", tmp_path, runner=LongLineRunner())
    adapter.mcp_tools = [("img", "make_image")]
    [events] = run_turns(adapter, lambda a: a.start_task("hi"))
    assert events[-1].type is EventType.COMPLETED
    assert [e for e in events if e.type is EventType.NOTICE and e.data.get("reason") == "mcp_allow_list_skipped"]


def test_the_allow_list_is_capped_and_claudes_command_line_stays_short_at_the_cap(
    wired: WiredHub, tmp_path: Path
) -> None:
    """Finding 2: at most 100 tools per agent (422 with a clear message), and at the cap with the longest names
    Claude's command line stays far under Windows' 32,767 characters."""
    import subprocess

    from app.adapters.claude import ClaudeAdapter
    from app.files.documents import DocumentAccess
    from app.models import MCP_ALLOW_LIMIT, MCP_NAME_LIMIT

    many = [
        (f"s{i:03d}".ljust(MCP_NAME_LIMIT, "x"), f"t{i:03d}".ljust(MCP_NAME_LIMIT, "y"))
        for i in range(MCP_ALLOW_LIMIT + 1)
    ]
    response = put_allowed(wired.client, claude=many)
    assert response.status_code == 422 and "At most 100" in response.text
    allow(wired.client, claude=many[:MCP_ALLOW_LIMIT])
    adapter = ClaudeAdapter(tmp_path, command=[r"C:\Users\someone\.local\bin\claude.exe"])
    adapter.documents = DocumentAccess(tmp_path / "outputs", bin_dir=tmp_path)
    adapter.mcp_tools = many[:MCP_ALLOW_LIMIT]
    line = subprocess.list2cmdline([*adapter._command, *adapter._args(["--session-id", "x" * 36], mcp=True)])
    assert len(line) < 25_000, len(line)


@pytest.mark.parametrize("name", ["a__b", "img_", "x" * 65])
def test_names_claude_cant_tell_apart_or_too_long_cant_be_allowed(name: str) -> None:
    """Findings 3 and 5: `__` inside or `_` at the end (Claude's `mcp__a__b__c` is ambiguous) and names over 64
    characters are refused on save and listed as not allowable with a reason."""
    from app.mcp_tools import tool_list

    with pytest.raises(ValidationError):
        McpAllowList.model_validate({"claude": [{"server": "img", "tool": name}]})
    with pytest.raises(ValidationError):
        McpAllowList.model_validate({"codex": [{"server": name, "tool": "x"}]})
    [server] = tool_list([("img", "connected", [name, "fine"])]).servers
    rows = {t.name: t for t in server.tools}
    assert rows["fine"].allowable and not rows[name[:200]].allowable and rows[name[:200]].reason
    assert claude_rules([("img", name), (name, "x")]) == []


def test_mcp_images_are_saved_only_when_the_adapter_prepares_the_event(tmp_path: Path) -> None:
    """Finding 4: the parser defers decoding and writing to `prepare`, which adapters run in a thread
    (`base.prepared`); until then nothing is written and the content holds no base64."""
    import asyncio

    from app.adapters.base import prepared
    from app.adapters.codex import TurnParser

    data = base64.b64encode(png()).decode("ascii")
    parser = TurnParser("th", "tu", outputs=tmp_path)
    item = {
        "type": "mcpToolCall",
        "id": "m1",
        "server": "img",
        "tool": "make_image",
        "status": "completed",
        "result": {"content": [{"type": "image", "data": data, "mimeType": "image/png"}]},
    }
    [use, result] = parser.parse(
        {"method": "item/completed", "params": {"threadId": "th", "turnId": "tu", "item": item}}
    )
    assert result.prepare is not None and list(tmp_path.iterdir()) == [] and data not in result.data["content"]
    asyncio.run(prepared(result))
    [saved] = list(tmp_path.iterdir())
    assert saved.name in result.data["content"] and data not in str(result.raw)


def test_a_failed_start_reads_the_servers_stderr_even_if_the_write_failed_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding 6: a server that exits at once (before reading `initialize`) still leaves its stderr for the caller."""
    import asyncio
    import sys

    from app.adapters.codex_server import AppServer, AppServerError
    from app.adapters.runner import HostRunner
    from support.paths import FAKE_CODEX

    monkeypatch.setenv("FAKE_CODEX_STARTUP_FAIL", "Error: invalid transport\nin `mcp_servers.img`")
    server = AppServer([sys.executable, str(FAKE_CODEX), "ok"], tmp_path, HostRunner())

    async def go() -> None:
        with pytest.raises(AppServerError):
            await server.start()

    asyncio.run(go())
    assert "mcp_servers.img" in server.startup_error


def test_a_claude_refresh_keeps_project_servers_a_turn_reported(
    wired: WiredHub, claude_log, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding 7: a Refresh (outside any project) merges with what a session's init reported: the refresh wins for
    the servers it lists, the others stay."""
    from support.mcp import stored_servers

    monkeypatch.setenv("FAKE_CLAUDE_MCP", "probe")
    session_id = new_session(wired.client, "claude", "ask")
    assert send_and_rest(wired.client, session_id, "hi")["status"] == "completed"
    monkeypatch.delenv("FAKE_CLAUDE_MCP")  # the refresh sees only the user's `fake-mcp`
    response = refresh(wired.client, "claude")
    assert response.status_code == 200
    names = [s["name"] for s in stored_servers(wired.client, "claude")]
    assert names[0] == "fake-mcp" and "img" in names and "plugin:engineering:slack" in names
    assert [s["name"] for s in response.json()["servers"]] == names


def test_one_line_with_two_mcp_results_blanks_both_copies_in_order(tmp_path: Path) -> None:
    """Finding 10: with several tool_result blocks in one line, `tool_use_result` gets every note in order."""
    import asyncio

    from app.adapters.base import prepared
    from app.adapters.claude import TurnParser

    first, second = (base64.b64encode(png(rgb=c)).decode("ascii") for c in ((255, 0, 0), (0, 0, 255)))
    parser = TurnParser(outputs=tmp_path)
    parser.take(
        {
            "type": "assistant",
            "message": {
                "content": [
                    {"type": "tool_use", "id": "a", "name": "mcp__img__make_image", "input": {}},
                    {"type": "tool_use", "id": "b", "name": "mcp__img__other_image", "input": {}},
                ]
            },
        }
    )

    def block(tool_id: str, data: str) -> dict:
        return {
            "type": "tool_result",
            "tool_use_id": tool_id,
            "content": [{"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": data}}],
        }

    line = {
        "type": "user",
        "message": {"content": [block("a", first), block("b", second)]},
        "tool_use_result": [
            {"type": "image", "source": {"data": first}},
            {"type": "image", "source": {"data": second}},
        ],
    }
    events = parser.take(line)
    for event in events:
        asyncio.run(prepared(event))
    notes = [e.data["content"] for e in events]
    assert "make_image" in notes[0] and "other_image" in notes[1]
    assert [b["source"]["data"] for b in line["tool_use_result"]] == notes
    assert first not in str(line) and second not in str(line)
