"""Images an MCP tool returned (revision 7 PR 3): saved to the session's outputs folder, so they show as the outputs
card a file an agent wrote gets, and stay with the session on a handoff.

Claude's `tool_result` holds `{type: image, source: {type: base64, media_type, data}}` (repeated in the line's
top-level `tool_use_result`); Codex's `mcpToolCall.result.content` holds `{type: image, data, mimeType}`. For each:
- the base64 length is checked before decoding (more than `IMAGE_CAP` decoded is skipped), then the decoded size;
- the type comes from the magic bytes only (PNG, JPEG, GIF, WebP; the declared type is ignored), so an SVG or HTML
  page is never saved under a picture's name and served inline;
- it is written under a new unique name (exclusive create: nothing is overwritten);
- its base64 is replaced, in place, by a one-line note naming the saved file or why it was skipped, so no image data
  reaches the database (the event's `raw` is the same object).
"""

import base64
import binascii
import logging
import math
import re
import secrets
from collections.abc import Iterator
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

IMAGE_CAP = 10 * 1024 * 1024  # bytes, decoded
BASE64_CAP = 4 * math.ceil(IMAGE_CAP / 3)
MAGIC: list[tuple[bytes, str]] = [(b"\x89PNG\r\n\x1a\n", ".png"), (b"\xff\xd8\xff", ".jpg"), (b"GIF87a", ".gif"),
                                  (b"GIF89a", ".gif")]
NAME_PART = re.compile(r"[^A-Za-z0-9_-]+")


def image_suffix(data: bytes) -> str | None:
    """The file extension the bytes' magic number gives, or None for anything but PNG, JPEG, GIF and WebP."""
    for magic, suffix in MAGIC:
        if data.startswith(magic):
            return suffix
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    return None


def image_blocks(value: Any) -> Iterator[tuple[dict[str, Any], str]]:
    """Each image block's base64 field in `value` (a content list, or anything holding one), as (dict, key), in
    document order. Iterative: a line nested deeper than Python's recursion limit mustn't take the turn down."""
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, list):
            stack.extend(reversed(item))
        elif isinstance(item, dict):
            if item.get("type") == "image":
                source = item.get("source")
                if isinstance(source, dict) and "data" in source:
                    yield source, "data"
                elif "data" in item:
                    yield item, "data"
                continue
            stack.extend(v for v in reversed(list(item.values())) if isinstance(v, (dict, list)))


def keep_images(content: Any, tool: str, outputs: Path | None) -> list[str]:
    """Save each image in `content` to `outputs` and replace its base64 with a note; the notes, in order."""
    notes = []
    for holder, key in list(image_blocks(content)):
        note = _keep(holder.get(key), tool, outputs)
        holder[key] = note
        notes.append(note)
    return notes


def replace_images(value: Any, notes: list[str]) -> None:
    """Put the notes in place of the base64 of a second copy of the same images (Claude's `tool_use_result`)."""
    for index, (holder, key) in enumerate(list(image_blocks(value))):
        holder[key] = notes[index] if index < len(notes) else "[Image data not kept]"


def _keep(data: Any, tool: str, outputs: Path | None) -> str:
    if not isinstance(data, str) or not data:
        return _skipped("the tool sent no image data")
    if len(data) > BASE64_CAP:
        return _skipped("it is larger than 10 MB")
    try:
        decoded = base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError):
        return _skipped("its data isn't valid base64")
    if len(decoded) > IMAGE_CAP:
        return _skipped("it is larger than 10 MB")
    suffix = image_suffix(decoded)
    if suffix is None:
        return _skipped("it isn't a PNG, JPEG, GIF or WebP picture")
    if outputs is None:
        return _skipped("this session has no outputs folder")
    stem = NAME_PART.sub("-", tool).strip("-")[:40] or "mcp-image"
    try:
        outputs.mkdir(parents=True, exist_ok=True)
        for _ in range(10):
            path = outputs / f"{stem}-{secrets.token_hex(4)}{suffix}"
            try:
                with open(path, "xb") as file:
                    file.write(decoded)
                return f"[Image saved in the outputs folder as {path.name}]"
            except FileExistsError:
                continue
    except OSError as exc:
        log.warning("Couldn't save an image from %s: %s", tool, exc)
        return _skipped(f"the hub couldn't write it ({exc.strerror or exc})")
    return _skipped("the hub found no free file name for it")


def _skipped(reason: str) -> str:
    return f"[Image skipped, not saved: {reason}]"
