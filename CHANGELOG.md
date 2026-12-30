# Changelog

## 0.6.0 — 2026-12-30

- `--check-conflicts` validates a documented subset of `@path` references in `AGENTS.md` and
  `CLAUDE.md`, and in the Markdown files they lead to. The report gives the source file, line and
  normalized target of each reference and says whether the target exists, is missing or was not
  checked, with a reason.
  - New possible findings: `missing-reference` and `reference-cycle`. References never produce a
    confirmed finding, so they do not change the exit code.
  - Targets outside the repository, links, Windows reparse points and unsafe paths are rejected.
    Only Markdown targets are opened, up to 1 MB each, four references deep and 1,000 references
    in total.
  - JSON reports have a new `references` key, and text reports a `References` list, only when a
    reference was found. Other reports are byte-for-byte unchanged and the format is still
    `ai-repo-rules-conflicts/1`.
  - References are still listed as not checked (`unsupported-syntax`), because the instructions in
    their targets are not compared with other rules. A reference from one checked instruction
    file to another, such as `@AGENTS.md` in `CLAUDE.md`, is no longer listed there. References
    in headings and several references on one line are now found.

## 0.5.0 — 2026-12-25

- `--check-conflicts` reports `duplicate-instruction`: a hand-written list item or paragraph
  repeated word for word in several instruction files, or twice in one section of a file.
  It is a possible finding and never changes the exit code. The report format is unchanged;
  the closing limitations sentence now mentions repetitions.

## 0.4.0 — 2026-12-04

- Add read-only `--check-conflicts` (with `--conflicts-format text|json`). It checks
  `AGENTS.md`, `CLAUDE.md`, `.github/copilot-instructions.md` and Claude Code project settings
  (`.claude/settings.json`, `.claude/settings.local.json`) for contradicting rules. Each finding
  gives the source file, the line and an explanation.
  - Confirmed structured conflicts: permission rules listed in more than one of
    allow/ask/deny, generated check commands blocked by deny rules, duplicate permission rules,
    settings keys and project scopes, generated sections that disagree with each other or with
    the repository metadata, and edited or malformed generated sections.
  - Possible conflicts, reported separately and never as confirmed: simple required/forbidden
    phrasings about the same code span, forbidden code spans that the generated section lists,
    allow rules shadowed by broader deny rules, and duplicate heading paths.
  - Not checked: unsupported syntax such as JSON with comments, wildcard rules other than a
    trailing `:*`, `@path` imports, non-UTF-8 files, links and oversized files.
  - Exit code `5` when a confirmed conflict is found. Nothing is executed, followed, written or
    sent anywhere.
- Fixture tests for positive and negative cases, unsupported syntax and false-positive guards,
  plus golden text and JSON reports. Generation behavior and output formats are unchanged.

## 0.3.0 — 2026-11-20

- Add read-only `--explain` (with `--explain-format text|json`). It shows the safe
  metadata observations behind every generated instruction, with confidence and
  project scope. It never plans, reads, or writes instruction files and rejects
  `--dry-run`, `--diff`, `--update`, and `--force`.
- Add fixture and golden tests for nested monorepos, unknown manifests, and
  ambiguous package managers. Generated output is unchanged.
- Detection warnings now use `/` path separators on every platform, so warnings
  in generated sections and explanations match across Windows and POSIX.

## 0.2.1 — 2026-11-14

- Rerunning without `--update` on an up-to-date file now reports `Unchanged` and
  exits 0 instead of a conflict; existing files are still never modified.
- Multi-file writes are all-or-nothing: updates are staged first, and any failure
  rolls back completed writes and removes newly created directories.

## 0.2.0 — 2026-11-14

- Add Codex, Claude Code, and GitHub Copilot output adapters with shared rules.
- Detect nested projects, source languages, supported frameworks, package managers,
  and configured check invocations from local evidence.
- Add non-writing `--dry-run` and `--diff` previews and checksummed `--update` sections.
- Preserve manual instructions, reject edited generated blocks, and preflight all
  requested destinations before writing.
- Exclude hidden directories, dependencies, build output, links, and Git metadata.
- Package the dependency-free CLI as `ai-repo-rules`; retain `generate_rules.py`.
- Add pytest coverage, typed modules, cross-platform CI, fixtures, generated samples,
  and a reproducible terminal demo.

Compatibility: Python 3.11+ is now required. `--force` remains accepted as a
deprecated alias for safe `--update`; it no longer deletes manual instructions.

## 0.1.0

- Initial standalone Python prototype generating `AGENTS.md` from root manifests.
