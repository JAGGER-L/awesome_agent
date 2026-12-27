"""Bounded comparison of recorded text snapshots, shared by history and /diff."""

from __future__ import annotations

import codecs
import difflib
import io

MAX_DIFF_CHARS = 30_000
_MAX_TEXT_BYTES = 2 * 1024 * 1024
_MAX_LINES = 20_000
_MAX_MATCH_CELLS = 1_000_000
_CONTEXT = 3
_TRUNCATED = "\n[Diff truncated at 30,000 characters. More recorded content exists.]\n"


def _line_count(data: bytes) -> int:
    return (
        data.count(b"\n")
        + data.count(b"\r")
        - data.count(b"\r\n")
        + int(bool(data) and not data.endswith((b"\r", b"\n")))
    )


def _validate_utf8(data: bytes) -> None:
    decoder = codecs.getincrementaldecoder("utf-8")()
    size = 64 * 1024
    for start in range(0, len(data), size):
        decoder.decode(data[start : start + size])
    decoder.decode(b"", final=True)


def _range(start: int, stop: int) -> str:
    size = stop - start
    if size == 0:
        return f"{start},0"
    return str(start + 1) if size == 1 else f"{start + 1},{size}"


class DiffPreview:
    """A per-ChangeSet work budget and an optional, bounded text sink."""

    def __init__(self, *, render: bool) -> None:
        self._cells = _MAX_MATCH_CELLS
        self._remaining = MAX_DIFF_CHARS if render else 0
        self._render = render
        self._truncated = False
        self._parts: list[str] = []

    def write(self, text: str) -> None:
        if not self._render or self._truncated:
            return
        if len(text) > self._remaining:
            self._truncated = True
            text = text[: self._remaining]
        self._parts.append(text)
        self._remaining -= len(text)

    def content(self) -> str:
        text = "".join(self._parts)
        if self._truncated:
            return text[: MAX_DIFF_CHARS - len(_TRUNCATED)] + _TRUNCATED
        return text

    def _lines(self, prefix: str, lines: list[str], start: int, end: int) -> None:
        for index in range(start, end):
            if self._truncated:
                return
            line = lines[index]
            self.write(prefix)
            self.write(line)
            if line.endswith("\r"):
                self.write("\n")
            elif not line.endswith("\n"):
                self.write("\n\\ No newline at end of file\n")

    def _replacement(
        self, path: str, additions: int, deletions: int
    ) -> tuple[int, int]:
        self.write(
            f"File-level replacement: {path} (+{additions} -{deletions}). "
            "Line detail omitted because the comparison budget was exceeded.\n"
        )
        return additions, deletions

    def compare(self, path: str, before: bytes, after: bytes) -> tuple[int, int]:
        """Count the edits used to render hunks. Reject invalid UTF-8."""
        removed, added = _line_count(before), _line_count(after)
        if len(before) + len(after) > _MAX_TEXT_BYTES or removed + added > _MAX_LINES:
            _validate_utf8(before)
            _validate_utf8(after)
            if before == after:
                self.write(f"File change: {path} (unchanged text)\n")
                return 0, 0
            return self._replacement(path, added, removed)

        left = list(io.StringIO(before.decode("utf-8"), newline=""))
        right = list(io.StringIO(after.decode("utf-8"), newline=""))
        if left == right:
            self.write(f"File change: {path} (unchanged text)\n")
            return 0, 0

        # Trim common edges in linear time before matching repetitive input.
        prefix = 0
        shortest = min(len(left), len(right))
        while prefix < shortest and left[prefix] == right[prefix]:
            prefix += 1
        suffix = 0
        while suffix < shortest - prefix and left[-1 - suffix] == right[-1 - suffix]:
            suffix += 1
        offset = max(0, prefix - _CONTEXT)
        tail = max(0, suffix - _CONTEXT)
        left = left[offset : len(left) - tail]
        right = right[offset : len(right) - tail]
        cells = len(left) * len(right)
        if cells > self._cells:
            return self._replacement(path, added, removed)
        self._cells -= cells
        matcher = difflib.SequenceMatcher(a=left, b=right, autojunk=False)
        self.write(f"--- a/{path}\n+++ b/{path}\n")
        additions = deletions = 0
        for group in matcher.get_grouped_opcodes(_CONTEXT):
            if self._render and not self._truncated:
                old = _range(offset + group[0][1], offset + group[-1][2])
                new = _range(offset + group[0][3], offset + group[-1][4])
                self.write(f"@@ -{old} +{new} @@\n")
            for tag, i, j, k, end in group:
                if tag != "equal":
                    additions += end - k
                    deletions += j - i
                if not self._render or self._truncated:
                    continue
                if tag == "equal":
                    self._lines(" ", left, i, j)
                else:
                    self._lines("-", left, i, j)
                    self._lines("+", right, k, end)
        return additions, deletions
