"""Fixture tests for the read-only --check-conflicts mode.

Each fixture under tests/fixtures/conflicts holds manifests, hand-written instructions and
Claude Code settings. Tests copy a fixture, add generated sections with the real generator
(``--agent all --update``) and then run the check. Regenerate the golden reports after an
intentional change with:
    UPDATE_GOLDEN=1 python -m pytest tests/test_conflicts.py
"""

import json
import os
import shutil
import socket
import subprocess
from pathlib import Path

import pytest

from ai_repo_rules.cli import CONFLICTS_FOUND, main
from ai_repo_rules.conflicts import check
from ai_repo_rules.detection import scan
from ai_repo_rules.generation import block

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "conflicts"
GOLDEN = Path(__file__).resolve().parent / "golden"


def prepare(tmp_path: Path, name: str, generate: bool = True) -> Path:
    project = tmp_path / name
    shutil.copytree(FIXTURES / name, project)
    if generate:
        assert main([str(project), "--agent", "all", "--update"]) == 0
    return project


def run(capsys, project: Path, fmt: str = "json") -> tuple[int, dict]:
    capsys.readouterr()
    code = main([str(project), "--check-conflicts", "--conflicts-format", fmt])
    out = capsys.readouterr().out
    return code, (json.loads(out) if fmt == "json" else {"text": out})


def found(data: dict, kind: str) -> list[tuple[str, str]]:
    return sorted((f["code"], f["subject"]) for f in data["findings"] if f["kind"] == kind)


def snapshot(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


# --------------------------------------------------------------------------- negative cases


def test_consistent_project_has_no_findings(capsys, tmp_path):
    code, data = run(capsys, prepare(tmp_path, "clean"))
    assert code == 0
    assert data["findings"] == []
    assert data["summary"] == {"confirmed": 0, "possible": 0, "not-checked": 0}
    assert data["files"]["read"] == [
        ".claude/settings.json",
        ".github/copilot-instructions.md",
        "AGENTS.md",
        "CLAUDE.md",
    ]
    assert data["files"]["missing"] == [".claude/settings.local.json"]


def test_false_positive_guards(capsys, tmp_path):
    # Multi-span lines, conditions, questions, code blocks, comments, e-mail addresses,
    # different heading paths, non-usage verbs, case differences and rule prefixes that
    # stop mid-word must not produce findings.
    code, data = run(capsys, prepare(tmp_path, "false-positives"))
    assert code == 0, data["findings"]
    assert data["findings"] == []


def test_project_without_instruction_files(capsys, tmp_path):
    project = prepare(tmp_path, "clean", generate=False)
    for name in ("AGENTS.md", "CLAUDE.md"):
        (project / name).unlink()
    shutil.rmtree(project / ".claude")
    code, data = run(capsys, project)
    assert code == 0
    assert data["files"]["read"] == []
    assert data["findings"] == []


# --------------------------------------------------------------------------- confirmed conflicts


def test_settings_conflicts(capsys, tmp_path):
    code, data = run(capsys, prepare(tmp_path, "settings"))
    assert code == CONFLICTS_FOUND
    assert found(data, "confirmed") == [
        ("allow-deny-conflict", "WebFetch"),
        ("denied-check-command", "pnpm run test"),
        ("duplicate-rule-id", ".claude/settings.json permissions.allow"),
        ("duplicate-rule-id", ".claude/settings.local.json permissions"),
    ]
    assert found(data, "possible") == [("shadowed-allow-rule", "Bash(npm install)")]
    by_code = {f["code"]: f for f in data["findings"]}
    lines = [(loc["path"], loc["line"]) for loc in by_code["allow-deny-conflict"]["locations"]]
    assert lines == [(".claude/settings.json", 7), (".claude/settings.json", 10)]
    denied = {loc["path"] for loc in by_code["denied-check-command"]["locations"]}
    assert denied == {
        ".claude/settings.json",
        "AGENTS.md",
        "CLAUDE.md",
        ".github/copilot-instructions.md",
    }


def test_generated_sections_that_drifted_apart(capsys, tmp_path):
    project = prepare(tmp_path, "clean")
    manifest = project / "package.json"
    data = json.loads(manifest.read_text(encoding="utf-8"))
    data["scripts"]["typecheck"] = "tsc --noEmit"
    manifest.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    # Refresh only AGENTS.md: CLAUDE.md and the Copilot file now disagree with it.
    assert main([str(project), "--agent", "codex", "--update"]) == 0
    code, result = run(capsys, project)
    assert code == CONFLICTS_FOUND
    assert found(result, "confirmed") == [
        ("inconsistent-generated-values", "scope .: Check commands"),
        ("stale-generated-values", ".github/copilot-instructions.md"),
        ("stale-generated-values", "CLAUDE.md"),
    ]
    stale = next(f for f in result["findings"] if f["subject"] == "CLAUDE.md")
    assert "`pnpm run typecheck`" in stale["message"]
    inconsistent = next(f for f in result["findings"] if f["code"].startswith("inconsistent"))
    assert (
        "AGENTS.md: `pnpm run lint`, `pnpm run test`, `pnpm run typecheck`"
        in (inconsistent["message"])
    )


def test_edited_and_malformed_generated_sections(capsys, tmp_path):
    project = prepare(tmp_path, "clean")
    agents = project / "AGENTS.md"
    agents.write_text(
        agents.read_text(encoding="utf-8").replace("`pnpm run lint`", "`npm run lint`"),
        encoding="utf-8",
    )
    claude = project / "CLAUDE.md"
    claude.write_text(
        claude.read_text(encoding="utf-8").replace("<!-- ai-repo-rules:end -->", ""),
        encoding="utf-8",
    )
    code, data = run(capsys, project)
    assert code == CONFLICTS_FOUND
    assert found(data, "confirmed") == [
        ("generated-section-integrity", "AGENTS.md"),
        ("generated-section-integrity", "CLAUDE.md"),
    ]


def test_duplicate_scope_in_a_generated_section(capsys, tmp_path):
    project = prepare(tmp_path, "clean", generate=False)
    scope = "### `.`\n\nRun commands from this project directory.\n\n- Languages: `JavaScript`.\n"
    body = "# Agent instructions\n\n## Detected projects\n\n" + scope + "\n" + scope
    (project / "AGENTS.md").write_text(block(body), encoding="utf-8")
    code, data = run(capsys, project)
    assert code == CONFLICTS_FOUND
    duplicate = [f for f in data["findings"] if f["code"] == "duplicate-rule-id"]
    assert [(loc["path"], loc["line"]) for loc in duplicate[0]["locations"]] == [
        ("AGENTS.md", 6),
        ("AGENTS.md", 12),
    ]


# --------------------------------------------------------------------------- possible ambiguities


def test_natural_language_ambiguities_are_never_confirmed(capsys, tmp_path):
    code, data = run(capsys, prepare(tmp_path, "natural-language"))
    assert code == 0  # possible findings alone do not fail the check
    assert found(data, "confirmed") == []
    assert found(data, "possible") == [
        ("directive-conflict", "npm"),
        ("directive-vs-generated", "pnpm"),
        ("directive-vs-generated", "pnpm run test"),
        ("duplicate-section", "AGENTS.md Team rules > Testing"),
    ]
    conflict = next(f for f in data["findings"] if f["code"] == "directive-conflict")
    assert [(loc["path"], loc["line"], loc["detail"]) for loc in conflict["locations"]] == [
        ("AGENTS.md", 3, "- Always use `npm` for scripts."),
        ("CLAUDE.md", 3, "- Never use `npm`."),
    ]


def duplicates(data: dict) -> list[list[tuple[str, int]]]:
    return [
        [(loc["path"], loc["line"]) for loc in f["locations"]]
        for f in data["findings"]
        if f["code"] == "duplicate-instruction"
    ]


def test_duplicate_instructions_across_and_within_files(capsys, tmp_path):
    project = prepare(tmp_path, "duplicates", generate=False)
    code, data = run(capsys, project)
    assert code == 0  # duplicates never fail the check
    assert found(data, "confirmed") == []
    assert duplicates(data) == [
        [("AGENTS.md", 5), ("AGENTS.md", 7)],
        [("AGENTS.md", 9), ("CLAUDE.md", 3)],
        [("AGENTS.md", 3), ("CLAUDE.md", 5)],
        [(".github/copilot-instructions.md", 3), ("AGENTS.md", 6), ("CLAUDE.md", 6)],
    ]


def test_duplicate_instructions_survive_generation(capsys, tmp_path):
    # The generated sections are identical by design and must not be reported.
    _, data = run(capsys, prepare(tmp_path, "duplicates"))
    assert len(duplicates(data)) == 4
    assert data["summary"]["confirmed"] == 0


@pytest.mark.parametrize(
    ("agents", "claude"),
    [
        ("- Use `Make test` here.", "- Use `make test` here."),  # code is case-sensitive
        ("- Keep functions small.", "- Keep functions very small."),
        ("- See below.", "- See below."),  # too short
        ("Run these commands:", "Run these commands:"),  # introduces something else
        ("```\nnpm run some script\n```", "```\nnpm run some script\n```"),
        ("<!--\nkeep functions small\n-->", "<!--\nkeep functions small\n-->"),
        ("| a | b | c |", "| a | b | c |"),
    ],
)
def test_not_a_duplicate_instruction(capsys, tmp_path, agents, claude):
    (tmp_path / "AGENTS.md").write_text(agents + "\n", encoding="utf-8")
    (tmp_path / "CLAUDE.md").write_text(claude + "\n", encoding="utf-8")
    _, data = run(capsys, tmp_path)
    assert duplicates(data) == []


def test_text_around_a_generated_section_is_not_joined(capsys, tmp_path):
    project = prepare(tmp_path, "clean")
    path = project / "CLAUDE.md"
    text = path.read_text(encoding="utf-8")
    start, end = text.index("<!-- ai-repo-rules"), text.rindex("-->") + 3
    path.write_text("Keep functions\n" + text[start:end] + "\nsmall and tested\n", encoding="utf-8")
    agents = project / "AGENTS.md"
    agents.write_text(
        "Keep functions small and tested\n\n" + agents.read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    _, data = run(capsys, project)
    assert duplicates(data) == []


# --------------------------------------------------------------------------- unsupported syntax


def test_unsupported_syntax_is_reported_as_not_checked(capsys, tmp_path):
    project = prepare(tmp_path, "unsupported")
    copilot = project / ".github" / "copilot-instructions.md"
    copilot.write_bytes(b"# Notes\n\nCaf\xe9 rules\n")
    code, data = run(capsys, project)
    assert code == 0
    assert found(data, "not-checked") == [
        ("unsupported-syntax", ".claude/settings.json"),
        ("unsupported-syntax", ".claude/settings.local.json permissions.allow"),
        ("unsupported-syntax", ".claude/settings.local.json wildcard rules"),
        ("unsupported-syntax", ".github/copilot-instructions.md"),
        ("unsupported-syntax", "CLAUDE.md @docs/agent-guide.md"),
    ]
    assert ".github/copilot-instructions.md" not in data["files"]["read"]


def test_links_are_not_followed(capsys, tmp_path):
    project = prepare(tmp_path, "clean", generate=False)
    outside = tmp_path / "outside.md"
    outside.write_text("- Never use `pnpm`.\n", encoding="utf-8")
    (project / "AGENTS.md").unlink()
    try:
        (project / "AGENTS.md").symlink_to(outside)
    except OSError:
        pytest.skip("symlinks are not available")
    code, data = run(capsys, project)
    assert found(data, "not-checked") == [("unreadable-file", "AGENTS.md")]
    assert found(data, "possible") == []


def test_oversized_file_is_not_read(capsys, tmp_path, monkeypatch):
    from ai_repo_rules import conflicts

    monkeypatch.setattr(conflicts, "MAX_CONFIG_BYTES", 10)
    project = prepare(tmp_path, "clean", generate=False)
    _, data = run(capsys, project)
    assert ("unreadable-file", "AGENTS.md") in found(data, "not-checked")


# --------------------------------------------------------------------------- safety and output


def test_check_is_read_only_offline_and_runs_nothing(capsys, tmp_path, monkeypatch):
    project = prepare(tmp_path, "settings")
    before = snapshot(project)

    def forbidden(*args, **kwargs):
        raise AssertionError("the conflict check must not use the network or run processes")

    monkeypatch.setattr(socket, "socket", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setattr(os, "system", forbidden)
    code, _ = run(capsys, project)
    assert code == CONFLICTS_FOUND
    assert snapshot(project) == before


def test_output_is_deterministic_and_location_independent(capsys, tmp_path):
    first = prepare(tmp_path / "one", "natural-language")
    second = prepare(tmp_path / "another" / "checkout", "natural-language")
    outputs = []
    for project in (first, second, first):
        for fmt in ("json", "text"):
            capsys.readouterr()
            main([str(project), "--check-conflicts", "--conflicts-format", fmt])
            outputs.append(capsys.readouterr().out)
    assert outputs[0] == outputs[2] == outputs[4]
    assert outputs[1] == outputs[3] == outputs[5]
    assert str(tmp_path) not in outputs[0] and str(tmp_path) not in outputs[1]


@pytest.mark.parametrize("name", ["settings", "natural-language", "duplicates", "references"])
@pytest.mark.parametrize("fmt", ["text", "json"])
def test_golden_reports(capsys, tmp_path, name, fmt):
    project = prepare(tmp_path, name)
    capsys.readouterr()
    main([str(project), "--check-conflicts", "--conflicts-format", fmt])
    out = capsys.readouterr().out
    golden = GOLDEN / f"{name}.conflicts.{'txt' if fmt == 'text' else 'json'}"
    if os.environ.get("UPDATE_GOLDEN"):
        golden.write_text(out, encoding="utf-8", newline="\n")
    assert out == golden.read_text(encoding="utf-8")


def test_text_output_escapes_control_characters(capsys, tmp_path):
    project = prepare(tmp_path, "clean", generate=False)
    rule = "Bash(evil\u001b[2J\u202e)"
    settings = {"permissions": {"allow": [rule], "deny": [rule]}}
    (project / ".claude" / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
    code, data = run(capsys, project, fmt="text")
    assert code == CONFLICTS_FOUND
    assert "\u001b" not in data["text"] and "\u202e" not in data["text"]


def test_check_function_matches_cli(capsys, tmp_path):
    project = prepare(tmp_path, "settings")
    _, data = run(capsys, project)
    assert check(project, scan(project)) == data


# --------------------------------------------------------------------------- CLI rules


@pytest.mark.parametrize(
    "extra",
    [
        ["--dry-run"],
        ["--diff"],
        ["--update"],
        ["--force"],
        ["--explain"],
        ["--agent", "codex"],
    ],
)
def test_check_conflicts_rejects_other_modes(tmp_path, extra):
    project = prepare(tmp_path, "clean", generate=False)
    with pytest.raises(SystemExit) as exc:
        main([str(project), "--check-conflicts", *extra])
    assert exc.value.code == 2


def test_conflicts_format_requires_check(tmp_path):
    with pytest.raises(SystemExit) as exc:
        main([str(tmp_path), "--conflicts-format", "json"])
    assert exc.value.code == 2


def test_generation_still_defaults_to_codex(capsys, tmp_path):
    project = prepare(tmp_path, "clean", generate=False)
    (project / "AGENTS.md").unlink()
    capsys.readouterr()
    assert main([str(project), "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "Would Create: AGENTS.md" in out and "CLAUDE.md" not in out
