"""Offline tests for the registered general single-file public score sources."""

import json
from dataclasses import replace
from pathlib import Path

import duckdb
import pytest

from ge_api.services.public_score_extract import extract_public_scores
from ge_api.services.public_score_registry import get_public_score_source
from ge_api.services.tau_task_ids import tau_task_id


def test_beyond_plain_mcp_groups_confirmatory_trials_by_seed(tmp_path: Path) -> None:
    """Separate seeds and take the median of config C trial totals."""
    trial = {
        "task_id": "assignee-ATL-0008",
        "world_seed": 0,
        "sut": "gemma",
        "config": "C",
        "split": "confirmatory",
        "metrics": {"success": 1},
        "steps": [{"ms": 250}, {"ms": 1000}, {"ms": 0}],
    }
    rows = [
        trial,
        dict(trial, config="A", world_seed=1),
        dict(trial, split="exploratory", world_seed=2),
        dict(trial, world_seed=False),
    ]
    (tmp_path / "test_gemma_core.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
    )
    for model, ms, success in (("qwen", 500, 0), ("nemotron", 3000, 1)):
        row = dict(trial, sut=model, steps=[{"ms": ms}], metrics={"success": success})
        (tmp_path / f"test_{model}_core.jsonl").write_text(json.dumps(row))
    (tmp_path / "ext2_gemma_s345.jsonl").write_text(
        json.dumps(dict(trial, world_seed=3, steps=[{"ms": 0}]))
    )
    (tmp_path / "test_qwen_scale_n158.jsonl").write_text(
        json.dumps(dict(trial, world_seed=1))
    )
    spec = get_public_score_source("beyond-plain-mcp")
    export = extract_public_scores(spec, tmp_path)
    records = [json.loads(line) for line in export.jsonl.splitlines()]
    assert [record["task_name"] for record in records] == [
        "test-s0-assignee-ATL-0008",
        "test-s3-assignee-ATL-0008",
    ]
    first, second = records
    assert first["per_model_scores"] == {"gemma": 1, "nemotron": 1, "qwen": 0}
    assert first["score_unit"] == "binary_pass"
    assert first["typical_runtime_sec"] == 1.25
    assert first["runtime_field_name"] == "steps[].ms"
    assert first["runtime_unit"] == "milliseconds"
    assert second["typical_runtime_sec"] is None
    assert json.loads(export.report_json)["excluded_rows"] == 3


def test_mapped_runtime_validates_each_step_of_scored_rows(tmp_path: Path) -> None:
    """A positive sum cannot conceal a negative duration."""
    spec = get_public_score_source("automationbench")
    assert spec.field_map is not None
    mapping = replace(spec.field_map, runtime_col="events[].seconds")
    spec = replace(spec, field_map=mapping)
    path = tmp_path / "attempts.jsonl"
    trial = {"task_name": "task", "model": "base", "passed": 1}
    events = [{"seconds": 10}, {"seconds": -1}]
    path.write_text(
        json.dumps(trial) + "\n" + json.dumps(dict(trial, passed=None, events=events))
    )
    export = extract_public_scores(spec, path)
    assert json.loads(export.jsonl)["typical_runtime_sec"] is None
    assert json.loads(export.report_json)["unscored_rows"] == 1
    path.write_text(json.dumps(dict(trial, events=events)))
    with pytest.raises(ValueError, match="runtime"):
        extract_public_scores(spec, path)


def test_mapped_globs_validate_and_count_overlapping_files_once(tmp_path: Path) -> None:
    """Validate each pattern and deduplicate paths before averaging scores."""
    spec = get_public_score_source("wildbench")
    assert spec.field_map is not None
    with pytest.raises(ValueError, match="file_glob"):
        replace(spec.field_map, file_glob=("*.json", "../*.json"))
    mapping = replace(spec.field_map, file_glob=("*.json", "a*.json"))
    for name, score in (("a", 1), ("b", 10)):
        row = {"session_id": "s", "model_test": "m", "score": score}
        (tmp_path / f"{name}.json").write_text(json.dumps([row]))
    export = extract_public_scores(replace(spec, field_map=mapping), tmp_path)
    assert json.loads(export.jsonl)["per_model_scores"] == {"m": 0.5}


def test_otel_bench_extracts_pass_rate_and_median_runtime(tmp_path: Path) -> None:
    """Aggregate OTel-Bench attempts per model and convert Duration to seconds."""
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
    assert record["typical_runtime_sec"] == 300.0
    assert record["runtime_field_name"] == "Duration"
    assert record["runtime_unit"] == "nanoseconds"
    assert json.loads(export.report_json)["runtime_task_count"] == 1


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
    assert record["task_name"] == "t1-bushing"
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


def test_robocode_filters_black_box_methods_and_aggregates_parquets(
    tmp_path: Path,
) -> None:
    """Keep only strict black-box AgenticGenPlan runs across parquet files."""
    with duckdb.connect(":memory:") as con:
        con.execute(
            """
            CREATE TABLE r1 (
                method_id VARCHAR, model VARCHAR, environment VARCHAR,
                solve_rate DOUBLE, gen_wall_time_s DOUBLE
            );
            INSERT INTO r1 VALUES
                ('astra', 'GPT-6 Astra', 'balancebeam3d', 0.6, 100.0),
                ('astra', 'GPT-6 Astra', 'balancebeam3d', 1.0, 200.0),
                ('astra-source', 'GPT-6 Astra', 'balancebeam3d', 0.9, 50.0),
                ('planner', '', 'balancebeam3d', 0.1, NULL);
            CREATE TABLE r2 (
                method_id VARCHAR, model VARCHAR, environment VARCHAR,
                solve_rate DOUBLE, gen_wall_time_s DOUBLE
            );
            INSERT INTO r2 VALUES
                ('opus5', 'Opus 5', 'balancebeam3d', 0.5, 400.0),
                ('opus5-source', 'Opus 5', 'balancebeam3d', 0.9, 10.0),
                ('llmgenplan', 'Opus 5', 'balancebeam3d', 0.2, NULL);
            """
        )
        con.execute(f"COPY r1 TO '{tmp_path / 'astra.parquet'}' (FORMAT PARQUET)")
        con.execute(f"COPY r2 TO '{tmp_path / 'opus5.parquet'}' (FORMAT PARQUET)")

    export = extract_public_scores(get_public_score_source("robocode"), tmp_path)
    (record,) = [json.loads(line) for line in export.jsonl.splitlines()]
    report = json.loads(export.report_json)
    assert record["task_name"] == "balancebeam3d"
    assert record["score_unit"] == "normalized_0_1"
    assert record["per_model_scores"] == pytest.approx({"astra": 0.8, "opus5": 0.5})
    assert record["typical_runtime_sec"] == 200.0
    assert record["runtime_field_name"] == "gen_wall_time_s"
    assert record["runtime_unit"] == "seconds"
    assert report["excluded_rows"] == 4
    assert report["model_count"] == 2


def test_robocode_suffixes_only_the_variable_count_environments(
    tmp_path: Path,
) -> None:
    """Append _generalized to variable-count envs and keep fixed-count envs bare."""
    with duckdb.connect(":memory:") as con:
        con.execute(
            """
            CREATE TABLE runs (
                method_id VARCHAR, environment VARCHAR,
                solve_rate DOUBLE, gen_wall_time_s DOUBLE
            );
            INSERT INTO runs VALUES
                ('astra', 'clutteredretrieval2d', 0.4, 10.0),
                ('astra', 'balancebeam3d', 0.6, 20.0);
            """
        )
        con.execute(f"COPY runs TO '{tmp_path / 'astra.parquet'}' (FORMAT PARQUET)")
    export = extract_public_scores(get_public_score_source("robocode"), tmp_path)
    names = {json.loads(line)["task_name"] for line in export.jsonl.splitlines()}
    assert names == {"clutteredretrieval2d_generalized", "balancebeam3d"}


def test_appsci_bench_maps_l3_labels_and_leaves_other_levels(
    tmp_path: Path,
) -> None:
    """Map an L3 display label to its slug and keep a non-L3 label unmapped."""
    artifact = tmp_path / "results.csv"
    artifact.write_text(
        "Task,Model ,Task Accuracy,Valid/Invalid,User\n"
        "Airline,m,0.8,VALID,L3\n"
        "Airline,m,0.2,VALID,L1\n"
        "Airline,m,0.9,INVALID,L3\n",
        encoding="utf-8",
    )
    export = extract_public_scores(get_public_score_source("appsci-bench"), artifact)
    names = {json.loads(line)["task_name"] for line in export.jsonl.splitlines()}
    report = json.loads(export.report_json)
    assert names == {"airline_rebooking-l3", "Airline"}
    assert report["excluded_rows"] == 1


def test_longtail_swe_uses_agent_config_id_and_handles_null_resolved(
    tmp_path: Path,
) -> None:
    """Group multi-file parquet rows by agent_config_id and count null outcomes."""
    with duckdb.connect(":memory:") as con:
        con.execute(
            """
            CREATE TABLE m1 (
                instance_id VARCHAR, agent_config_id VARCHAR,
                model VARCHAR, resolved BIGINT
            );
            INSERT INTO m1 VALUES
                ('org__repo-1', 'swelike__deepseek-v4-flash-max',
                 'deepseek/deepseek-v4-flash-0731', 1),
                ('org__repo-1', 'swelike__deepseek-v4-flash-max',
                 'deepseek_v4_flash', 0);
            CREATE TABLE m2 (
                instance_id VARCHAR, agent_config_id VARCHAR,
                model VARCHAR, resolved BIGINT
            );
            INSERT INTO m2 VALUES
                ('org__repo-1', 'swelike__gpt-6.1-sol-high', 'gpt-6.1-sol', 1),
                ('org__repo-1', 'swelike__gpt-6.1-sol-high', 'gpt-6.1-sol', NULL);
            """
        )
        con.execute(f"COPY m1 TO '{tmp_path / 'm1.parquet'}' (FORMAT PARQUET)")
        con.execute(f"COPY m2 TO '{tmp_path / 'm2.parquet'}' (FORMAT PARQUET)")

    export = extract_public_scores(get_public_score_source("longtail-swe"), tmp_path)
    (record,) = [json.loads(line) for line in export.jsonl.splitlines()]
    report = json.loads(export.report_json)
    assert record["task_name"] == "org__repo-1"
    assert record["score_unit"] == "pass_rate"
    assert record["per_model_scores"] == {
        "swelike__deepseek-v4-flash-max": 0.5,
        "swelike__gpt-6.1-sol-high": 1.0,
    }
    assert record["typical_runtime_sec"] is None
    assert record["runtime_field_name"] is None
    assert record["runtime_unit"] is None
    assert report["unscored_rows"] == 1
    assert report["model_count"] == 2


def test_whatworkedbench_averages_eight_measurement_attempts(tmp_path: Path) -> None:
    """Keep failed submissions scored zero and exclude runs with other budgets."""
    artifact = tmp_path / "agent_results.json"
    rows = [
        {
            "instance": "co2",
            "job_id": job,
            "model": "deepseek-v4-pro",
            "budget": budget,
            "artifact_valid": valid,
            "score": {"effect_recovery": score},
        }
        for job, budget, valid, score in (
            ("co2_code_b4_r0", 4, True, 0.9),
            ("co2_code_b8_r0_sched1", 8, False, 0.0),
            ("main_co2_b8_r1", 8, False, 0.0),
            ("main_co2_b8_r2", 8, True, 0.6),
        )
    ]
    artifact.write_text(json.dumps(rows), encoding="utf-8")
    export = extract_public_scores(get_public_score_source("whatworkedbench"), artifact)
    record = json.loads(export.jsonl)
    assert record["task_name"] == "co2"
    assert record["per_model_scores"] == pytest.approx({"deepseek-v4-pro": 0.2})
    assert json.loads(export.report_json)["excluded_rows"] == 1


def test_wildbench_combines_model_files_and_scales_wb_scores(tmp_path: Path) -> None:
    """Join model files by session and normalize the one-to-ten score."""
    for model, score in (("alpha", "1"), ("beta", "7"), ("gamma", "10")):
        row = {"session_id": "ae006110bb364606", "model_test": model, "score": score}
        (tmp_path / f"{model}.json").write_text(json.dumps([row]), encoding="utf-8")
    export = extract_public_scores(get_public_score_source("wildbench"), tmp_path)
    record = json.loads(export.jsonl)
    assert record["task_name"] == "ae006110bb364606"
    assert record["per_model_scores"] == pytest.approx(
        {"alpha": 0, "beta": 2 / 3, "gamma": 1}
    )
    assert json.loads(export.report_json)["multi_model_task_count"] == 1


def test_a_mapped_task_id_is_still_slugified(tmp_path: Path) -> None:
    """Slugify the value returned by task_id_map."""
    from ge_api.services.public_score_adapters import PublicScoreFieldMap, ScoreUnit
    from ge_api.services.public_score_registry import PublicScoreSourceSpec

    spec = PublicScoreSourceSpec(
        benchmark="example",
        adapter_id="hf_github_per_task",
        source_url="https://example.com/" + "a" * 40 + "/rows.jsonl",
        source_revision="a" * 40,
        score_unit=ScoreUnit.PASS_RATE,
        artifact_path_hint="rows.jsonl",
        notes="A mapped value is slugified.",
        field_map=PublicScoreFieldMap(
            task_id_col="task",
            model_col="model",
            score_col="score",
            task_id_map={"A": "Some Value"},
            task_id_slugify=True,
        ),
    )
    artifact = tmp_path / "rows.jsonl"
    artifact.write_text(
        json.dumps({"task": "A", "model": "m", "score": 1}) + "\n", encoding="utf-8"
    )
    export = extract_public_scores(spec, artifact)
    (record,) = [json.loads(line) for line in export.jsonl.splitlines()]
    assert record["task_name"] == "Some-Value"


def test_automationbench_slugifies_task_names_and_keeps_binary_pass(
    tmp_path: Path,
) -> None:
    """Slugify dot/underscore task IDs, keep binary passed, and median model_time_s."""
    artifact = tmp_path / "tasks_all.csv"
    artifact.write_text(
        "task_name,model,passed,score,model_time_s\n"
        "Sales.Update_Contact_Phone,base,0,0.5,120.0\n"
        "Sales.Update_Contact_Phone,gemma,1,1.0,240.0\n",
        encoding="utf-8",
    )
    export = extract_public_scores(get_public_score_source("automationbench"), artifact)
    (record,) = [json.loads(line) for line in export.jsonl.splitlines()]
    assert record["task_name"] == "sales-update-contact-phone"
    assert record["score_unit"] == "binary_pass"
    assert record["per_model_scores"] == {"base": 0.0, "gemma": 1.0}
    assert record["typical_runtime_sec"] == 180.0
    assert record["runtime_field_name"] == "model_time_s"
    assert record["runtime_unit"] == "seconds"


def test_deepsearchqa_filters_completed_maps_ids_and_converts_ms(
    tmp_path: Path,
) -> None:
    """Keep completed rows, map deepsearchqa-N to dsqa-NNN, and convert ms to s."""
    artifact = tmp_path / "results.jsonl"
    rows = [
        {
            "taskId": "deepsearchqa-5",
            "model": "minimax/minimax-m3",
            "score": 0.75,
            "durationMs": 4000,
            "status": "completed",
            "gradable": True,
        },
        {
            "taskId": "deepsearchqa-5",
            "model": "minimax/minimax-m3",
            "score": 0.25,
            "durationMs": 6000,
            "status": "completed",
            "gradable": True,
        },
        {
            "taskId": "deepsearchqa-5",
            "model": "minimax/minimax-m3",
            "score": 0.0,
            "durationMs": 1000,
            "status": "completed",
            "gradable": False,
        },
        {
            "taskId": "deepsearchqa-5",
            "model": "",
            "score": 0.0,
            "durationMs": 9000,
            "status": "timed_out",
            "gradable": True,
        },
    ]
    artifact.write_text(
        "\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8"
    )
    export = extract_public_scores(get_public_score_source("deepsearchqa"), artifact)
    (record,) = [json.loads(line) for line in export.jsonl.splitlines()]
    report = json.loads(export.report_json)
    assert record["task_name"] == "dsqa-005"
    assert record["score_unit"] == "normalized_0_1"
    assert record["per_model_scores"] == pytest.approx({"minimax/minimax-m3": 0.5})
    assert record["typical_runtime_sec"] == 5.0
    assert record["runtime_field_name"] == "durationMs"
    assert record["runtime_unit"] == "milliseconds"
    assert report["excluded_rows"] == 2


def _harbor_trial(task: str, model: str, reward: float) -> str:
    """Build a Harbor trial with a one-second agent execution."""
    return json.dumps(
        {
            "task_name": task,
            "config": {"agent": {"model_name": model}},
            "verifier_result": {"rewards": {"reward": reward}},
            "agent_execution": {
                "started_at": "2026-01-01T00:00:00+00:00",
                "finished_at": "2026-01-01T00:00:01+00:00",
            },
        }
    )


def test_tau_slug_hashes_the_long_telecom_ids() -> None:
    """Keep a short id whole and suffix a long one with the raw id's sha1."""
    assert tau_task_id("0|airline") == "airline-0"
    long_id = (
        "[mms_issue]airplane_mode_on|bad_network_preference|bad_wifi_calling|"
        "break_apn_mms_setting|break_app_both_permissions|data_mode_off|"
        "data_usage_exceeded|unseat_sim_card|"
        "user_abroad_roaming_disabled_on[PERSONA:Hard]"
    )
    slug = tau_task_id(long_id + "|telecom")
    assert slug is not None and slug.endswith("-c80b3b90")


def test_tau2_bench_v2_maps_meta_ids_and_keeps_runtime(tmp_path: Path) -> None:
    """Map meta.task_id plus the domain, and skip a row that omits the id."""
    artifact = tmp_path
    row = {
        "task_name": "airline",
        "meta": {"task_id": "0", "duration_seconds": 12.5},
        "model_path": "org/model-a",
        "eval_result": {"score": 1.0},
    }
    (artifact / "a.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")
    row["model_path"] = "org/model-b"
    row["eval_result"] = {"score": 0.0}
    row["meta"] = {"id": 0, "duration_seconds": 9.0}
    (artifact / "b.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")
    spec = get_public_score_source("tau2-bench-v2")
    assert spec.artifact_path_hint == "."
    export = extract_public_scores(spec, artifact / spec.artifact_path_hint)
    (record,) = [json.loads(line) for line in export.jsonl.splitlines()]
    assert record["task_name"] == "airline-0"
    assert record["per_model_scores"] == {"org/model-a": 1.0}
    assert record["typical_runtime_sec"] == 12.5
    assert json.loads(export.report_json)["excluded_rows"] == 1


def test_tau3_bench_uses_the_same_id_mapping(tmp_path: Path) -> None:
    """tau3-bench reads the same trajectories and maps the joined id the same way."""
    artifact = tmp_path
    (artifact / "a.jsonl").write_text(
        json.dumps(
            {
                "task_name": "retail",
                "meta": {"task_id": "12", "duration_seconds": 3.0},
                "model_path": "org/model-a",
                "eval_result": {"score": 1.0},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    spec = get_public_score_source("tau3-bench")
    assert spec.artifact_path_hint == "."
    export = extract_public_scores(spec, artifact / spec.artifact_path_hint)
    (record,) = [json.loads(line) for line in export.jsonl.splitlines()]
    assert record["task_name"] == "retail-12"
    assert record["typical_runtime_sec"] == 3.0


def test_tau_long_telecom_id_keeps_its_hash_and_a_missing_domain_is_dropped(
    tmp_path: Path,
) -> None:
    """Hash the long telecom ids, and drop a row whose domain column is absent."""
    artifact = tmp_path
    rows = [
        {
            "task_name": "telecom",
            "meta": {
                "task_id": (
                    "[mms_issue]airplane_mode_on|bad_network_preference|"
                    "bad_wifi_calling|break_apn_mms_setting|"
                    "break_app_both_permissions|data_mode_off|"
                    "data_usage_exceeded|unseat_sim_card|"
                    "user_abroad_roaming_disabled_on[PERSONA:Hard]"
                ),
                "duration_seconds": 4.0,
            },
            "model_path": "org/model-a",
            "eval_result": {"score": 1.0},
        },
        {
            "meta": {"task_id": "9999", "duration_seconds": 2.0},
            "model_path": "org/model-a",
            "eval_result": {"score": 0.0},
        },
        {
            "meta": {
                "task_id": "[mms_issue]airplane_mode_on|data_mode_off",
                "duration_seconds": 2.0,
            },
            "model_path": "org/model-a",
            "eval_result": {"score": 1.0},
        },
    ]
    (artifact / "a.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
    )
    spec = get_public_score_source("tau2-bench-v2")
    assert spec.artifact_path_hint == "."
    export = extract_public_scores(spec, artifact / spec.artifact_path_hint)
    records = {
        record["task_name"]: record
        for record in (json.loads(line) for line in export.jsonl.splitlines())
    }
    assert (
        records[
            "telecom-mms-issue-airplane-mode-on-bad-network-preference-bad-wifi-"
            "calling-break-apn-m-c80b3b90"
        ]["per_model_scores"]["org/model-a"]
        == 1.0
    )
    assert set(records) == {
        "telecom-mms-issue-airplane-mode-on-bad-network-preference-bad-wifi-"
        "calling-break-apn-m-c80b3b90"
    }
    assert json.loads(export.report_json)["excluded_rows"] == 2


def test_finance_agent_reads_job_dir_runtime(tmp_path: Path) -> None:
    """Drop the financeagent- prefix and time the trial from agent_execution."""
    trial = tmp_path / "trial1" / "financeagent-0__abc"
    trial.mkdir(parents=True)
    (trial / "result.json").write_text(
        _harbor_trial("financeagent-0", "openai/gpt-5.2-2025-12-11", 1.0),
        encoding="utf-8",
    )
    export = extract_public_scores(
        get_public_score_source("vals-ai/finance-agent-benchmark"), tmp_path / "trial1"
    )
    (record,) = [json.loads(line) for line in export.jsonl.splitlines()]
    assert record["task_name"] == "0"
    assert record["per_model_scores"] == {"openai/gpt-5.2-2025-12-11": 1.0}
    assert record["typical_runtime_sec"] == 1.0


def test_research_code_bench_reads_two_job_levels(tmp_path: Path) -> None:
    """Average nested trials per model and ignore the parent job summary."""
    jobs = (("job-a", "openai/gpt-4.1-mini"), ("job-b", "openai/gpt-4o-mini"))
    for job, model in jobs:
        trial = tmp_path / "harbor_parity" / job / "trial"
        trial.mkdir(parents=True)
        (trial / "result.json").write_text(
            _harbor_trial("paper_task_1", model, 1.0), encoding="utf-8"
        )
    repeat = tmp_path / "harbor_parity" / "job-a" / "gpt-4.1-mini-repeat"
    repeat.mkdir()
    (repeat / "result.json").write_text(
        _harbor_trial("paper_task_1", "openai/gpt-4.1-mini", 0.0), encoding="utf-8"
    )
    (tmp_path / "harbor_parity" / "job-a" / "result.json").write_text(
        json.dumps({"stats": {}}), encoding="utf-8"
    )
    export = extract_public_scores(
        get_public_score_source("PatrickHua/ResearchCodeBench"),
        tmp_path / "harbor_parity",
    )
    (record,) = [json.loads(line) for line in export.jsonl.splitlines()]
    assert record["task_name"] == "paper_task_1"
    assert record["per_model_scores"]["openai/gpt-4.1-mini"] == 0.5
    assert record["per_model_scores"]["openai/gpt-4o-mini"] == 1.0
    assert record["typical_runtime_sec"] == 1.0


def test_simpleqa_pads_task_ids(tmp_path: Path) -> None:
    """Map simpleqa-N to the zero-padded Dev source_task_id."""
    trial = tmp_path / "job" / "simpleqa-7__abc"
    trial.mkdir(parents=True)
    (trial / "result.json").write_text(
        _harbor_trial("simpleqa-7", "anthropic/claude-opus-4-6", 1.0),
        encoding="utf-8",
    )
    export = extract_public_scores(
        get_public_score_source("openai/simpleqa"), tmp_path / "job"
    )
    (record,) = [json.loads(line) for line in export.jsonl.splitlines()]
    assert record["task_name"] == "simpleqa-0007"
    assert record["typical_runtime_sec"] == 1.0
