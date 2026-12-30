"""Shared line filter for hand-written Markdown."""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator

_FENCE_RE = re.compile(r"^\s*(```|~~~)")


def visible_lines(lines: Iterable[tuple[int, str]]) -> Iterator[tuple[int, str]]:
    """Yield the lines, blanking out fenced code blocks and multi-line HTML comments."""
    fence: str | None = None
    in_comment = False
    for number, line in lines:
        if fence is not None:
            if line.strip().startswith(fence):
                fence = None
            line = ""
        elif m := _FENCE_RE.match(line):
            fence = m.group(1)
            line = ""
        elif in_comment:
            in_comment = "-->" not in line
            line = ""
        elif "<!--" in line and "-->" not in line.split("<!--", 1)[1]:
            in_comment = True
            line = ""
        yield number, line
