"""Unit tests for ge-okf CLI commands and options."""

import json
import re
import textwrap
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

from rich.console import Console
from typer.testing import CliRunner

from ge_cli.main import app as ge_app
from ge_okf import cli as cli_module
from ge_okf.cli import app
from ge_okf.graph import graph_export_formats
from ge_okf.models import (
    FreshnessReport,
    StalenessItem,
    StalenessReason,
    ValidationErrorItem,
    ValidationReport,
)

runner = CliRunner()


def test_cli_validate_success(sample_populated_kb: Path):
    result = runner.invoke(app, ["validate", str(sample_populated_kb), "--no-strict"])
    assert result.exit_code == 0


def test_cli_validate_v02_profile_accepts_minimal_concept(tmp_path: Path):
    okf_dir = tmp_path / "okf"
    okf_dir.mkdir()
    (okf_dir / "minimal.md").write_text(
        "---\ntype: Custom Type\n---\n\nSee [future](missing.md).\n",
        encoding="utf-8",
    )
    result = runner.invoke(
        app,
        ["validate", str(okf_dir), "--profile", "okf-v0.2", "--strict"],
    )
    assert result.exit_code == 0
    assert "okf-v0.2" in result.stdout
    assert "PASSED" in result.stdout


def test_cli_validate_failure(temp_okf_workspace: Path):
    bad_file = temp_okf_workspace / "architectures" / "bad.md"
    bad_file.write_text("---\ntitle: Missing Type\n---\n# Bad", encoding="utf-8")

    result = runner.invoke(app, ["validate", str(temp_okf_workspace)])
    assert result.exit_code == 1


def test_cli_validate_table_prints_markup_in_findings_literally(
    tmp_path: Path, monkeypatch
):
    """A finding whose text looks like Rich markup prints it as written."""
    report = ValidationReport(
        file_count=1,
        errors=[
            ValidationErrorItem(
                rule_id="LNK-007",
                message="[bold red]X[/bold red]",
                file_path="[b]f[/b].md",
                line=3,
            )
        ],
    )
    monkeypatch.setattr(
        cli_module, "validate_directory", lambda *args, **kwargs: report
    )

    result = runner.invoke(app, ["validate", str(tmp_path)])

    assert "[bold red]X[/bold red]" in result.output
    assert "[b]f[/b].md" in result.output


def test_cli_validate_table_drops_terminal_controls_from_findings(
    tmp_path: Path, monkeypatch
):
    """A finding carrying an ESC sequence reaches the terminal without the ESC."""
    report = ValidationReport(
        file_count=1,
        errors=[
            ValidationErrorItem(
                rule_id="LNK-007",
                message="clear\x1b[2Jme",
                file_path="spoof\x1b]0;title\x07.md",
                line=3,
            )
        ],
    )
    monkeypatch.setattr(
        cli_module, "validate_directory", lambda *args, **kwargs: report
    )

    result = runner.invoke(app, ["validate", str(tmp_path)])

    assert "\x1b" not in result.output
    assert "clear" in result.output


def test_cli_freshness_table_prints_markup_in_findings_literally(
    tmp_path: Path, monkeypatch
):
    """A freshness finding whose text looks like Rich markup prints it as written."""
    item = StalenessItem(
        rule_id="FRS-001",
        concept_id="[i]c[/i].md",
        concept_title="C",
        reason=StalenessReason.HARD_EXPIRED,
        message="[b]X[/b]",
    )
    report = FreshnessReport(
        evaluated_at=datetime(2026, 12, 1, tzinfo=UTC),
        reference_time="2026-12-01T00:00:00Z",
        total_concepts_evaluated=1,
        items=[item],
    )
    monkeypatch.setattr(cli_module, "check_freshness", lambda *args, **kwargs: report)

    result = runner.invoke(app, ["freshness", str(tmp_path)])

    assert "[b]X[/b]" in result.output
    assert "[i]c[/i].md" in result.output


def test_cli_graph_errors_print_markup_in_the_values_literally(tmp_path: Path):
    """A graph format or path holding bracket tags prints as written."""
    unknown = runner.invoke(app, ["graph", str(tmp_path), "--format", "[b]x[/b]"])
    absent = runner.invoke(app, ["graph", str(tmp_path / "[bold]gone[/bold]")])

    assert "'[b]x[/b]'" in unknown.output
    # Rich folds a long path at 80 columns, so compare without whitespace.
    assert "[bold]gone[/bold]" in "".join(absent.output.split())


def test_cli_report_error_prints_markup_in_the_path_literally(tmp_path: Path):
    """A report path holding bracket tags prints as written."""
    result = runner.invoke(app, ["report", str(tmp_path / "[i]gone[/i]")])

    # Rich folds a long path at 80 columns, so compare without whitespace.
    assert "[i]gone[/i]" in "".join(result.output.split())


def test_cli_graph_success_prints_the_output_path_literally(
    sample_populated_kb: Path, tmp_path: Path, monkeypatch
):
    """The graph artifact table prints an output dir with bracket tags as written."""
    # A wide console keeps the table from folding the path across rows.
    monkeypatch.setattr(cli_module, "console", Console(width=400))

    result = runner.invoke(
        app,
        [
            "graph",
            str(sample_populated_kb),
            "-o",
            str(tmp_path / "[b]out[/b]"),
            "--format",
            "json",
        ],
    )

    assert result.exit_code == 0
    assert "[b]out[/b]" in result.output


def test_cli_report_success_prints_the_output_path_literally(
    sample_populated_kb: Path, tmp_path: Path, monkeypatch
):
    """The report confirmation prints an output path with bracket tags as written."""
    monkeypatch.setattr(cli_module, "console", Console(width=400))

    result = runner.invoke(
        app,
        ["report", str(sample_populated_kb), "--output", str(tmp_path / "[i]r[/i].md")],
    )

    assert result.exit_code == 0
    assert "[i]r[/i].md" in result.output


def test_cli_impact_prints_markup_in_the_base_and_findings_literally(
    tmp_path: Path, monkeypatch
):
    """The impact base and its missing-update lines print bracket tags as written."""
    report = SimpleNamespace(
        changed_paths=["[b]src[/b].py"],
        unmapped_paths=[],
        required_unmapped_paths=[],
        excluded_paths=[],
        missing_updates=[
            SimpleNamespace(source_path="[b]src[/b].py", concept_paths=["[i]c[/i].md"])
        ],
        edited_dependency_only=[],
        is_current=False,
    )
    monkeypatch.setattr(cli_module, "check_impact", lambda *args, **kwargs: report)

    result = runner.invoke(app, ["impact", str(tmp_path), "--base", "[u]HEAD[/u]"])

    assert result.exit_code == 1
    assert "Base: [u]HEAD[/u]" in result.output
    assert "[b]src[/b].py requires: [i]c[/i].md" in result.output


def test_cli_impact_drops_terminal_controls_from_the_paths_it_prints(
    tmp_path: Path, monkeypatch
):
    """The impact unmapped-path and dependency-only lines carry no ESC byte."""
    report = SimpleNamespace(
        changed_paths=["src\x1b[2J.py"],
        unmapped_paths=["src\x1b[2J.py"],
        required_unmapped_paths=[],
        excluded_paths=[],
        missing_updates=[],
        edited_dependency_only=["note\x1b]0;t\x07.md"],
        is_current=False,
    )
    monkeypatch.setattr(cli_module, "check_impact", lambda *args, **kwargs: report)

    result = runner.invoke(app, ["impact", str(tmp_path), "--base", "HEAD"])

    assert "\x1b" not in result.output
    assert "src[2J.py: advisory" in result.output
    assert "note]0;t.md: edited here" in result.output


def test_cli_freshness_base_error_drops_terminal_controls(tmp_path: Path, monkeypatch):
    """A comparison error that names a hostile ref reaches stderr without the ESC."""

    def refuse(*args, **kwargs):
        raise ValueError("bad\x1b[2Jref")

    monkeypatch.setattr(cli_module, "compare_freshness", refuse)

    result = runner.invoke(app, ["freshness", str(tmp_path), "--base", "main"])

    assert result.exit_code == 2
    assert "\x1b" not in result.stderr
    assert "error: bad[2Jref" in result.stderr


def test_cli_validate_missing_target():
    result = runner.invoke(app, ["validate", "non_existent_path_xyz"])
    assert result.exit_code == 2


def test_cli_validate_accepts_external_reference_root(tmp_path: Path):
    okf_dir = tmp_path / "okf"
    okf_dir.mkdir()
    (okf_dir / "concept.md").write_text(
        "---\ntype: concept\ntitle: Concept\n"
        "description: External companion reference.\n"
        "sources: [.notes/source.md]\n---\n# Concept\n",
        encoding="utf-8",
    )

    result = runner.invoke(
        app,
        [
            "validate",
            str(okf_dir),
            "--external-root",
            ".notes",
            "--no-strict",
        ],
    )

    assert result.exit_code == 0


def test_cli_validate_rejects_invalid_external_root_without_traceback(
    sample_populated_kb: Path,
):
    result = runner.invoke(
        app,
        ["validate", str(sample_populated_kb), "--external-root", "/tmp"],
    )

    assert result.exit_code == 2
    assert "invalid --external-root" in result.stderr
    assert result.exception is not None
    assert not isinstance(result.exception, ValueError)


def test_cli_validate_json_mode(sample_populated_kb: Path):
    result = runner.invoke(
        app, ["validate", str(sample_populated_kb), "--json", "--no-strict"]
    )
    assert result.exit_code == 0
    data = json.loads(result.stdout)
    assert "valid" in data
    assert "file_count" in data


def test_cli_graph_export_all(sample_populated_kb: Path, tmp_path: Path):
    out_dir = tmp_path / "graph_out"
    result = runner.invoke(
        app,
        [
            "graph",
            str(sample_populated_kb),
            "--output-dir",
            str(out_dir),
            "--format",
            "all",
        ],
    )
    assert result.exit_code == 0
    assert (out_dir / "graph.json").exists()
    assert (out_dir / "graph.jsonl").exists()
    assert (out_dir / "graph.graphml").exists()
    assert (out_dir / "GRAPH_REPORT.md").exists()


def test_cli_graph_refuses_a_symlinked_output_dir(
    sample_populated_kb: Path, tmp_path: Path
):
    real_dir = tmp_path / "graph_real"
    real_dir.mkdir()
    out_dir = tmp_path / "graph_out"
    out_dir.symlink_to(real_dir)

    result = runner.invoke(
        app,
        ["graph", str(sample_populated_kb), "--output-dir", str(out_dir)],
    )

    assert result.exit_code == 1
    assert not any(real_dir.iterdir())


def test_cli_graph_json_stdout(sample_populated_kb: Path, tmp_path: Path):
    out_dir = tmp_path / "graph_out_json"
    result = runner.invoke(
        app,
        [
            "graph",
            str(sample_populated_kb),
            "--output-dir",
            str(out_dir),
            "--json",
        ],
    )
    assert result.exit_code == 0
    data = json.loads(result.stdout)
    assert "node_count" in data
    assert "edge_count" in data


def test_cli_graph_rejects_unknown_format(sample_populated_kb: Path, tmp_path: Path):
    result = runner.invoke(
        app,
        [
            "graph",
            str(sample_populated_kb),
            "--output-dir",
            str(tmp_path / "graph_out"),
            "--format",
            "bogus",
        ],
    )

    assert result.exit_code == 2


def test_cli_graph_export_html(sample_populated_kb: Path, tmp_path: Path):
    """`--format html` writes the viewer page and none of the other exports."""
    out_dir = tmp_path / "graph_out"
    result = runner.invoke(
        app,
        ["graph", str(sample_populated_kb), "-o", str(out_dir), "--format", "html"],
    )

    assert result.exit_code == 0
    assert [path.name for path in out_dir.iterdir()] == ["graph.html"]
    assert 'id="okf-graph-data"' in (out_dir / "graph.html").read_text(encoding="utf-8")
    assert "HTML" in result.stdout


def test_cli_graph_help_names_every_format():
    """The `--format` help lists each registered export, its aliases and `all`."""
    result = runner.invoke(app, ["graph", "--help"])
    words = set(re.findall(r"[a-z]+", result.stdout))

    assert result.exit_code == 0
    assert set(graph_export_formats()) <= words
    assert "html" in graph_export_formats()


def test_cli_validate_rejects_empty_directory(tmp_path: Path):
    empty = tmp_path / "empty"
    empty.mkdir()

    result = runner.invoke(app, ["validate", str(empty)])

    assert result.exit_code == 1


def test_cli_freshness_success(sample_populated_kb: Path):
    result = runner.invoke(
        app,
        [
            "freshness",
            str(sample_populated_kb),
            "--as-of",
            "2026-09-01T00:00:00Z",
            "--no-strict",
        ],
    )
    assert result.exit_code == 0
    assert "FRESH" in result.stdout


def test_cli_freshness_failure(temp_okf_workspace: Path):
    expired = temp_okf_workspace / "architectures" / "expired_cli.md"
    expired.write_text(
        textwrap.dedent("""
        ---
        type: architecture
        title: Expired CLI
        description: Expired test.
        timestamp: 2026-01-01T00:00:00Z
        stale_after: 2026-06-01T00:00:00Z
        ---
        # Expired CLI
    """).strip(),
        encoding="utf-8",
    )

    result = runner.invoke(
        app,
        [
            "freshness",
            str(temp_okf_workspace),
            "--as-of",
            "2026-08-29T16:00:00Z",
        ],
    )
    assert result.exit_code == 1


def test_cli_non_strict_freshness_passes_but_does_not_call_an_expired_note_fresh(
    temp_okf_workspace: Path,
):
    """A passed date does not fail a non-strict run, and the verdict says stale."""
    expired = temp_okf_workspace / "architectures" / "expired_cli.md"
    expired.write_text(
        textwrap.dedent("""
        ---
        type: architecture
        title: Expired CLI
        description: Expired test.
        timestamp: 2026-01-01T00:00:00Z
        stale_after: 2026-06-01T00:00:00Z
        ---
        # Expired CLI
    """).strip(),
        encoding="utf-8",
    )

    result = runner.invoke(
        app,
        [
            "freshness",
            str(temp_okf_workspace),
            "--as-of",
            "2026-08-29T16:00:00Z",
            "--no-strict",
        ],
    )
    assert result.exit_code == 0
    assert "ALL CONCEPTS FRESH" not in result.stdout
    assert "PASSING WITH STALE CONCEPTS" in result.stdout


def test_cli_report_command(sample_populated_kb: Path, tmp_path: Path):
    report_file = tmp_path / "custom_report.md"
    result = runner.invoke(
        app,
        [
            "report",
            str(sample_populated_kb),
            "--output",
            str(report_file),
        ],
    )
    assert result.exit_code == 0
    assert report_file.exists()


def test_ge_cli_mounts_okf_subcommand():
    result = runner.invoke(ge_app, ["okf", "--help"])
    assert result.exit_code == 0
    assert "Open Knowledge Format (OKF v0.2)" in result.stdout
