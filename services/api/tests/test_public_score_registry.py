"""Offline tests for the registered general single-file public score sources."""

import json
from pathlib import Path

import duckdb
import pytest

from ge_api.services.public_score_extract import extract_public_scores
from ge_api.services.public_score_registry import get_public_score_source


def test_otel_bench_extracts_pass_rate_without_runtime(tmp_path: Path) -> None:
    """Aggregate repeated OTel-Bench attempts per model and omit ns duration."""
    artifact = tmp_path / "results.json"
    artifact.write_text(
        json.dumps(
            [
                {
                    "TaskName": "cpp-advanced",
                    "ModelName": "openrouter/google/gemini-3-pro-preview",
                    "Reward": 1,
                    "Duration": 433841680000,
                },
                {
                    "TaskName": "cpp-advanced",
                    "ModelName": "openrouter/google/gemini-3-pro-preview",
                    "Reward": 0,
                    "Duration": 200000000000,
                },
                {
                    "TaskName": "cpp-advanced",
                    "ModelName": "openrouter/openai/gpt-5.2",
                    "Reward": 1,
                    "Duration": 300000000000,
                },
            ]
        ),
        encoding="utf-8",
    )
    export = extract_public_scores(get_public_score_source("otel-bench"), artifact)
    (record,) = [json.loads(line) for line in export.jsonl.splitlines()]
    assert record["score_unit"] == "pass_rate"
    assert record["per_model_scores"] == {
        "openrouter/google/gemini-3-pro-preview": 0.5,
        "openrouter/openai/gpt-5.2": 1.0,
    }
    assert record["typical_runtime_sec"] is None
    assert record["runtime_field_name"] is None
    assert record["runtime_unit"] is None


def test_cad_silent_failure_filters_to_tool_use_passed(tmp_path: Path) -> None:
    """Keep only tool_use rows and preserve upstream source task casing."""
    artifact = tmp_path / "primary_population.jsonl"
    rows = [
        {
            "task_id": "T1-bushing",
            "model": "claude-sonnet-4-6",
            "condition": "tool_use",
            "passed": True,
            "score": 1.0,
        },
        {
            "task_id": "T1-bushing",
            "model": "claude-sonnet-4-6",
            "condition": "tool_use",
            "passed": False,
            "score": 0.8889,
        },
        {
            "task_id": "T1-bushing",
            "model": "deepseek/deepseek-v3.2",
            "condition": "single_shot",
            "passed": True,
            "score": 1.0,
        },
        {
            "task_id": "T1-bushing",
            "model": "qwen/qwen3.7-max",
            "condition": "multi_agent",
            "passed": False,
            "score": 0.5,
        },
    ]
    artifact.write_text(
        "\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8"
    )
    export = extract_public_scores(
        get_public_score_source("cad-silent-failure-bench"), artifact
    )
    (record,) = [json.loads(line) for line in export.jsonl.splitlines()]
    report = json.loads(export.report_json)
    assert record["task_name"] == "T1-bushing"
    assert record["score_unit"] == "pass_rate"
    assert record["per_model_scores"] == {"claude-sonnet-4-6": 0.5}
    assert record["typical_runtime_sec"] is None
    assert report["excluded_rows"] == 2


def test_distdebug_bench_keeps_configs_separate_with_runtime(tmp_path: Path) -> None:
    """Group block_coverage by harness config and keep median duration_seconds."""
    artifact = tmp_path / "attempts.parquet"
    with duckdb.connect(":memory:") as con:
        con.execute(
            """
            CREATE TABLE attempts (
                config VARCHAR,
                model VARCHAR,
                bug VARCHAR,
                block_coverage DOUBLE,
                duration_seconds DOUBLE
            );
            INSERT INTO attempts VALUES
                ('mini-swe-agent__o4-mini', 'o4-mini', 'ray-1', 0.5, 40.0),
                ('codex-cli__o4-mini', 'o4-mini', 'ray-1', 1.0, 100.0),
                ('mini-swe-agent__o4-mini', 'o4-mini', 'ray-1', 0.7, 60.0);
            """
        )
        con.execute(f"COPY attempts TO '{artifact}' (FORMAT PARQUET)")
    export = extract_public_scores(get_public_score_source("distdebug-bench"), artifact)
    (record,) = [json.loads(line) for line in export.jsonl.splitlines()]
    assert record["task_name"] == "ray-1"
    assert record["score_unit"] == "normalized_0_1"
    assert record["per_model_scores"] == pytest.approx(
        {"codex-cli__o4-mini": 1.0, "mini-swe-agent__o4-mini": 0.6}
    )
    assert record["typical_runtime_sec"] == 60.0
    assert record["runtime_field_name"] == "duration_seconds"
    assert record["runtime_unit"] == "seconds"


def test_webarena_pro_prefixes_test_split_and_keeps_fractional_rewards(
    tmp_path: Path,
) -> None:
    """Prefix task IDs with test- and keep partial normalized rewards."""
    artifact = tmp_path / "selected.jsonl"
    artifact.write_text(
        json.dumps(
            {
                "task_id": "001",
                "model": "openai/gpt-6.2-astra",
                "selected": True,
                "reward": 0.75,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    export = extract_public_scores(get_public_score_source("webarena-pro"), artifact)
    (record,) = [json.loads(line) for line in export.jsonl.splitlines()]
    assert record["task_name"] == "test-001"
    assert record["score_unit"] == "normalized_0_1"
    assert record["per_model_scores"] == {"openai/gpt-6.2-astra": 0.75}
    assert record["typical_runtime_sec"] is None


def test_bigcodebench_hard_resolves_explicit_summary_aliases(tmp_path: Path) -> None:
    """Map published Harbor summary aliases with the pinned evaluation model."""
    artifact = tmp_path / "result.json"
    artifact.write_text(
        json.dumps(
            {
                "stats": {
                    "evals": {
                        "codex__bigcodebench_hard_complete": {
                            "reward_stats": {
                                "reward": {
                                    "0.0": ["bigcodebench_17__ofVf932"],
                                    "1.0": ["bigcodebench_1003__mhTpGxY"],
                                }
                            }
                        }
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    export = extract_public_scores(
        get_public_score_source("bigcodebench-hard"), artifact
    )
    first, second = [json.loads(line) for line in export.jsonl.splitlines()]
    assert (first["task_name"], first["per_model_scores"]) == (
        "bigcodebench_1003",
        {"openai/gpt-5-mini-2025-08-07": 1.0},
    )
    assert (second["task_name"], second["per_model_scores"]) == (
        "bigcodebench_17",
        {"openai/gpt-5-mini-2025-08-07": 0.0},
    )
    assert first["score_unit"] == "binary_pass"
    assert first["typical_runtime_sec"] is None


def test_bigcodebench_hard_maps_every_registered_alias_once() -> None:
    """Keep all 145 trial aliases distinct and matched to canonical task names."""
    options = get_public_score_source("bigcodebench-hard").harbor_options
    assert options is not None
    assert options.model_by_evaluation == {
        "codex__bigcodebench_hard_complete": "openai/gpt-5-mini-2025-08-07"
    }
    assert len(options.task_by_trial) == 145
    assert len(set(options.task_by_trial.values())) == 145
    for alias, task in options.task_by_trial.items():
        assert alias.startswith(f"{task}__")
