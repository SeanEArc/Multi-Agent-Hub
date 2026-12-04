"""A minimal stdio MCP server for the opt-in live tests of revision 7 PR 3 (no dependencies; never run by the normal
suite). Tools: `make_image` returns a text block and a 4x4 red PNG; `other_tool` returns text. Every message received
is appended to the file named by MCP_IMG_LOG (when set), so a test can see whether a call reached the server."""

import base64
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from mcp_samples import IMAGE_TEXT, OTHER_TEXT, png  # noqa: E402

LOG = os.environ.get("MCP_IMG_LOG")
TOOLS = [
    {
        "name": "make_image",
        "description": "Make a small test picture.",
        "inputSchema": {"type": "object", "properties": {"subject": {"type": "string"}}},
    },
    {
        "name": "other_tool",
        "description": "Return a short test sentence.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def send(message: dict) -> None:
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


for line in sys.stdin:
    if not line.strip():
        continue
    message = json.loads(line)
    if LOG:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(message) + "\n")
    method, message_id = message.get("method"), message.get("id")
    if message_id is None:
        continue
    if method == "initialize":
        send(
            {
                "jsonrpc": "2.0",
                "id": message_id,
                "result": {
                    "protocolVersion": (message.get("params") or {}).get("protocolVersion", "2025-06-18"),
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "img", "version": "1"},
                },
            }
        )
    elif method == "tools/list":
        send({"jsonrpc": "2.0", "id": message_id, "result": {"tools": TOOLS}})
    elif method == "tools/call":
        name = (message.get("params") or {}).get("name")
        if name == "make_image":
            content = [
                {"type": "text", "text": IMAGE_TEXT},
                {"type": "image", "data": base64.b64encode(png()).decode("ascii"), "mimeType": "image/png"},
            ]
        else:
            content = [{"type": "text", "text": OTHER_TEXT}]
        send({"jsonrpc": "2.0", "id": message_id, "result": {"content": content, "isError": False}})
    else:
        send({"jsonrpc": "2.0", "id": message_id, "error": {"code": -32601, "message": f"unknown method {method}"}})
