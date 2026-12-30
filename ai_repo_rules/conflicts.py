"""Read-only rule-conflict check (``--check-conflicts``).

The check reads the instruction files this tool writes (``AGENTS.md``, ``CLAUDE.md`` and
``.github/copilot-instructions.md``) and Claude Code project settings
(``.claude/settings.json`` and ``.claude/settings.local.json``). Nothing found in them is
executed, followed or sent anywhere.

Findings come in three kinds, reported separately:

``confirmed``    a contradiction between structured values: generated sections, or
                 permission rules in JSON settings. These are facts about the files.
``possible``     a pattern in hand-written Markdown that may be a contradiction. Only a
                 few explicit phrasings and word-for-word repetitions are recognised; the
                 text is not understood. References (``@path``) to missing files and
                 reference cycles belong here too.
``not-checked``  something that could not be checked (unsupported syntax, unreadable
                 files), so that silence is never mistaken for a clean result.
"""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .detection import MAX_CONFIG_BYTES, is_link
from .generation import END, PREFIX, START_RE, digest
from .markdown import visible_lines
from .models import Project, Scan
from .references import EXISTING, MAX_REFERENCES, MISSING, UNSUPPORTED, Trace, trace_references
from .rendering import FIELDS, OUTPUTS, command_line, header_line, render

FORMAT = "ai-repo-rules-conflicts/1"
CONFIRMED = "confirmed"
POSSIBLE = "possible"
NOT_CHECKED = "not-checked"
KINDS = (CONFIRMED, POSSIBLE, NOT_CHECKED)
INSTRUCTION_FILES = {path: agent for agent, path in OUTPUTS.items()}
SETTINGS_FILES = (".claude/settings.json", ".claude/settings.local.json")
PERMISSION_LISTS = ("allow", "ask", "deny")
COMMANDS_FIELD = "Check commands"
MAX_EXCERPT = 100
MAX_DETAILS = 8
MIN_DUPLICATE_WORDS = 3  # shorter blocks ("See below.") repeat without being instructions

# Built from the rendering helpers so the parser follows the generated format exactly.
_SCOPE_RE = re.compile(re.escape(header_line(Project(path="SCOPEX"))).replace("SCOPEX", "([^`]*)"))
_COMMAND_RE = re.compile(
    re.escape(command_line("CMDX", "SRCX")).replace("CMDX", "([^`]*)").replace("SRCX", "([^`]*)")
)
_CODE_SPAN_RE = re.compile(r"`([^`\n]+)`")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_LEAD = r"^\s*(?:[-*+]\s+|\d+[.)]\s+)?(?:\*\*|__)?"
_DENY_RE = re.compile(
    _LEAD
    + r"(?:you\s+)?(?:never|do\s+not|don't|must\s+not|should\s+not|shall\s+not|avoid)\s+"
    + r"(?:(?:use|using|run|running|call|invoke|execute|install|add)\s+)?`([^`]+)`",
    re.IGNORECASE,
)
_ALLOW_RE = re.compile(
    _LEAD + r"(?:always\s+|you\s+must\s+|you\s+should\s+|please\s+)?(?:use|run|prefer)\s+`([^`]+)`",
    re.IGNORECASE,
)
_CONDITION_RE = re.compile(
    r"\b(?:if|unless|when|whenever|only|except|before|after|without|while|until|instead\s+of)\b",
    re.IGNORECASE,
)
_NEGATION_RE = re.compile(r"\b(?:not|never|don't|avoid|no)\b", re.IGNORECASE)
_ITEM_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(?:\[[ xX]\]\s+)?")
_TOKEN_RE = re.compile(r'"(?:[^"\\]|\\.)*"|[{}\[\]:,]|[^\s{}\[\]:,"]+|\s+')


@dataclass(frozen=True, order=True)
class Location:
    path: str
    line: int  # 1-based; 0 means the whole file
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"path": self.path, "line": self.line or None, "detail": self.detail}

    def text(self) -> str:
        where = f"{self.path}:{self.line}" if self.line else self.path
        return f"{where}: {self.detail}" if self.detail else where


@dataclass(frozen=True)
class Finding:
    kind: str
    code: str
    subject: str
    message: str
    locations: tuple[Location, ...]

    def sort_key(self) -> tuple[int, str, str, tuple[Location, ...]]:
        return (KINDS.index(self.kind), self.code, self.subject, self.locations)

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "code": self.code,
            "subject": self.subject,
            "message": self.message,
            "locations": [loc.to_dict() for loc in self.locations],
        }


@dataclass
class _Scope:
    line: int
    fields: dict[str, tuple[frozenset[str], int]] = field(default_factory=dict)
    command_lines: dict[str, int] = field(default_factory=dict)


@dataclass
class _Section:
    scopes: dict[str, _Scope] = field(default_factory=dict)


@dataclass
class _Report:
    read: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)

    def add(self, kind: str, code: str, subject: str, message: str, *locs: Location) -> None:
        self.findings.append(Finding(kind, code, subject, message, tuple(sorted(set(locs)))))


@dataclass(frozen=True)
class _Directive:
    allow: bool
    span: str
    location: Location


@dataclass(frozen=True)
class _Instruction:
    key: str  # normalised text, compared exactly
    section: tuple[str, ...]
    location: Location


# --------------------------------------------------------------------------- reading


def _read(root: Path, relative: str, report: _Report) -> str | None:
    """Return the file's text with ``\\n`` line endings, or None if absent or unusable."""
    path = root.joinpath(*relative.split("/"))
    try:
        path.lstat()
    except FileNotFoundError:
        report.missing.append(relative)
        return None
    except OSError:
        report.add(
            NOT_CHECKED,
            "unreadable-file",
            relative,
            "The file could not be read.",
            Location(relative, 0),
        )
        return None
    for part in (path, *path.parents):
        if part == root:
            break
        if is_link(part):
            report.add(
                NOT_CHECKED,
                "unreadable-file",
                relative,
                "The file or a parent directory is a link; links are not followed.",
                Location(relative, 0),
            )
            return None
    try:
        if not path.is_file():
            raise IsADirectoryError(relative)
        if path.stat().st_size > MAX_CONFIG_BYTES:
            report.add(
                NOT_CHECKED,
                "unreadable-file",
                relative,
                f"The file is larger than {MAX_CONFIG_BYTES} bytes.",
                Location(relative, 0),
            )
            return None
        data = path.read_bytes()
    except OSError:
        report.add(
            NOT_CHECKED,
            "unreadable-file",
            relative,
            "The file is not a regular readable file.",
            Location(relative, 0),
        )
        return None
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        report.add(
            NOT_CHECKED,
            "unsupported-syntax",
            relative,
            "The file is not UTF-8.",
            Location(relative, 0),
        )
        return None
    report.read.append(relative)
    return text.replace("\r\n", "\n").replace("\r", "\n")


# --------------------------------------------------------------------------- generated sections


def _split_section(
    relative: str, text: str, report: _Report
) -> tuple[_Section | None, list[tuple[int, str]]]:
    """Return the parsed generated section (if intact) and the manual lines around it."""
    lines = text.split("\n")
    numbered = list(enumerate(lines, start=1))
    if PREFIX not in text and END not in text:
        return None, numbered
    matches = list(START_RE.finditer(text))
    if len(matches) != 1 or text.count(PREFIX) != 1 or text.count(END) != 1:
        report.add(
            CONFIRMED,
            "generated-section-integrity",
            relative,
            "The generated-section markers are missing, duplicated or malformed, so the "
            "generated values cannot be trusted. Restore the section from version control.",
            *[Location(relative, n) for n, line in numbered if PREFIX in line or END in line],
        )
        return None, [(n, line) for n, line in numbered if PREFIX not in line and END not in line]
    match = matches[0]
    end = text.index(END)
    first = text.count("\n", 0, match.start()) + 1
    last = text.count("\n", 0, end) + 1
    manual = [(n, line) for n, line in numbered if n < first or n > last]
    if end < match.end() or digest(text[match.end() : end]) != match.group(1):
        report.add(
            CONFIRMED,
            "generated-section-integrity",
            relative,
            "The generated section was edited after generation (its checksum does not match), "
            "so its values cannot be trusted. Move manual edits outside the markers.",
            Location(relative, first),
        )
        return None, manual
    body = numbered[first : last - 1]
    return _parse_body(relative, body, report), manual


def _parse_body(relative: str, body: list[tuple[int, str]], report: _Report | None) -> _Section:
    section = _Section()
    in_projects = False
    current: _Scope | None = None
    labels = [label for label, _ in FIELDS]
    for number, line in body:
        if line == "## Detected projects":
            in_projects = True
            continue
        if line.startswith("## "):
            in_projects, current = False, None
            continue
        if not in_projects:
            continue
        if m := _SCOPE_RE.fullmatch(line):
            scope = m.group(1)
            if scope in section.scopes and report is not None:
                report.add(
                    CONFIRMED,
                    "duplicate-rule-id",
                    f"{relative} scope {scope}",
                    "The generated section lists the same project scope twice.",
                    Location(relative, section.scopes[scope].line),
                    Location(relative, number),
                )
            current = section.scopes.setdefault(scope, _Scope(number))
            continue
        if current is None:
            continue
        for label in labels:
            prefix = f"- {label}: "
            if line.startswith(prefix) and line.endswith("."):
                rest = line[len(prefix) : -1]
                values: frozenset[str] = (
                    frozenset()
                    if rest == "not detected"
                    else frozenset(_CODE_SPAN_RE.findall(rest))
                )
                current.fields[label] = (values, number)
                break
        else:
            if m := _COMMAND_RE.fullmatch(line):
                values, first_line = current.fields.get(COMMANDS_FIELD, (frozenset(), number))
                current.fields[COMMANDS_FIELD] = (values | {m.group(1)}, first_line)
                current.command_lines.setdefault(m.group(1), number)
    return section


def _values(section: _Section, scope: str, label: str) -> tuple[frozenset[str], int] | None:
    item = section.scopes.get(scope)
    if item is None:
        return None
    return item.fields.get(label, (frozenset(), item.line))


def _show(values: frozenset[str] | None) -> str:
    if values is None:
        return "scope absent"
    return ", ".join(f"`{v}`" for v in sorted(values)) if values else "none"


def _compare_sections(sections: dict[str, _Section], report: _Report) -> None:
    """Report scopes and values that differ between the generated sections of several files."""
    if len(sections) < 2:
        return
    scopes = sorted({scope for s in sections.values() for scope in s.scopes})
    for scope in scopes:
        present = {path: s.scopes.get(scope) for path, s in sections.items()}
        if any(v is None for v in present.values()):
            report.add(
                CONFIRMED,
                "inconsistent-generated-values",
                f"scope {scope}",
                f"Project scope `{scope}` appears in some generated sections but not in others: "
                + "; ".join(f"{p}: {'present' if v else 'absent'}" for p, v in present.items())
                + ". Regenerate all files with --update.",
                *[Location(p, v.line) for p, v in present.items() if v is not None],
            )
            continue
        for label in [*(label for label, _ in FIELDS), COMMANDS_FIELD]:
            found = {path: _values(s, scope, label) for path, s in sections.items()}
            distinct = {item[0] if item else None for item in found.values()}
            if len(distinct) > 1:
                report.add(
                    CONFIRMED,
                    "inconsistent-generated-values",
                    f"scope {scope}: {label}",
                    f"{label} for `{scope}` differ between generated sections: "
                    + "; ".join(f"{p}: {_show(v[0] if v else None)}" for p, v in found.items())
                    + ". Regenerate all files with --update.",
                    *[Location(p, v[1]) for p, v in found.items() if v is not None],
                )


def _compare_with_scan(relative: str, section: _Section, scan: Scan, report: _Report) -> None:
    """Report a generated section whose values no longer match the repository metadata."""
    fresh_body = render(scan, INSTRUCTION_FILES[relative])
    fresh = _parse_body(relative, list(enumerate(fresh_body.split("\n"), 1)), None)
    details: list[str] = []
    locations: list[Location] = []
    for scope in sorted(set(section.scopes) | set(fresh.scopes)):
        if scope not in fresh.scopes:
            details.append(f"`{scope}` is no longer detected")
            locations.append(Location(relative, section.scopes[scope].line))
            continue
        if scope not in section.scopes:
            details.append(f"`{scope}` is detected now but not listed")
            continue
        for label in [*(label for label, _ in FIELDS), COMMANDS_FIELD]:
            old = _values(section, scope, label)
            new = _values(fresh, scope, label)
            if (old[0] if old else None) != (new[0] if new else None):
                details.append(
                    f"`{scope}` {label}: {_show(old[0] if old else None)} -> now "
                    f"{_show(new[0] if new else None)}"
                )
                if old is not None:
                    locations.append(Location(relative, old[1]))
    if details:
        shown = details[:MAX_DETAILS]
        more = len(details) - len(shown)
        report.add(
            CONFIRMED,
            "stale-generated-values",
            relative,
            "The generated section no longer matches the repository metadata: "
            + "; ".join(shown)
            + (f"; and {more} more" if more > 0 else "")
            + ". Preview the refresh with --update --diff.",
            *(locations or [Location(relative, 0)]),
        )


# --------------------------------------------------------------------------- settings


@dataclass(frozen=True)
class _Rule:
    list_name: str
    value: str
    location: Location


def _settings_rules(relative: str, text: str, report: _Report) -> list[_Rule]:
    """Parse permission rules with their line numbers; never evaluates anything."""
    try:
        doc = json.loads(text)
    except (json.JSONDecodeError, RecursionError):
        report.add(
            NOT_CHECKED,
            "unsupported-syntax",
            relative,
            "The file is not plain JSON (comments and trailing commas are not supported), so "
            "its permission rules were not checked.",
            Location(relative, 0),
        )
        return []
    permissions = doc.get("permissions") if isinstance(doc, dict) else None
    if permissions is None:
        return []
    if not isinstance(permissions, dict):
        report.add(
            NOT_CHECKED,
            "unsupported-syntax",
            relative,
            "`permissions` is not an object, so it was not checked.",
            Location(relative, 0),
        )
        return []
    for name in PERMISSION_LISTS:
        value = permissions.get(name)
        if value is not None and (
            not isinstance(value, list) or not all(isinstance(v, str) for v in value)
        ):
            report.add(
                NOT_CHECKED,
                "unsupported-syntax",
                f"{relative} permissions.{name}",
                f"`permissions.{name}` is not a list of strings, so it was not checked.",
                Location(relative, 0),
            )
    rules, duplicate_keys = _scan_json(relative, text)
    for path, first, second in duplicate_keys:
        report.add(
            CONFIRMED,
            "duplicate-rule-id",
            f"{relative} {path}",
            f"The key `{path}` is defined twice; JSON readers keep only the last value, so the "
            "first one is silently ignored.",
            first,
            second,
        )
    valid = {
        name
        for name in PERMISSION_LISTS
        if isinstance(permissions.get(name), list)
        and all(isinstance(v, str) for v in permissions[name])
    }
    rules = [r for r in rules if r.list_name in valid]
    seen: dict[tuple[str, str], Location] = {}
    for rule in rules:
        key = (rule.list_name, rule.value)
        if key in seen:
            report.add(
                CONFIRMED,
                "duplicate-rule-id",
                f"{relative} permissions.{rule.list_name}",
                f"The rule `{rule.value}` is listed twice in `permissions.{rule.list_name}`.",
                seen[key],
                rule.location,
            )
        else:
            seen[key] = rule.location
    return rules


def _scan_json(
    relative: str, text: str
) -> tuple[list[_Rule], list[tuple[str, Location, Location]]]:
    """Walk valid JSON tokens, recording permission strings and duplicate keys with lines."""
    rules: list[_Rule] = []
    duplicates: list[tuple[str, Location, Location]] = []
    # Each frame: [container type, path, keys seen {key: line}, expecting a key]
    stack: list[list[Any]] = []
    pending: str | None = None
    line = 1
    for match in _TOKEN_RE.finditer(text):
        token = match.group(0)
        if token.isspace():
            line += token.count("\n")
            continue
        top = stack[-1] if stack else None
        if token in "{[":
            path = (
                (*top[1], pending)
                if top is not None and pending is not None
                else (top[1] if top is not None else ())
            )
            stack.append([token, path, {}, token == "{"])
            pending = None
        elif token in "}]":
            stack.pop()
            pending = None
        elif token == ":":
            continue
        elif token == ",":
            if top is not None and top[0] == "{":
                top[3] = True
        elif token.startswith('"'):
            value = json.loads(token)
            if top is not None and top[0] == "{" and top[3]:
                key_path = ".".join((*top[1], value))
                if value in top[2]:
                    duplicates.append(
                        (key_path, Location(relative, top[2][value]), Location(relative, line))
                    )
                top[2][value] = line
                top[3] = False
                pending = value
                continue
            if (
                top is not None
                and top[0] == "["
                and len(top[1]) == 2
                and top[1][0] == "permissions"
                and top[1][1] in PERMISSION_LISTS
                and len(stack) == 3
            ):
                rules.append(
                    _Rule(top[1][1], value, Location(relative, line, f"permissions.{top[1][1]}"))
                )
            pending = None
        else:
            pending = None
    return rules, duplicates


def _bash_match(rule: str, command: str) -> bool | None:
    """True/False if a deny rule matches a command; None if its syntax is not evaluated."""
    if rule == "Bash":
        return True
    if not (rule.startswith("Bash(") and rule.endswith(")")):
        return False
    spec = rule[5:-1]
    if spec.endswith(":*") and "*" not in spec[:-2]:
        prefix = spec[:-2]
        return command == prefix or command.startswith(prefix + " ")
    if "*" in spec:
        return None
    return command == spec


def _check_rules(rules: list[_Rule], commands: dict[str, list[Location]], report: _Report) -> None:
    by_value: dict[str, dict[str, list[Location]]] = {}
    for rule in rules:
        by_value.setdefault(rule.value, {}).setdefault(rule.list_name, []).append(rule.location)
    for value, lists in sorted(by_value.items()):
        if len(lists) > 1:
            names = " and ".join(n for n in PERMISSION_LISTS if n in lists)
            report.add(
                CONFIRMED,
                "allow-deny-conflict",
                value,
                f"The rule `{value}` is listed in {names}; the lists contradict each other.",
                *[loc for locs in lists.values() for loc in locs],
            )
    denies = [r for r in rules if r.list_name == "deny"]
    allows = [r for r in rules if r.list_name == "allow"]
    unevaluated: dict[str, int] = {}
    for deny in denies:
        for command, locations in sorted(commands.items()):
            result = _bash_match(deny.value, command)
            if result is None:
                unevaluated[deny.location.path] = unevaluated.get(deny.location.path, 0) + 1
                break
            if result:
                report.add(
                    CONFIRMED,
                    "denied-check-command",
                    command,
                    f"The generated instructions list `{command}` as a configured check, but the "
                    f"deny rule `{deny.value}` blocks it.",
                    deny.location,
                    *locations,
                )
        for allow in allows:
            if (
                allow.value != deny.value
                and allow.value.startswith("Bash(")
                and allow.value.endswith(")")
            ):
                spec = allow.value[5:-1]
                if "*" not in spec and _bash_match(deny.value, spec):
                    report.add(
                        POSSIBLE,
                        "shadowed-allow-rule",
                        allow.value,
                        f"The allow rule `{allow.value}` is also matched by the deny rule "
                        f"`{deny.value}`. Claude Code documents that deny rules take precedence, "
                        "so the allow rule may have no effect.",
                        allow.location,
                        deny.location,
                    )
    for path, count in sorted(unevaluated.items()):
        report.add(
            NOT_CHECKED,
            "unsupported-syntax",
            f"{path} wildcard rules",
            f"{count} deny rule(s) use wildcard patterns other than a trailing `:*`; they were "
            "not compared with generated commands.",
            Location(path, 0),
        )


# --------------------------------------------------------------------------- manual text


def _printable(text: str) -> str:
    """Replace control characters and other non-printable characters for terminal output."""
    return "".join(c if c.isprintable() else "?" for c in text)


def _excerpt(line: str) -> str:
    text = _printable(line.strip())
    return text if len(text) <= MAX_EXCERPT else text[: MAX_EXCERPT - 3] + "..."


def _manual_directives(
    relative: str, lines: list[tuple[int, str]], report: _Report
) -> list[_Directive]:
    directives: list[_Directive] = []
    headings: dict[tuple[str, ...], int] = {}
    stack: list[tuple[int, str]] = []
    for number, line in visible_lines(lines):
        if m := _HEADING_RE.match(line):
            level, title = len(m.group(1)), m.group(2)
            stack = [(lv, t) for lv, t in stack if lv < level] + [(level, title)]
            key = tuple(t for _, t in stack)
            if key in headings:
                report.add(
                    POSSIBLE,
                    "duplicate-section",
                    f"{relative} {' > '.join(key)}",
                    "The same heading path appears twice; instructions under the two copies may "
                    "disagree or one may be outdated.",
                    Location(relative, headings[key], _excerpt(line)),
                    Location(relative, number, _excerpt(line)),
                )
            else:
                headings[key] = number
            continue
        spans = _CODE_SPAN_RE.findall(line)
        if len(spans) != 1 or line.count("`") != 2 or line.rstrip().endswith("?"):
            continue
        if _CONDITION_RE.search(line):
            continue
        location = Location(relative, number, _excerpt(line))
        if m := _DENY_RE.match(line):
            directives.append(_Directive(False, m.group(1).strip(), location))
        elif (m := _ALLOW_RE.match(line)) and not _NEGATION_RE.search(line):
            directives.append(_Directive(True, m.group(1).strip(), location))
    return directives


def _normalise(text: str) -> str:
    """Fold differences that do not change an instruction; code spans keep their case."""
    parts = re.split(r"(`[^`]*`)", " ".join(unicodedata.normalize("NFC", text).split()))
    folded = "".join(p if p.startswith("`") else p.casefold() for p in parts)
    return folded.replace("**", "").replace("__", "").rstrip(" .;,!")


def _manual_instructions(relative: str, lines: list[tuple[int, str]]) -> list[_Instruction]:
    """Split hand-written Markdown into list items and paragraphs."""
    result: list[_Instruction] = []
    stack: list[tuple[int, str]] = []
    block: list[str] = []
    start = previous = 0

    def flush() -> None:
        key = _normalise(" ".join(block))
        if len(key.split()) >= MIN_DUPLICATE_WORDS and not key.endswith(("?", ":")):
            section = tuple(title for _, title in stack)
            location = Location(relative, start, _excerpt(" ".join(block)))
            result.append(_Instruction(key, section, location))
        block.clear()

    for number, line in visible_lines(lines):
        item = _ITEM_RE.match(line)
        heading = _HEADING_RE.match(line)
        ignored = not line.strip() or line.lstrip().startswith(("|", "<!--"))
        if block and (item or heading or ignored or number != previous + 1):
            flush()
        previous = number
        if heading:
            level, title = len(heading.group(1)), heading.group(2)
            stack = [(lv, t) for lv, t in stack if lv < level] + [(level, title)]
        elif not ignored:
            if not block:
                start = number
            block.append(line[item.end() :] if item else line.strip())
    if block:
        flush()
    return result


def _check_duplicates(instructions: list[_Instruction], report: _Report) -> None:
    """Report instructions repeated in several files, or within one section of a file."""
    by_key: dict[str, list[_Instruction]] = {}
    for instruction in instructions:
        by_key.setdefault(instruction.key, []).append(instruction)
    for _, group in sorted(by_key.items()):
        paths = sorted({i.location.path for i in group})
        if len(paths) > 1:
            report.add(
                POSSIBLE,
                "duplicate-instruction",
                group[0].location.detail,
                f"The same instruction is written by hand in {', '.join(paths)}. This can be "
                "intended, because agents read different files, but the copies have to be "
                "changed together.",
                *[i.location for i in group],
            )
            continue
        # Within one file the same words under different headings can have different scopes.
        by_section: dict[tuple[str, ...], list[Location]] = {}
        for i in group:
            by_section.setdefault(i.section, []).append(i.location)
        for _, locations in sorted(by_section.items()):
            if len(locations) > 1:
                report.add(
                    POSSIBLE,
                    "duplicate-instruction",
                    locations[0].detail,
                    "The same instruction appears more than once in the same section. Keep one copy.",
                    *locations,
                )


def _check_directives(
    directives: list[_Directive],
    commands: dict[str, list[Location]],
    managers: dict[str, list[Location]],
    report: _Report,
) -> None:
    by_span: dict[str, dict[bool, list[Location]]] = {}
    for d in directives:
        by_span.setdefault(d.span, {}).setdefault(d.allow, []).append(d.location)
    for span, groups in sorted(by_span.items()):
        if True in groups and False in groups:
            report.add(
                POSSIBLE,
                "directive-conflict",
                span,
                f"`{span}` is required in one instruction and forbidden in another. This is a "
                "pattern match on simple phrasing; check whether the instructions apply to "
                "different situations.",
                *groups[True],
                *groups[False],
            )
        if False in groups:
            generated = commands.get(span, []) + managers.get(span, [])
            if generated:
                what = "configured check" if span in commands else "package manager"
                report.add(
                    POSSIBLE,
                    "directive-vs-generated",
                    span,
                    f"A manual instruction forbids `{span}`, but the generated section lists it as "
                    f"a {what}. Check which one is current.",
                    *groups[False],
                    *generated,
                )


# --------------------------------------------------------------------------- references


def _check_references(trace: Trace, report: _Report) -> None:
    """Turn traced ``@path`` references into findings. None of them is ever confirmed."""
    for ref in trace.references:
        location = Location(ref.source, ref.line, _excerpt(ref.excerpt))
        shown = _excerpt(f"@{ref.raw}")
        if ref.status == UNSUPPORTED:
            message = f"but {ref.explanation()}. It was not checked."
        else:
            message = "but the instructions in imported files are not checked for conflicts."
        # A reference from one checked instruction file to another leaves nothing unchecked.
        if ref.status != EXISTING or ref.target not in INSTRUCTION_FILES:
            report.add(
                NOT_CHECKED,
                "unsupported-syntax",
                f"{ref.source} {shown}",
                f"`{shown}` looks like an import, {message}",
                location,
            )
        if ref.status == MISSING:
            report.add(
                POSSIBLE,
                "missing-reference",
                f"{ref.source} {shown}",
                f"`{shown}` looks like an import, but `{ref.target}` does not exist.",
                location,
            )
    for cycle in trace.cycles:
        files = [ref.source for ref in cycle]
        report.add(
            POSSIBLE,
            "reference-cycle",
            " -> ".join([*files, files[0]]),
            "These references lead back to the file they started from: "
            + " -> ".join(f"`{path}`" for path in [*files, files[0]])
            + ".",
            *[Location(ref.source, ref.line, _excerpt(ref.excerpt)) for ref in cycle],
        )
    for path, reason in trace.unreadable.items():
        report.add(
            NOT_CHECKED,
            "unreadable-file",
            path,
            f"{reason} References in it were not checked.",
            Location(path, 0),
        )
    if trace.truncated:
        report.add(
            NOT_CHECKED,
            "reference-limit",
            "references",
            f"There are more than {MAX_REFERENCES} references; the rest were not checked.",
        )


# --------------------------------------------------------------------------- entry point


def check(root: Path, scan: Scan) -> dict[str, Any]:
    """Check instruction files and settings under ``root``. Reads files only."""
    report = _Report()
    sections: dict[str, _Section] = {}
    directives: list[_Directive] = []
    instructions: list[_Instruction] = []
    manual_lines: dict[str, list[tuple[int, str]] | None] = {}
    for relative in INSTRUCTION_FILES:
        manual_lines[relative] = None
        text = _read(root, relative, report)
        if text is None:
            continue
        section, manual = _split_section(relative, text, report)
        if section is not None:
            sections[relative] = section
            _compare_with_scan(relative, section, scan, report)
        manual_lines[relative] = manual
        directives += _manual_directives(relative, manual, report)
        instructions += _manual_instructions(relative, manual)
    _compare_sections(sections, report)

    commands: dict[str, list[Location]] = {}
    managers: dict[str, list[Location]] = {}
    for relative, section in sections.items():
        for scope in section.scopes.values():
            for command, line in scope.command_lines.items():
                commands.setdefault(command, []).append(Location(relative, line))
            values, line = scope.fields.get("Package managers", (frozenset(), 0))
            for manager in values:
                managers.setdefault(manager, []).append(Location(relative, line))
    commands = {k: sorted(set(v)) for k, v in commands.items()}
    managers = {k: sorted(set(v)) for k, v in managers.items()}

    rules: list[_Rule] = []
    for relative in SETTINGS_FILES:
        text = _read(root, relative, report)
        if text is not None:
            rules += _settings_rules(relative, text, report)
    _check_rules(rules, commands, report)
    _check_directives(directives, commands, managers, report)
    _check_duplicates(instructions, report)
    trace = trace_references(root, manual_lines)
    _check_references(trace, report)

    findings = sorted(set(report.findings), key=Finding.sort_key)
    result: dict[str, Any] = {
        "format": FORMAT,
        "files": {"read": sorted(report.read), "missing": sorted(report.missing)},
        "summary": {kind: sum(1 for f in findings if f.kind == kind) for kind in KINDS},
        "findings": [f.to_dict() for f in findings],
        "limitations": LIMITATIONS,
    }
    # Only present when there is something to list, so other reports stay as they were.
    if trace.references:
        result["references"] = {
            "followed": trace.followed,
            "found": [ref.to_dict() for ref in trace.references],
        }
    return result


LIMITATIONS = (
    "Confirmed findings compare structured values only: generated sections and JSON permission "
    "rules. Possible findings are pattern matches (a few explicit phrasings or word-for-word "
    "repetitions in Markdown, or permission rules whose patterns overlap) and are not an "
    "understanding of the instructions. "
    "No result here shows that instructions are free of contradictions."
)


def has_confirmed(result: dict[str, Any]) -> bool:
    return bool(result["summary"][CONFIRMED])


def to_json(result: dict[str, Any]) -> str:
    return json.dumps(result, indent=2, sort_keys=True, ensure_ascii=True) + "\n"


HEADINGS = {
    CONFIRMED: "Confirmed structured conflicts",
    POSSIBLE: "Possible conflicts (Markdown phrasing or overlapping rule patterns; review manually)",
    NOT_CHECKED: "Not checked",
}


def to_text(result: dict[str, Any]) -> str:
    files = result["files"]
    lines = [
        "ai-repo-rules conflict check (read-only; nothing was executed or written)",
        "Files read: " + (", ".join(files["read"]) or "none"),
        "Not present: " + (", ".join(files["missing"]) or "none"),
        "",
    ]
    for kind in KINDS:
        items = [f for f in result["findings"] if f["kind"] == kind]
        lines.append(f"{HEADINGS[kind]}: {len(items)}")
        for item in items:
            lines.append(f"  [{item['code']}] {_printable(item['message'])}")
            for loc in item["locations"]:
                where = f"{loc['path']}:{loc['line']}" if loc["line"] else loc["path"]
                detail = f"  {_printable(loc['detail'])}" if loc["detail"] else ""
                lines.append(f"    {_printable(where)}{detail}")
        lines.append("")
    if references := result.get("references"):
        lines.append(f"References (@path): {len(references['found'])}")
        for ref in references["found"]:
            target = ref["target"] or ref["reference"]
            reason = f" ({ref['reason']})" if ref["reason"] else ""
            where = _printable(f"{ref['source']}:{ref['line']} -> {target}")
            lines.append(f"  {ref['status']:<11}  {where}{reason}")
        lines.append(
            "  Files opened to look for further references: "
            + (_printable(", ".join(references["followed"])) or "none")
        )
        lines.append("")
    summary = result["summary"]
    lines.append(
        f"Result: {summary[CONFIRMED]} confirmed, {summary[POSSIBLE]} possible, "
        f"{summary[NOT_CHECKED]} not checked."
    )
    lines.append(result["limitations"])
    return "\n".join(lines) + "\n"
