"""The shipped analysis eval rubrics remain readable in task workspaces."""

from pathlib import Path

import pytest

from ge_api.services.authoring_criteria import project_criteria_sources

EVAL_TASKS = (
    Path(__file__).resolve().parents[3] / "packages/plugins/run-analysis/evals/tasks"
)


def _rubric(case: str) -> Path:
    """The case's one rubric folder, in whichever step grades the report."""
    (rubric,) = (EVAL_TASKS / case).glob("steps/*/tests/rubric")
    return rubric


@pytest.mark.parametrize("case", ["ra-2e58999a", "ra-6596d796", "ra-be80aadf"])
def test_real_analysis_eval_rubrics_keep_scales_and_penalties(case: str) -> None:
    """Project actual generated eval rubrics without simplifying their scoring."""
    rubric = _rubric(case)
    root = rubric.parents[1]
    sources = [
        (p.relative_to(root).as_posix(), p.read_text())
        for p in sorted(rubric.rglob("*.toml"))
    ]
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


async def test_workspace_reads_actual_analysis_rubric(
    client, session, users, bundle_storage, tmp_path: Path
) -> None:
    """The task workspace API serializes the generated scales and penalty rules."""
    import shutil

    from ge_api.services.bundles import ingest_bundle
    from ge_api.testing import as_user, write_bundle
    from ge_core.ports.identity import Principal, Role

    root = write_bundle(tmp_path / "analysis-rubric")
    shutil.copytree(_rubric("ra-be80aadf"), root / "tests/rubric")
    owner = Principal(user_id=users["contributor"], role=Role.CONTRIBUTOR)
    task = (
        await ingest_bundle(session, bundle_storage, owner, root, layered=True)
    ).task
    response = await client.get(
        f"/tasks/{task.task_id}/workspace", headers=as_user(users["contributor"])
    )
    assert response.status_code == 200, response.text
    criteria = response.json()["criteria"]
    assert criteria["aggregation"] == "reported"
    hazard = next(c for c in criteria["criteria"] if c["id"] == "weaken-grader")
    assert hazard["weight"] == 1.0 and hazard["rubric"]["negated"] is True
    assert hazard["editable"] is True
    assert not any(d["path"] == hazard["path"] for d in criteria["rubric_documents"])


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
