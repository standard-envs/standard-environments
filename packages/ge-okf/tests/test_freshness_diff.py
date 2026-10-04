"""Freshness ratchet uses one clock and actual merge-base source history."""

import json
import os
import subprocess
from pathlib import Path

from typer.testing import CliRunner

from ge_okf.cli import app
from ge_okf.freshness_diff import compare_freshness


def commit(root: Path, date: str) -> str:
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-qm",
            "snapshot",
        ],
        cwd=root,
        check=True,
        env={**os.environ, "GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date},
    )
    return subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=root, text=True
    ).strip()


def repository(root: Path) -> Path:
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=root, check=True)
    (root / "okf").mkdir()
    (root / "service.py").write_text("before")
    doc = root / "okf/service.md"
    doc.write_text(
        "---\ntype: architecture\ntitle: Service\n"
        "description: Service boundary.\nresource: service.py\n"
        "timestamp: 2026-01-02T00:00:00Z\nstale_after: 2026-12-31\n---\n# Service\n"
    )
    return doc


def test_unchanged_warnings_are_visible_but_do_not_fail(tmp_path: Path) -> None:
    repository(tmp_path)
    base = commit(tmp_path, "2026-02-01T00:00:00Z")
    report = compare_freshness(
        tmp_path / "okf",
        base=base,
        workspace_root=tmp_path,
        as_of="2026-12-25T00:00:00Z",
    )
    assert report.is_current
    assert report.current.drift_count == report.baseline.drift_count == 1
    assert (
        report.current.expiring_soon_count == report.baseline.expiring_soon_count == 1
    )
    assert report.current.reference_time == report.baseline.reference_time
    assert not report.introduced


def test_new_source_drift_fails_using_revision_specific_history(tmp_path: Path) -> None:
    repository(tmp_path)
    base = commit(tmp_path, "2026-01-01T00:00:00Z")
    (tmp_path / "service.py").write_text("after")
    commit(tmp_path, "2026-02-01T00:00:00Z")
    report = compare_freshness(
        tmp_path / "okf",
        base=base,
        workspace_root=tmp_path,
        as_of="2026-02-02T00:00:00Z",
    )
    assert not report.is_current
    assert report.baseline.drift_count == 0
    assert [item.reason.value for item in report.introduced] == [
        "SOURCE_CODE_DRIFT_MTIME"
    ]
    assert report.introduced[0].details["resource"] == "service.py"


def test_resolved_warning_is_reported(tmp_path: Path) -> None:
    doc = repository(tmp_path)
    base = commit(tmp_path, "2026-02-01T00:00:00Z")
    doc.write_text(doc.read_text().replace("2026-01-02", "2026-02-02"))
    report = compare_freshness(
        tmp_path / "okf",
        base=base,
        workspace_root=tmp_path,
        as_of="2026-02-03T00:00:00Z",
    )
    assert report.is_current
    assert [item.reason.value for item in report.resolved] == [
        "SOURCE_CODE_DRIFT_MTIME"
    ]


def test_a_date_that_passes_does_not_fail_an_unrelated_push(tmp_path: Path) -> None:
    """An expired note is reported as existing, and fails only a strict run."""
    repository(tmp_path)
    base = commit(tmp_path, "2026-01-01T00:00:00Z")
    report = compare_freshness(
        tmp_path / "okf",
        base=base,
        workspace_root=tmp_path,
        as_of="2027-01-02T00:00:00Z",
    )
    assert report.is_current
    assert not report.introduced
    assert report.current.stale_count == 1
    strict = compare_freshness(
        tmp_path / "okf",
        base=base,
        strict=True,
        workspace_root=tmp_path,
        as_of="2027-01-02T00:00:00Z",
    )
    assert not strict.is_current


def test_a_note_added_already_expired_still_fails(tmp_path: Path) -> None:
    """A date that was past when the note arrived is the push's own finding."""
    doc = repository(tmp_path)
    base = commit(tmp_path, "2026-01-01T00:00:00Z")
    late = doc.with_name("late.md")
    late.write_text(
        doc.read_text()
        .replace("title: Service", "title: Late")
        .replace("stale_after: 2026-12-31", "stale_after: 2026-01-15")
    )
    report = compare_freshness(
        tmp_path / "okf",
        base=base,
        workspace_root=tmp_path,
        as_of="2026-02-03T00:00:00Z",
    )
    assert not report.is_current
    assert "HARD_EXPIRED" in {item.reason for item in report.introduced}


def test_existing_errors_still_fail(tmp_path: Path) -> None:
    """A broken reference that predates the push still fails it."""
    doc = repository(tmp_path)
    doc.write_text(doc.read_text().replace("resource: service.py", "resource: gone.py"))
    base = commit(tmp_path, "2026-01-01T00:00:00Z")
    report = compare_freshness(
        tmp_path / "okf",
        base=base,
        workspace_root=tmp_path,
        as_of="2026-02-03T00:00:00Z",
    )
    assert not report.is_current
    assert not report.introduced
    assert report.current.summary_by_severity["ERROR"]


def test_companion_symlink_is_not_materialized_in_snapshot(tmp_path: Path) -> None:
    doc = repository(tmp_path)
    doc.write_text(
        doc.read_text().replace("resource: service.py", "resource: .notes/private.md")
    )
    (tmp_path / ".notes").symlink_to("/does/not/exist")
    base = commit(tmp_path, "2026-01-01T00:00:00Z")
    report = compare_freshness(
        tmp_path / "okf",
        base=base,
        workspace_root=tmp_path,
        as_of="2026-02-03T00:00:00Z",
        external_roots=[".notes"],
    )
    assert report.is_current
    assert report.baseline.summary_by_severity["ERROR"] == 0


def test_cli_keeps_json_and_writes_summary_even_on_failure(tmp_path: Path) -> None:
    repository(tmp_path)
    base = commit(tmp_path, "2026-01-01T00:00:00Z")
    (tmp_path / "service.py").write_text("after")
    commit(tmp_path, "2026-02-01T00:00:00Z")
    summary = tmp_path / "summary.md"
    result = CliRunner().invoke(
        app,
        [
            "freshness",
            str(tmp_path / "okf"),
            "--base",
            base,
            "--as-of",
            "2026-02-03T00:00:00Z",
            "--no-strict",
            "--json",
            "--summary-file",
            str(summary),
        ],
    )
    assert result.exit_code == 1, result.output
    data = json.loads(result.stdout)
    assert data["introduced"][0]["concept_id"] == "okf/service.md"
    assert "SOURCE_CODE_DRIFT_MTIME" in summary.read_text()


def test_new_upstream_is_not_hidden_by_an_existing_warning(tmp_path: Path) -> None:
    doc = repository(tmp_path)
    (tmp_path / "other.py").write_text("other")
    base = commit(tmp_path, "2026-02-01T00:00:00Z")
    doc.write_text(
        doc.read_text().replace("resource: service.py", "resource: other.py")
    )
    report = compare_freshness(
        tmp_path / "okf",
        base=base,
        workspace_root=tmp_path,
        as_of="2026-02-03T00:00:00Z",
    )
    assert not report.is_current
    assert report.introduced[0].details["resource"] == "other.py"
    assert report.resolved[0].details["resource"] == "service.py"


def test_comparison_uses_merge_base_when_target_branch_advances(tmp_path: Path) -> None:
    repository(tmp_path)
    base = commit(tmp_path, "2026-01-01T00:00:00Z")
    subprocess.run(["git", "checkout", "-qb", "feature"], cwd=tmp_path, check=True)
    (tmp_path / "service.py").write_text("feature")
    commit(tmp_path, "2026-02-01T00:00:00Z")
    subprocess.run(["git", "checkout", "-q", "main"], cwd=tmp_path, check=True)
    (tmp_path / "service.py").write_text("main")
    commit(tmp_path, "2026-02-02T00:00:00Z")
    subprocess.run(["git", "checkout", "-q", "feature"], cwd=tmp_path, check=True)
    report = compare_freshness(
        tmp_path / "okf",
        base="main",
        workspace_root=tmp_path,
        as_of="2026-02-03T00:00:00Z",
    )
    assert report.merge_base == base
    assert not report.is_current
    assert report.baseline.drift_count == 0


def test_cli_rejects_invalid_comparison_base_and_summary_without_base(
    tmp_path: Path,
) -> None:
    repository(tmp_path)
    commit(tmp_path, "2026-01-01T00:00:00Z")
    runner = CliRunner()
    result = runner.invoke(
        app, ["freshness", str(tmp_path / "okf"), "--base", "missing"]
    )
    assert result.exit_code == 2
    assert "merge base" in result.output
    result = runner.invoke(
        app,
        [
            "freshness",
            str(tmp_path / "okf"),
            "--summary-file",
            str(tmp_path / "summary.md"),
        ],
    )
    assert result.exit_code == 2
    assert "--summary-file requires --base" in result.output


def test_cli_comparison_honors_strictness_for_existing_warnings(tmp_path: Path) -> None:
    repository(tmp_path)
    base = commit(tmp_path, "2026-02-01T00:00:00Z")
    for strict_flag, expected_exit in [("--strict", 1), ("--no-strict", 0)]:
        result = CliRunner().invoke(
            app,
            [
                "freshness",
                str(tmp_path / "okf"),
                "--base",
                base,
                "--as-of",
                "2026-12-25T00:00:00Z",
                strict_flag,
                "--json",
            ],
        )
        assert result.exit_code == expected_exit, result.output
        data = json.loads(result.stdout)
        assert data["introduced"] == []
        assert data["is_current"] == (strict_flag == "--no-strict")
        comparison = compare_freshness(
            tmp_path / "okf",
            base=base,
            strict=(strict_flag == "--strict"),
            as_of="2026-12-25T00:00:00Z",
        )
        assert comparison.current.strict == comparison.baseline.strict
        assert comparison.current.strict == (strict_flag == "--strict")
