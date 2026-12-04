"""Revision 7 PR 3 (MCP tools and images): what the fake CLIs report about MCP servers and the images their MCP tools
return. Shared by the fakes (they import it as a sibling module when they run as scripts) and the tests (as
`support.mcp_samples`), so a test knows the exact bytes and names a fake sends. Standard library only.

Shapes from the step 0 probe (`sub-agents/runs/2026-12-02-rev7-pr3-mcp/probe.md`, Claude Code `mcp_status` re-checked
2026-12-03): every value here is made up. The `SENTINELS` stand in for what a server's launch config, headers, URLs,
descriptions and schemas may hold (commands, arguments, API keys): the hub must never store, log or send any of them.
"""

import base64
import struct
import zlib

MIB = 1024 * 1024
IMAGE_CAP = 10 * MIB  # spec: images from MCP results are capped at 10 MB (decoded)

# Made-up secrets in the places the hub must not keep: config command, args, env, URL, headers; tool descriptions and
# schemas; Codex's httpOrigin and toolListMeta.
SENTINEL_COMMAND = "SENTINEL-LAUNCH-7f3a"
SENTINEL_ARG = "SENTINEL-ARG-91c2"
SENTINEL_ENV = "SENTINEL-ENV-KEY-55d0"
SENTINEL_URL = "SENTINEL-ORIGIN-3b8e"
SENTINEL_HEADER = "SENTINEL-HEADER-e2b9"
SENTINEL_DESCRIPTION = "SENTINEL-DESC-a1f4"
SENTINEL_SCHEMA = "SENTINEL-SCHEMA-0c6d"
SENTINELS = (
    SENTINEL_COMMAND,
    SENTINEL_ARG,
    SENTINEL_ENV,
    SENTINEL_URL,
    SENTINEL_HEADER,
    SENTINEL_DESCRIPTION,
    SENTINEL_SCHEMA,
)

NAME_PATTERN = r"^[A-Za-z0-9_-]+$"  # spec decision 1: only such server and tool names can be allowed


# --- Images -------------------------------------------------------------------------------------------------------


def png(width: int = 4, height: int = 4, rgb: tuple[int, int, int] = (255, 0, 0)) -> bytes:
    """A small valid PNG filled with one color (the probe's server returns a 4x4 red one)."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    rows = b"".join(b"\x00" + bytes(rgb) * width for _ in range(height))
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(rows))
        + chunk(b"IEND", b"")
    )


JPEG = (
    b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    + b"\xff\xdb\x00\x43\x00"
    + bytes(range(64))
    + b"\xff\xd9"
)
GIF = (
    b"GIF89a\x01\x00\x01\x00\x80\x00\x00\xff\x00\x00\x00\x00\x00!\xf9\x04\x01\x00\x00\x00\x00"
    b",\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;"
)
_VP8L = b"\x2f\x00\x00\x00\x00\x07\x10\x11\x11\x88\x88\xfe\x07\x00"
WEBP = b"RIFF" + struct.pack("<I", 4 + 8 + len(_VP8L)) + b"WEBP" + b"VP8L" + struct.pack("<I", len(_VP8L)) + _VP8L
SVG = b'<svg xmlns="http://www.w3.org/2000/svg" width="4" height="4"><script>alert(1)</script></svg>'
HTML = b"<!doctype html><html><body><script>alert(1)</script></body></html>"


def padded_png(size: int) -> bytes:
    """`size` bytes that start like a PNG (the type is decided by magic bytes only)."""
    head = png()
    return head + b"\x00" * (size - len(head))


# kind -> (bytes, declared mime type, the extensions the saved file may have; () = must not be saved)
IMAGES: dict[str, tuple[bytes, str, tuple[str, ...]]] = {
    "png": (png(), "image/png", (".png",)),
    "blue": (png(rgb=(0, 0, 255)), "image/png", (".png",)),
    "jpeg": (JPEG, "image/jpeg", (".jpg", ".jpeg")),
    "gif": (GIF, "image/gif", (".gif",)),
    "webp": (WEBP, "image/webp", (".webp",)),
    "gif_as_png": (GIF, "image/png", (".gif",)),  # the declared type is ignored: the bytes are a GIF
    "png_as_svg": (png(), "image/svg+xml", (".png",)),  # ... and a real PNG declared as SVG is still a PNG
    "svg": (SVG, "image/svg+xml", ()),  # never saved (could run script if served inline)
    "html_as_png": (HTML, "image/png", ()),
    "junk": (b"this is not an image at all, just text", "image/png", ()),
}
BAD_BASE64 = "@@@ this is not base64 @@@"
# Built on demand (megabytes): the largest kind accepted under any reading of "10 MB", and one byte past 10 MiB.
LARGE = {"nearcap": 9_900_000, "overcap": IMAGE_CAP + 1}


def image_bytes(kind: str) -> bytes | None:
    """The decoded bytes a fake sends for `kind` (None for `badb64`, which isn't base64)."""
    if kind in LARGE:
        return padded_png(LARGE[kind])
    if kind == "badb64":
        return None
    return IMAGES[kind][0]


def image_data(kind: str) -> tuple[str, str]:
    """(base64 data, declared mime type) for one image kind."""
    if kind == "badb64":
        return BAD_BASE64, "image/png"
    if kind in LARGE:
        return base64.b64encode(padded_png(LARGE[kind])).decode("ascii"), "image/png"
    data, mime, _ = IMAGES[kind]
    return base64.b64encode(data).decode("ascii"), mime


def saved_extensions(kind: str) -> tuple[str, ...]:
    if kind == "nearcap":
        return (".png",)
    if kind in ("overcap", "badb64"):
        return ()
    return IMAGES[kind][2]


IMAGE_TEXT = "Here is the picture."  # the text block before the image, as the probe's server returns it
OTHER_TEXT = "other_tool says hello."


def claude_content(tool: str, kinds: list[str]) -> list[dict]:
    """A Claude `tool_result` content list for an MCP tool (probe: text, then `{type: image, source: {type: base64,
    media_type, data}}`)."""
    if not kinds:
        return [{"type": "text", "text": OTHER_TEXT if tool != "make_image" else IMAGE_TEXT}]
    blocks: list[dict] = [{"type": "text", "text": IMAGE_TEXT}]
    for kind in kinds:
        data, mime = image_data(kind)
        blocks.append({"type": "image", "source": {"type": "base64", "media_type": mime, "data": data}})
    return blocks


def codex_content(tool: str, kinds: list[str]) -> list[dict]:
    """A Codex `mcpToolCall.result.content` list (probe: text, then `{type: image, data, mimeType}`)."""
    if not kinds:
        return [{"type": "text", "text": OTHER_TEXT if tool != "make_image" else IMAGE_TEXT}]
    blocks: list[dict] = [{"type": "text", "text": IMAGE_TEXT}]
    for kind in kinds:
        data, mime = image_data(kind)
        blocks.append({"type": "image", "data": data, "mimeType": mime})
    return blocks


def default_kinds(tool: str) -> list[str]:
    """What a tool returns when the directive names no image kind: make_image a PNG, anything else text only."""
    return ["png"] if tool == "make_image" else []


# --- Server lists -------------------------------------------------------------------------------------------------


def _stdio_config(server: str) -> dict:
    return {
        "type": "stdio",
        "command": f"C:/made-up/{SENTINEL_COMMAND}/python.exe",
        "args": ["-I", f"C:/made-up/{server}.py", "--token", SENTINEL_ARG],
        "env": {"IMG_API_KEY": SENTINEL_ENV},
    }


def _http_config() -> dict:
    return {
        "type": "http",
        "url": f"https://{SENTINEL_URL}.example/mcp",
        "headers": {"Authorization": f"Bearer {SENTINEL_HEADER}"},
    }


def _claude_server(name: str, status: str, tools: list[str], http: bool = False) -> dict:
    return {
        "name": name,
        "status": status,
        "serverInfo": {"name": name, "version": "1"} if status == "connected" else None,
        "config": _http_config() if http else _stdio_config(name),
        "transport": "http" if http else "stdio",
        "scope": "dynamic",
        "source": "plugin" if name.startswith("plugin:") else "dynamic",
        "tools": [{"name": t, "annotations": {"title": SENTINEL_DESCRIPTION}} for t in tools],
    }


# Claude Code's `control_request {subtype: mcp_status}` reply body (`response.mcpServers`), with FAKE_CLAUDE_MCP=probe.
CLAUDE_STATUS_PROBE = [
    _claude_server("img", "connected", ["make_image", "other_tool"]),
    _claude_server("my.dotted", "connected", ["make_image"]),  # Claude accepts dots (re-checked 2026-12-03)
    _claude_server("docs", "connected", ["fetch", "search.query"]),  # a tool name that can't go on a command line
    _claude_server("plugin:engineering:google calendar", "failed", [], http=True),
    _claude_server("plugin:engineering:slack", "needs-auth", [], http=True),
]
# Without FAKE_CLAUDE_MCP: the one server the fake's `init` has always listed.
CLAUDE_STATUS_DEFAULT = [_claude_server("fake-mcp", "connected", [])]

# What `system/init` lists with FAKE_CLAUDE_MCP=probe: `mcp_servers` [{name, status, source}] for every server and
# `tools` with the full names of connected servers' tools (probe check 1).
CLAUDE_INIT_SERVERS_PROBE = [
    {"name": s["name"], "status": s["status"], "source": s["source"]}
    for s in CLAUDE_STATUS_PROBE
    if s["name"] != "my.dotted"
]
CLAUDE_INIT_TOOLS_PROBE = ["mcp__img__make_image", "mcp__img__other_tool", "mcp__docs__fetch"]


def _codex_tools(names: list[str]) -> dict:
    return {
        n: {
            "name": n,
            "description": f"{SENTINEL_DESCRIPTION} {n}",
            "inputSchema": {"type": "object", "properties": {"q": {"type": "string", "description": SENTINEL_SCHEMA}}},
        }
        for n in names
    }


def _codex_server(name: str, tools: list[str], auth: str = "unsupported", origin: bool = False) -> dict:
    return {
        "name": name,
        "runtimeStatus": None,
        "pluginId": None,
        "httpOrigin": f"https://{SENTINEL_URL}.example" if origin else None,
        "serverInfo": {"name": name, "title": None, "version": "0.1.0", "description": SENTINEL_DESCRIPTION},
        "serverCapabilities": {"tools": {"listChanged": False}},
        "toolListMeta": {"openai/apps": [{"connectorId": f"connector_{SENTINEL_HEADER}"}]} if origin else None,
        "tools": _codex_tools(tools),
        "toolsError": None,
        "resources": [],
        "resourceTemplates": [],
        "authStatus": auth,
    }


CODEX_APPS_TOOLS = [f"connector_tool_{i:03d}" for i in range(310)]  # ChatGPT connectors (~310 in the probe)
# `mcpServerStatus/list` with FAKE_CODEX_MCP=probe: two pages (`nextCursor`), built-in servers first as in the probe.
CODEX_PAGES_PROBE = [
    [_codex_server("codex_app", []), _codex_server("codex_apps", CODEX_APPS_TOOLS, "bearerToken", origin=True)],
    [
        _codex_server("cua_repl", ["click", "type_text", "screenshot"]),
        _codex_server("node_repl", ["eval", "reset", "load", "inspect"]),
        _codex_server("img", ["make_image", "other_tool"]),
        _codex_server("my.dotted", ["make_image"]),
        _codex_server("docs", ["fetch", "search.query"], "notLoggedIn"),
    ],
]
CODEX_CURSOR = "cursor-page-2"
