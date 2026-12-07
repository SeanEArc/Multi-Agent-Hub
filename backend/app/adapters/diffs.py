"""Edits as unified diffs, the same shape for every agent, so the UI renders one kind of diff.

A tool result that edited files carries `diffs`: a list of
`{"path", "kind": "add"|"update"|"delete", "diff": str | None, "base": ..., "truncated": bool}`.
`diff` holds only hunks (`@@ -a,b +c,d @@` and their lines), no `---`/`+++` header, and is
None when the hub couldn't tell what changed (a binary or very large file, or no earlier copy).

Claude reports a structured patch for each edit and Codex a diff for each change of a patch, so both come from
the stream; the local model's tools work theirs out from the file contents (`base` says what it was diffed against).
"""

import difflib
from typing import Any, cast

# Diffs are saved in the event, so a huge rewrite is cut instead of bloating the database.
MAX_DIFF_CHARS = 40_000
# Larger files are not read at all.
MAX_FILE_BYTES = 1_000_000
CONTEXT_LINES = 3


def hunks(old: str, new: str) -> str:
    """The unified diff of two texts, hunks only."""
    lines = difflib.unified_diff(old.splitlines(), new.splitlines(), n=CONTEXT_LINES, lineterm="")
    # The first two lines are the ---/+++ header.
    return "\n".join(list(lines)[2:])


def from_structured_patch(patch: list[dict[str, Any]]) -> str:
    """Claude Code's `structuredPatch` (hunks with start lines, counts and +/-/space lines) as unified diff text."""
    out = []
    for hunk in patch:
        out.append(
            f"@@ -{hunk.get('oldStart', 0)},{hunk.get('oldLines', 0)} "
            f"+{hunk.get('newStart', 0)},{hunk.get('newLines', 0)} @@"
        )
        out.extend(str(line) for line in hunk.get("lines") or [])
    return "\n".join(out)


def file_diff(path: str, kind: str, diff: str | None, base: str | None = None) -> dict[str, Any]:
    truncated = diff is not None and len(diff) > MAX_DIFF_CHARS
    return {
        "path": path,
        "kind": kind,
        "diff": cast(str, diff)[:MAX_DIFF_CHARS] if truncated else diff,  # truncated: diff is a str
        "base": base,
        "truncated": truncated,
    }


def claude_diffs(result: Any) -> list[dict[str, Any]] | None:
    """The diff of a Claude Edit, MultiEdit or Write, from the `tool_use_result` its stream reports."""
    if not isinstance(result, dict) or not isinstance(result.get("filePath"), str):
        return None
    path = result["filePath"]
    if result.get("type") == "create" and isinstance(result.get("content"), str):
        return [file_diff(path, "add", hunks("", result["content"]))]
    patch = result.get("structuredPatch")
    if isinstance(patch, list) and patch:
        return [file_diff(path, "update", from_structured_patch(patch))]
    return None
