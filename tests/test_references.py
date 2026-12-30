"""Tests for ``@path`` reference validation in the read-only --check-conflicts mode."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from test_conflicts import FIXTURES, prepare, run, snapshot

from ai_repo_rules import references
from ai_repo_rules.references import MAX_REFERENCE_DEPTH, trace_references


def write(root: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


def link(path: Path, target: Path, directory: bool = False) -> None:
    try:
        path.symlink_to(target, target_is_directory=directory)
    except OSError:
        pytest.skip("symlinks are not available")


def refs(data: dict) -> list[tuple[str, int, str, str | None, str | None]]:
    return [
        (r["source"], r["line"], r["status"], r["target"], r["reason"])
        for r in data.get("references", {}).get("found", [])
    ]


def codes(data: dict) -> list[tuple[str, str]]:
    return sorted({(f["kind"], f["code"]) for f in data["findings"]})


def one(capsys, root: Path, line: str, files: dict[str, str] | None = None) -> tuple:
    """Check a CLAUDE.md with one line and return (status, target, reason) of its reference."""
    write(root, {"CLAUDE.md": line + "\n", **(files or {})})
    code, data = run(capsys, root)
    assert code == 0
    assert data["summary"]["confirmed"] == 0
    [item] = data["references"]["found"]
    assert (item["source"], item["line"]) == ("CLAUDE.md", 1)
    return item["status"], item["target"], item["reason"]


# --------------------------------------------------------------------------- supported syntax


def test_fixture_reports_nested_missing_and_unsupported_references(capsys, tmp_path):
    project = prepare(tmp_path, "references", generate=False)
    code, data = run(capsys, project)
    assert code == 0
    assert refs(data) == [
        (".github/copilot-instructions.md", 3, "unsupported", None, "file"),
        ("AGENTS.md", 3, "missing", "docs/architecture.md", None),
        ("CLAUDE.md", 3, "existing", "AGENTS.md", None),
        ("CLAUDE.md", 5, "existing", "docs/testing.md", None),
        ("CLAUDE.md", 6, "existing", "docs/käyttöohje.md", None),
        ("CLAUDE.md", 7, "existing", "docs/release steps.md", None),
        ("CLAUDE.md", 8, "unsupported", None, "home"),
        ("CLAUDE.md", 9, "unsupported", None, "outside"),
        ("CLAUDE.md", 10, "unsupported", "types/node", "ambiguous"),
        ("docs/guides/naming.md", 3, "existing", "docs/testing.md", None),
        ("docs/testing.md", 3, "existing", "docs/guides/naming.md", None),
        ("docs/testing.md", 3, "missing", "docs/guides/removed.md", None),
    ]
    possible = sorted(
        (f["code"], f["subject"]) for f in data["findings"] if f["kind"] == "possible"
    )
    assert possible == [
        ("missing-reference", "AGENTS.md @docs/architecture.md"),
        ("missing-reference", "docs/testing.md @guides/removed.md"),
        ("reference-cycle", "docs/guides/naming.md -> docs/testing.md -> docs/guides/naming.md"),
    ]
    # Target texts are not compared with other rules, so references stay listed as not checked.
    # AGENTS.md is an instruction file that the check reads anyway.
    assert data["summary"] == {"confirmed": 0, "possible": 3, "not-checked": 11}
    assert "CLAUDE.md @AGENTS.md" not in [f["subject"] for f in data["findings"]]


def test_line_numbers_count_the_generated_section(capsys, tmp_path):
    project = prepare(tmp_path, "references")
    path = project / "AGENTS.md"
    path.write_text(path.read_text(encoding="utf-8") + "\n@docs/last.md\n", encoding="utf-8")
    expected = path.read_text(encoding="utf-8").split("\n").index("@docs/last.md") + 1
    _, data = run(capsys, project)
    assert ("AGENTS.md", expected, "missing", "docs/last.md", None) in refs(data)


@pytest.mark.parametrize(
    ("line", "target"),
    [
        ("See @docs/a.md.", "docs/a.md"),
        ("@./docs/a.md", "docs/a.md"),
        ("@b.md, then more", "b.md"),
        ("- @docs/data.json", "docs/data.json"),
        ("# Heading @b.md", "b.md"),
        ("@docs/a\\ b.md", "docs/a b.md"),
        ("@docs/LICENSE", "docs/LICENSE"),
        ("\t@.hidden/x.md", ".hidden/x.md"),
        ("@docs/日本語.md", "docs/日本語.md"),
        ("@docs/a\u0308.md", "docs/a\u0308.md"),  # decomposed form, kept as written
    ],
)
def test_supported_references_to_existing_files(capsys, tmp_path, line, target):
    assert one(capsys, tmp_path, line, {target: "text\n"}) == ("existing", target, None)


def test_paths_are_relative_to_the_file_that_contains_them(capsys, tmp_path):
    write(
        tmp_path,
        {
            "CLAUDE.md": "@docs/a.md\n",
            "docs/a.md": "@sub/b.md\n@../README.md\n@docs/a.md\n",
            "docs/sub/b.md": "@../../../outside.md\n",
            "README.md": "",
        },
    )
    _, data = run(capsys, tmp_path)
    assert refs(data)[1:] == [
        ("docs/a.md", 1, "existing", "docs/sub/b.md", None),
        ("docs/a.md", 2, "existing", "README.md", None),
        ("docs/a.md", 3, "missing", "docs/docs/a.md", None),
        ("docs/sub/b.md", 1, "unsupported", None, "outside"),
    ]


def test_missing_reference_is_possible_and_never_confirmed(capsys, tmp_path):
    assert one(capsys, tmp_path, "@docs/a.md") == ("missing", "docs/a.md", None)
    _, data = run(capsys, tmp_path)
    assert codes(data) == [("not-checked", "unsupported-syntax"), ("possible", "missing-reference")]
    missing = next(f for f in data["findings"] if f["code"] == "missing-reference")
    assert missing["locations"] == [{"path": "CLAUDE.md", "line": 1, "detail": "@docs/a.md"}]


def test_a_file_used_as_a_directory_is_missing(capsys, tmp_path):
    result = one(capsys, tmp_path, "@README.md/a.md", {"README.md": ""})
    assert result == ("missing", "README.md/a.md", None)


# --------------------------------------------------------------------------- unsupported syntax


@pytest.mark.parametrize(
    ("line", "reason"),
    [
        ("@~/notes/a.md", "home"),
        ("@/etc/hosts.md", "absolute"),
        ("@C:/docs/a.md", "absolute"),
        ("@C:\\docs\\a.md", "absolute"),
        ("@\\\\server\\share\\a.md", "absolute"),
        ("@docs\\a.md", "backslash"),
        ("@../a.md", "outside"),
        ("@./../a.md", "outside"),
        ("@docs/../../a.md", "segments"),
        ("@docs/../a.md", "segments"),
        ("@docs//a.md", "segments"),
        ("@docs./a.md", "segments"),
        ("@docs/sub/", "directory"),
        ('@"docs/my file.md"', "quoted"),
        ("@docs/a.md#section", "characters"),
        ("@docs/*.md", "characters"),
        ("@docs/a.md:stream.md", "characters"),
        ("@docs/a\u202e.md", "characters"),
        ("(@docs/a.md)", "wrapped"),
        ("**@docs/a.md**", "wrapped"),
    ],
)
def test_unsupported_references_are_not_looked_up(capsys, tmp_path, monkeypatch, line, reason):
    def forbidden(*args):
        raise AssertionError("an unsupported reference must not reach the file system")

    monkeypatch.setattr(references, "_inspect", forbidden)
    root = tmp_path / "project"
    write(tmp_path, {"a.md": "outside\n"})
    root.mkdir()
    status, target, found = one(capsys, root, line)
    assert (status, target, found) == ("unsupported", None, reason)
    _, data = run(capsys, root)
    assert codes(data) == [("not-checked", "unsupported-syntax")]


@pytest.mark.parametrize(
    "line",
    [
        "Contact team@example.com or dev@example.com/team.md",
        "Thanks @octocat, see @README and @media.",
        "Write `@docs/a.md` or ``x ` @docs/a.md`` literally",
        "<!-- @docs/a.md -->",
        "text <!-- one --> and <!-- @docs/a.md -->@docs/b.md",
        "<!--\n@docs/a.md\n-->",
        "```\n@docs/a.md\n```",
        "~~~\n@docs/a.md\n~~~",
        '@app.route("/users")',
        "@ docs/a.md",
    ],
)
def test_text_that_is_not_a_reference(capsys, tmp_path, line):
    write(tmp_path, {"CLAUDE.md": line + "\n"})
    code, data = run(capsys, tmp_path)
    assert code == 0
    assert data["findings"] == []
    assert "references" not in data


def test_directories_and_package_names(capsys, tmp_path):
    assert one(capsys, tmp_path, "@docs/sub", {"docs/sub/a.md": ""})[2] == "directory"
    assert one(capsys, tmp_path, "@babel/core")[2] == "ambiguous"


@pytest.mark.parametrize(
    "line",
    [
        "<!-- --> " * 100_000,
        "<!-- --> " + "<!--" * 200_000,
        "".join("`" * n + "a" for n in range(1, 1300)),
        '@"' * 400_000,
        "@" + "a/" * 400_000,
    ],
    ids=["comments", "unclosed-comments", "backticks", "quotes", "long-path"],
)
def test_hostile_lines_are_handled_quickly(tmp_path, line):
    started = time.monotonic()
    trace_references(tmp_path, {"CLAUDE.md": [(1, line)]})
    assert time.monotonic() - started < 10  # quadratic scanning would take minutes


# --------------------------------------------------------------------------- repository boundary


def test_linked_targets_are_rejected_and_never_opened(capsys, tmp_path, monkeypatch):
    root = write(tmp_path / "project", {"CLAUDE.md": "@docs/a.md\n@linked/b.md\n@docs/gone.md\n"})
    write(tmp_path / "outside", {"a.md": "@secret.md\n", "b.md": "@secret.md\n"})
    (root / "docs").mkdir()
    link(root / "docs" / "a.md", tmp_path / "outside" / "a.md")
    link(root / "docs" / "gone.md", tmp_path / "nowhere.md")
    link(root / "linked", tmp_path / "outside", directory=True)
    code, data = run(capsys, root)
    assert code == 0
    assert refs(data) == [
        ("CLAUDE.md", 1, "unsupported", "docs/a.md", "link"),
        ("CLAUDE.md", 2, "unsupported", "linked/b.md", "link"),
        ("CLAUDE.md", 3, "unsupported", "docs/gone.md", "link"),
    ]
    assert data["references"]["followed"] == []
    assert codes(data) == [("not-checked", "unsupported-syntax")]


@pytest.mark.skipif(sys.platform != "win32", reason="junctions exist only on Windows")
def test_windows_junctions_are_rejected(capsys, tmp_path):
    root = write(tmp_path / "project", {"CLAUDE.md": "@linked/b.md\n"})
    write(tmp_path / "outside", {"b.md": "@secret.md\n"})
    command = ["cmd", "/c", "mklink", "/J", str(root / "linked"), str(tmp_path / "outside")]
    subprocess.run(command, check=True, capture_output=True)
    _, data = run(capsys, root)
    assert refs(data) == [("CLAUDE.md", 1, "unsupported", "linked/b.md", "link")]


def test_reparse_points_are_rejected_on_every_platform(capsys, tmp_path, monkeypatch):
    write(tmp_path, {"docs/a.md": "@b.md\n"})
    monkeypatch.setattr(references, "is_link", lambda path: path.name == "docs")
    assert one(capsys, tmp_path, "@docs/a.md") == ("unsupported", "docs/a.md", "link")


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="named pipes are not available")
def test_special_files_are_not_opened(capsys, tmp_path):
    (tmp_path / "docs").mkdir()
    os.mkfifo(tmp_path / "docs" / "pipe.md")
    assert one(capsys, tmp_path, "@docs/pipe.md") == ("unsupported", "docs/pipe.md", "irregular")


def test_only_markdown_targets_are_opened(capsys, tmp_path):
    write(tmp_path, {"config/app.env": "@docs/a.md\n", "docs/b.md": "text\n"})
    write(tmp_path, {"CLAUDE.md": "@config/app.env\n@docs/b.md\n"})
    _, data = run(capsys, tmp_path)
    assert data["references"]["followed"] == ["docs/b.md"]
    assert len(refs(data)) == 2


# --------------------------------------------------------------------------- cycles and limits


def cycles(data: dict) -> list[str]:
    return [f["subject"] for f in data["findings"] if f["code"] == "reference-cycle"]


def test_cycles(capsys, tmp_path):
    write(
        tmp_path,
        {
            "CLAUDE.md": "@AGENTS.md\n@docs/self.md\n@docs/one.md\n@docs/leaf.md\n",
            "AGENTS.md": "text\n@CLAUDE.md\n",
            "docs/self.md": "@self.md\n",
            "docs/one.md": "@two.md\n@leaf.md\n",
            "docs/two.md": "@three.md\n@leaf.md\n",
            "docs/three.md": "@one.md\n",
            "docs/leaf.md": "shared, but not a cycle\n",
        },
    )
    code, data = run(capsys, tmp_path)
    assert code == 0  # a cycle never fails the check
    assert data["summary"]["confirmed"] == 0
    assert cycles(data) == [
        "AGENTS.md -> CLAUDE.md -> AGENTS.md",
        "docs/one.md -> docs/two.md -> docs/three.md -> docs/one.md",
        "docs/self.md -> docs/self.md",
    ]
    first = next(f for f in data["findings"] if f["code"] == "reference-cycle")
    assert [(loc["path"], loc["line"]) for loc in first["locations"]] == [
        ("AGENTS.md", 2),
        ("CLAUDE.md", 1),
    ]


def test_depth_is_bounded(capsys, tmp_path):
    files = {f"docs/{n}.md": f"@{n + 1}.md\n" for n in range(1, 10)}
    write(tmp_path, {"CLAUDE.md": "@docs/1.md\n", **files})
    _, data = run(capsys, tmp_path)
    assert MAX_REFERENCE_DEPTH == 4
    assert data["references"]["followed"] == [f"docs/{n}.md" for n in range(1, 5)]
    assert refs(data)[-1] == ("docs/4.md", 1, "unsupported", "docs/5.md", "depth")


def test_shortest_chain_decides_the_depth(capsys, tmp_path):
    files = {f"docs/{n}.md": f"@{n + 1}.md\n" for n in range(1, 6)}
    write(tmp_path, {"CLAUDE.md": "@docs/1.md\n", "AGENTS.md": "@docs/4.md\n", **files})
    _, data = run(capsys, tmp_path)
    assert ("docs/4.md", 1, "existing", "docs/5.md", None) in refs(data)


def test_number_of_references_is_bounded(capsys, tmp_path, monkeypatch):
    monkeypatch.setattr(references, "MAX_REFERENCES", 5)
    write(tmp_path, {"CLAUDE.md": "".join(f"@docs/{n}.md\n" for n in range(20))})
    _, data = run(capsys, tmp_path)
    assert len(refs(data)) == 5
    assert ("not-checked", "reference-limit") in codes(data)


def test_long_chains_of_cycles_do_not_overflow(tmp_path):
    names = [f"d/{n}.md" for n in range(400)]
    files = {f"d/{n}.md": f"@{(n + 1) % 400}.md\n" for n in range(400)}
    root = write(tmp_path, files)
    lines = [(n, f"@{name}") for n, name in enumerate(names, start=1)]
    trace = trace_references(root, {"CLAUDE.md": lines})
    assert [len(cycle) for cycle in trace.cycles] == [400]


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (b"x" * 50, "larger than"),
        (b"Caf\xe9\n", "not UTF-8"),
    ],
)
def test_unusable_targets_exist_but_are_not_followed(
    capsys, tmp_path, monkeypatch, content, message
):
    monkeypatch.setattr(references, "MAX_CONFIG_BYTES", 40)
    write(tmp_path, {"CLAUDE.md": "@docs/a.md\n", "docs/b.md": ""})
    (tmp_path / "docs" / "a.md").write_bytes(content)
    code, data = run(capsys, tmp_path)
    assert code == 0
    assert refs(data) == [("CLAUDE.md", 1, "existing", "docs/a.md", None)]
    assert data["references"]["followed"] == []
    [finding] = [f for f in data["findings"] if f["code"] == "unreadable-file"]
    assert finding["kind"] == "not-checked" and message in finding["message"]


# --------------------------------------------------------------------------- report


def test_check_does_not_write(capsys, tmp_path):
    project = prepare(tmp_path, "references")
    before = snapshot(project)
    run(capsys, project)
    run(capsys, project, fmt="text")
    assert snapshot(project) == before


def test_reports_without_references_have_no_new_keys(capsys, tmp_path):
    _, data = run(capsys, prepare(tmp_path, "clean"))
    assert sorted(data) == ["files", "findings", "format", "limitations", "summary"]


def test_references_do_not_hide_confirmed_conflicts(capsys, tmp_path):
    project = prepare(tmp_path, "settings")
    path = project / "CLAUDE.md"
    path.write_text("@docs/gone.md\n\n" + path.read_text(encoding="utf-8"), encoding="utf-8")
    code, data = run(capsys, project)
    assert code == 5
    assert data["summary"]["confirmed"] == 4


def test_text_report_lists_references_and_escapes_control_characters(capsys, tmp_path):
    write(tmp_path, {"CLAUDE.md": "@docs/a.md\n@docs/\u001b[2J.md\n", "docs/a.md": ""})
    code, data = run(capsys, tmp_path, fmt="text")
    assert code == 0
    assert "  existing     CLAUDE.md:1 -> docs/a.md\n" in data["text"]
    assert "  unsupported  CLAUDE.md:2 -> @docs/?[2J.md (characters)\n" in data["text"]
    assert "\u001b" not in data["text"]


def test_json_is_ascii(capsys, tmp_path):
    project = prepare(tmp_path, "references", generate=False)
    capsys.readouterr()
    from ai_repo_rules.cli import main

    main([str(project), "--check-conflicts", "--conflicts-format", "json"])
    out = capsys.readouterr().out
    assert out.isascii()
    assert "docs/käyttöohje.md" in json.dumps(json.loads(out), ensure_ascii=False)
    assert (FIXTURES / "references" / "docs" / "käyttöohje.md").is_file()
