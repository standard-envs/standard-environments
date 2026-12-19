"""451: criteria and reasoning come from whichever details file the grader wrote.

Fixtures keep the keys `apex-agents-v1.1-grader:0.1.0` wrote for job 55380b97.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ge_core.harbor import verifier_details
from ge_core.harbor.reward_details import InvalidRewardDetails, parse_reward_details
from ge_core.harbor.verifier_details import (
    MAX_CHECK_NAME_CHARS,
    MAX_DETAILS_BYTES,
    VERIFIER_DETAIL_FORMATS,
    InvalidVerifierDetails,
    VerifierDetailFormat,
    collect_verifier_details,
    detail_format,
    is_grader_path,
)
from ge_core.models.trial import RewardStatus

_FAILED = "ver_76649e1997c84be4859591a617c9627d"
_BROKEN = "ver_06d203e730c947048d5667ab2c6c3c06"


def _result(verifier_id: str, score: float, grade: str, **over: object) -> dict:
    return {
        "verifier_id": verifier_id,
        "verifier_version": 1,
        "score": score,
        "verifier_result_values": {
            "judge_grade": grade,
            "grade_rationale": f"## Evidence\nAnswer read.\n## Verdict\n{grade}",
            "evaluated_artifacts": "",
            "grading_target_unresolved": False,
        },
        "status": "ok",
        "message": "",
        **over,
    }


def _grade_details(*results: dict, final_score: float) -> dict:
    return {
        "grading_run_id": "gr_task_3f38c565dc4b441588e6a6fea6bf9a10",
        "grading_run_status": "completed",
        "verifier_results": list(results),
        "scoring_results": {
            "final_score": final_score,
            "scoring_method_result_values": {
                "task_score": final_score,
                "universal_penalty": 0.0,
                "capped_penalty": 0.0,
                "task_verifier_count": len(results),
                "universal_verifier_count": 0,
            },
        },
    }


def _grading_config(*verifier_ids: str) -> dict:
    return {
        "metadata": {"task_id": "task_3f38c565dc4b441588e6a6fea6bf9a10"},
        "grading_settings": {
            "llm_judge_model": "vertex_ai/gemini-2.5-flash",
            "llm_judge_extra_args": None,
        },
        "verifiers": [
            {
                "verifier_id": verifier_id,
                "verifier_version": 1,
                "eval_config_id": "output_llm",
                "verifier_values": {
                    "tags": ["Reasoning (numerical)"],
                    "criteria": f"States the expected impact for {verifier_id}",
                    "modality": "Free text",
                    "negative_criteria": "States another value",
                    "expected_file_type": "Final Answer Only (No Files)",
                },
                "verifier_index": index,
                "verifier_dependencies": [],
            }
            for index, verifier_id in enumerate(verifier_ids)
        ],
    }


def _trial(tmp_path: Path, name: str, document: object) -> Path:
    verifier = tmp_path / "trial" / "verifier"
    verifier.mkdir(parents=True)
    (verifier / name).write_text(json.dumps(document))
    return verifier


def _task(tmp_path: Path, config: object) -> Path:
    tests = tmp_path / "task" / "tests"
    tests.mkdir(parents=True)
    (tests / "grading_config.json").write_text(json.dumps(config))
    return tmp_path / "task"


def test_grade_details_become_criteria_with_the_tasks_own_wording(
    tmp_path: Path,
) -> None:
    verifier = _trial(
        tmp_path,
        "grade_details.json",
        _grade_details(_result(_FAILED, 0.0, "fail"), final_score=0.0),
    )
    task = _task(tmp_path, _grading_config(_FAILED))

    details = collect_verifier_details(verifier, task_dir=task)

    assert details is not None
    (row,) = parse_reward_details(details)
    assert row.dimension == "reward"
    assert row.criterion_id == _FAILED
    assert row.description == f"States the expected impact for {_FAILED}"
    assert row.score == 0.0 and row.passed is False
    assert row.raw == "fail"
    assert row.reasoning is not None and row.reasoning.startswith("## Evidence")
    assert row.kind == "llm" and row.judge_model is None
    assert details["reward"]["score"] == 0.0


def test_a_missing_task_still_yields_the_verdict_and_reasoning(
    tmp_path: Path,
) -> None:
    verifier = _trial(
        tmp_path,
        "grade_details.json",
        _grade_details(_result(_FAILED, 1.0, "pass"), final_score=1.0),
    )

    details = collect_verifier_details(verifier, task_dir=None)

    assert details is not None
    (row,) = parse_reward_details(details)
    assert row.description is None
    assert row.criterion_name == "verifier 1"
    assert row.passed is True and row.reasoning is not None


def test_a_verifier_that_did_not_run_is_an_errored_criterion(tmp_path: Path) -> None:
    broken = _result(_BROKEN, 0.0, "fail", status="error", message="judge timed out")
    verifier = _trial(
        tmp_path,
        "grade_details.json",
        _grade_details(broken, _result(_FAILED, 1.0, "pass"), final_score=0.5),
    )

    details = collect_verifier_details(verifier, task_dir=None)

    assert details is not None
    rows = {row.criterion_id: row for row in parse_reward_details(details)}
    assert rows[_BROKEN].status is RewardStatus.ERRORED
    assert rows[_BROKEN].error == "judge timed out"
    assert rows[_FAILED].status is RewardStatus.SCORED


def test_rewardkit_details_pass_through_and_win_over_another_format(
    tmp_path: Path,
) -> None:
    rewardkit = {"reward": {"score": 1.0, "criteria": []}}
    verifier = _trial(tmp_path, "reward-details.json", rewardkit)
    (verifier / "grade_details.json").write_text(
        json.dumps(_grade_details(_result(_FAILED, 0.0, "fail"), final_score=0.0))
    )

    assert collect_verifier_details(verifier, task_dir=None) == rewardkit


def test_no_details_file_is_none_and_a_broken_one_is_refused(tmp_path: Path) -> None:
    verifier = _trial(tmp_path, "reward.json", {"reward": 1.0})
    assert collect_verifier_details(verifier, task_dir=None) is None

    (verifier / "grade_details.json").write_text('{"verifier_results": "nope"}')
    with pytest.raises(InvalidVerifierDetails):
        collect_verifier_details(verifier, task_dir=None)
    (verifier / "grade_details.json").write_text("not json")
    with pytest.raises(InvalidVerifierDetails):
        collect_verifier_details(verifier, task_dir=None)


def test_every_format_names_a_distinct_file() -> None:
    names = [row.filename for row in VERIFIER_DETAIL_FORMATS]
    assert names[0] == "reward-details.json"
    assert len(names) == len(set(names))


def test_a_companion_symlinked_out_of_the_task_is_not_read(tmp_path: Path) -> None:
    """PR 445 T7."""
    verifier = _trial(
        tmp_path,
        "grade_details.json",
        _grade_details(_result(_FAILED, 0.0, "fail"), final_score=0.0),
    )
    outside = tmp_path / "elsewhere.json"
    outside.write_text(json.dumps(_grading_config(_FAILED)))
    tests = tmp_path / "task" / "tests"
    tests.mkdir(parents=True)
    (tests / "grading_config.json").symlink_to(outside)

    details = collect_verifier_details(verifier, task_dir=tmp_path / "task")

    assert details is not None
    assert details["reward"]["criteria"][0]["description"] is None


def test_a_details_file_over_its_cap_is_refused_and_one_at_the_cap_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ge_core.harbor import verifier_details

    document = _grade_details(_result(_FAILED, 1.0, "pass"), final_score=1.0)
    verifier = _trial(tmp_path, "grade_details.json", document)
    size = (verifier / "grade_details.json").stat().st_size

    monkeypatch.setattr(verifier_details, "MAX_DETAILS_BYTES", size)
    assert collect_verifier_details(verifier, task_dir=None) is not None
    monkeypatch.setattr(verifier_details, "MAX_DETAILS_BYTES", size - 1)
    with pytest.raises(InvalidVerifierDetails):
        collect_verifier_details(verifier, task_dir=None)


def test_an_unreadable_or_oversized_companion_is_logged_not_silent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from ge_core.harbor import verifier_details

    verifier = _trial(
        tmp_path,
        "grade_details.json",
        _grade_details(_result(_FAILED, 1.0, "pass"), final_score=1.0),
    )
    task = _task(tmp_path, _grading_config(_FAILED))

    monkeypatch.setattr(verifier_details, "MAX_COMPANION_BYTES", 8)
    with caplog.at_level("WARNING"):
        details = collect_verifier_details(verifier, task_dir=task)
    assert details is not None
    assert details["reward"]["criteria"][0]["description"] is None
    assert "over 8 bytes" in caplog.text

    caplog.clear()
    monkeypatch.undo()
    (task / "tests" / "grading_config.json").write_text("{not json")
    with caplog.at_level("WARNING"):
        collect_verifier_details(verifier, task_dir=task)
    assert "unreadable verifier document" in caplog.text


# 480: `automationbench.rubric` partial_credit wrote this for job 727bd36c,
# trial sha256-a30e70839dcd2dc7091ed0e33__6vboEKU (reward.json reward 1.0).
_ASSERTIONS = (
    Path(__file__).parent / "fixtures/automationbench-assertion-results-2026-09-22.json"
)


def _assertions() -> list[dict]:
    return json.loads(_ASSERTIONS.read_text())


def test_automationbench_assertions_become_criteria_on_the_reward_dimension(
    tmp_path: Path,
) -> None:
    verifier = _trial(tmp_path, "assertion_results.json", _assertions())

    details = collect_verifier_details(verifier, task_dir=None)

    assert details is not None
    rows = parse_reward_details(details)
    assert len(rows) == 29 and {row.dimension for row in rows} == {"reward"}
    assert len({row.criterion_id for row in rows}) == 29
    assert rows[0].criterion_name != rows[1].criterion_name
    assert rows[0].criterion_name is not None
    assert rows[0].criterion_name.startswith("zendesk_ticket_has_tag")
    assert "tkt_q01" in rows[0].criterion_name
    assert rows[0].description is not None and "tkt_q01" in rows[0].description
    excluded = [row for row in rows if row.weight == 0.0]
    assert len(excluded) == 14
    assert all(row.raw == "pass, excluded" for row in excluded)
    assert all(row.raw == "pass" for row in rows if row.weight == 1.0)
    assert rows[0].kind == "programmatic"
    assert details["reward"]["score"] == 1.0


def test_a_verifier_dir_with_only_assertion_results_picks_its_row(
    tmp_path: Path,
) -> None:
    verifier = _trial(tmp_path, "assertion_results.json", _assertions())

    row = detail_format(verifier)

    assert row is not None and row.filename == "assertion_results.json"


def test_a_failed_counted_check_lowers_the_score_and_an_excluded_one_does_not(
    tmp_path: Path,
) -> None:
    entries = _assertions()
    entries[0]["passed"] = False
    assert entries[9]["excluded"] is True
    entries[9]["passed"] = False
    verifier = _trial(tmp_path, "assertion_results.json", entries)

    details = collect_verifier_details(verifier, task_dir=None)

    assert details is not None
    assert details["reward"]["score"] == pytest.approx(14 / 15)
    rows = parse_reward_details(details)
    assert rows[0].passed is False and rows[0].raw == "fail"
    assert rows[9].raw == "fail, excluded" and rows[9].weight == 0.0


def test_a_second_check_list_row_with_other_field_names_needs_no_new_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ge_core.harbor import verifier_details
    from ge_core.harbor.verifier_details import CheckListFields, _check_list

    row = VerifierDetailFormat(
        "checks.json",
        None,
        _check_list(
            CheckListFields(name="check", passed="ok", excluded="skip", detail="args")
        ),
    )
    monkeypatch.setattr(
        verifier_details, "VERIFIER_DETAIL_FORMATS", (*VERIFIER_DETAIL_FORMATS, row)
    )
    checks = [
        {"check": "file_exists", "ok": True, "skip": False, "args": {"path": "/a"}},
        {"check": "file_exists", "ok": False, "skip": False, "args": {"path": "/b"}},
        {"check": "no_network", "ok": True, "skip": True, "args": {}},
    ]
    verifier = _trial(tmp_path, "checks.json", checks)

    details = collect_verifier_details(verifier, task_dir=None)

    assert details is not None
    rows = parse_reward_details(details)
    assert [row.criterion_id for row in rows] == [
        "1:file_exists",
        "2:file_exists",
        "3:no_network",
    ]
    assert [row.raw for row in rows] == ["pass", "fail", "pass, excluded"]
    assert details["reward"]["score"] == 0.5


def test_a_fractional_check_verdict_is_not_reported_as_a_binary_pass_or_fail(
    tmp_path: Path,
) -> None:
    checks = [
        {"type": "score", "passed": 0.5, "excluded": False, "params": {}},
        {"type": "score", "passed": 0.0, "excluded": False, "params": {}},
        {"type": "score", "passed": 1, "excluded": False, "params": {}},
    ]
    verifier = _trial(tmp_path, "assertion_results.json", checks)

    details = collect_verifier_details(verifier, task_dir=None)

    assert details is not None
    rows = parse_reward_details(details)
    assert [row.raw for row in rows] == ["0.5", "fail", "pass"]
    assert [row.score for row in rows] == [0.5, 0.0, 1.0]


@pytest.mark.parametrize(
    "document",
    [
        {"type": "not a list"},
        ["not an object"],
        [{"passed": True}],
        [{"type": "t", "passed": "yes"}],
        [{"type": "t", "passed": 1.5}],
        [{"type": "t", "passed": True, "excluded": "no"}],
    ],
)
def test_a_check_list_with_the_wrong_shape_is_refused(
    tmp_path: Path, document: object
) -> None:
    verifier = _trial(tmp_path, "assertion_results.json", document)

    with pytest.raises(InvalidVerifierDetails):
        collect_verifier_details(verifier, task_dir=None)


@pytest.mark.parametrize("name", ["reward-details.json", "grade_details.json"])
def test_a_top_level_array_is_refused_by_the_object_formats(
    tmp_path: Path, name: str
) -> None:
    verifier = _trial(tmp_path, name, [{"reward": {"score": 1.0}}])

    with pytest.raises(InvalidVerifierDetails):
        collect_verifier_details(verifier, task_dir=None)


# As PinchBench's grader writes it (`pb_grade.py` `write_reward`, image
# pinchbench-grader:0.1.0): trial e3e9887a, task pinchbench/humanizer, reward 0.9.
_PINCHBENCH = (
    Path(__file__).parent / "fixtures/pinchbench-grading-details-2026-10-07.json"
)


def test_pinchbench_scores_become_criteria_with_the_judges_notes(
    tmp_path: Path,
) -> None:
    """The grader's named scores are the criteria, its notes their reasoning, and
    its own total the dimension's score: 0.9 here, not the criteria's mean."""
    document = json.loads(_PINCHBENCH.read_text())
    verifier = _trial(tmp_path, "grading_details.json", document)

    row = detail_format(verifier)
    details = collect_verifier_details(verifier, task_dir=None)

    assert row is not None and row.filename == "grading_details.json"
    assert details is not None and details["reward"]["score"] == 0.9
    rows = parse_reward_details(details)
    assert {r.criterion_id: r.score for r in rows} == {
        "skill_usage_or_manual_rewrite": 0.85,
        "output_quality_natural_voice": 0.9,
        "content_preservation": 0.95,
        "task_completion": 1.0,
    }
    assert {r.dimension for r in rows} == {"reward"}
    assert all(r.reasoning == document["notes"] for r in rows)
    assert {(r.kind, r.judge_agent, r.judge_model) for r in rows} == {
        ("llm", "claude-code", "claude-haiku-4-5-20251001")
    }


def test_a_score_map_without_a_judge_is_programmatic_and_keeps_its_note(
    tmp_path: Path,
) -> None:
    """An automated PinchBench task names no judge; with no scores at all, the
    grader's note is the dimension's."""
    document = {
        "score": 0.0,
        "breakdown": {},
        "notes": "No automated grading code found",
    }
    verifier = _trial(tmp_path, "grading_details.json", document)

    details = collect_verifier_details(verifier, task_dir=None)

    assert details == {
        "reward": {
            "score": 0.0,
            "kind": "programmatic",
            "note": "No automated grading code found",
            "criteria": [],
        }
    }


@pytest.mark.parametrize(
    "document",
    [
        {"score": "high", "breakdown": {}},
        {"score": 0.5, "breakdown": {"quality": 1.4}},
        {"score": 0.5, "breakdown": ["quality"]},
        {"score": 0.5},
        # Ingest catches only InvalidVerifierDetails: a total no float can hold,
        # or one that is not a number at all, must be refused, never raised.
        {"score": 10**400, "breakdown": {}},
        {"score": float("nan"), "breakdown": {}},
        {"score": float("inf"), "breakdown": {}},
        # The one rationale is stored on every criterion, so their number is capped,
        # and a name is the criterion's stored id, so its length is too.
        {"score": 0.5, "notes": "why", "breakdown": {f"c{n}": 1.0 for n in range(201)}},
        {"score": 0.5, "breakdown": {"n" * 121: 1.0}},
    ],
)
def test_a_score_map_of_another_shape_is_refused(
    tmp_path: Path, document: dict
) -> None:
    """A total, score or name ingest could not store is refused as invalid details."""
    verifier = _trial(tmp_path, "grading_details.json", document)

    with pytest.raises(InvalidVerifierDetails):
        collect_verifier_details(verifier, task_dir=None)


@pytest.mark.parametrize(
    "field",
    [
        '"notes": "cut \\ud83d off"',
        '"notes": "a\\u0000b"',
        '"judge": "claude\\u0000-code"',
        # A NUL inside a key would hide it from the scrubber, then be stored whole
        # if the text were cleaned up afterwards: it is refused, never rewritten.
        '"notes": "key sk-ant-api03\\u0000-AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"',
    ],
)
def test_grader_text_no_store_can_hold_is_refused_never_rewritten(
    tmp_path: Path, field: str
) -> None:
    """A NUL or a lone surrogate (a judge's emoji cut in half) would fail the
    insert or the UTF-8 bound; rewriting it could change meaning or undo a scrub."""
    document = json.loads(f'{{"score": 0.5, {field}, "breakdown": {{"quality": 1.0}}}}')
    verifier = _trial(tmp_path, "grading_details.json", document)

    details = collect_verifier_details(verifier, task_dir=None)

    assert details is not None
    with pytest.raises(InvalidRewardDetails):
        parse_reward_details(details)


def test_an_error_of_unstorable_text_never_reads_as_no_error() -> None:
    """Dropping a NUL would turn this error into an empty one, and the criterion
    into a scored one: the document is refused instead."""
    details = json.loads(
        '{"reward": {"score": 0.0, "criteria": [{"id": "quality", "name": "quality",'
        ' "value": 1.0, "weight": 1.0, "error": "\\u0000"}]}}'
    )
    with pytest.raises(InvalidRewardDetails):
        parse_reward_details(details)


@pytest.mark.parametrize("name", ["qual\\u0000ity", "qual\\ud800ity"])
def test_a_criterion_id_no_store_can_hold_is_refused_as_invalid_details(
    name: str,
) -> None:
    """An id is identity, so it is never rewritten: ingest refuses the document
    with the one error it catches."""
    details = json.loads(
        '{"reward": {"score": 0.5, "criteria":'
        f' [{{"id": "{name}", "name": "quality", "value": 1.0, "weight": 1.0}}]}}}}'
    )
    with pytest.raises(InvalidRewardDetails):
        parse_reward_details(details)
    with pytest.raises(InvalidRewardDetails):
        parse_reward_details({json.loads(f'"{name}"'): details["reward"]})


def test_a_score_maps_note_is_bounded_across_the_criteria_it_is_copied_to(
    tmp_path: Path,
) -> None:
    """The one note lands on every criterion and ingest scrubs each copy in full, so
    the copies together may not outgrow the cap on the file itself."""
    scores = {f"c{n}": 1.0 for n in range(200)}
    fits = MAX_DETAILS_BYTES // len(scores)
    kept = _trial(
        tmp_path / "kept",
        "grading_details.json",
        {"score": 1.0, "notes": "n" * fits, "breakdown": scores},
    )
    refused = _trial(
        tmp_path / "refused",
        "grading_details.json",
        {"score": 1.0, "notes": "n" * (fits + 1), "breakdown": scores},
    )

    details = collect_verifier_details(kept, task_dir=None)

    assert len(details["reward"]["criteria"]) == 200
    with pytest.raises(InvalidVerifierDetails):
        collect_verifier_details(refused, task_dir=None)


def test_rewardkit_0_2_grouped_details_yield_every_criterion() -> None:
    """RewardKit 0.2 nests a dimension's criteria files as group components."""
    # Written by rewardkit.run (0.2.1) on two files in `quality/` and one in `format/`.
    fixture = (
        Path(__file__).parent / "fixtures/rewardkit_0_2/grouped-reward-details.json"
    )
    rows = parse_reward_details(json.loads(fixture.read_text()))

    assert sorted((row.dimension, row.criterion_id, row.score) for row in rows) == [
        ("format", "file_exists:a.txt", 1.0),
        ("quality", "file_contains:a.txt", 1.0),
        ("quality", "file_exists:a.txt", 1.0),
        ("quality", "file_exists:missing.txt", 0.0),
    ]


@pytest.mark.parametrize(
    ("path", "graded"),
    [
        ("task.toml", True),
        ("tests/test.sh", True),
        ("tests/grading_config.json", True),
        ("steps/review/tests/test_outputs.py", True),
        ("steps/review/tests/grading_config.json", True),
        # A real task names a step `tests`; only its own `tests/` folder is the grader.
        ("steps/tests/tests/test.sh", True),
        ("steps/solution/tests/test.sh", True),
        ("steps/tests/instruction.md", False),
        ("solution/solve.sh", False),
        ("steps/review/solution/solve.sh", False),
        ("instruction.md", False),
        ("README.md", False),
        ("environment/Dockerfile", False),
        ("environment/skills/review/SKILL.md", False),
        ("steps/validator/workdir/setup.sh", False),
    ],
)
def test_grader_paths_follow_the_task_shape(path: str, graded: bool) -> None:
    """Paths from a real multi-step task manifest; a reference solution never counts."""
    assert is_grader_path(path) is graded


def test_a_new_companion_is_a_grader_file_by_its_row_alone(monkeypatch) -> None:
    """A format's companion outside `tests/` needs no classifier change."""
    monkeypatch.setattr(
        verifier_details, "TASK_COMPANION_FILES", ("grading/rubric.json",)
    )

    assert is_grader_path("grading/rubric.json")
    assert is_grader_path("steps/review/grading/rubric.json")
    assert not is_grader_path("grading/notes.md")


def _ctrf_report(*tests: dict) -> dict:
    """A CTRF report with the keys pytest-json-ctrf 0.3.5 wrote for job 3dc3fe7a."""
    return {
        "results": {
            "tool": {"name": "pytest", "version": "8.4.1"},
            "summary": {"tests": len(tests), "passed": 0, "failed": 0},
            "tests": [
                {"duration": 0.1, "file_path": "test_outputs.py", "retries": 0, **test}
                for test in tests
            ],
        }
    }


def test_a_ctrf_report_becomes_one_criterion_per_test_that_ran(tmp_path: Path) -> None:
    """Passed and failed tests become weight-0 criteria; a skipped one is left out."""
    report = _ctrf_report(
        {
            "name": "test_outputs.py::TestPDFValid::test_output_file_valid",
            "status": "passed",
        },
        {
            "name": "test_outputs.py::test_claim",
            "status": "failed",
            "message": "assert 1 == 2",
        },
        {"name": "test_outputs.py::test_later", "status": "skipped"},
    )
    verifier = _trial(tmp_path, "ctrf.json", report)

    rows = parse_reward_details(collect_verifier_details(verifier, task_dir=None))

    assert [(r.criterion_name, r.passed, r.weight, r.raw) for r in rows] == [
        ("test_outputs.py::TestPDFValid::test_output_file_valid", True, 0.0, "passed"),
        ("test_outputs.py::test_claim", False, 0.0, "failed"),
    ]
    assert rows[1].reasoning == "assert 1 == 2"
    assert {r.dimension for r in rows} == {"reward"}
    assert all(r.kind == "programmatic" for r in rows)


def test_a_ctrf_report_without_tests_or_with_an_unnamed_test_is_refused(
    tmp_path: Path,
) -> None:
    """A report with no test list, or a test with no name, is not a CTRF report."""
    for index, report in enumerate(
        ({"results": {}}, _ctrf_report({"status": "passed"}))
    ):
        verifier = _trial(tmp_path / str(index), "ctrf.json", report)
        with pytest.raises(InvalidVerifierDetails):
            collect_verifier_details(verifier, task_dir=None)


def test_a_ctrf_dimension_scores_as_its_pass_or_fail_reward_and_bounds_its_ids(
    tmp_path: Path,
) -> None:
    """The dimension scores 1 only when every test that ran passed, and a long test
    name keeps its criterion id within the name limit."""
    long_name = "test_outputs.py::test_case[" + "x" * 5000 + "]"
    mixed = _trial(
        tmp_path / "mixed",
        "ctrf.json",
        _ctrf_report(
            {"name": "test_a", "status": "passed"},
            {"name": long_name, "status": "failed"},
        ),
    )
    clean = _trial(
        tmp_path / "clean",
        "ctrf.json",
        _ctrf_report(
            {"name": "test_a", "status": "passed"},
            {"name": "test_b", "status": "skipped"},
        ),
    )

    mixed_details = collect_verifier_details(mixed, task_dir=None)
    clean_details = collect_verifier_details(clean, task_dir=None)

    assert mixed_details is not None and clean_details is not None
    assert mixed_details["reward"]["score"] == 0.0
    assert clean_details["reward"]["score"] == 1.0
    ids = [c["id"] for c in mixed_details["reward"]["criteria"]]
    assert ids[1].startswith("2:test_outputs.py::test_case[")
    assert len(ids[1]) <= MAX_CHECK_NAME_CHARS + len("2:")
