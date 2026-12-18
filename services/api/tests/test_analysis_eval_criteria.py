"""The shipped analysis eval rubrics remain readable in task workspaces."""

from pathlib import Path

import pytest

# Pre-load the RewardKit modules `project_criteria_sources` imports on its first
# call, so the one-time import is not charged to the generated-rubric test's phase.
import rewardkit.models as _rewardkit_models  # noqa: F401
import rewardkit.reward as _rewardkit_reward  # noqa: F401
import rewardkit.runner as _rewardkit_runner  # noqa: F401

from ge_api.services.authoring_criteria import project_criteria_sources
from scripts.repo_scans import scanned_files

REPO = Path(__file__).resolve().parents[3]
EVAL_TASKS = REPO / "packages/plugins/run-analysis/evals/tasks"
#: The files this guard reads (grammar: `scripts/repo_scans.py`).
SCANS = ("packages/plugins/run-analysis/evals/tasks/*/steps/*/tests/rubric/**/*.toml",)


def _rubric(case: str) -> tuple[Path, list[Path]]:
    """The case's one rubric folder, in whichever step grades the report, and its
    TOML files."""
    files = [
        path
        for path in scanned_files(REPO, SCANS, untracked=True)
        if path.is_relative_to(EVAL_TASKS / case)
    ]
    depth = len((EVAL_TASKS / case).parts) + 4
    (rubric,) = {Path(*path.parts[:depth]) for path in files}
    return rubric, files


@pytest.mark.parametrize("case", ["ra-2e58999a", "ra-6596d796", "ra-be80aadf"])
def test_real_analysis_eval_rubrics_keep_scales_and_penalties(case: str) -> None:
    """Project actual generated eval rubrics without simplifying their scoring."""
    rubric, files = _rubric(case)
    root = rubric.parents[1]
    sources = [(p.relative_to(root).as_posix(), p.read_text()) for p in files]
    result = project_criteria_sources(sources)
    assert result.aggregation == "reported"
    assert len(result.criteria) > 10
    citation = next(c for c in result.criteria if c.id == "cited")
    assert citation.config["criterion"]["type"] == "rubric"
    assert len(citation.config["criterion"]["levels"]) == 4
    hazard = next(c for c in result.criteria if c.id == "weaken-grader")
    assert hazard.weight == 1.0 and hazard.rubric and hazard.rubric.negated
    assert "scoring" not in hazard.config
    assert "negate = true" in dict(sources)[hazard.path]
    assert "weighted-sum" not in dict(sources)[hazard.path]
    assert not citation.editable and hazard.editable
    documents = {d.path: d.content for d in result.rubric_documents}
    assert documents[citation.path] == dict(sources)[citation.path]
    assert hazard.path not in documents
    companions = {
        path: content for path, content in sources if path.endswith("/reward.toml")
    }
    assert companions
    assert {path: documents[path] for path in companions} == companions


@pytest.mark.parametrize(
    "replacement", ['levels = ["only one"]', 'levels = ["", "good"]']
)
def test_invalid_native_scale_is_still_rejected(replacement: str) -> None:
    """Source display does not hide an invalid rubric scale."""
    from ge_api.services.authoring import AuthoringValidationError

    source = (
        '[judge]\n[[criterion]]\nname="quality"\ndescription="Quality"\ntype="rubric"\n'
        + replacement
    )
    with pytest.raises(
        AuthoringValidationError, match="criteria projection is invalid"
    ):
        project_criteria_sources([("tests/quality/judge.toml", source)])


@pytest.mark.parametrize(
    "source",
    [
        (
            "[judge]\n"
            'judge="openai/gpt-5"\n'
            "[[criterion]]\n"
            'name="quality"\n'
            'description="Quality"\n'
            'type="rubric"\n'
            'levels=["bad", "good"]\n'
            'files=["report.md"]'
        ),
        (
            "[judge]\n"
            'judge="claude-code"\n'
            "[scoring]\n"
            'aggregation="required_pass"\n'
            "[[criterion]]\n"
            'name="quality"\n'
            'description="Quality"\n'
            "weight=-1\n"
            "optional=true"
        ),
    ],
)
def test_source_projection_preserves_invalid_combination_rejections(
    source: str,
) -> None:
    """Read-only criteria retain runtime combination validation."""
    from ge_api.services.authoring import AuthoringValidationError

    with pytest.raises(
        AuthoringValidationError, match="criteria projection is invalid"
    ):
        project_criteria_sources([("tests/quality/judge.toml", source)])


def test_source_annotations_are_json_serializable() -> None:
    """TOML date annotations do not make an otherwise valid workspace unreadable."""
    from ge_api.authoring_schemas import TaskCriteriaRead

    source = (
        "[judge]\n"
        "[[criterion]]\n"
        'name="quality"\n'
        'description="Quality"\n'
        'type="rubric"\n'
        'levels=["bad", "good"]\n'
        "[criterion.annotations]\n"
        "recorded=2026-10-15\n"
    )
    projection = project_criteria_sources([("tests/quality/judge.toml", source)])
    wire = TaskCriteriaRead.model_validate(projection).model_dump(mode="json")
    assert (
        wire["criteria"][0]["config"]["criterion"]["annotations"]["recorded"]
        == "2026-10-15"
    )
    assert wire["rubric_documents"][0]["content"] == source


@pytest.mark.parametrize(
    "criterion",
    [
        "weight=-1",
        'type="likert"\npoints=1',
        'type="numeric"\nmin=2\nmax=1',
    ],
)
def test_read_only_projection_matches_runtime_rejections(criterion):
    """Advanced projection validates runtime weights and every output format."""
    from ge_api.services.authoring import AuthoringValidationError

    scoring = (
        "" if criterion == "weight=-1" else '[scoring]\naggregation="weighted-sum"\n'
    )
    source = (
        "[judge]\n"
        + scoring
        + '[[criterion]]\nname="quality"\ndescription="Quality"\n'
        + criterion
    )
    with pytest.raises(
        AuthoringValidationError, match="criteria projection is invalid"
    ):
        project_criteria_sources([("tests/quality/judge.toml", source)])


def test_unnamed_read_only_criterion_uses_runtime_identity():
    """Valid unnamed rubric criteria retain RewardKit's derived identity."""
    source = (
        '[judge]\n[[criterion]]\ndescription="Evidence is grounded"\n'
        'type="rubric"\nlevels=["bad", "good"]'
    )
    projection = project_criteria_sources([("tests/quality/judge.toml", source)])
    assert projection.criteria[0].id == "evidence_is_grounded"


def test_read_only_shared_config_is_not_multiplied_per_criterion():
    """A large judge table remains once in the source rather than once per criterion."""
    from ge_api.authoring_schemas import TaskCriteriaRead

    source = (
        '[judge]\nfiles=["'
        + "x" * 10000
        + '"]\n[scoring]\naggregation="weighted-sum"\n'
    )
    source += "".join(
        f'[[criterion]]\nname="c{i}"\ndescription="Quality {i}"\n' for i in range(100)
    )
    projection = project_criteria_sources([("tests/quality/judge.toml", source)])
    wire = TaskCriteriaRead.model_validate(projection).model_dump_json()
    assert len(wire.encode()) < len(source.encode()) * 5
    assert projection.rubric_documents[0].content == source


@pytest.mark.parametrize("weight", ['"2.5"', "10001"])
def test_read_only_projection_uses_validated_weights(weight):
    """Runtime-supported scalar values survive source projection normalization."""
    source = (
        '[judge]\n[scoring]\naggregation="weighted-sum"\n'
        '[[criterion]]\ndescription="Evidence is grounded"\n'
        f'weight={weight}\ntype="likert"\npoints="7"'
    )
    projection = project_criteria_sources([("tests/quality/judge.toml", source)])
    assert projection.criteria[0].weight == float(weight.strip('"'))
    assert projection.criteria[0].config["criterion"]["points"] == 7
    assert projection.rubric_documents[0].content == source


def test_batched_files_with_launch_judge_retain_source() -> None:
    """A launch-selected CLI can read separate evidence for each criterion."""
    path = "tests/rubric/quality/judge.toml"
    source = (
        '[judge]\ncwd = "/logs/artifacts"\n'
        '[[criterion]]\nname = "handoff"\ndescription = "Evidence of handoff"\n'
        'files = ["/logs/artifacts/coordination.json"]\n'
    )
    projection = project_criteria_sources([(path, source)])
    (criterion,) = projection.criteria
    assert criterion.id == "handoff"
    assert criterion.config["criterion"]["files"] == [
        "/logs/artifacts/coordination.json"
    ]
    assert not criterion.editable
    assert projection.aggregation == "reported"
    assert projection.rubric_documents[0].content == source


def test_batched_files_with_registered_agent_judge() -> None:
    """Every registered agent judge can read files in batched mode."""
    source = (
        '[judge]\njudge = "agy"\n'
        '[[criterion]]\nname = "id"\ndescription = "Proof"\nfiles = ["proof.json"]'
    )
    projection = project_criteria_sources([("tests/quality/judge.toml", source)])
    (criterion,) = projection.criteria
    assert criterion.rubric and criterion.rubric.judge == "agy"
    assert criterion.rubric.files == ("proof.json",)


@pytest.mark.parametrize("judge", ["jev", "provider/model"])
def test_batched_files_still_refuse_incompatible_judges(judge: str) -> None:
    """Batching with a fixed model or JEV cannot use per-criterion files."""
    from ge_api.services.authoring import AuthoringValidationError

    source = (
        f'[judge]\njudge = "{judge}"\n'
        '[[criterion]]\nname = "id"\ndescription = "Proof"\nfiles = ["proof.json"]'
    )
    with pytest.raises(
        AuthoringValidationError, match="criteria projection is invalid"
    ):
        project_criteria_sources([("tests/quality/judge.toml", source)])
