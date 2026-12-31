"""Exercise registry-backed public leaderboard extraction without network."""

import csv
import json
from dataclasses import replace
from pathlib import Path
from stat import S_IMODE

import pytest

from ge_api import cli
from ge_api.services.public_score_adapters import (
    PUBLIC_SCORE_ADAPTERS,
    HarborScoreOptions,
)
from ge_api.services.public_score_extract import extract_public_scores
from ge_api.services.public_score_registry import (
    build_public_score_registry,
    get_public_score_source,
)


def test_cli_extracts_versioned_harbor_output(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Extract a scored Harbor observation and its measured timing."""
    artifact = tmp_path / "result.json"
    artifact.write_text(
        json.dumps(
            {
                "task_name": "synthetic-trial",
                "config": {"agent": {"model_name": "example/model"}},
                "verifier_result": {"rewards": {"reward": 1}},
                "agent_execution": {
                    "started_at": "2026-12-29T12:00:00Z",
                    "finished_at": "2026-12-29T12:00:42Z",
                },
            }
        ),
        encoding="utf-8",
    )
    output = tmp_path / "scores.jsonl"
    report = tmp_path / "report.json"
    command = [
        "public-scores",
        "extract",
        "humanevalfix",
        "--input",
        str(artifact),
        "--output",
        str(output),
        "--report-json",
        str(report),
    ]
    try:
        result = cli.main(command)
    except SystemExit as exc:
        pytest.fail(f"the public score command exited before extraction: {exc.code}")
    assert result == 0
    (record,) = [json.loads(line) for line in output.read_text().splitlines()]
    assert record["schema_version"] == 1
    assert record["benchmark"] == "humanevalfix"
    assert record["task_name"] == "synthetic-trial"
    assert record["source_adapter"] == "harbor_parity"
    assert record["source_revision"] == "9e2aebde419579e58d7183136184b0071faac3a3"
    assert record["per_model_scores"] == {"example/model": 1.0}
    assert record["typical_runtime_sec"] == 42.0
    assert record["runtime_field_name"] == "agent_execution"
    assert record["runtime_unit"] == "seconds"
    assert record["score_unit"] == "binary_pass"
    contents = report.read_text()
    assert contents == capsys.readouterr().out
    metadata = json.loads(contents)
    assert metadata["schema_version"] == 1
    assert metadata["source_revision"] == record["source_revision"]
    assert metadata["task_count"] == metadata["model_count"] == 1
    assert metadata["single_model_task_count"] == metadata["runtime_task_count"] == 1
    assert metadata["multi_model_task_count"] == 0


def test_source_list_provides_pinned_inputs(capsys: pytest.CaptureFixture[str]) -> None:
    """Expose the reviewed general sources and exact revisions in name order."""
    assert cli.main(["public-scores", "sources"]) == 0
    records = json.loads(capsys.readouterr().out)
    expected = {
        "PatrickHua/ResearchCodeBench": "9e2aebde419579e58d7183136184b0071faac3a3",
        "appsci-bench": "c3bb5a5c5eb90dfb1e188bee5de93a170144c62c",
        "automationbench": "4dcfa213b64b1f73a83f25a89aac238cbe431614",
        "beyond-plain-mcp": "a86e26293ecd98129e6b70757f0b802db5f27729",
        "bigcodebench-hard": "9e2aebde419579e58d7183136184b0071faac3a3",
        "cad-silent-failure-bench": "c95d9ebedd5a3ce0c36513cb41768cdc63ef1369",
        "deepsearchqa": "1a01f157ada5b267cdaa50e134ac936b3ebb13de",
        "distdebug-bench": "7f33ae27797ceb40e0017c71afd32ee7af702e85",
        "humanevalfix": "9e2aebde419579e58d7183136184b0071faac3a3",
        "longtail-swe": "dfd6075c56b7841b9c254cc70a57e39c1df0076c",
        "openai/simpleqa": "9e2aebde419579e58d7183136184b0071faac3a3",
        "otel-bench": "e2c2b1e7e8e8652db00577155494d7404852a625",
        "robo-swe": "bbc22b944fa353cdd5016d044b23b63d2af6329b",
        "robocode": "7dec3d08af944eed88f8529d030a5e531a21f5b2",
        "tau2-bench-v2": "07264f1d253a618fc20966670eddc44246212916",
        "tau3-bench": "07264f1d253a618fc20966670eddc44246212916",
        "vals-ai/finance-agent-benchmark": "9e2aebde419579e58d7183136184b0071faac3a3",
        "webarena-pro": "fe1c9f27ca6bd5e44dda6c74593a04df0fbf43e0",
        "whatworkedbench": "ddb68ea0f59965d2270b0334ed1fb1b4de56dd8c",
        "wildbench": "d6b8dcaf377d173d031980f97c16e1a82618c03d",
    }
    assert [record["benchmark"] for record in records] == list(expected)
    for record in records:
        revision = expected[record["benchmark"]]
        assert record["source_revision"] == revision
        if record["benchmark"] in {"tau2-bench-v2", "tau3-bench"}:
            assert record["artifact_path_hint"] == "."
            assert record["source_url"] == (
                "https://huggingface.co/datasets/AgentSuite/"
                f"tau2-bench-trajectories/tree/{revision}"
            )
        else:
            assert record["source_url"].endswith(
                f"/{revision}/{record['artifact_path_hint']}"
            )
        assert record["adapter_id"] in PUBLIC_SCORE_ADAPTERS


def test_cli_extracts_multi_file_directory(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Extract a multi-file parquet directory source through the operator CLI."""
    import duckdb

    input_dir = tmp_path / "runs"
    input_dir.mkdir()
    with duckdb.connect(":memory:") as con:
        con.execute(
            """
            CREATE TABLE a (
                method_id VARCHAR, environment VARCHAR,
                solve_rate DOUBLE, gen_wall_time_s DOUBLE
            );
            INSERT INTO a VALUES ('astra', 'dynpusht2d', 0.8, 100.0);
            CREATE TABLE b (
                method_id VARCHAR, environment VARCHAR,
                solve_rate DOUBLE, gen_wall_time_s DOUBLE
            );
            INSERT INTO b VALUES ('opus55', 'dynpusht2d', 1.0, 300.0);
            """
        )
        con.execute(f"COPY a TO '{input_dir / 'astra.parquet'}' (FORMAT PARQUET)")
        con.execute(f"COPY b TO '{input_dir / 'opus55.parquet'}' (FORMAT PARQUET)")
    output = tmp_path / "scores.jsonl"
    report = tmp_path / "report.json"
    status = cli.main(
        [
            "public-scores",
            "extract",
            "robocode",
            "--input",
            str(input_dir),
            "--output",
            str(output),
            "--report-json",
            str(report),
        ]
    )
    assert status == 0
    (record,) = [json.loads(line) for line in output.read_text().splitlines()]
    assert record["benchmark"] == "robocode"
    assert record["task_name"] == "dynpusht2d"
    assert record["per_model_scores"] == {"astra": 0.8, "opus55": 1.0}
    assert record["typical_runtime_sec"] == 200.0
    assert record["runtime_field_name"] == "gen_wall_time_s"
    assert record["runtime_unit"] == "seconds"
    assert json.loads(capsys.readouterr().out) == json.loads(report.read_text())


def test_registry_rejects_duplicate_benchmark_and_mismatched_commit() -> None:
    """Refuse duplicate keys and source URLs with a different commit pin."""
    spec = get_public_score_source("robo-swe")
    with pytest.raises(ValueError, match="duplicate"):
        build_public_score_registry([spec, spec])
    with pytest.raises(ValueError, match="commit pin"):
        build_public_score_registry([replace(spec, source_revision="0" * 40)])


@pytest.mark.parametrize(
    ("adapter_id", "use_mapping", "harbor_options", "message"),
    [
        ("unknown", True, None, "unknown public score adapter"),
        ("hf_github_per_task", False, None, "field mapping is required"),
        (
            "hf_github_per_task",
            True,
            HarborScoreOptions(),
            "structured Harbor results",
        ),
    ],
)
def test_spec_rejects_unusable_adapter_options(
    adapter_id: str,
    use_mapping: bool,
    harbor_options: HarborScoreOptions | None,
    message: str,
) -> None:
    """Detect unusable decoder settings before accepting a source."""
    spec = get_public_score_source("appsci-bench")
    with pytest.raises(ValueError, match=message):
        replace(
            spec,
            adapter_id=adapter_id,
            field_map=spec.field_map if use_mapping else None,
            harbor_options=harbor_options,
        )


def test_mapped_csv_round_trips_and_replays_byte_for_byte(tmp_path: Path) -> None:
    """Keep AppSci eligibility, absent runtime and deterministic row order."""
    source = get_public_score_source("appsci-bench")
    path = tmp_path / "source.csv"
    header = "Task,Model ,Task Accuracy,Valid/Invalid,Build time\n"
    rows = [
        "z,beta,0.6,VALID,50s\n",
        "a,alpha,0.8,VALID*,2m\n",
        "z,alpha,0.2,VALID,90s\n",
        "a,beta,0.9,INVALID,8m\n",
    ]
    path.write_text(header + "".join(rows), encoding="utf-8")
    export = extract_public_scores(source, path)
    assert list(tmp_path.iterdir()) == [path]
    first_output = export.jsonl.encode("utf-8")
    assert first_output.endswith(b"\n")
    summary = json.loads(export.report_json)
    assert (
        summary["task_count"],
        summary["model_count"],
        summary["excluded_rows"],
        summary["runtime_task_count"],
    ) == (2, 2, 1, 0)
    first, last = map(json.loads, first_output.splitlines())
    assert first == {
        "schema_version": 1,
        "benchmark": "appsci-bench",
        "task_name": "a",
        "source_adapter": "hf_github_per_task",
        "source_url": (
            "https://raw.githubusercontent.com/sanjari-orb/appsci-bench/"
            "c3bb5a5c5eb90dfb1e188bee5de93a170144c62c/"
            "scripts/paper_plots/data/results_per_trial_sheet_optimization_enabled_runs.csv"
        ),
        "source_revision": "c3bb5a5c5eb90dfb1e188bee5de93a170144c62c",
        "score_unit": "normalized_0_1",
        "model_count": 1,
        "strongest_model": "alpha",
        "strongest_score": 0.8,
        "weakest_model": "alpha",
        "weakest_score": 0.8,
        "mean_score": 0.8,
        "median_score": 0.8,
        "per_model_scores": {"alpha": 0.8},
        "typical_runtime_sec": None,
        "runtime_field_name": None,
        "runtime_unit": None,
    }
    assert (last["task_name"], last["per_model_scores"]) == (
        "z",
        {"alpha": 0.2, "beta": 0.6},
    )
    path.write_text(header + "".join(reversed(rows)), encoding="utf-8")
    replay = extract_public_scores(source, path)
    assert replay.report_json == export.report_json
    assert replay.jsonl.encode("utf-8") == first_output


def test_robo_swe_aggregates_outcomes_and_trial_seconds(tmp_path: Path) -> None:
    """Preserve false outcomes and median full trial duration."""
    artifact = tmp_path / "complete-cycles.csv"
    artifact.write_text(
        "instance_id,model,resolved,trial_seconds\n"
        "one,alpha,True,20\n"
        "one,alpha,False,30\n"
        "one,beta,True,90\n",
        encoding="utf-8",
    )
    export = extract_public_scores(get_public_score_source("robo-swe"), artifact)
    report = json.loads(export.report_json)
    (row,) = export.jsonl.splitlines()
    record = json.loads(row)
    assert record["score_unit"] == "pass_rate"
    assert record["per_model_scores"] == {"alpha": 0.5, "beta": 1.0}
    assert record["typical_runtime_sec"] == 30.0
    assert (record["runtime_field_name"], record["runtime_unit"]) == (
        "trial_seconds",
        "seconds",
    )
    assert report["model_count"] == 2
    assert report["runtime_task_count"] == report["multi_model_task_count"] == 1


def test_cli_refuses_unregistered_input_before_opening_artifact(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Refuse an unknown source regardless of the local file's existence."""
    output = tmp_path / "out.jsonl"
    assert (
        cli.main(
            [
                "public-scores",
                "extract",
                "not-registered",
                "--input",
                str(tmp_path / "absent.json"),
                "--output",
                str(output),
            ]
        )
        == 2
    )
    assert "benchmark has no registered public score source" in capsys.readouterr().err
    assert not output.exists()


def _extract_robo_swe(
    artifact: Path, output: Path, report_json: Path | None = None
) -> int:
    """Run the normal operator command for a Robo-SWE fixture."""
    command = [
        "public-scores",
        "extract",
        "robo-swe",
        "--input",
        str(artifact),
        "--output",
        str(output),
    ]
    if report_json is not None:
        command.extend(["--report-json", str(report_json)])
    return cli.main(command)


def test_extraction_keeps_previous_outputs_after_rejected_score(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Leave the previous JSONL and report intact after a malformed observation."""
    artifact = tmp_path / "complete-cycles.csv"
    artifact.write_text(
        "instance_id,model,resolved,trial_seconds\none,alpha,2,10\n",
        encoding="utf-8",
    )
    output = tmp_path / "out.jsonl"
    report = tmp_path / "report.json"
    output.write_text("previous snapshots\n", encoding="utf-8")
    report.write_text("previous totals\n", encoding="utf-8")
    assert _extract_robo_swe(artifact, output, report) == 2
    assert "outside" in capsys.readouterr().err
    assert output.read_bytes() == b"previous snapshots\n"
    assert report.read_bytes() == b"previous totals\n"


def test_extraction_refuses_overwriting_its_input(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Keep the upstream input intact when a destination refers to it."""
    path = tmp_path / "complete-cycles.csv"
    contents = b"instance_id,model,resolved,trial_seconds\none,alpha,True,15\n"
    path.write_bytes(contents)
    assert _extract_robo_swe(path, path) == 2
    assert "paths must be distinct" in capsys.readouterr().err
    assert path.read_bytes() == contents


@pytest.fixture
def robo_swe_input(tmp_path: Path) -> Path:
    """Write an extractable result to an isolated local CSV."""
    path = tmp_path / "complete-cycles.csv"
    path.write_text(
        "instance_id,model,resolved,trial_seconds\none,alpha,True,15\n",
        encoding="utf-8",
    )
    return path


@pytest.mark.parametrize("destination_is_directory", [False, True])
def test_unwritable_report_keeps_existing_jsonl(
    tmp_path: Path,
    robo_swe_input: Path,
    destination_is_directory: bool,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Keep the previous JSONL when the report destination cannot be replaced."""
    output = tmp_path / "out.jsonl"
    output.write_text("previous scores\n", encoding="utf-8")
    report = tmp_path / "missing" / "report.json"
    if destination_is_directory:
        report = tmp_path / "report.json"
        report.mkdir()
    assert _extract_robo_swe(robo_swe_input, output, report) == 2
    expected = (
        "destination is a directory" if destination_is_directory else "No such file"
    )
    assert expected in capsys.readouterr().err
    assert output.read_text() == "previous scores\n"


def test_reextract_keeps_existing_output_modes(
    tmp_path: Path, robo_swe_input: Path
) -> None:
    """Honor the chosen access modes when replacing a previous local export."""
    output = tmp_path / "out.jsonl"
    report = tmp_path / "report.json"
    for path, permissions in ((output, 0o640), (report, 0o644)):
        path.write_text("previous data\n", encoding="utf-8")
        path.chmod(permissions)
    assert _extract_robo_swe(robo_swe_input, output, report) == 0
    assert (S_IMODE(output.stat().st_mode), S_IMODE(report.stat().st_mode)) == (
        0o640,
        0o644,
    )


def test_cli_reports_csv_parser_errors(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Report a delimited field the reader rejects through the CLI error path."""
    artifact = tmp_path / "complete-cycles.csv"
    with artifact.open("w", newline="", encoding="utf-8") as file:
        writer = csv.writer(file)
        writer.writerow(["instance_id", "model", "resolved", "trial_seconds", "notes"])
        writer.writerow(["one", "alpha", True, 30, "a" * (csv.field_size_limit() + 1)])
    try:
        status = _extract_robo_swe(artifact, tmp_path / "out.jsonl")
    except csv.Error:
        pytest.fail("CSV parser failure escaped the CLI error handler")
    assert status == 2
    assert "field larger than field limit" in capsys.readouterr().err
