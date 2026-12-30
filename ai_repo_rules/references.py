"""Read-only validation of ``@path`` references in instruction files.

Only a small, documented subset is resolved: relative paths with forward slashes that stay
inside the repository. Everything else is reported as unsupported with a reason and never
touched. A target is looked up on disk; only Markdown targets are opened, and only to find
the references in them. Nothing written in a file is followed as an instruction.
"""

from __future__ import annotations

import re
import stat
import unicodedata
from collections import deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .detection import MAX_CONFIG_BYTES, is_link
from .markdown import visible_lines

EXISTING = "existing"
MISSING = "missing"
UNSUPPORTED = "unsupported"
STATUSES = (EXISTING, MISSING, UNSUPPORTED)

# Claude Code documents "a maximum depth of four hops" for imports.
MAX_REFERENCE_DEPTH = 4
MAX_REFERENCES = 1_000

# Files in which Claude Code expands ``@path``. It has no documented meaning elsewhere.
REFERENCE_FILES = ("AGENTS.md", "CLAUDE.md")

_REFERENCE_RE = re.compile(
    r"""(?:^|(?<=\s))(?P<wrap>[(\[<*_"']*)@(?P<raw>"[^"]*"|'[^']*'|(?:\\[ ]|\S)+)"""
)
# A path with a separator, or a bare Markdown file name. ``@name`` alone is a mention.
_PATH_LIKE_RE = re.compile(r"(?:[A-Za-z]:)?~?[\w. +-]*[/\\][^\s/\\]")
_SAFE_PUNCTUATION = frozenset("._-+@= ")

_REASONS = {
    "file": "`@path` references have no documented meaning in this file",
    "wrapped": "it follows punctuation instead of a space, so it may not be a reference",
    "quoted": "quoted paths are not references",
    "home": "home-directory paths are outside the repository",
    "absolute": "absolute paths are not resolved",
    "backslash": "a backslash is only supported before a space; separate folders with `/`",
    "characters": "it contains characters outside the supported set",
    "segments": "`..` is only supported at the start, and empty or dot-ended names are not",
    "outside": "it points outside the repository",
    "link": "it goes through a link; links are not followed",
    "directory": "it points to a directory",
    "irregular": "it does not point to a regular file",
    "unreadable": "the target could not be inspected",
    "ambiguous": "nothing exists at that path and it has no file extension, so it may be a "
    "package or team name",
    "depth": f"it is more than {MAX_REFERENCE_DEPTH} references away from an instruction file",
}


@dataclass(frozen=True, order=True)
class Reference:
    source: str
    line: int
    raw: str  # as written, without the leading ``@``
    status: str
    target: str | None = None  # normalised path relative to the repository root
    reason: str | None = None
    excerpt: str = field(default="", compare=False)

    def explanation(self) -> str:
        return _REASONS[self.reason] if self.reason else ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "line": self.line,
            "reference": f"@{self.raw}",
            "status": self.status,
            "target": self.target,
            "reason": self.reason,
        }


@dataclass
class Trace:
    references: list[Reference] = field(default_factory=list)
    cycles: list[list[Reference]] = field(default_factory=list)
    followed: list[str] = field(default_factory=list)  # opened besides the instruction files
    unreadable: dict[str, str] = field(default_factory=dict)
    truncated: bool = False


def _without_comments(line: str) -> str:
    """Replace complete HTML comments with a placeholder."""
    parts: list[str] = []
    position = 0
    while (start := line.find("<!--", position)) >= 0:
        end = line.find("-->", start + 4)
        if end < 0:
            break
        parts.append(line[position:start])
        position = end + 3
    return "`".join([*parts, line[position:]])


def _without_code(line: str) -> str:
    """Replace code spans: a run of backticks up to the next run of the same length."""
    runs = [match.span() for match in re.finditer("`+", line)]
    closing: dict[int, int] = {}  # run length -> nearest later run, filled from the right
    partner: list[int | None] = [None] * len(runs)
    for index in range(len(runs) - 1, -1, -1):
        length = runs[index][1] - runs[index][0]
        partner[index] = closing.get(length)
        closing[length] = index
    parts: list[str] = []
    position = index = 0
    while index < len(runs):
        close = partner[index]
        if close is not None:
            parts.append(line[position : runs[index][0]])
            position = runs[close][1]
            index = close
        index += 1
    return "`".join([*parts, line[position:]])


def _extract(lines: Iterable[tuple[int, str]]) -> Iterable[tuple[int, str, bool, str]]:
    """Yield (line number, raw path, wrapped in punctuation, line text) for path-like tokens."""
    for number, line in visible_lines(lines):
        # A placeholder keeps text next to a code span or comment from looking separate.
        text = _without_code(_without_comments(line))
        for match in _REFERENCE_RE.finditer(text):
            raw = match["raw"]
            if raw[0] not in "\"'":
                raw = raw.rstrip(".,;:!?)]}>*\"'" + ("_" if match["wrap"] else ""))
            path = unicodedata.normalize("NFC", raw.strip("\"'").replace("\\ ", " "))
            if _PATH_LIKE_RE.match(path) or path.casefold().endswith(".md"):
                yield number, raw, bool(match["wrap"]), line


def _normalise(source: str, raw: str) -> tuple[str | None, str | None]:
    """Return (target, None) for a supported path, or (None, reason). Text only, no I/O."""
    if raw[0] in "\"'":
        return None, "quoted"
    path = raw.replace("\\ ", " ")
    if path.startswith("~"):
        return None, "home"
    if path.startswith(("/", "\\")) or re.match(r"[A-Za-z]:", path):
        return None, "absolute"
    if "\\" in path:
        return None, "backslash"
    if not all(
        c == "/" or c.isalnum() or c in _SAFE_PUNCTUATION or unicodedata.category(c)[0] == "M"
        for c in path
    ):
        return None, "characters"
    parts = path.split("/")
    if parts[-1] == "":
        return None, "directory"
    if parts[0] == ".":
        parts = parts[1:]
    base = source.split("/")[:-1]
    while parts and parts[0] == "..":
        if not base:
            return None, "outside"
        base.pop()
        parts = parts[1:]
    # Windows drops trailing dots and spaces, so such names could mean another file there.
    if not parts or any(not p or p.endswith((".", " ")) for p in parts):
        return None, "segments"
    return "/".join([*base, *parts]), None


def _inspect(root: Path, target: str) -> tuple[str, str | None]:
    """Look the target up one component at a time, stopping at the first link."""
    path = root
    names = target.split("/")
    for index, name in enumerate(names):
        path = path / name
        try:
            mode = path.lstat().st_mode
            if is_link(path):
                return UNSUPPORTED, "link"
        except (FileNotFoundError, NotADirectoryError):
            if "." in names[-1].lstrip("."):
                return MISSING, None
            return UNSUPPORTED, "ambiguous"
        except (OSError, ValueError):
            return UNSUPPORTED, "unreadable"
        if index == len(names) - 1 and not stat.S_ISREG(mode):
            return UNSUPPORTED, "directory" if stat.S_ISDIR(mode) else "irregular"
    return EXISTING, None


def _open(root: Path, target: str, trace: Trace) -> list[tuple[int, str]] | None:
    """Read a Markdown target that ``_inspect`` accepted, within the usual size limit."""
    try:
        with root.joinpath(*target.split("/")).open("rb") as stream:
            data = stream.read(MAX_CONFIG_BYTES + 1)
        if len(data) > MAX_CONFIG_BYTES:
            trace.unreadable[target] = f"The file is larger than {MAX_CONFIG_BYTES} bytes."
            return None
        text = data.decode("utf-8-sig")
    except OSError:
        trace.unreadable[target] = "The file could not be read."
        return None
    except UnicodeDecodeError:
        trace.unreadable[target] = "The file is not UTF-8."
        return None
    trace.followed.append(target)
    return list(enumerate(text.replace("\r\n", "\n").replace("\r", "\n").split("\n"), start=1))


def trace_references(root: Path, instructions: Mapping[str, list[tuple[int, str]] | None]) -> Trace:
    """Resolve the references in the instruction files and in the Markdown files they reach.

    ``instructions`` maps each instruction file to its hand-written lines, or to None if the
    file is absent or could not be used. Files are visited breadth first, so each is read once
    at its shortest distance from an instruction file.
    """
    trace = Trace()
    queue = deque((path, lines, 0) for path, lines in instructions.items() if lines is not None)
    seen = set(instructions)
    while queue:
        source, lines, depth = queue.popleft()
        for number, raw, wrapped, line in _extract(lines):
            if len(trace.references) >= MAX_REFERENCES:
                trace.truncated = True
                queue.clear()
                break
            target: str | None = None
            status, reason = UNSUPPORTED, None
            if source in instructions and source not in REFERENCE_FILES:
                reason = "file"
            elif wrapped:
                reason = "wrapped"
            else:
                target, reason = _normalise(source, raw)
                if target is not None and depth >= MAX_REFERENCE_DEPTH:
                    reason = "depth"
                elif target is not None:
                    status, reason = _inspect(root, target)
            trace.references.append(Reference(source, number, raw, status, target, reason, line))
            if status == EXISTING and target is not None and target not in seen:
                seen.add(target)
                if target.casefold().endswith(".md"):
                    content = _open(root, target, trace)
                    if content is not None:
                        queue.append((target, content, depth + 1))
    trace.references = sorted(set(trace.references))
    trace.followed.sort()
    trace.cycles = _find_cycles(trace.references)
    return trace


def _find_cycles(references: list[Reference]) -> list[list[Reference]]:
    """Return one cycle for every reference that leads back to a file on the current chain."""
    edges: dict[str, dict[str, Reference]] = {}
    for ref in references:
        if ref.status == EXISTING and ref.target is not None:
            edges.setdefault(ref.source, {}).setdefault(ref.target, ref)
    cycles: list[list[Reference]] = []
    done: set[str] = set()
    for start in sorted(edges):
        if start in done:
            continue
        chain: list[Reference] = []  # the references between the files in ``nodes``
        nodes = [start]
        stack = [iter(sorted(edges[start].items()))]
        while stack:
            step = next(stack[-1], None)
            if step is None:
                stack.pop()
                done.add(nodes.pop())
                if chain:
                    chain.pop()
                continue
            target, ref = step
            if target in nodes:
                cycle = [*chain[nodes.index(target) :], ref]
                first = min(range(len(cycle)), key=lambda i: cycle[i].source)
                cycles.append(cycle[first:] + cycle[:first])
            elif target not in done and target in edges:
                chain.append(ref)
                nodes.append(target)
                stack.append(iter(sorted(edges[target].items())))
    return sorted(cycles)
