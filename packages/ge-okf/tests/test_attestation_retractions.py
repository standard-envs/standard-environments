"""CLI and record-domain tests for exact OKF attestation retractions."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from threading import Event, Thread

import pytest
from rich.console import Console

import ge_okf.attestations as attestations
import ge_okf.cli as cli
from ge_okf.attestations import attestation_path, load_attestations, parse_records
from ge_okf.cli import app

from .attestation_test_support import NOTE, RETRACTABLE, _attest, _bundle, _tier, runner


def test_attest_names_a_missing_note_with_bracket_tags_literally(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A note path holding bracket tags is reported as written, not styled."""
    # The error prints the note and bundle paths; a long temp root would wrap
    # the sentence at the module console's 80 columns, so widen it for this test.
    monkeypatch.setattr(cli, "err_console", Console(stderr=True, width=400))
    okf = _bundle(tmp_path)
    missing = tmp_path / "[b]ghost[/b].md"

    result = runner.invoke(
        app,
        [
            "attest",
            str(missing),
            "--name",
            "a",
            "--okf",
            str(okf),
            "--by",
            "codex/a",
            "--method",
            "Read the note.",
        ],
    )

    assert result.exit_code != 0
    assert "[b]ghost[/b].md is not a note" in result.output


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
    "selector_args",
    [
        ["--status", "unknown"],
        ["--status", "unknown", "--retract-at", "not-a-timestamp"],
    ],
    ids=("missing", "malformed"),
)
def test_attest_refuses_bad_retraction_selectors_without_changing_file(
    tmp_path: Path, selector_args: list[str]
) -> None:
    """Missing and malformed selectors refuse without changing the source file."""
    okf = _bundle(tmp_path)
    source = _attest(okf, RETRACTABLE, attestation_path(okf, "a").name)
    original = source.read_bytes()

    result = runner.invoke(
        app,
        [
            "attest",
            str(tmp_path / NOTE),
            "--name",
            "a",
            "--okf",
            str(okf),
            "--by",
            "codex/a",
            "--method",
            "The earlier review was incomplete.",
            *selector_args,
        ],
    )

    assert result.exit_code == 2, result.output
    assert source.read_bytes() == original


def test_retract_records_owns_canonical_record_updates() -> None:
    """Attestation-domain retraction validates and updates canonical records."""
    retract_at = attestations.parse_timestamp("2026-10-12T10:00:00Z")
    assert retract_at is not None

    updated, problem = attestations.retract_records(
        RETRACTABLE,
        "okf/attestations/a.yaml",
        [NOTE],
        "codex/a",
        retract_at,
        "2026-10-12T10:00:00Z",
        "The earlier review was incomplete.",
        None,
    )

    assert problem is None
    assert updated is not None
    records, problems = parse_records(updated, "okf/attestations/a.yaml")
    assert problems == []
    assert len(records) == 1
    assert records[0].status == "unknown"


def test_attest_refuses_invalid_utf8_when_retracting(tmp_path: Path) -> None:
    """A non-UTF-8 source gets a controlled refusal and remains unchanged."""
    okf = _bundle(tmp_path)
    source = _attest(okf, "", attestation_path(okf, "a").name)
    source.write_bytes(b"\xff\xfe")

    result = runner.invoke(
        app,
        [
            "attest",
            str(tmp_path / NOTE),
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

    assert result.exit_code == 2, result.output
    assert "cannot read" in result.output.lower()
    assert source.read_bytes() == b"\xff\xfe"


def test_attest_retracts_all_notes_stamped_in_one_command(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """One timestamp identifies every note stamped by the same invocation."""
    okf = _bundle(tmp_path)
    second_note = tmp_path / "okf/architectures/other.md"
    second_note.write_text(
        "---\ntype: architecture\ntitle: Other\ndescription: Another note.\n"
        "status: stable\n---\n# Other\n",
        encoding="utf-8",
    )
    samples = iter(
        [
            datetime(2026, 10, 12, 10, 0, 0, 123456, tzinfo=UTC),
            datetime(2026, 10, 12, 10, 0, 0, 654321, tzinfo=UTC),
        ]
    )

    class FixedDateTime(datetime):
        """Return distinct fixed instants for sequential CLI clock reads."""

        @classmethod
        def now(cls, tz=None) -> datetime:
            """Return the next configured instant."""
            return next(samples)

    monkeypatch.setattr(cli, "datetime", FixedDateTime)
    args = [
        "attest",
        str(tmp_path / NOTE),
        str(second_note),
        "--by",
        "codex/batch",
        "--method",
        "Read both service notes.",
        "--name",
        "batch",
        "--okf",
        str(okf),
    ]

    stamped = runner.invoke(app, args)
    assert stamped.exit_code == 0, stamped.output
    records, problems = load_attestations(okf)
    assert problems == []
    assert len(records) == 2
    assert records[0].at == records[1].at

    retracted = runner.invoke(
        app,
        [
            *args[:3],
            "--by",
            "codex/batch",
            "--method",
            "The batch review was incomplete.",
            "--status",
            "unknown",
            "--retract-at",
            attestations.format_timestamp(records[0].at),
            "--name",
            "batch",
            "--okf",
            str(okf),
        ],
    )

    assert retracted.exit_code == 0, retracted.output
    records, problems = load_attestations(okf)
    assert problems == []
    assert [record.status for record in records] == ["unknown", "unknown"]


def test_concurrent_attestation_append_waits_for_retraction_write(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A concurrent append waits and survives a retraction's read-modify-write."""
    okf = _bundle(tmp_path)
    _attest(okf, RETRACTABLE, attestation_path(okf, "a").name)
    note = tmp_path / NOTE
    worker_started = Event()
    worker_write_reached = Event()
    workers: list[Thread] = []
    append_crossed_retraction = []
    worker_errors: list[Exception] = []
    real_write = cli._write_output

    def concurrent_append() -> None:
        """Append another record from a concurrent CLI invocation."""
        worker_started.set()
        try:
            cli.attest_cmd(
                [note],
                by="codex/concurrent",
                method="Concurrent verification.",
                dependency_only=False,
                status="pass",
                retract_at=None,
                details=None,
                name="a",
                path=okf,
            )
        except Exception as exc:
            worker_errors.append(exc)

    def interleaved_write(path: Path, text: str) -> None:
        """Start the append before the retraction replaces its source file."""
        if "status: unknown" in text and not worker_started.is_set():
            worker = Thread(target=concurrent_append)
            workers.append(worker)
            worker.start()
            assert worker_started.wait(timeout=2)
            append_crossed_retraction.append(worker_write_reached.wait(timeout=1))
            real_write(path, text)
            return
        if worker_started.is_set():
            worker_write_reached.set()
        real_write(path, text)

    monkeypatch.setattr(cli, "_write_output", interleaved_write)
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

    for worker in workers:
        worker.join(timeout=2)
        assert not worker.is_alive()
    records, problems = load_attestations(okf)
    assert retraction.exit_code == 0, retraction.output
    assert append_crossed_retraction == [False]
    assert worker_errors == []
    assert problems == []
    assert [(record.by, record.status) for record in records] == [
        ("codex/a", "unknown"),
        ("codex/concurrent", "pass"),
    ]
