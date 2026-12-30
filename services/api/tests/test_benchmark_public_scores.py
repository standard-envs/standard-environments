"""Offline unit tests for benchmark-level public leaderboard extractors."""

from __future__ import annotations

import csv
import json
from dataclasses import replace
from pathlib import Path
from stat import S_IMODE

import duckdb
import pytest

from ge_api import cli
from ge_api.services.benchmark_public_scores import (
    BENCHMARK_PUBLIC_SCORE_ADAPTER_ID,
    BenchmarkPublicScoreFieldMap,
    BenchmarkPublicScoreSourceSpec,
    build_benchmark_public_score_registry,
    extract_benchmark_public_scores,
    get_benchmark_public_score_source,
)
from ge_api.services.public_score_adapters import (
    PublicScoreFieldMap,
    RuntimeUnit,
    ScoreScale,
    ScoreUnit,
)
from ge_api.services.public_score_import import (
    ParsedPublicScoreRecord,
    parse_public_score_line,
)


def _assert_all_lines_importable(jsonl: str) -> list[ParsedPublicScoreRecord]:
    """Verify every emitted JSONL line passes public_score_import validation."""
    lines = [line for line in jsonl.splitlines() if line.strip()]
    assert lines, "expected at least one JSONL line"
    parsed: list[ParsedPublicScoreRecord] = []
    for idx, line in enumerate(lines, start=1):
        result = parse_public_score_line(idx, line)
        assert isinstance(result, ParsedPublicScoreRecord), result
        assert result.kind == "benchmark"
        assert result.task_name is None
        assert result.split_name is not None
        parsed.append(result)
    return parsed


def test_cli_benchmark_sources_lists_pinned_general_sources(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """List registered general benchmark-level sources with exact commit pins."""
    assert cli.main(["public-scores", "benchmark-sources"]) == 0
    records = json.loads(capsys.readouterr().out)
    expected = {
        "agentvqa": "f3f353d887b1b2c5e683dd983ff2da379e3b82a7",
        "aider-polyglot": "5dc9490bb35f9729ef2c95d00a19ccd30c26339c",
        "enterprise-bench-l1-l2-v2": "caaa5e633c8c2d9dfd346a339fe7f62a949754b8",
        "facebook/BigOBench": "bf7fc2c1e03bd1bb25cc85d15efc734f09e474b9",
        "gaia": "b8292cc23aefaee94c94fc8ebff85ed51468c459",
        "google/simpleqa-verified": "bf710e1aa06910e92810b341a12552c6deb11eae",
        "multiverse": "979f2b1f1404648eabd50f2f5b92f8a3011acf7c",
        "screenspot-pro": "6b9262b785f66f5ba12ad4627dc36bbdfe874374",
        "swebench-multilingual/swebench-multilingual": (
            "b60530cbb6114d521646180f8365d265d0bef942"
        ),
        "swtbench": "be12d4c8e7a5315a6bd60b0cad72736e96a4af3e",
    }
    assert [record["benchmark"] for record in records] == list(expected)
    for record in records:
        revision = expected[record["benchmark"]]
        assert record["source_revision"] == revision
        assert record["adapter_id"] == BENCHMARK_PUBLIC_SCORE_ADAPTER_ID
        assert record["source_url"].startswith("https://")
        assert record["source_url"].endswith(
            f"/{revision}/{record['artifact_path_hint']}"
        )


def test_registry_rejects_duplicate_http_and_mismatched_commit() -> None:
    """Refuse duplicate benchmark IDs, non-HTTPS URLs, and unpinned commits."""
    spec = get_benchmark_public_score_source("agentvqa")
    with pytest.raises(ValueError, match="duplicate"):
        build_benchmark_public_score_registry([spec, spec])
    with pytest.raises(ValueError, match="commit pin"):
        build_benchmark_public_score_registry([replace(spec, source_revision="0" * 40)])
    with pytest.raises(ValueError, match="commit pin"):
        build_benchmark_public_score_registry(
            [
                replace(
                    spec,
                    source_url=spec.source_url.replace("https://", "http://", 1),
                )
            ]
        )


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"runtime_col": "sec"}, "runtime_col and runtime_unit"),
        ({"runtime_unit": RuntimeUnit.SECONDS}, "runtime_col and runtime_unit"),
        ({"eligibility_col": "status"}, "eligibility_col and eligible_values"),
        (
            {"eligible_values": frozenset({"display"})},
            "eligibility_col and eligible_values",
        ),
        ({"split_score_cols": {"": "score_l1"}}, "split_name"),
        ({"split_score_cols": {"   ": "score_l1"}}, "split_name"),
    ],
)
def test_field_map_rejects_invalid_options(
    kwargs: dict[str, object], message: str
) -> None:
    """Validate paired options and split names."""
    base: dict[str, object] = {"model_col": "model", "score_col": "score"}
    base.update(kwargs)
    with pytest.raises(ValueError, match=message):
        BenchmarkPublicScoreFieldMap(**base)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "pattern", ["../secret.yaml", "a/../b", "/a/*.json", r"a\*.json", " ", "a\0b"]
)
def test_score_maps_reject_unsafe_globs(pattern: str) -> None:
    """Reject unsafe patterns for task and benchmark inputs alike."""
    with pytest.raises(ValueError, match="file_glob"):
        PublicScoreFieldMap("id", "model", "score", file_glob=pattern)
    with pytest.raises(ValueError, match="file_glob"):
        BenchmarkPublicScoreFieldMap("model", "score", file_glob=pattern)


def test_spec_rejects_bad_adapter_and_relative_hint() -> None:
    """Reject unknown benchmark adapters and unsafe artifact path hints."""
    spec = get_benchmark_public_score_source("gaia")
    with pytest.raises(ValueError, match="unknown benchmark public score adapter"):
        replace(spec, adapter_id="other")
    with pytest.raises(ValueError, match="artifact_path_hint"):
        replace(spec, artifact_path_hint="/abs/path.parquet")
    with pytest.raises(ValueError, match="artifact_path_hint"):
        replace(spec, artifact_path_hint="../escape.parquet")


def test_gaia_parquet_extracts_total_and_level_splits_deterministically(
    tmp_path: Path,
) -> None:
    """Extract GAIA validation Parquet with blank skip, trimming, and mean dedup."""
    rows = [
        ("GPT4", 0.10, 0.20, 0.05, 0.0),
        ("GPT4", 0.00, 0.00, 0.00, 0.0),
        ("", 0.11, 0.20, 0.09, 0.0),
        ("GPT4 Turbo ", 0.80, 0.90, 0.75, 0.50),
        ("MasterAgent", 0.95, 1.00, 0.90, 0.80),
    ]
    artifact = tmp_path / "validation-00000-of-00001.parquet"

    def _write(items: list[tuple[str, float, float, float, float]]) -> None:
        with duckdb.connect(":memory:") as con:
            con.execute(
                """
                CREATE TABLE gaia_val (
                    model VARCHAR,
                    score DOUBLE,
                    score_level1 DOUBLE,
                    score_level2 DOUBLE,
                    score_level3 DOUBLE
                )
                """
            )
            con.executemany("INSERT INTO gaia_val VALUES (?, ?, ?, ?, ?)", items)
            con.execute(f"COPY gaia_val TO '{artifact}' (FORMAT PARQUET)")

    _write(rows)
    spec = get_benchmark_public_score_source("gaia")
    export = extract_benchmark_public_scores(spec, artifact)
    parsed = _assert_all_lines_importable(export.jsonl)
    assert [r.split_name for r in parsed] == ["", "level1", "level2", "level3"]
    total = parsed[0]
    assert total.benchmark == "gaia"
    assert total.model_count == 3
    assert total.per_model_scores == pytest.approx(
        {"GPT4": 0.05, "GPT4 Turbo": 0.80, "MasterAgent": 0.95}
    )
    assert total.strongest_model == "MasterAgent"
    assert total.weakest_model == "GPT4"
    assert total.typical_runtime_sec is None
    assert parsed[1].per_model_scores == pytest.approx(
        {"GPT4": 0.10, "GPT4 Turbo": 0.90, "MasterAgent": 1.00}
    )
    report = json.loads(export.report_json)
    assert report["schema_version"] == 1
    assert report["split_count"] == 4
    assert report["model_count"] == 3
    assert report["total_model_count"] == 3
    assert report["runtime_split_count"] == 0
    assert report["excluded_rows"] == 1
    assert report["unscored_rows"] == 0

    _write(list(reversed(rows)))
    replay = extract_benchmark_public_scores(spec, artifact)
    assert replay.jsonl == export.jsonl
    assert replay.report_json == export.report_json


def test_enterprise_bench_multifile_yaml_scales_scores_and_median_runtime(
    tmp_path: Path,
) -> None:
    """Read multi-file YAML entries, filter display status, rescale, and median time."""
    entries = tmp_path / "entries"
    entries.mkdir()
    (entries / "2026-11-10__codex__gpt.yaml").write_text(
        "rows:\n"
        "  - status: display\n"
        "    metadata:\n"
        "      agent_display_name: Codex\n"
        "      model_display_name: GPT-6.1 Sol\n"
        "    metrics:\n"
        "      accuracy: 60.0\n"
        "      avg_trial_duration_sec: 200.0\n",
        encoding="utf-8",
    )
    (entries / "2026-11-13__computer__gpt.yaml").write_text(
        "rows:\n"
        "  - status: display\n"
        "    metadata:\n"
        "      agent_display_name: Computer\n"
        "      model_display_name: GPT-6.1 Sol\n"
        "    metrics:\n"
        "      accuracy: 90.0\n"
        "      avg_trial_duration_sec: 100.0\n"
        "  - status: hidden\n"
        "    metadata:\n"
        "      agent_display_name: Draft\n"
        "      model_display_name: Ignored Model\n"
        "    metrics:\n"
        "      accuracy: 10.0\n"
        "      avg_trial_duration_sec: 999.0\n",
        encoding="utf-8",
    )
    (entries / "2026-11-11__claude__opus.yaml").write_text(
        "rows:\n"
        "  - status: display\n"
        "    metadata:\n"
        "      agent_display_name: Claude Code\n"
        "      model_display_name: Claude Opus 5.5\n"
        "    metrics:\n"
        "      accuracy: 50.0\n"
        "      avg_trial_duration_sec: 400.0\n",
        encoding="utf-8",
    )
    spec = get_benchmark_public_score_source("enterprise-bench-l1-l2-v2")
    export = extract_benchmark_public_scores(spec, entries)
    (record,) = _assert_all_lines_importable(export.jsonl)
    assert record.benchmark == "enterprise-bench-l1-l2-v2"
    assert record.split_name == ""
    assert record.model_count == 2
    assert record.per_model_scores == pytest.approx(
        {"Claude Opus 5.5": 0.50, "GPT-6.1 Sol": 0.75}
    )
    assert record.typical_runtime_sec == pytest.approx(200.0)
    assert record.runtime_field_name == "metrics.avg_trial_duration_sec"
    assert record.runtime_unit == "seconds"
    report = json.loads(export.report_json)
    assert report["excluded_rows"] == 1
    assert report["runtime_split_count"] == 1


def test_agentvqa_csv_scales_percent_overall_and_category_splits(
    tmp_path: Path,
) -> None:
    """Scale AgentVQA percentage columns into [0, 1] total and five split rows."""
    csv_path = tmp_path / "results.csv"
    csv_path.write_text(
        "Model,Web Agents,Egocentric Videos,Games,Spatial Planning,Robotics,Overall\n"
        "Alpha,40.0,60.0,50.0,30.0,20.0,40.0\n"
        "Beta,80.0,70.0,60.0,50.0,40.0,60.0\n",
        encoding="utf-8",
    )
    export = extract_benchmark_public_scores(
        get_benchmark_public_score_source("agentvqa"), csv_path
    )
    parsed = _assert_all_lines_importable(export.jsonl)
    assert [r.split_name for r in parsed] == [
        "",
        "egocentric_videos",
        "games",
        "robotics",
        "spatial_planning",
        "web_agents",
    ]
    assert parsed[0].per_model_scores == pytest.approx({"Alpha": 0.4, "Beta": 0.6})
    assert parsed[0].mean_score == pytest.approx(0.5)
    assert parsed[-1].per_model_scores == pytest.approx({"Alpha": 0.4, "Beta": 0.8})


def test_model_key_is_row_key_requires_model_column() -> None:
    """Refuse a keyed-object map whose model column is not the injected key."""
    with pytest.raises(ValueError, match="model_col"):
        BenchmarkPublicScoreFieldMap(
            model_col="name",
            score_col="time.generation.pass@1",
            model_key_is_row_key=True,
        )


def test_bigobench_reads_model_keyed_object_and_scales_pass_at_1(
    tmp_path: Path,
) -> None:
    """Read a model-keyed JSON object into one scaled total split."""
    artifact = tmp_path / "model_results_for_leaderboard.json"
    artifact.write_text(
        json.dumps(
            {
                "Model A": {
                    "time": {"generation": {"pass@1": 46.5}},
                    "space": {"generation": {"pass@1": 36.6}},
                },
                "Model B": {
                    "time": {"generation": {"pass@1": 5.2}},
                    "space": {"generation": {"pass@1": 30.4}},
                },
            }
        ),
        encoding="utf-8",
    )
    export = extract_benchmark_public_scores(
        get_benchmark_public_score_source("facebook/BigOBench"), artifact
    )
    (record,) = _assert_all_lines_importable(export.jsonl)
    assert record.split_name == ""
    assert record.per_model_scores == pytest.approx(
        {"Model A": 0.465, "Model B": 0.052}
    )
    assert record.typical_runtime_sec is None
    report = json.loads(export.report_json)
    assert report["model_count"] == 2
    assert report["total_model_count"] == 2


def test_missing_total_score_still_extracts_present_split_scores(
    tmp_path: Path,
) -> None:
    """Keep populated split scores when total is blank while counting unscored."""
    csv_path = tmp_path / "partial.csv"
    csv_path.write_text(
        "Model,Web Agents,Egocentric Videos,Games,Spatial Planning,Robotics,Overall\n"
        "Alpha,40.0,60.0,50.0,30.0,20.0,40.0\n"
        "Partial,,70.0,80.0,,,\n"
        "Empty,,,,,,\n",
        encoding="utf-8",
    )
    export = extract_benchmark_public_scores(
        get_benchmark_public_score_source("agentvqa"), csv_path
    )
    parsed = _assert_all_lines_importable(export.jsonl)
    by_split = {record.split_name: record for record in parsed}
    assert by_split[""].per_model_scores == pytest.approx({"Alpha": 0.4})
    assert by_split["egocentric_videos"].per_model_scores == pytest.approx(
        {"Alpha": 0.6, "Partial": 0.7}
    )
    assert by_split["games"].per_model_scores == pytest.approx(
        {"Alpha": 0.5, "Partial": 0.8}
    )
    assert by_split["web_agents"].per_model_scores == pytest.approx({"Alpha": 0.4})
    report = json.loads(export.report_json)
    assert report["model_count"] == 2
    assert report["total_model_count"] == 1
    assert report["unscored_rows"] == 2


@pytest.mark.parametrize(
    ("unit", "duration"),
    [("milliseconds", 1_500), ("nanoseconds", 1_500_000_000)],
)
def test_generic_json_reader_supports_records_key_and_runtime(
    tmp_path: Path,
    unit: str,
    duration: int,
) -> None:
    """Convert measured totals to seconds and skip zero and unscored durations."""
    revision = "a" * 40
    spec = BenchmarkPublicScoreSourceSpec(
        benchmark="synthetic-json",
        adapter_id=BENCHMARK_PUBLIC_SCORE_ADAPTER_ID,
        source_url=f"https://example.org/repo/{revision}/leaderboard.json",
        source_revision=revision,
        score_unit=ScoreUnit.NORMALIZED_0_1,
        artifact_path_hint="leaderboard.json",
        notes="Synthetic JSON reader check.",
        field_map=BenchmarkPublicScoreFieldMap(
            model_col="model",
            score_col="metrics.score",
            score_scale=ScoreScale(0.0, 100.0),
            runtime_col="metrics.duration",
            runtime_unit=RuntimeUnit(unit),
            records_key="entries",
        ),
    )
    artifact = tmp_path / "leaderboard.json"
    artifact.write_text(
        json.dumps(
            {
                "entries": [
                    {
                        "model": "m1",
                        "metrics": {"score": 75.0, "duration": duration},
                    },
                    {
                        "model": "m2",
                        "metrics": {"score": 25.0, "duration": 0},
                    },
                    {
                        "model": "m3",
                        "metrics": {"score": None, "duration": 500},
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    export = extract_benchmark_public_scores(spec, artifact)
    (record,) = _assert_all_lines_importable(export.jsonl)
    assert record.per_model_scores == pytest.approx({"m1": 0.75, "m2": 0.25})
    assert record.typical_runtime_sec == pytest.approx(1.5)
    assert record.runtime_unit == unit
    assert record.runtime_field_name == "metrics.duration"
    report = json.loads(export.report_json)
    assert report["unscored_rows"] == 1


def test_blank_model_fails_without_explicit_skip_opt_in(tmp_path: Path) -> None:
    """Reject blank model names unless skip_blank_models=True is opted in."""
    csv_path = tmp_path / "results.csv"
    csv_path.write_text(
        "Model,Web Agents,Egocentric Videos,Games,Spatial Planning,Robotics,Overall\n"
        " ,40.0,60.0,50.0,30.0,20.0,40.0\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="model"):
        extract_benchmark_public_scores(
            get_benchmark_public_score_source("agentvqa"), csv_path
        )


def test_invalid_inputs_rejected_cleanly(tmp_path: Path) -> None:
    """Reject out-of-range scores, empty directories, and malformed YAML."""
    csv_path = tmp_path / "bad.csv"
    csv_path.write_text(
        "Model,Web Agents,Egocentric Videos,Games,Spatial Planning,Robotics,Overall\n"
        "Alpha,40.0,60.0,50.0,30.0,20.0,101.0\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="outside"):
        extract_benchmark_public_scores(
            get_benchmark_public_score_source("agentvqa"), csv_path
        )

    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    with pytest.raises(ValueError, match="no matching files"):
        extract_benchmark_public_scores(
            get_benchmark_public_score_source("enterprise-bench-l1-l2-v2"), empty_dir
        )

    bad_yaml = tmp_path / "broken.yaml"
    bad_yaml.write_text("rows: [unclosed\n", encoding="utf-8")
    with pytest.raises(ValueError, match="invalid YAML"):
        extract_benchmark_public_scores(
            get_benchmark_public_score_source("enterprise-bench-l1-l2-v2"), bad_yaml
        )

    neg_yaml = tmp_path / "neg_runtime.yaml"
    neg_yaml.write_text(
        "rows:\n"
        "  - status: display\n"
        "    metadata:\n"
        "      model_display_name: ModelA\n"
        "    metrics:\n"
        "      accuracy: 50.0\n"
        "      avg_trial_duration_sec: -10.0\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="positive, finite seconds"):
        extract_benchmark_public_scores(
            get_benchmark_public_score_source("enterprise-bench-l1-l2-v2"), neg_yaml
        )

    with pytest.raises(ValueError, match="duplicate split_name"):
        BenchmarkPublicScoreFieldMap(
            model_col="m",
            score_col="s",
            split_score_cols={"level1": "a", " level1 ": "b"},
        )

    outside = tmp_path / "outside.yaml"
    outside.write_text("rows: []\n", encoding="utf-8")
    escape_dir = tmp_path / "escape_dir"
    escape_dir.mkdir()
    (escape_dir / "escape.yaml").symlink_to(outside)
    with pytest.raises(ValueError, match="escapes directory"):
        extract_benchmark_public_scores(
            get_benchmark_public_score_source("enterprise-bench-l1-l2-v2"), escape_dir
        )

    broken_dir = tmp_path / "broken_dir"
    broken_dir.mkdir()
    (broken_dir / "broken.yaml").symlink_to(broken_dir / "missing.yaml")
    with pytest.raises(ValueError, match="broken symlink"):
        extract_benchmark_public_scores(
            get_benchmark_public_score_source("enterprise-bench-l1-l2-v2"), broken_dir
        )


def test_duplicate_keys_and_headers_rejected_across_formats(tmp_path: Path) -> None:
    """Reject duplicate JSON/JSONL/YAML mapping keys and duplicate CSV headers."""
    dup_csv = tmp_path / "dup.csv"
    dup_csv.write_text("Model,Overall,Overall\nAlpha,40.0,90.0\n", encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate header"):
        extract_benchmark_public_scores(
            get_benchmark_public_score_source("agentvqa"), dup_csv
        )

    dup_yaml = tmp_path / "dup.yaml"
    dup_yaml.write_text(
        "rows:\n"
        "  - status: display\n"
        "    metadata:\n"
        "      model_display_name: ModelA\n"
        "    metrics:\n"
        "      accuracy: 40.0\n"
        "      accuracy: 90.0\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="duplicate key"):
        extract_benchmark_public_scores(
            get_benchmark_public_score_source("enterprise-bench-l1-l2-v2"), dup_yaml
        )

    revision = "b" * 40
    json_spec = BenchmarkPublicScoreSourceSpec(
        benchmark="dup-json",
        adapter_id=BENCHMARK_PUBLIC_SCORE_ADAPTER_ID,
        source_url=f"https://example.org/repo/{revision}/scores.json",
        source_revision=revision,
        score_unit=ScoreUnit.NORMALIZED_0_1,
        artifact_path_hint="scores.json",
        notes="Duplicate key check.",
        field_map=BenchmarkPublicScoreFieldMap(model_col="Model", score_col="Overall"),
    )
    dup_json = tmp_path / "dup.json"
    dup_json.write_text('[{"Model":"A","Overall":0.4,"Overall":0.9}]', encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate key"):
        extract_benchmark_public_scores(json_spec, dup_json)

    dup_jsonl = tmp_path / "dup.jsonl"
    dup_jsonl.write_text(
        '{"Model":"A","Overall":0.4,"Overall":0.9}\n', encoding="utf-8"
    )
    with pytest.raises(ValueError, match="duplicate key"):
        extract_benchmark_public_scores(json_spec, dup_jsonl)


def test_cli_unwritable_report_keeps_existing_output(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Keep previous JSONL intact when --report-json destination cannot be staged."""
    artifact = tmp_path / "results.csv"
    artifact.write_text(
        "Model,Web Agents,Egocentric Videos,Games,Spatial Planning,Robotics,Overall\n"
        "Alpha,40.0,60.0,50.0,30.0,20.0,40.0\n",
        encoding="utf-8",
    )
    output = tmp_path / "out.jsonl"
    output.write_text("previous\n", encoding="utf-8")
    bad_report = tmp_path / "missing_dir" / "report.json"
    assert (
        cli.main(
            [
                "public-scores",
                "extract-benchmark",
                "agentvqa",
                "--input",
                str(artifact),
                "--output",
                str(output),
                "--report-json",
                str(bad_report),
            ]
        )
        == 2
    )
    assert "No such file" in capsys.readouterr().err
    assert output.read_text(encoding="utf-8") == "previous\n"


def test_cli_extract_benchmark_stages_outputs_and_preserves_modes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Write JSONL and report atomically while preserving existing file mode bits."""
    artifact = tmp_path / "results.csv"
    artifact.write_text(
        "Model,Web Agents,Egocentric Videos,Games,Spatial Planning,Robotics,Overall\n"
        "Alpha,40.0,60.0,50.0,30.0,20.0,40.0\n"
        "Beta,80.0,70.0,60.0,50.0,40.0,60.0\n",
        encoding="utf-8",
    )
    output = tmp_path / "bench.jsonl"
    report = tmp_path / "report.json"
    for path, mode in ((output, 0o640), (report, 0o644)):
        path.write_text("old\n", encoding="utf-8")
        path.chmod(mode)

    status = cli.main(
        [
            "public-scores",
            "extract-benchmark",
            "agentvqa",
            "--input",
            str(artifact),
            "--output",
            str(output),
            "--report-json",
            str(report),
        ]
    )
    assert status == 0
    assert (S_IMODE(output.stat().st_mode), S_IMODE(report.stat().st_mode)) == (
        0o640,
        0o644,
    )
    parsed = _assert_all_lines_importable(output.read_text(encoding="utf-8"))
    assert len(parsed) == 6
    assert report.read_text(encoding="utf-8") == capsys.readouterr().out


def test_cli_extract_benchmark_error_paths_preserve_existing_files(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Exit 2 on unknown benchmark, colliding path, or CSV error without overwrite."""
    output = tmp_path / "out.jsonl"
    output.write_text("keep\n", encoding="utf-8")
    assert (
        cli.main(
            [
                "public-scores",
                "extract-benchmark",
                "unknown-bench",
                "--input",
                str(tmp_path / "missing.csv"),
                "--output",
                str(output),
            ]
        )
        == 2
    )
    assert "no registered benchmark public score source" in capsys.readouterr().err
    assert output.read_text(encoding="utf-8") == "keep\n"

    artifact = tmp_path / "results.csv"
    artifact.write_text(
        "Model,Web Agents,Egocentric Videos,Games,Spatial Planning,Robotics,Overall\n"
        "Alpha,40.0,60.0,50.0,30.0,20.0,40.0\n",
        encoding="utf-8",
    )
    assert (
        cli.main(
            [
                "public-scores",
                "extract-benchmark",
                "agentvqa",
                "--input",
                str(artifact),
                "--output",
                str(artifact),
            ]
        )
        == 2
    )
    assert "paths must be distinct" in capsys.readouterr().err

    oversized = tmp_path / "oversized.csv"
    with oversized.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["Model", "Overall", "Extra"])
        writer.writerow(["Alpha", "40.0", "x" * (csv.field_size_limit() + 1)])
    assert (
        cli.main(
            [
                "public-scores",
                "extract-benchmark",
                "agentvqa",
                "--input",
                str(oversized),
                "--output",
                str(output),
            ]
        )
        == 2
    )
    assert "field larger than field limit" in capsys.readouterr().err
    assert output.read_text(encoding="utf-8") == "keep\n"


def test_simpleqa_verified_averages_only_verified_runs(tmp_path: Path) -> None:
    """Group nested verified summaries by model, ignoring sibling suites."""
    spec = get_benchmark_public_score_source("google/simpleqa-verified")
    for model, suite, date, score in (
        ("A", "simpleqa_verified", "20260429", 0.25),
        ("A", "simpleqa_verified", "20260610", 0.75),
        ("B", "simpleqa_verified", "20260429", 0.35),
        ("B", "simpleqa", "20260429", 0.95),
    ):
        path = tmp_path / model / suite / f"{date}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        row = {"model_config": {"name": model}, "summary": {"mean_correct": score}}
        path.write_text(json.dumps(row), encoding="utf-8")
    (record,) = _assert_all_lines_importable(
        extract_benchmark_public_scores(spec, tmp_path).jsonl
    )
    assert record.split_name == ""
    assert record.per_model_scores == {"A": 0.5, "B": 0.35}


def test_nested_glob_checks_symlinks(tmp_path: Path) -> None:
    """Reject a broken leaf and an intermediate directory pointing outside the input."""
    root = tmp_path / "input"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "score.yaml").write_text("rows: []\n", encoding="utf-8")
    (root / "sub").symlink_to(outside, target_is_directory=True)
    base = get_benchmark_public_score_source("enterprise-bench-l1-l2-v2")
    pattern = "sub/*.yaml"
    PublicScoreFieldMap("id", "model", "score", file_glob=pattern)
    spec = replace(base, field_map=replace(base.field_map, file_glob=pattern))
    with pytest.raises(ValueError, match="escapes directory"):
        extract_benchmark_public_scores(spec, root)
    (root / "sub").unlink()
    (root / "sub").mkdir()
    (root / "sub" / "broken.yaml").symlink_to(root / "missing.yaml")
    with pytest.raises(ValueError, match="broken symlink"):
        extract_benchmark_public_scores(spec, root)


def test_swebench_multilingual_selects_pinned_split(tmp_path: Path) -> None:
    """Scale the Multilingual resolved percentage without mixing other leaderboards."""
    artifact = tmp_path / "leaderboards.json"
    boards = [
        {"name": "Multilingual", "results": [{"model_display": "A", "resolved": 72.7}]},
        {"name": "Test", "results": [{"model_display": "A", "resolved": 20}]},
    ]
    artifact.write_text(json.dumps({"leaderboards": boards}), encoding="utf-8")
    spec = get_benchmark_public_score_source(
        "swebench-multilingual/swebench-multilingual"
    )
    (record,) = _assert_all_lines_importable(
        extract_benchmark_public_scores(spec, artifact).jsonl
    )
    assert record.split_name == ""
    assert record.per_model_scores == pytest.approx({"A": 0.727})


def test_dotted_paths_distinguish_list_indices_from_keys(tmp_path: Path) -> None:
    """Index lists while preserving numeric object keys and literal dotted columns."""
    artifact = tmp_path / "scores.json"
    row = {"model": "A", "scores": [{"0": 0.1}, {"0": 0.6}]}
    override = {"model": "B", "scores.1.0": 0.9, "scores": row["scores"]}
    artifact.write_text(json.dumps([row, override]), encoding="utf-8")
    spec = replace(
        get_benchmark_public_score_source("agentvqa"),
        field_map=BenchmarkPublicScoreFieldMap("model", "scores.1.0"),
    )
    export = extract_benchmark_public_scores(spec, artifact)
    assert json.loads(export.report_json)["total_model_count"] == 2
    (record,) = _assert_all_lines_importable(export.jsonl)
    assert record.per_model_scores == {"A": 0.6, "B": 0.9}


@pytest.mark.parametrize("index", ["-1", "1", "bad"])
def test_records_key_rejects_invalid_list_indices(tmp_path: Path, index: str) -> None:
    """Keep invalid list selectors on the missing-array error path."""
    artifact = tmp_path / "scores.yaml"
    artifact.write_text("boards:\n  - rows: []\n", encoding="utf-8")
    base = get_benchmark_public_score_source("enterprise-bench-l1-l2-v2")
    mapping = replace(base.field_map, records_key=f"boards.{index}.rows")
    with pytest.raises(ValueError, match="must be an array"):
        extract_benchmark_public_scores(replace(base, field_map=mapping), artifact)


def test_multiverse_scales_bare_validation_totals(tmp_path: Path) -> None:
    """Use bare submission totals across validation settings."""
    for model, harness, passed in (
        ("A", "bare", 35),
        ("B", "bare", 183),
        ("C", "other", 200),
    ):
        submission = {
            "entry": {"model": {"name": model}, "harness": harness},
            "summary": {"Average": {"passed": passed, "scored": 400}},
        }
        (tmp_path / f"{model}-{harness}.json").write_text(
            json.dumps(submission), encoding="utf-8"
        )
    export = extract_benchmark_public_scores(
        get_benchmark_public_score_source("multiverse"), tmp_path
    )
    (record,) = _assert_all_lines_importable(export.jsonl)
    assert record.split_name == ""
    assert record.per_model_scores == pytest.approx({"A": 0.0875, "B": 0.4575})


def test_screenspot_pro_uses_overall_accuracy_by_model(tmp_path: Path) -> None:
    """Read overall accuracy from each model entry."""
    artifact = tmp_path / "screenspot_pro.json"
    scores = {"avg": 0.85, "icon": 0.73, "text": 0.92}
    artifact.write_text(
        json.dumps({"A": {"results": {"overall": scores}}}), encoding="utf-8"
    )
    export = extract_benchmark_public_scores(
        get_benchmark_public_score_source("screenspot-pro"), artifact
    )
    (record,) = _assert_all_lines_importable(export.jsonl)
    assert record.split_name == ""
    assert record.per_model_scores == {"A": 0.85}


def test_swtbench_filters_to_verified_and_groups_model_details(tmp_path: Path) -> None:
    """Average verified success percentages for each published model label."""
    artifact = tmp_path / "runs.csv"
    artifact.write_text(
        "table_type,emojis,model_name,model_details,success_rate,coverage_increase,date,data_mode\n"
        "lite,,SWE-Agent+,GPT-4,18.5,27.6,2024-05-22,unittest\n"
        "verified,,OpenHands,GPT-5,79.8,66.3,2025-08-22,unittest\n"
        "verified,,OpenHands,GPT-5-mini,62.4,60.6,2025-08-22,unittest\n"
        "verified,,DPIAgent,GPT-5,81.5,68.5,2026-10-23,unittest\n",
        encoding="utf-8",
    )
    export = extract_benchmark_public_scores(
        get_benchmark_public_score_source("swtbench"), artifact
    )
    (record,) = _assert_all_lines_importable(export.jsonl)
    assert record.split_name == ""
    assert record.per_model_scores == pytest.approx(
        {"GPT-5": 0.8065, "GPT-5-mini": 0.624}
    )
    assert json.loads(export.report_json)["excluded_rows"] == 1


def test_aider_polyglot_scales_pass_rate_2_and_averages_duplicate_models(
    tmp_path: Path,
) -> None:
    """Scale pass_rate_2 from [0, 100], average repeat models, and median runtime."""
    artifact = tmp_path / "polyglot_leaderboard.yml"
    artifact.write_text(
        "- model: Alpha\n"
        "  pass_rate_2: 50.0\n"
        "  seconds_per_case: 40.0\n"
        "- model: Beta\n"
        "  pass_rate_2: 8.0\n"
        "  seconds_per_case: 20.0\n"
        "- model: Beta\n"
        "  pass_rate_2: 16.0\n"
        "  seconds_per_case: 60.0\n",
        encoding="utf-8",
    )
    export = extract_benchmark_public_scores(
        get_benchmark_public_score_source("aider-polyglot"), artifact
    )
    (record,) = _assert_all_lines_importable(export.jsonl)
    assert record.split_name == ""
    assert record.score_unit == "pass_rate"
    assert record.per_model_scores == pytest.approx({"Alpha": 0.5, "Beta": 0.12})
    assert record.typical_runtime_sec == pytest.approx(40.0)
    assert record.runtime_field_name == "seconds_per_case"
    assert record.runtime_unit == "seconds"
