from app.adapters.diffs import MAX_DIFF_CHARS, file_diff, from_structured_patch, hunks


def test_hunks_have_no_file_header() -> None:
    assert hunks("a\nb\n", "a\nc\n") == "@@ -1,2 +1,2 @@\n a\n-b\n+c"
    assert hunks("", "x\n") == "@@ -0,0 +1 @@\n+x"


def test_structured_patch() -> None:
    patch = [{"oldStart": 1, "oldLines": 1, "newStart": 1, "newLines": 2, "lines": ["-a", "+a", "+b"]}]
    assert from_structured_patch(patch) == "@@ -1,1 +1,2 @@\n-a\n+a\n+b"


def test_long_diff_is_truncated() -> None:
    entry = file_diff("x", "update", "+" * (MAX_DIFF_CHARS + 10))
    assert entry["truncated"] is True
    assert len(entry["diff"]) == MAX_DIFF_CHARS
