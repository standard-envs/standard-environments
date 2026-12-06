"""Per-PR attestation files: loading, impact, trust tier, clock and validation."""

from __future__ import annotations

import subprocess
from datetime import date
from pathlib import Path
from typing import Any

import pytest

import ge_okf.attestations as attestations
from ge_okf import impact as impact_module
from ge_okf.attestations import attestation_path, load_attestations, parse_records
from ge_okf.cli import app
from ge_okf.graph import KnowledgeGraphBuilder, build_knowledge_graph
from ge_okf.impact import ImpactConfigurationError, check_impact
from ge_okf.validator import validate_directory

from .attestation_test_support import (
    DEPENDENCY,
    NOTE,
    PASS,
    _attest,
    _bundle,
    _commit,
    _tier,
    runner,
)


def test_a_valid_file_loads_its_records(tmp_path: Path) -> None:
    """Both kinds load, each remembering the file it came from."""
    okf = _bundle(tmp_path)
    _attest(okf, PASS + DEPENDENCY)

    records, problems = load_attestations(okf)

    assert problems == []
    assert [(r.kind, r.status) for r in records] == [
        ("reread", "pass"),
        ("dependency-only", "unknown"),
    ]
    assert {r.source_file for r in records} == {"okf/attestations/2026-10-12-pr.yaml"}


@pytest.mark.parametrize(
    "text,message",
    [
        ("not: a list\n", "non-empty list"),
        (PASS.replace("kind: reread", "kind: guessed"), "`kind` must be one of"),
        (DEPENDENCY.replace("unknown", "pass"), "dependency-only record is `unknown`"),
        (
            DEPENDENCY.replace("Dependency-only: searched", "searched"),
            "dependency-only record is `unknown`",
        ),
        (PASS.replace("status: pass", "status: fail"), "reread record has"),
        (PASS.replace('"2026-10-12T10:00:00Z"', "yesterday"), "needs `at`"),
        (PASS.replace("by: claude/a", "by: ''"), "non-empty `by`"),
    ],
)
def test_a_record_that_breaks_the_contract_is_a_problem(
    tmp_path: Path, text: str, message: str
) -> None:
    """Each fault is reported against its file, and the record is not loaded."""
    okf = _bundle(tmp_path)
    _attest(okf, text)

    records, problems = load_attestations(okf)

    assert records == []
    assert any(message in problem.message for problem in problems)


def test_a_dependency_only_record_confirms_nothing_a_reread_does(
    tmp_path: Path,
) -> None:
    """The trust tier counts only records that claim a passing check."""
    okf = _bundle(tmp_path)
    _attest(okf, DEPENDENCY)
    assert _tier(okf) == "unverified"

    _attest(okf, PASS, name="2026-10-12-other.yaml")
    assert _tier(okf) == "machine_confirmed"


def test_a_retracted_reread_loads_without_confirming_the_note(tmp_path: Path) -> None:
    """An explicitly retracted read stays visible but cannot confirm the note."""
    okf = _bundle(tmp_path)
    _attest(okf, PASS.replace("status: pass", "status: unknown"))

    records, problems = load_attestations(okf)

    assert problems == []
    assert [(record.kind, record.status) for record in records] == [
        ("reread", "unknown")
    ]
    assert _tier(okf) == "unverified"


def test_an_attestation_later_than_the_note_moves_its_clock(tmp_path: Path) -> None:
    """Any record, a dependency-only one too, moves the drift clock as a stamp does."""
    okf = _bundle(tmp_path, "timestamp: 2026-01-01T00:00:00Z\n")
    _attest(okf, DEPENDENCY)

    graph = build_knowledge_graph(okf, workspace_root=tmp_path)

    node = next(n for n in graph.nodes if n.id == NOTE)
    assert node.timestamp.isoformat().startswith("2026-10-12T11:00:00")


@pytest.fixture
def repository(tmp_path: Path) -> Path:
    """A git repository with the note covering a service source."""
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=tmp_path, check=True)
    _bundle(tmp_path, "covers:\n  - services/api/src/**/*.py\n")
    source = tmp_path / "services/api/src/service.py"
    source.parent.mkdir(parents=True)
    source.write_text("before\n", encoding="utf-8")
    return tmp_path


def test_a_changed_attestation_file_satisfies_impact_for_its_note(
    repository: Path,
) -> None:
    """The note is named, not edited; its attestation file in the diff is enough."""
    base = _commit(repository)
    (repository / "services/api/src/service.py").write_text("after\n", encoding="utf-8")
    missing = check_impact(repository / "okf", base=base, workspace_root=repository)

    _attest(repository / "okf", DEPENDENCY)
    covered = check_impact(repository / "okf", base=base, workspace_root=repository)

    assert not missing.is_current
    assert covered.is_current
    assert "okf/attestations/2026-10-12-pr.yaml" not in covered.unmapped_paths


def test_an_unknown_reread_does_not_satisfy_impact_for_its_note(
    repository: Path,
) -> None:
    """A retraction alone is not a fresh note review for changed source."""
    base = _commit(repository)
    (repository / "services/api/src/service.py").write_text("after\n", encoding="utf-8")
    _attest(
        repository / "okf",
        PASS.replace("status: pass", "status: unknown"),
    )

    report = check_impact(repository / "okf", base=base, workspace_root=repository)

    assert not report.is_current


def test_an_attestation_naming_another_note_does_not_satisfy_impact(
    repository: Path,
) -> None:
    """Only the notes a changed file names count."""
    base = _commit(repository)
    (repository / "services/api/src/service.py").write_text("after\n", encoding="utf-8")
    _attest(repository / "okf", DEPENDENCY.replace("service.md", "other.md"))

    report = check_impact(repository / "okf", base=base, workspace_root=repository)

    assert not report.is_current


def test_validation_reports_a_bad_record_but_not_a_note_since_renamed(
    tmp_path: Path,
) -> None:
    """A fault in a record is ATT-001; a record for a note since renamed is history."""
    okf = _bundle(tmp_path)
    _attest(okf, PASS.replace("claude/a", "''"), name="2026-10-12-bad.yaml")
    _attest(okf, PASS.replace("service.md", "missing.md"), name="2026-10-12-gone.yaml")

    report = validate_directory(okf, repo_root=tmp_path)

    rules = {(e.rule_id, Path(e.file_path).name) for e in report.errors}
    assert rules == {("ATT-001", "2026-10-12-bad.yaml")}


def test_a_file_that_is_not_utf8_is_a_problem_not_a_crash(tmp_path: Path) -> None:
    """A corrupted attestation file is reported and the others still load."""
    okf = _bundle(tmp_path)
    _attest(okf, PASS)
    (okf / "attestations" / "2026-10-12-bad.yaml").write_bytes(b"- note: \xff\xfe\n")

    records, problems = load_attestations(okf)

    assert len(records) == 1
    assert [Path(p.source_file).name for p in problems] == ["2026-10-12-bad.yaml"]


def test_branch_names_that_slug_alike_write_to_files_of_their_own(
    tmp_path: Path,
) -> None:
    """`okf/foo` and `okf-foo` are two PRs, so they never share a file."""
    day = date(2026, 10, 12)

    first = attestation_path(tmp_path, "okf/foo", day)
    second = attestation_path(tmp_path, "okf-foo", day)

    assert first != second
    assert first == attestation_path(tmp_path, "okf/foo", day)


def test_a_note_newer_than_its_attestations_keeps_its_own_clock(tmp_path: Path) -> None:
    """The clock is the later of the two, so an older attestation does not move it."""
    okf = _bundle(tmp_path, "timestamp: 2027-01-01T00:00:00Z\n")
    _attest(okf, DEPENDENCY)

    graph = build_knowledge_graph(okf, workspace_root=tmp_path)

    node = next(n for n in graph.nodes if n.id == NOTE)
    assert node.timestamp.isoformat().startswith("2027-01-01")


def test_a_builder_reused_for_documents_does_not_keep_the_last_attestations(
    tmp_path: Path,
) -> None:
    """Attestations belong to one directory build, not to the builder."""
    okf = _bundle(tmp_path)
    _attest(okf, PASS)
    builder = KnowledgeGraphBuilder(workspace_root=tmp_path, okf_root=okf)

    builder.build_from_directory(okf)

    assert builder._attested == {}


def test_impact_sees_attestations_when_the_okf_root_is_the_workspace(
    tmp_path: Path,
) -> None:
    """With the bundle at the repository root, attestations live in `attestations`."""
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=tmp_path, check=True)
    (tmp_path / "service.md").write_text(
        "---\ntype: architecture\ntitle: Service\ndescription: Governs.\n"
        "covers:\n  - src/**/*.py\n---\n# Service\n",
        encoding="utf-8",
    )
    source = tmp_path / "src" / "a.py"
    source.parent.mkdir()
    source.write_text("before\n", encoding="utf-8")
    base = _commit(tmp_path)
    source.write_text("after\n", encoding="utf-8")
    folder = tmp_path / "attestations"
    folder.mkdir()
    (folder / "2026-10-12-pr.yaml").write_text(
        DEPENDENCY.replace("okf/architectures/service.md", "service.md"),
        encoding="utf-8",
    )

    report = check_impact(tmp_path, base=base, workspace_root=tmp_path)

    assert report.is_current


def test_attest_names_the_note_from_the_repository_root(tmp_path: Path) -> None:
    """With the bundle at the repository root, the note's id has no folder prefix."""
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=tmp_path, check=True)
    note = tmp_path / "service.md"
    note.write_text(
        "---\ntype: architecture\ntitle: Service\ndescription: Governs.\n---\n# S\n",
        encoding="utf-8",
    )

    result = runner.invoke(
        app,
        ["attest", str(note), "--by", "b", "--method", "m", "--name", "n"]
        + ["--okf", str(tmp_path)],
    )

    assert result.exit_code == 0, result.output
    records, _ = load_attestations(tmp_path)
    assert [r.note for r in records] == ["service.md"]


def test_attest_refuses_a_dependency_only_record_that_says_nothing(
    tmp_path: Path,
) -> None:
    """A bare prefix is not evidence of what was searched."""
    okf = _bundle(tmp_path)

    result = runner.invoke(
        app,
        ["attest", str(tmp_path / NOTE), "--by", "b", "--dependency-only"]
        + ["--method", "", "--name", "n", "--okf", str(okf)],
    )

    assert result.exit_code == 2
    assert not (okf / "attestations").exists()


def test_attest_starts_a_new_record_on_its_own_line(tmp_path: Path) -> None:
    """A file with no final newline is not run into the next record."""
    okf = _bundle(tmp_path)
    args = ["attest", str(tmp_path / NOTE), "--by", "b", "--name", "n"]
    runner.invoke(app, [*args, "--method", "first", "--okf", str(okf)])
    [path] = (okf / "attestations").glob("*.yaml")
    path.write_text(path.read_text().rstrip("\n"), encoding="utf-8")

    runner.invoke(app, [*args, "--method", "second", "--okf", str(okf)])

    records, problems = load_attestations(okf)
    assert problems == [] and [r.method for r in records] == ["first", "second"]


def test_attest_writes_this_prs_file_and_validation_accepts_it(tmp_path: Path) -> None:
    """The helper prefixes `Dependency-only:` and appends to the PR's own file."""
    okf = _bundle(tmp_path)
    note = tmp_path / NOTE

    args = [
        "attest",
        str(note),
        "--by",
        "claude/x",
        "--name",
        "my branch",
        "--okf",
        str(okf),
    ]
    first = runner.invoke(
        app, [*args, "--dependency-only", "--method", "searched for upload"]
    )
    second = runner.invoke(
        app, [*args, "--method", "read the passage", "--details", "d"]
    )

    assert first.exit_code == 0 and second.exit_code == 0, first.output + second.output
    files = list((okf / "attestations").glob("*-my-branch-*.yaml"))
    assert len(files) == 1
    records, problems = load_attestations(okf)
    assert problems == []
    assert [(r.kind, r.status) for r in records] == [
        ("dependency-only", "unknown"),
        ("reread", "pass"),
    ]
    assert records[0].method.startswith("Dependency-only: searched")
    assert validate_directory(okf, repo_root=tmp_path).errors == []


def test_attest_refuses_a_path_outside_the_bundle(tmp_path: Path) -> None:
    """Only a file under the OKF root can be attested."""
    okf = _bundle(tmp_path)
    stray = tmp_path / "stray.md"
    stray.write_text("x\n", encoding="utf-8")

    result = runner.invoke(
        app,
        [
            "attest",
            str(stray),
            "--by",
            "b",
            "--method",
            "m",
            "--name",
            "n",
            "--okf",
            str(okf),
        ],
    )

    assert result.exit_code == 2


def test_attest_refuses_a_status_a_reread_cannot_have(tmp_path: Path) -> None:
    """A bad --status is refused before anything is written."""
    okf = _bundle(tmp_path)
    note = tmp_path / NOTE

    result = runner.invoke(
        app,
        ["attest", str(note), "--by", "b", "--method", "m", "--name", "n"]
        + ["--status", "fail", "--okf", str(okf)],
    )

    assert result.exit_code == 2
    assert not (okf / "attestations").exists()


def test_cli_and_parser_share_the_reread_status_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both validators use the same registry of statuses a reread can carry."""
    monkeypatch.setattr(
        attestations, "REREAD_STATUSES", ("pass", "unknown"), raising=False
    )
    warning = PASS.replace("status: pass", "status: warning")

    records, problems = parse_records(warning, "2026-10-12-pr.yaml")

    assert records == []
    assert any("a reread record" in problem.message for problem in problems)
    okf = _bundle(tmp_path)
    result = runner.invoke(
        app,
        [
            "attest",
            str(tmp_path / NOTE),
            "--by",
            "codex/a",
            "--method",
            "Read the service note.",
            "--status",
            "warning",
            "--name",
            "a",
            "--okf",
            str(okf),
        ],
    )

    assert result.exit_code == 2
    assert not (okf / "attestations").exists()


@pytest.mark.parametrize(
    "by,method",
    [("human:dave", "Read the passage."), ("claude/a", "manual-read of the passage")],
)
def test_a_human_attestation_makes_the_note_human_reviewed(
    tmp_path: Path, by: str, method: str
) -> None:
    """`human:` as the author, or a `manual-` method, outranks a machine check."""
    okf = _bundle(tmp_path)
    _attest(okf, PASS.replace("claude/a", by).replace("Read the passage", method))

    assert _tier(okf) == "human_reviewed"


def test_an_invalid_calendar_date_is_a_problem_not_a_crash(tmp_path: Path) -> None:
    """PyYAML raises ValueError, not YAMLError, for `at: 2026-02-30`."""
    okf = _bundle(tmp_path)
    _attest(okf, PASS.replace('"2026-10-12T10:00:00Z"', "2026-02-30"))

    records, problems = load_attestations(okf)

    assert records == [] and "cannot be read" in problems[0].message
    assert any(e.rule_id == "ATT-001" for e in validate_directory(okf).errors)


def test_touching_an_old_attestation_file_does_not_satisfy_impact(
    repository: Path,
) -> None:
    """Only a record the PR adds counts, not the old ones in a file it edits."""
    _attest(repository / "okf", PASS)
    base = _commit(repository)
    (repository / "services/api/src/service.py").write_text("after\n", encoding="utf-8")
    path = repository / "okf/attestations/2026-10-12-pr.yaml"
    path.write_text(path.read_text() + "# touched\n", encoding="utf-8")

    touched = check_impact(repository / "okf", base=base, workspace_root=repository)
    path.write_text(path.read_text() + DEPENDENCY, encoding="utf-8")
    added = check_impact(repository / "okf", base=base, workspace_root=repository)

    assert not touched.is_current
    assert added.is_current


def test_a_dependency_only_record_for_a_note_the_pr_edits_fails_impact(
    repository: Path,
) -> None:
    """An edited note needs a reread; a dependency-only stamp would move its clock."""
    base = _commit(repository)
    (repository / "services/api/src/service.py").write_text("after\n", encoding="utf-8")
    note = repository / NOTE
    note.write_text(note.read_text() + "Edited.\n", encoding="utf-8")
    edited = check_impact(repository / "okf", base=base, workspace_root=repository)

    _attest(repository / "okf", DEPENDENCY)
    stamped = check_impact(repository / "okf", base=base, workspace_root=repository)
    shown = runner.invoke(
        app,
        [
            "impact",
            str(repository / "okf"),
            "--base",
            base,
            "--workspace-root",
            str(repository),
        ],
        catch_exceptions=False,
        env={"COLUMNS": "200"},
    )

    assert edited.is_current
    assert not stamped.is_current
    assert stamped.edited_dependency_only == (NOTE,)
    assert shown.exit_code == 1
    assert f"{NOTE}: edited here, so a dependency-only record" in shown.stdout


def test_a_dependency_only_record_held_at_the_base_does_not_fail_an_edit(
    repository: Path,
) -> None:
    """Only a record the PR adds is judged, not an older one beside its edit."""
    _attest(repository / "okf", DEPENDENCY)
    base = _commit(repository)
    (repository / "services/api/src/service.py").write_text("after\n", encoding="utf-8")
    note = repository / NOTE
    note.write_text(note.read_text() + "Edited.\n", encoding="utf-8")

    report = check_impact(repository / "okf", base=base, workspace_root=repository)

    assert report.is_current
    assert report.edited_dependency_only == ()


def _held_one_show_per_file(root: Path, base: str) -> set[tuple[object, ...]]:
    """The merge-base stamps read the old way, one `git show` per attestation file."""
    listed = subprocess.run(
        ["git", "ls-tree", "-r", "--name-only", base, "--", "okf/attestations/"],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.split()
    keys: set[tuple[object, ...]] = set()
    for path in listed:
        shown = subprocess.run(
            ["git", "show", f"{base}:{path}"], cwd=root, capture_output=True, text=True
        )
        if shown.returncode == 0:
            records, _ = parse_records(shown.stdout, path)
            keys.update(impact_module._record_key(record) for record in records)
    return keys


def _drop_object(root: Path, base: str, path: str) -> None:
    """Delete the loose object *path* names at *base*, leaving the store as a
    partial clone that lacks it."""
    oid = subprocess.run(
        ["git", "rev-parse", f"{base}:{path}"],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    (root / ".git" / "objects" / oid[:2] / oid[2:]).unlink()


def test_impact_reads_the_merge_base_through_one_git_process(
    repository: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Impact reads merge-base stamps and notes with one `git cat-file` each, never
    a `git show` per file, and gets the stamps a `git show` per file reads."""
    for day in (1, 2, 3):
        stamp = PASS.replace("claude/a", f"claude/{day}")
        _attest(repository / "okf", stamp, f"2026-10-0{day}-pr.yaml")
    base = _commit(repository)
    (repository / "services/api/src/service.py").write_text("after\n", encoding="utf-8")
    _attest(repository / "okf", DEPENDENCY)
    expected = _held_one_show_per_file(repository, base)
    calls: list[list[str]] = []
    run = subprocess.run

    def counted(command: list[str], *args: Any, **kwargs: Any) -> Any:
        """Record each command, then run it."""
        calls.append(list(command))
        return run(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", counted)
    report = check_impact(repository / "okf", base=base, workspace_root=repository)
    reads = [command[1] for command in calls if command[1] in {"show", "cat-file"}]
    held = impact_module._base_records(repository, base, "okf/attestations")

    assert report.is_current
    assert reads == ["cat-file", "cat-file"]
    assert len(expected) == 3
    assert held == expected


def test_a_stamp_file_missing_at_the_merge_base_is_skipped_as_before(
    repository: Path,
) -> None:
    """An attestation blob missing from the object store adds no stamps, as a
    failed `git show` of it added none."""
    _attest(repository / "okf", PASS, "2026-10-01-pr.yaml")
    _attest(repository / "okf", DEPENDENCY, "2026-10-02-pr.yaml")
    base = _commit(repository)
    _drop_object(repository, base, "okf/attestations/2026-10-01-pr.yaml")

    held = impact_module._base_records(repository, base, "okf/attestations")

    assert held == _held_one_show_per_file(repository, base)
    assert {key[1] for key in held} == {"claude/b"}


def test_a_merge_base_stamp_file_reaches_the_parser_to_its_last_byte(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stamp file with no final newline reaches `parse_records` whole, so the
    field that ends the file keeps its last character."""
    method = "Read the passage against service.py."
    text = PASS.replace(f'"{method}"', method).rstrip("\n").encode()
    oid = "a" * 40
    listing = f"100644 blob {oid}\tokf/attestations/2026-10-01-pr.yaml\0".encode()
    batch = f"{oid} blob {len(text)}\n".encode() + text + b"\n"

    def git(command: list[str], *args: Any, **kwargs: Any) -> Any:
        """Answer `ls-tree` and `cat-file --batch` as git does for one stamp file."""
        output = listing if command[1] == "ls-tree" else batch
        return subprocess.CompletedProcess(command, 0, output, b"")

    monkeypatch.setattr(subprocess, "run", git)
    held = impact_module._base_records(Path("unused"), "base", "okf/attestations")

    assert {key[5] for key in held} == {method}


def test_a_note_missing_at_the_merge_base_still_fails_impact(repository: Path) -> None:
    """A note blob the object store lacks stops impact, as `git show` failing did."""
    base = _commit(repository)
    _drop_object(repository, base, NOTE)

    with pytest.raises(ImpactConfigurationError, match=f"cannot read '{NOTE}'"):
        check_impact(repository / "okf", base=base, workspace_root=repository)


UNREACHABLE = b"fatal: could not fetch 5626abf0f72e from promisor remote\n"


def _fail_git(monkeypatch: pytest.MonkeyPatch, subcommand: str) -> None:
    """Make every `git <subcommand>` exit 128 as a partial clone does offline."""
    run = subprocess.run

    def failing(command: list[str], *args: Any, **kwargs: Any) -> Any:
        """Fail *subcommand* with git's stderr; run any other command."""
        if command[1] == subcommand:
            return subprocess.CompletedProcess(command, 128, b"", UNREACHABLE)
        return run(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", failing)


@pytest.mark.parametrize("subcommand", ["ls-tree", "cat-file"])
def test_a_failed_git_read_of_merge_base_stamps_stops_impact(
    repository: Path, monkeypatch: pytest.MonkeyPatch, subcommand: str
) -> None:
    """A git process that fails while reading merge-base stamps raises its error,
    so an unreachable remote cannot empty the stamps a renamed file carries."""
    _attest(repository / "okf", PASS, "2026-10-01-pr.yaml")
    base = _commit(repository)
    _fail_git(monkeypatch, subcommand)

    with pytest.raises(ImpactConfigurationError, match="could not fetch"):
        impact_module._base_records(repository, base, "okf/attestations")


def test_a_failed_git_read_of_merge_base_notes_names_the_git_error(
    repository: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A `git cat-file` that fails while reading merge-base notes raises git's
    error instead of reporting the first note as missing."""
    base = _commit(repository)
    _fail_git(monkeypatch, "cat-file")

    with pytest.raises(ImpactConfigurationError, match="could not fetch"):
        check_impact(repository / "okf", base=base, workspace_root=repository)


def test_the_edited_note_remedy_removes_the_dependency_only_record(
    repository: Path,
) -> None:
    """A reread beside the record still fails, so the message says to remove it."""
    base = _commit(repository)
    (repository / "services/api/src/service.py").write_text("after\n", encoding="utf-8")
    note = repository / NOTE
    note.write_text(note.read_text() + "Edited.\n", encoding="utf-8")
    _attest(repository / "okf", DEPENDENCY + PASS)
    beside = check_impact(repository / "okf", base=base, workspace_root=repository)
    shown = runner.invoke(
        app,
        [
            "impact",
            str(repository / "okf"),
            "--base",
            base,
            "--workspace-root",
            str(repository),
        ],
        catch_exceptions=False,
        env={"COLUMNS": "200"},
    )

    _attest(repository / "okf", PASS)
    removed = check_impact(repository / "okf", base=base, workspace_root=repository)

    assert beside.edited_dependency_only == (NOTE,)
    assert shown.exit_code == 1
    assert "remove the dependency-only record" in shown.stdout
    assert removed.is_current


def _attest_args(note: Path, okf: Path, *extra: str) -> list[str]:
    """The CLI arguments of a plain re-read record."""
    return [
        "attest",
        str(note),
        "--by",
        "b",
        "--method",
        "m",
        "--okf",
        str(okf),
        *extra,
    ]


def test_attest_deduplicates_repeated_note_paths_and_keeps_first_order(
    tmp_path: Path,
) -> None:
    """One record per canonical note is written in first-argument order."""
    okf = _bundle(tmp_path)
    other = okf / "architectures" / "other.md"
    other.write_text(
        "---\ntype: architecture\ntitle: Other\ndescription: Another note.\n"
        "status: stable\n---\n# Other\n",
        encoding="utf-8",
    )

    result = runner.invoke(
        app,
        [
            "attest",
            str(tmp_path / NOTE),
            str(other),
            str(tmp_path / NOTE),
            "--by",
            "codex/a",
            "--method",
            "Read both notes.",
            "--name",
            "a",
            "--okf",
            str(okf),
        ],
    )

    assert result.exit_code == 0, result.output
    records, problems = load_attestations(okf)
    assert problems == []
    assert [record.note for record in records] == [
        NOTE,
        "okf/architectures/other.md",
    ]


def test_attest_deduplicates_distinct_paths_to_same_canonical_note(
    tmp_path: Path,
) -> None:
    """Distinct spellings of one note produce one canonical record."""
    okf = _bundle(tmp_path)
    note = tmp_path / NOTE
    alias_dir = note.parent / "alias"
    alias_dir.mkdir()
    alias = alias_dir / ".." / note.name
    assert str(alias) != str(note)
    assert alias.resolve() == note.resolve()

    result = runner.invoke(
        app,
        [
            "attest",
            str(alias),
            str(note),
            "--by",
            "codex/a",
            "--method",
            "Read the note.",
            "--name",
            "a",
            "--okf",
            str(okf),
        ],
    )

    assert result.exit_code == 0, result.output
    records, problems = load_attestations(okf)
    assert problems == []
    assert [record.note for record in records] == [NOTE]


@pytest.mark.parametrize("by", ["", "   "])
def test_attest_refuses_a_blank_author(tmp_path: Path, by: str) -> None:
    """A blank --by would write a record validation then rejects."""
    okf = _bundle(tmp_path)

    result = runner.invoke(
        app,
        ["attest", str(tmp_path / NOTE), "--by", by, "--method", "m"]
        + ["--name", "n", "--okf", str(okf)],
    )

    assert result.exit_code == 2
    assert not (okf / "attestations").exists()


@pytest.mark.parametrize("where", ["file", "folder"])
def test_attest_never_writes_through_a_symlink(tmp_path: Path, where: str) -> None:
    """A planted link at the PR's file or folder is refused; its target is untouched."""
    okf = _bundle(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    victim = outside / "victim.yaml"
    victim.write_text("keep\n", encoding="utf-8")
    if where == "folder":
        (okf / "attestations").symlink_to(outside)
    else:
        (okf / "attestations").mkdir()
        attestation_path(okf, "n").symlink_to(victim)

    result = runner.invoke(app, _attest_args(tmp_path / NOTE, okf, "--name", "n"))

    assert result.exit_code == 2
    assert victim.read_text() == "keep\n" and list(outside.iterdir()) == [victim]


def test_attest_refuses_a_file_that_is_not_a_parsed_note(tmp_path: Path) -> None:
    """A YAML file under the root is no note, so a stamp on it could never count."""
    okf = _bundle(tmp_path)
    (okf / "attestations").mkdir()
    stray = _attest(okf, PASS)

    result = runner.invoke(app, _attest_args(stray, okf, "--name", "n"))

    assert result.exit_code == 2
    assert [p.name for p in (okf / "attestations").iterdir()] == [stray.name]


def test_attest_takes_the_branch_of_the_target_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Run from another repository, the default file name is still this one's branch."""
    mine, elsewhere = tmp_path / "mine", tmp_path / "elsewhere"
    for repo, branch in ((mine, "feat-mine"), (elsewhere, "feat-other")):
        repo.mkdir()
        subprocess.run(["git", "init", "-q", "-b", branch], cwd=repo, check=True)
    okf = _bundle(mine)
    (elsewhere / "f").write_text("x", encoding="utf-8")
    for repo in (mine, elsewhere):
        _commit(repo)
    monkeypatch.chdir(elsewhere)

    result = runner.invoke(app, _attest_args(mine / NOTE, okf))

    assert result.exit_code == 0, result.output
    assert list((okf / "attestations").glob("*-feat-mine-*.yaml"))


def test_copying_an_old_attestation_file_does_not_satisfy_impact(
    repository: Path,
) -> None:
    """A record already in some file at the merge base is not new under a new name."""
    _attest(repository / "okf", PASS)
    base = _commit(repository)
    (repository / "services/api/src/service.py").write_text("after\n", encoding="utf-8")
    _attest(repository / "okf", PASS, name="2026-10-13-copy.yaml")

    copied = check_impact(repository / "okf", base=base, workspace_root=repository)
    _attest(repository / "okf", DEPENDENCY, name="2026-10-13-copy.yaml")
    stamped = check_impact(repository / "okf", base=base, workspace_root=repository)

    assert not copied.is_current
    assert stamped.is_current


def test_a_symlinked_attestation_file_is_a_problem_and_is_not_read(
    tmp_path: Path,
) -> None:
    """A planted link is reported unopened, so its contents reach no report."""
    okf = _bundle(tmp_path)
    secret = tmp_path / "secret.txt"
    secret.write_text("TOPSECRET: [unclosed\n", encoding="utf-8")
    (okf / "attestations").mkdir()
    (okf / "attestations" / "leak.yaml").symlink_to(secret)

    records, problems = load_attestations(okf)

    assert records == [] and "symlink" in problems[0].message
    assert "TOPSECRET" not in problems[0].message


def test_attest_keeps_one_file_for_a_branch_across_days(tmp_path: Path) -> None:
    """The branch's later records go to the file it started, not a new dated one."""
    okf = _bundle(tmp_path)
    first = attestation_path(okf, "n", date(2026, 10, 12))
    first.parent.mkdir()
    first.write_text(PASS, encoding="utf-8")

    assert attestation_path(okf, "n", date(2026, 10, 13)) == first


def test_a_non_yaml_file_under_the_attestation_folder_is_still_a_source_change(
    repository: Path,
) -> None:
    """Only a YAML file there is an attestation; any other file there is not exempt."""
    base = _commit(repository)
    stray = repository / "okf/attestations/notes.txt"
    stray.parent.mkdir()
    stray.write_text("x\n", encoding="utf-8")

    report = check_impact(repository / "okf", base=base, workspace_root=repository)

    assert "okf/attestations/notes.txt" in report.unmapped_paths


def test_a_symlinked_attestation_folder_is_not_listed_or_read(tmp_path: Path) -> None:
    """A link in place of the folder is reported once; nothing behind it is opened."""
    okf = _bundle(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "x.yaml").write_text(PASS, encoding="utf-8")
    (okf / "attestations").symlink_to(outside)

    records, problems = load_attestations(okf)

    assert records == [] and "symlink" in problems[0].message


def test_a_reread_record_cannot_carry_the_dependency_only_prefix(
    tmp_path: Path,
) -> None:
    """The prefix marks a record that read nothing; a re-read may not borrow it."""
    okf = _bundle(tmp_path)
    prefixed = PASS.replace("Read the passage", "Dependency-only: Read the passage")
    _attest(okf, prefixed)

    records, problems = load_attestations(okf)
    result = runner.invoke(
        app,
        ["attest", str(tmp_path / NOTE), "--by", "b", "--name", "n"]
        + ["--method", "Dependency-only: searched", "--okf", str(okf)],
    )

    assert records == [] and "does not start" in problems[0].message
    assert result.exit_code == 2


def test_attest_stamps_an_index_note_and_strips_the_method(tmp_path: Path) -> None:
    """The graph applies records to index notes, so the helper must accept one; a
    padded method is judged as the validator judges it."""
    okf = _bundle(tmp_path)
    index = okf / "architectures" / "index.md"
    index.write_text(
        "---\ntype: index\ntitle: Architectures\ndescription: The notes.\n---\n# A\n",
        encoding="utf-8",
    )
    args = ["attest", str(index), "--by", "b", "--name", "n", "--okf", str(okf)]

    stamped = runner.invoke(app, [*args, "--method", "read it"])
    padded = runner.invoke(app, [*args, "--method", "  Dependency-only: searched"])

    assert stamped.exit_code == 0, stamped.output
    assert padded.exit_code == 2
