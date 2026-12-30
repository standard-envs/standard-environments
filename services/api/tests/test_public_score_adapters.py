"""Unit tests for public per-task scores."""

import csv
import json
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest

from ge_api.services.public_score_adapters import (
    PUBLIC_SCORE_ADAPTERS,
    HarborScoreOptions,
    PublicScoreFieldMap,
    PublicScoreSource,
    RuntimeUnit,
    ScoreScale,
    ScoreUnit,
    resolve_public_score_adapter,
)

_SOURCE = PublicScoreSource(
    benchmark="example",
    source_url="https://example.org/results",
    source_revision="2026-12-29",
    score_unit=ScoreUnit.NORMALIZED_0_1,
)
_MAPPING = PublicScoreFieldMap(task_id_col="task", model_col="model", score_col="score")


def test_tabular_scores_weight_models_equally(tmp_path: Path) -> None:
    """Average repeated trials by model and convert measured milliseconds."""
    path = tmp_path / "scores.csv"
    path.write_text(
        "task,model,percentage,elapsed_ms\n"
        "first,beta,90,4000\n"
        "first,alpha,20,\n"
        "first,alpha,40,2000\n"
        "second,beta,75,0\n",
        encoding="utf-8",
    )
    mapping = PublicScoreFieldMap(
        task_id_col="task",
        model_col="model",
        score_col="percentage",
        score_scale=ScoreScale(maximum=100),
        runtime_col="elapsed_ms",
        runtime_unit=RuntimeUnit.MILLISECONDS,
    )
    result = resolve_public_score_adapter("hf_github_per_task")(
        path, _SOURCE, mapping=mapping
    )

    first, second = result.records
    assert list(first.per_model_scores) == ["alpha", "beta"]
    assert first.per_model_scores == pytest.approx({"alpha": 0.3, "beta": 0.9})
    assert (first.weakest_model, first.strongest_model) == ("alpha", "beta")
    assert (first.weakest_score, first.strongest_score) == pytest.approx((0.3, 0.9))
    assert (first.mean_score, first.median_score) == pytest.approx((0.6, 0.6))
    assert first.model_count == 2
    assert (
        first.typical_runtime_sec,
        first.runtime_field_name,
        first.runtime_unit,
    ) == (
        3.0,
        "elapsed_ms",
        RuntimeUnit.MILLISECONDS,
    )
    assert second.model_count == 1
    assert second.typical_runtime_sec is None
    assert second.runtime_field_name is None
    assert second.runtime_unit is None
    assert result.summary.task_count == 2
    assert result.summary.model_count == 2
    assert result.summary.single_model_task_count == 1
    assert result.summary.multi_model_task_count == 1
    assert result.summary.runtime_task_count == 1


def test_nanosecond_measurements_keep_fractional_seconds(tmp_path: Path) -> None:
    """Exclude zero measurements and reject negative durations."""
    assert "nanoseconds" in set(RuntimeUnit)
    mapping = replace(
        _MAPPING, runtime_col="elapsed", runtime_unit=RuntimeUnit.NANOSECONDS
    )
    adapter = resolve_public_score_adapter("hf_github_per_task")
    path = tmp_path / "scores.csv"
    header = "task,model,score,elapsed\n"
    path.write_text(header + "one,m,1,0\none,m,0,125000000\n", encoding="utf-8")
    (record,) = adapter(path, _SOURCE, mapping=mapping).records
    assert record.typical_runtime_sec == 0.125
    assert record.runtime_unit == RuntimeUnit.NANOSECONDS

    path.write_text(header + "one,m,1,-1\n", encoding="utf-8")
    with pytest.raises(ValueError, match="positive, finite seconds"):
        adapter(path, _SOURCE, mapping=mapping)


@pytest.mark.parametrize(
    ("filename", "content", "records_key"),
    [
        (
            "scores.json",
            '{"results":{"trials":[{"task":"one","model":"m","score":0.7}]}}',
            "results.trials",
        ),
        ("scores.jsonl", '{"task":"one","model":"m","score":0.7}\n\n', None),
        ("scores.tsv", "task\tmodel\tscore\none\tm\t0.7\n", None),
    ],
)
def test_mapped_source_formats(
    tmp_path: Path, filename: str, content: str, records_key: str | None
) -> None:
    """Decode mapped JSON, JSONL and TSV into the same normalized score."""
    path = tmp_path / filename
    path.write_text(content, encoding="utf-8")
    result = resolve_public_score_adapter("hf_github_per_task")(
        path, _SOURCE, mapping=replace(_MAPPING, records_key=records_key)
    )
    (record,) = result.records
    assert (record.task_name, record.strongest_model, record.strongest_score) == (
        "one",
        "m",
        0.7,
    )
    assert (record.source_adapter, record.source_url, record.source_revision) == (
        "hf_github_per_task",
        "https://example.org/results",
        "2026-12-29",
    )


def test_mapped_source_counts_filtered_and_missing_scores(tmp_path: Path) -> None:
    """Skip excluded and unmeasured rows and keep an eligible zero score."""
    path = tmp_path / "scores.csv"
    path.write_text(
        "task,model,score,status\n"
        "one,m,0,VALID\n"
        "one,excluded,0.9,INVALID\n"
        "two,unscored,,VALID\n"
        "three,m,0.9,VALID*\n",
        encoding="utf-8",
    )
    mapping = replace(
        _MAPPING,
        eligibility_col="status",
        eligible_values=frozenset({"VALID", "VALID*"}),
    )
    result = resolve_public_score_adapter("hf_github_per_task")(
        path, _SOURCE, mapping=mapping
    )

    assert [(r.task_name, r.per_model_scores) for r in result.records] == [
        ("one", {"m": 0.0}),
        ("three", {"m": 0.9}),
    ]
    assert result.summary.excluded_rows == 1
    assert result.summary.unscored_rows == 1


@pytest.mark.parametrize(
    ("value", "unit", "message"),
    [
        ("nan", ScoreUnit.NORMALIZED_0_1, "finite"),
        ("inf", ScoreUnit.NORMALIZED_0_1, "finite"),
        ("-0.1", ScoreUnit.NORMALIZED_0_1, "outside"),
        ("1.01", ScoreUnit.NORMALIZED_0_1, "outside"),
        ("garbage", ScoreUnit.NORMALIZED_0_1, "numeric"),
        ("0.5", ScoreUnit.BINARY_PASS, "binary_pass"),
    ],
)
def test_mapped_source_rejects_invalid_scores(
    tmp_path: Path, value: str, unit: ScoreUnit, message: str
) -> None:
    """Reject malformed values, nonfinite values and violations of the chosen unit."""
    path = tmp_path / "scores.csv"
    path.write_text(f"task,model,score\none,m,{value}\n", encoding="utf-8")
    with pytest.raises(ValueError, match=message):
        resolve_public_score_adapter("hf_github_per_task")(
            path, replace(_SOURCE, score_unit=unit), mapping=_MAPPING
        )


def _trial(task: str, score: float) -> dict[str, object]:
    """Mirror the persisted Harbor trial payload fields used by the adapter."""
    return {
        "task_name": task,
        "trial_name": f"{task}__abCdefG",
        "config": {
            "agent": {"model_name": "example/model", "override_timeout_sec": 600}
        },
        "agent_info": {"model_info": {"name": "model"}},
        "verifier_result": {"rewards": {"reward": score}},
        "agent_execution": None,
    }


def test_harbor_directory_keeps_measured_single_model_trials(tmp_path: Path) -> None:
    """Read trial files once and ignore declared timeouts."""
    measured = _trial("one", 1.0)
    measured["agent_execution"] = {
        "started_at": "2026-12-29T12:00:00.250Z",
        "finished_at": "2026-12-29T12:00:05.750Z",
    }
    unmeasured = _trial("two", 0.0)
    for name, trial in (("trial_b", measured), ("trial_a", unmeasured)):
        child = tmp_path / name
        child.mkdir()
        (child / "result.json").write_text(json.dumps(trial), encoding="utf-8")
    (tmp_path / "result.json").write_text(
        json.dumps({"trial_results": [_trial("different", 1.0)]}), encoding="utf-8"
    )
    source = replace(_SOURCE, score_unit=ScoreUnit.BINARY_PASS)
    result = resolve_public_score_adapter("harbor_parity")(tmp_path, source)

    assert [r.task_name for r in result.records] == ["one", "two"]
    first, second = result.records
    assert first.per_model_scores == {"example/model": 1.0}
    assert first.model_count == 1
    assert first.strongest_score == first.weakest_score == 1.0
    assert first.typical_runtime_sec == 5.5
    assert first.runtime_field_name == "agent_execution"
    assert first.runtime_unit == RuntimeUnit.SECONDS
    assert second.typical_runtime_sec is None
    assert result.summary.model_count == 1
    assert result.summary.single_model_task_count == 2
    assert result.summary.multi_model_task_count == 0


@pytest.mark.parametrize("mark_on_verifier", [False, True], ids=["trial", "verifier"])
def test_harbor_embedded_trials_exclude_invalid_rewards(
    tmp_path: Path, mark_on_verifier: bool
) -> None:
    """Exclude the reward under either Harbor validity marker."""
    marked_trial = _trial("two", 1.0)
    if mark_on_verifier:
        marked_trial["verifier_result"] = {
            "rewards": {"reward": 1.0},
            "reward_valid": False,
        }
    else:
        marked_trial["reward_valid"] = False
    path = tmp_path / "result.json"
    path.write_text(
        json.dumps(
            {
                "trial_results": [
                    _trial("one", 0.0),
                    marked_trial,
                ]
            }
        ),
        encoding="utf-8",
    )
    result = resolve_public_score_adapter("harbor_parity")(path, _SOURCE)

    assert [record.task_name for record in result.records] == ["one"]
    (record,) = result.records
    assert record.per_model_scores == {"example/model": 0.0}
    assert result.summary.excluded_rows == 1


def test_harbor_summary_uses_exact_alias_mapping(tmp_path: Path) -> None:
    """Resolve shortened trial aliases without guessing the publication task name."""
    path = tmp_path / "result.json"
    path.write_text(
        json.dumps(
            {
                "stats": {
                    "evals": {
                        "agent__dataset": {
                            "reward_stats": {
                                "reward": {
                                    "0.0": ["truncated_task__aBCdefG"],
                                    "1.0": ["truncated_task__hIJklmN"],
                                }
                            }
                        }
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    options = HarborScoreOptions(
        model_by_evaluation={"agent__dataset": "example/model"},
        task_by_trial={
            "truncated_task__aBCdefG": "truncated_task_has_a_longer_upstream_name",
            "truncated_task__hIJklmN": "truncated_task_has_a_longer_upstream_name",
        },
    )
    source = replace(_SOURCE, score_unit=ScoreUnit.PASS_RATE)
    read_harbor = resolve_public_score_adapter("harbor_parity")
    (record,) = read_harbor(path, source, harbor=options).records
    assert record.task_name == "truncated_task_has_a_longer_upstream_name"
    assert record.per_model_scores == {"example/model": 0.5}
    assert record.typical_runtime_sec is None

    with pytest.raises(ValueError, match="task for trial truncated_task"):
        read_harbor(path, source, harbor=replace(options, task_by_trial={}))


def test_registry_resolves_both_adapters() -> None:
    """Return each registered adapter and reject an unknown ID."""
    assert set(PUBLIC_SCORE_ADAPTERS) == {"harbor_parity", "hf_github_per_task"}
    assert (
        resolve_public_score_adapter("harbor_parity")
        is PUBLIC_SCORE_ADAPTERS["harbor_parity"]
    )
    assert (
        resolve_public_score_adapter("hf_github_per_task")
        is PUBLIC_SCORE_ADAPTERS["hf_github_per_task"]
    )
    with pytest.raises(ValueError, match="unknown public score adapter"):
        resolve_public_score_adapter("example")


@pytest.mark.parametrize(("extension", "delimiter"), [("csv", ","), ("tsv", "\t")])
def test_delimited_binary_outcomes_match_json(
    tmp_path: Path, extension: str, delimiter: str
) -> None:
    """Decode delimited booleans emitted by the CSV writer like JSON booleans."""
    rows = [
        {"task": "one", "model": "alpha", "score": True},
        {"task": "one", "model": "beta", "score": False},
    ]
    table_path = tmp_path / f"scores.{extension}"
    with table_path.open("w", encoding="utf-8", newline="") as file:
        writer = csv.DictWriter(
            file, fieldnames=["task", "model", "score"], delimiter=delimiter
        )
        writer.writeheader()
        writer.writerows(rows)
    json_path = tmp_path / "scores.json"
    json_path.write_text(json.dumps(rows), encoding="utf-8")
    source = replace(_SOURCE, score_unit=ScoreUnit.BINARY_PASS)
    adapter = resolve_public_score_adapter("hf_github_per_task")

    expected = adapter(json_path, source, mapping=_MAPPING)
    assert expected.records[0].per_model_scores == {"alpha": 1.0, "beta": 0.0}
    try:
        observed = adapter(table_path, source, mapping=_MAPPING)
    except ValueError as exc:
        pytest.fail(f"{extension} failed to decode a binary outcome: {exc}")
    assert observed == expected


def test_snapshot_keeps_model_scores_consistent_with_extrema(tmp_path: Path) -> None:
    """Keep published extrema tied to the normalized scores after return."""
    path = tmp_path / "scores.csv"
    path.write_text("task,model,score\none,alpha,1\none,beta,0.4\n", encoding="utf-8")
    result = resolve_public_score_adapter("hf_github_per_task")(
        path, _SOURCE, mapping=_MAPPING
    )
    (record,) = result.records

    with pytest.raises(TypeError):
        cast(dict[str, float], record.per_model_scores)["alpha"] = 0.0
    assert record.strongest_score == record.per_model_scores["alpha"] == 1.0


def test_mapped_source_prepends_task_id_prefix(tmp_path: Path) -> None:
    """Prefix valid task IDs while leaving missing or invalid IDs untouched."""
    path = tmp_path / "scores.jsonl"
    path.write_text(
        '{"task":"001","model":"m","score":0.5}\n'
        '{"task":null,"model":"m","score":null}\n',
        encoding="utf-8",
    )
    mapping = replace(_MAPPING, task_id_prefix="test-")
    result = resolve_public_score_adapter("hf_github_per_task")(
        path, _SOURCE, mapping=mapping
    )
    (record,) = result.records
    assert record.task_name == "test-001"
    assert record.per_model_scores == {"m": 0.5}
    assert result.summary.unscored_rows == 1


@pytest.mark.parametrize("prefix", ["", "   ", "test\0-"])
def test_field_map_rejects_invalid_task_id_prefix(prefix: str) -> None:
    """Reject empty, whitespace-only or NUL-containing task ID prefixes."""
    with pytest.raises(ValueError, match="task_id_prefix"):
        replace(_MAPPING, task_id_prefix=prefix)


def test_mapped_source_applies_task_id_transforms_in_order(tmp_path: Path) -> None:
    """Prefix, map by a second column, slugify, then lowercase the task id."""
    path = tmp_path / "scores.csv"
    path.write_text(
        "task,level,model,score\nT1,L3,m,0.5\nSales.Update_Phone,L1,m,0.2\n",
        encoding="utf-8",
    )
    mapping = replace(
        _MAPPING,
        task_id_prefix="x-",
        task_id_from_col="level",
        task_id_from_sep="|",
        task_id_map={"x-T1|L3": "x-Stem"},
        task_id_slugify=True,
        task_id_lowercase=True,
    )
    result = resolve_public_score_adapter("hf_github_per_task")(
        path, _SOURCE, mapping=mapping
    )
    names = {record.task_name for record in result.records}
    assert names == {"x-stem", "x-sales-update-phone"}


@pytest.mark.parametrize(
    "kwargs",
    [
        {"task_id_map": {"": "stem"}},
        {"task_id_map": {"T1": ""}},
        {"task_id_map": {"T1\x00": "stem"}},
        {"task_id_map": {"a": "stem", "b": "stem"}},
        {"task_id_from_col": "level"},
        {"task_id_from_sep": "|"},
        {"task_id_from_col": "", "task_id_from_sep": "|", "task_id_map": {"a": "b"}},
    ],
)
def test_field_map_rejects_invalid_task_id_transform(kwargs: dict[str, object]) -> None:
    """Reject blank, NUL, ambiguous or unpaired task id transform settings."""
    with pytest.raises(ValueError, match="task_id"):
        replace(_MAPPING, **cast(Any, kwargs))


def test_mapped_source_still_rejects_invalid_task_id_with_prefix(
    tmp_path: Path,
) -> None:
    """Keep rejecting blank or non-string task IDs on scored rows when prefixed."""
    path = tmp_path / "scores.jsonl"
    path.write_text('{"task":"  ","model":"m","score":0.5}\n', encoding="utf-8")
    with pytest.raises(ValueError, match="task_name"):
        resolve_public_score_adapter("hf_github_per_task")(
            path, _SOURCE, mapping=replace(_MAPPING, task_id_prefix="test-")
        )


def test_mapped_directory_aggregates_matching_files_in_order(tmp_path: Path) -> None:
    """Read matching files in sorted relative order and skip non-matching entries."""
    (tmp_path / "b.csv").write_text(
        "task,model,score,elapsed_s\nt1,beta,0.8,30\nt2,beta,0.4,10\n",
        encoding="utf-8",
    )
    (tmp_path / "a.csv").write_text(
        "task,model,score,elapsed_s\nt1,alpha,0.2,10\n",
        encoding="utf-8",
    )
    (tmp_path / "ignored.csv").write_text(
        "task,model,score,elapsed_s\nt3,gamma,999,1\n",
        encoding="utf-8",
    )
    (tmp_path / "subdir.part").mkdir()
    mapping = replace(
        _MAPPING,
        file_glob="[ab].csv",
        runtime_col="elapsed_s",
        runtime_unit=RuntimeUnit.SECONDS,
    )
    result = resolve_public_score_adapter("hf_github_per_task")(
        tmp_path, _SOURCE, mapping=mapping
    )

    first, second = result.records
    assert (first.task_name, first.per_model_scores, first.typical_runtime_sec) == (
        "t1",
        {"alpha": 0.2, "beta": 0.8},
        20.0,
    )
    assert (second.task_name, second.per_model_scores, second.typical_runtime_sec) == (
        "t2",
        {"beta": 0.4},
        10.0,
    )
    assert result.summary.task_count == 2
    assert result.summary.model_count == 2
    assert result.summary.single_model_task_count == 1
    assert result.summary.multi_model_task_count == 1
    assert result.summary.runtime_task_count == 2


def test_mapped_directory_requires_file_glob_and_nonempty_match(
    tmp_path: Path,
) -> None:
    """Reject directory inputs without file_glob or without matching regular files."""
    (tmp_path / "a.csv").write_text(
        "task,model,score\nt1,alpha,0.5\n", encoding="utf-8"
    )
    adapter = resolve_public_score_adapter("hf_github_per_task")
    with pytest.raises(ValueError, match="file_glob"):
        adapter(tmp_path, _SOURCE, mapping=_MAPPING)
    (tmp_path / "empty.parquet").mkdir()
    with pytest.raises(ValueError, match="no input files match"):
        adapter(tmp_path, _SOURCE, mapping=replace(_MAPPING, file_glob="*.parquet"))


def test_mapped_directory_rejects_symlink_escape(tmp_path: Path) -> None:
    """Reject matched symlinks resolving outside the input directory, even broken."""
    input_dir = tmp_path / "input"
    input_dir.mkdir()
    outside = tmp_path / "outside.csv"
    outside.write_text("task,model,score\nt1,alpha,0.5\n", encoding="utf-8")
    (input_dir / "link.csv").symlink_to(outside)
    adapter = resolve_public_score_adapter("hf_github_per_task")
    mapping = replace(_MAPPING, file_glob="*.csv")
    with pytest.raises(ValueError, match="escapes directory"):
        adapter(input_dir, _SOURCE, mapping=mapping)

    (input_dir / "link.csv").unlink()
    (input_dir / "broken.csv").symlink_to(tmp_path / "missing.csv")
    with pytest.raises(ValueError, match="escapes directory"):
        adapter(input_dir, _SOURCE, mapping=mapping)


def test_mapped_directory_allows_internal_symlink(tmp_path: Path) -> None:
    """Allow a symlink whose resolved target remains inside the input directory."""
    nested = tmp_path / "nested"
    nested.mkdir()
    target = nested / "real.csv"
    target.write_text("task,model,score\nt1,alpha,0.5\n", encoding="utf-8")
    (tmp_path / "alias.csv").symlink_to(target)
    result = resolve_public_score_adapter("hf_github_per_task")(
        tmp_path, _SOURCE, mapping=replace(_MAPPING, file_glob="*.csv")
    )
    (record,) = result.records
    assert (record.task_name, record.per_model_scores) == ("t1", {"alpha": 0.5})


@pytest.mark.parametrize(
    "pattern",
    ["", "   ", "a\0b", "/abs/*.csv", "../outside/*.csv", "sub/../a.csv", "a\\*.csv"],
)
def test_field_map_rejects_invalid_file_glob(pattern: str) -> None:
    """Reject blank, NUL, absolute, backslash, or parent-traversing file globs."""
    with pytest.raises(ValueError, match="file_glob"):
        replace(_MAPPING, file_glob=pattern)


def test_mapped_directory_single_file_remains_compatible(tmp_path: Path) -> None:
    """Keep reading a single file directly even when the mapping defines file_glob."""
    path = tmp_path / "scores.csv"
    path.write_text("task,model,score\nt1,alpha,0.75\n", encoding="utf-8")
    result = resolve_public_score_adapter("hf_github_per_task")(
        path, _SOURCE, mapping=replace(_MAPPING, file_glob="*.parquet")
    )
    (record,) = result.records
    assert (record.task_name, record.per_model_scores) == ("t1", {"alpha": 0.75})


def test_extra_eligibility_matches_exact_string_or_boolean_types(
    tmp_path: Path,
) -> None:
    """Require exact bool/str matches so ints do not satisfy boolean filters."""
    path = tmp_path / "scores.jsonl"
    rows = [
        {"task": "t1", "model": "m", "score": 0.8, "status": "ok", "gradable": True},
        {"task": "t1", "model": "m", "score": 0.0, "status": "ok", "gradable": False},
        {"task": "t1", "model": "m", "score": 0.0, "status": "ok", "gradable": 1},
        {"task": "t1", "model": "m", "score": 0.0, "status": "ok"},
    ]
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    mapping = replace(
        _MAPPING,
        eligibility_col="status",
        eligible_values=frozenset({"ok"}),
        extra_eligibility=(("gradable", frozenset({True})),),
    )
    result = resolve_public_score_adapter("hf_github_per_task")(
        path, _SOURCE, mapping=mapping
    )
    (record,) = result.records
    assert record.per_model_scores == {"m": 0.8}
    assert result.summary.excluded_rows == 3
    with pytest.raises(ValueError, match="extra_eligibility"):
        replace(_MAPPING, extra_eligibility=(("gradable", frozenset()),))
