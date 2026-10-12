"""Native benchmark rubrics remain visible without executing their grader."""

import json

import pytest

from ge_api.services.authoring import AuthoringValidationError
from ge_api.services.authoring_criteria import (
    is_criteria_source,
    project_criteria_sources,
)


def native_config():
    """The retained APEX configuration shape, including its scoring policy."""
    return {
        "verifiers": [
            {
                "verifier_id": "ver_city",
                "eval_config_id": "output_llm",
                "verifier_values": {
                    "criteria": "States Waymo RMS is 1.00",
                    "negative_criteria": "States another value",
                },
            }
        ],
        "grading_settings": {"llm_judge_model": "declared-model"},
        "scoring_config": {
            "scoring_config_name": "Task Score Unweighted + Universal Penalty"
        },
    }


@pytest.mark.parametrize("prefix", ["", "steps/research/"])
def test_native_configuration_projects_the_rubric(prefix):
    """JSON rubric files supply wording and provenance on both task shapes."""
    path = f"{prefix}tests/grading_config.json"
    assert is_criteria_source(path, {})
    projection = project_criteria_sources([(path, json.dumps(native_config()))])
    assert projection.aggregation == "reported"
    (criterion,) = projection.criteria
    assert criterion.id == "ver_city"
    assert criterion.statement == "States Waymo RMS is 1.00"
    assert criterion.config["negative_criteria"] == "States another value"
    assert (
        criterion.config["scoring_policy"]
        == "Task Score Unweighted + Universal Penalty"
    )
    assert criterion.editable is False
    assert criterion.dimension == ("research/reward" if prefix else "reward")


def test_invalid_native_configuration_does_not_look_empty():
    """A recognized but invalid rubric is a projection error."""
    with pytest.raises(AuthoringValidationError):
        project_criteria_sources(
            [("tests/grading_config.json", '{"verifiers": "bad"}')]
        )


@pytest.mark.parametrize(
    "name,content",
    [
        ("rubric.md", "# Quality\nExplain the result."),
        ("rubrics.json", '[{"rubric_text":"Explain the result"}]'),
    ],
)
def test_source_rubrics_are_preserved_without_inventing_criterion_ids(name, content):
    """Native prose and JSON remain readable when no structured adapter exists."""
    path = f"tests/{name}"
    assert is_criteria_source(path, {})
    projection = project_criteria_sources([(path, content)])
    assert projection.aggregation == "reported"
    (document,) = projection.rubric_documents
    assert document.path == path
    assert document.content == content


def test_step_report_uses_its_own_task_companion(tmp_path):
    """Repeated native identifiers join against the rubric belonging to their step."""
    from ge_api.services.results import _collect_reward_details

    task = tmp_path / "bundles" / "task"
    tests = task / "steps" / "research" / "tests"
    tests.mkdir(parents=True)
    (tests / "grading_config.json").write_text(json.dumps(native_config()))
    trial = tmp_path / "trial"
    verifier = trial / "steps" / "research" / "verifier"
    verifier.mkdir(parents=True)
    (trial / "config.json").write_text(json.dumps({"task": {"path": str(task)}}))
    (verifier / "grade_details.json").write_text(
        json.dumps(
            {
                "verifier_results": [
                    {"verifier_id": "ver_city", "score": 1, "status": "ok"}
                ],
                "scoring_results": {"final_score": 1},
            }
        )
    )
    result = _collect_reward_details(trial, task_bundle_root=task.parent)
    assert (
        result["research/reward"]["criteria"][0]["description"]
        == "States Waymo RMS is 1.00"
    )


def test_wordless_native_verifier_keeps_the_task_readable():
    """Native programmatic checks need not carry prose criterion wording."""
    config = native_config()
    config["verifiers"].append({"verifier_id": "file_check"})
    projection = project_criteria_sources(
        [("tests/grading_config.json", json.dumps(config))]
    )
    assert [row.id for row in projection.criteria] == ["ver_city"]
    assert "file_check" in projection.rubric_documents[0].content


def test_non_utf8_source_rubric_does_not_hide_the_task(tmp_path):
    """An unreadable supplemental source is displayed as a diagnostic."""
    from ge_api.services.task_workspace import _criteria_sources

    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "rubric.json").write_bytes(b"\xff")
    sources = _criteria_sources(tmp_path)
    assert sources[0][0] == "tests/rubric.json"
    assert "not UTF-8" in sources[0][1]


def test_wordless_native_scoring_is_reported():
    """A native configuration owns scoring even without prose criterion wording."""
    projection = project_criteria_sources(
        [
            (
                "tests/grading_config.json",
                json.dumps({"verifiers": [{"verifier_id": "file"}]}),
            )
        ]
    )
    assert projection.criteria == ()
    assert projection.aggregation == "reported"


@pytest.mark.parametrize("function", [None, 3, {}, []])
def test_native_function_id_rejects_non_strings(function):
    """Malformed native function IDs fail projection rather than response encoding."""
    config = native_config()
    config["verifiers"][0]["eval_config_id"] = function
    with pytest.raises(AuthoringValidationError):
        project_criteria_sources([("tests/grading_config.json", json.dumps(config))])
