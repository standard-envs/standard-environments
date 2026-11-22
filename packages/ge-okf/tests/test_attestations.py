"""Per-PR attestation files: loading, impact, trust tier, clock and validation."""

from __future__ import annotations

import subprocess
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

import ge_okf.attestations as attestations
import ge_okf.cli as cli
from ge_okf.attestations import attestation_path, load_attestations, parse_records
from ge_okf.cli import app
from ge_okf.graph import KnowledgeGraphBuilder, build_knowledge_graph
from ge_okf.impact import check_impact
from ge_okf.validator import validate_directory

runner = CliRunner()
NOTE = "okf/architectures/service.md"

PASS = """- note: okf/architectures/service.md
  by: claude/a
  at: "2026-10-12T10:00:00Z"
  kind: reread
  status: pass
  method: "Read the passage against service.py."
"""
RETRACTABLE = """- note: "okf/architectures/service.md"
  by: "codex/a"
  at: "2026-10-12T10:00:00Z"
  kind: reread
  status: pass
  method: "Read the service note."
"""
DEPENDENCY = """- note: okf/architectures/service.md
  by: claude/b
  at: "2026-10-12T11:00:00Z"
  kind: dependency-only
  status: unknown
  method: "Dependency-only: searched for upload, not read."
"""


def _bundle(root: Path, front: str = "") -> Path:
    """A one-note bundle under *root*/okf; returns the okf folder."""
    note = root / NOTE
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text(
        "---\ntype: architecture\ntitle: Service\ndescription: Governs the service.\n"
        f"status: stable\n{front}---\n# Service\n",
        encoding="utf-8",
    )
    return root / "okf"


def _attest(okf: Path, text: str, name: str = "2026-10-12-pr.yaml") -> Path:
    """Write an attestation file into the bundle."""
    path = okf / "attestations" / name
    path.parent.mkdir(exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _tier(okf: Path) -> str:
    """The graph's trust tier for the bundle's note."""
    graph = build_knowledge_graph(okf, workspace_root=okf.parent)
    node = next(n for n in graph.nodes if n.id == NOTE)
    return str(getattr(node.trust_tier, "value", node.trust_tier))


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


def _commit(root: Path) -> str:
    """Commit everything and return the commit."""
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@e.invalid",
            "commit",
            "-qm",
            "c",
        ],
        cwd=root,
        check=True,
    )
    return subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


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


def test_attest_retracts_one_reread_and_a_later_correction_reconfirms(
    tmp_path: Path,
) -> None:
    """Retraction withdraws one identified stamp and a later pass can restore it."""
    okf = _bundle(tmp_path)
    note = tmp_path / NOTE
    args = ["attest", str(note), "--name", "a", "--okf", str(okf)]

    first = runner.invoke(
        app, [*args, "--by", "codex/a", "--method", "Read the service note."]
    )
    assert first.exit_code == 0, first.output
    [original] = load_attestations(okf)[0]
    retract_at = attestations.format_timestamp(original.at)
    retraction = runner.invoke(
        app,
        [
            *args,
            "--by",
            "codex/a",
            "--method",
            "The earlier read missed the implementation's second pass.",
            "--status",
            "unknown",
            "--retract-at",
            retract_at,
        ],
    )
    assert retraction.exit_code == 0, retraction.output
    records, problems = load_attestations(okf)
    assert problems == []
    assert len(records) == 1
    assert (records[0].by, records[0].status) == ("codex/a", "unknown")
    assert records[0].method == "Read the service note."
    assert records[0].at == original.at
    assert records[0].details == (
        "Retraction: The earlier read missed the implementation's second pass."
    )
    assert _tier(okf) == "unverified"

    corrected = runner.invoke(
        app,
        [*args, "--by", "codex/a", "--method", "Read the corrected second pass."],
    )
    assert corrected.exit_code == 0, corrected.output
    assert _tier(okf) == "machine_confirmed"


def test_attest_retraction_preserves_another_confirming_record(
    tmp_path: Path,
) -> None:
    """Retracting one author's stamp leaves another author's pass effective."""
    okf = _bundle(tmp_path)
    note = tmp_path / NOTE
    args = ["attest", str(note), "--name", "a", "--okf", str(okf)]
    first = runner.invoke(app, [*args, "--by", "codex/a", "--method", "Read the note."])
    assert first.exit_code == 0, first.output
    [original] = load_attestations(okf)[0]
    second = runner.invoke(
        app, [*args, "--by", "codex/b", "--method", "Verify the same note."]
    )
    assert second.exit_code == 0, second.output

    retraction = runner.invoke(
        app,
        [
            *args,
            "--by",
            "codex/a",
            "--method",
            "The earlier read missed a second pass.",
            "--status",
            "unknown",
            "--retract-at",
            attestations.format_timestamp(original.at),
        ],
    )

    assert retraction.exit_code == 0, retraction.output
    records, problems = load_attestations(okf)
    assert problems == []
    assert [(record.by, record.status) for record in records] == [
        ("codex/a", "unknown"),
        ("codex/b", "pass"),
    ]
    assert _tier(okf) == "machine_confirmed"


def test_attest_writes_distinct_fractional_timestamps_within_one_second(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Sequential rereads preserve enough time precision to retract one later."""
    okf = _bundle(tmp_path)
    note = tmp_path / NOTE
    samples = iter(
        [
            datetime(2026, 10, 12, 10, 0, 0, 123456, tzinfo=UTC),
            datetime(2026, 10, 12, 10, 0, 0, 654321, tzinfo=UTC),
        ]
    )

    class FixedDateTime(datetime):
        """Return fixed instants for this test's CLI writes."""

        @classmethod
        def now(cls, tz=None) -> datetime:
            """Return the next configured instant."""
            return next(samples)

    monkeypatch.setattr(cli, "datetime", FixedDateTime)
    args = [
        "attest",
        str(note),
        "--by",
        "codex/a",
        "--name",
        "a",
        "--okf",
        str(okf),
    ]

    first = runner.invoke(app, [*args, "--method", "Read the note."])
    second = runner.invoke(app, [*args, "--method", "Check the tests."])

    assert first.exit_code == 0, first.output
    assert second.exit_code == 0, second.output
    records, problems = load_attestations(okf)
    assert problems == []
    assert [record.at.microsecond for record in records] == [123456, 654321]


@pytest.mark.parametrize("details", [" review notes", "review notes\n"])
def test_attest_retraction_accepts_cli_created_details_whitespace(
    tmp_path: Path,
    details: str,
) -> None:
    """CLI-created details with surrounding whitespace remain retractable."""
    okf = _bundle(tmp_path)
    note = tmp_path / NOTE
    args = ["attest", str(note), "--name", "a", "--okf", str(okf)]
    stamped = runner.invoke(
        app,
        [
            *args,
            "--by",
            "codex/a",
            "--method",
            "Read the service note.",
            "--details",
            details,
        ],
    )
    assert stamped.exit_code == 0, stamped.output
    [original] = load_attestations(okf)[0]
    source = attestation_path(okf, "a")
    assert "details: " in source.read_text(encoding="utf-8")

    retraction = runner.invoke(
        app,
        [
            *args,
            "--by",
            "codex/a",
            "--method",
            "The earlier read was incomplete.",
            "--status",
            "unknown",
            "--retract-at",
            attestations.format_timestamp(original.at),
        ],
    )

    assert retraction.exit_code == 0, retraction.output
    records, problems = load_attestations(okf)
    assert problems == []
    assert len(records) == 1
    assert records[0].details == (
        f"{details}\nRetraction: The earlier read was incomplete."
    )


def test_attest_retraction_preserves_fractional_timestamps(tmp_path: Path) -> None:
    """Retraction keeps timestamp precision on every valid reread record."""
    okf = _bundle(tmp_path)
    note = tmp_path / NOTE
    source = attestation_path(okf, "a")
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text(
        """- note: "okf/architectures/service.md"
  by: "codex/a"
  at: "2026-10-12T10:00:00.123456Z"
  kind: reread
  status: pass
  method: "Read the service note."
- note: "okf/architectures/service.md"
  by: "codex/a"
  at: "2026-10-12T10:00:00.654321Z"
  kind: reread
  status: pass
  method: "Verify the service note."
""",
        encoding="utf-8",
    )

    retraction = runner.invoke(
        app,
        [
            "attest",
            str(note),
            "--name",
            "a",
            "--okf",
            str(okf),
            "--by",
            "codex/a",
            "--method",
            "The first review was incomplete.",
            "--status",
            "unknown",
            "--retract-at",
            "2026-10-12T10:00:00.123456Z",
        ],
    )

    assert retraction.exit_code == 0, retraction.output
    held = source.read_text(encoding="utf-8")
    assert 'at: "2026-10-12T10:00:00.123456Z"' in held
    assert 'at: "2026-10-12T10:00:00.654321Z"' in held
    records, problems = load_attestations(okf)
    assert problems == []
    assert [(record.at.microsecond, record.status) for record in records] == [
        (123456, "unknown"),
        (654321, "pass"),
    ]


@pytest.mark.parametrize(
    "timestamp,expected",
    [
        ("2026-10-12", "2026-10-12T00:00:00Z"),
        ("2026-10-12T10:00:00", "2026-10-12T10:00:00Z"),
    ],
)
def test_attest_retracts_a_date_or_timezone_free_timestamp(
    tmp_path: Path, timestamp: str, expected: str
) -> None:
    """Retraction accepts the same date and timezone-free values as stored rows."""
    okf = _bundle(tmp_path)
    note = tmp_path / NOTE
    source = _attest(
        okf,
        RETRACTABLE.replace('"2026-10-12T10:00:00Z"', f'"{timestamp}"'),
        attestation_path(okf, "a").name,
    )

    retraction = runner.invoke(
        app,
        [
            "attest",
            str(note),
            "--name",
            "a",
            "--okf",
            str(okf),
            "--by",
            "codex/a",
            "--method",
            "The earlier review was incomplete.",
            "--status",
            "unknown",
            "--retract-at",
            timestamp,
        ],
    )

    assert retraction.exit_code == 0, retraction.output
    assert f'at: "{expected}"' in source.read_text(encoding="utf-8")
    records, problems = load_attestations(okf)
    assert problems == []
    assert len(records) == 1
    assert (records[0].status, records[0].at.isoformat()) == (
        "unknown",
        expected.replace("Z", "+00:00"),
    )


def test_attest_retraction_refuses_to_drop_unmodeled_yaml(tmp_path: Path) -> None:
    """Retraction refuses comments or fields that its record renderer would drop."""
    okf = _bundle(tmp_path)
    note = tmp_path / NOTE
    source = _attest(
        okf,
        "# Keep this hand-written note.\n"
        + RETRACTABLE.replace(
            '  method: "Read the service note."',
            '  method: "Read the service note."\n  source: "manual"',
        ),
        attestation_path(okf, "a").name,
    )
    original = source.read_text(encoding="utf-8")

    retraction = runner.invoke(
        app,
        [
            "attest",
            str(note),
            "--name",
            "a",
            "--okf",
            str(okf),
            "--by",
            "codex/a",
            "--method",
            "The earlier review was incomplete.",
            "--status",
            "unknown",
            "--retract-at",
            "2026-10-12T10:00:00Z",
        ],
    )

    assert retraction.exit_code == 2, retraction.output
    assert source.read_text(encoding="utf-8") == original


def test_attest_retraction_refuses_a_tagged_timestamp_with_a_comment(
    tmp_path: Path,
) -> None:
    """A tagged multiline timestamp cannot hide its comment from the rewrite guard."""
    okf = _bundle(tmp_path)
    note = tmp_path / NOTE
    source = _attest(
        okf,
        RETRACTABLE.replace(
            'at: "2026-10-12T10:00:00Z"',
            'at: !!str # timestamp from audit log\n    "2026-10-12T10:00:00Z"',
        ),
        attestation_path(okf, "a").name,
    )
    original = source.read_text(encoding="utf-8")

    retraction = runner.invoke(
        app,
        [
            "attest",
            str(note),
            "--name",
            "a",
            "--okf",
            str(okf),
            "--by",
            "codex/a",
            "--method",
            "The earlier review was incomplete.",
            "--status",
            "unknown",
            "--retract-at",
            "2026-10-12T10:00:00Z",
        ],
    )

    assert retraction.exit_code == 2, retraction.output
    assert source.read_text(encoding="utf-8") == original


@pytest.mark.parametrize(
    "record_text,by,retract_at",
    [
        (RETRACTABLE, "codex/a", "2026-10-13T10:00:00Z"),
        (RETRACTABLE + RETRACTABLE, "codex/a", "2026-10-12T10:00:00Z"),
        (
            RETRACTABLE.replace('by: "codex/a"', 'by: "codex/b"'),
            "codex/a",
            "2026-10-12T10:00:00Z",
        ),
        (
            RETRACTABLE.replace("status: pass", "status: unknown"),
            "codex/a",
            "2026-10-12T10:00:00Z",
        ),
        ("not: [valid", "codex/a", "2026-10-12T10:00:00Z"),
    ],
    ids=("missing", "ambiguous", "wrong-author", "already-unknown", "invalid-file"),
)
def test_attest_refuses_retraction_targets_without_changing_file(
    tmp_path: Path, record_text: str, by: str, retract_at: str
) -> None:
    """Missing or unsafe retraction targets leave their source file unchanged."""
    okf = _bundle(tmp_path)
    note = tmp_path / NOTE
    source = _attest(okf, record_text, attestation_path(okf, "a").name)
    original = source.read_text(encoding="utf-8")

    retraction = runner.invoke(
        app,
        [
            "attest",
            str(note),
            "--name",
            "a",
            "--okf",
            str(okf),
            "--by",
            by,
            "--method",
            "The earlier review was incomplete.",
            "--status",
            "unknown",
            "--retract-at",
            retract_at,
        ],
    )

    assert retraction.exit_code == 2, retraction.output
    assert source.read_text(encoding="utf-8") == original


def test_attest_refuses_a_partial_multi_note_retraction(tmp_path: Path) -> None:
    """A failed target leaves earlier records in a multi-note request untouched."""
    okf = _bundle(tmp_path)
    first_note = tmp_path / NOTE
    second_note = tmp_path / "okf/architectures/other.md"
    second_note.write_text(
        "---\ntype: architecture\ntitle: Other\ndescription: Another note.\n"
        "status: stable\n---\n# Other\n",
        encoding="utf-8",
    )
    source = _attest(okf, RETRACTABLE, attestation_path(okf, "a").name)
    original = source.read_text(encoding="utf-8")

    retraction = runner.invoke(
        app,
        [
            "attest",
            str(first_note),
            str(second_note),
            "--name",
            "a",
            "--okf",
            str(okf),
            "--by",
            "codex/a",
            "--method",
            "The earlier review was incomplete.",
            "--status",
            "unknown",
            "--retract-at",
            "2026-10-12T10:00:00Z",
        ],
    )

    assert retraction.exit_code == 2, retraction.output
    assert source.read_text(encoding="utf-8") == original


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
