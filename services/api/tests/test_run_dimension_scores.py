"""Dimension-only team results in live and stored Runs rows."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import JobSubmission
from ge_api.services import runs
from ge_api.services.run_list_rows import assemble_run
from ge_cli_core.team import TEAM_HARNESS
from ge_core.ports.runner import RunStatus


def _seed() -> runs.RunRowSeed:
    """One successful team job with no projected overall reward."""
    job = JobSubmission(
        job_id=uuid4(),
        kind="harbor_run",
        status=RunStatus.SUCCEEDED,
        environment="docker",
        submitted_by="owner",
        harbor_job_config={"agents": [{"name": TEAM_HARNESS}]},
        attempts=1,
    )
    return runs.RunRowSeed(job, None, None, None, None)


def _session(
    trial: UUID, dimensions: dict[str, float | None], status: str | None, agent: str
) -> AsyncSession:
    """Return the selected trial facts, flattened rewards and empty route lookups."""
    facts = [(trial, None, True, False, None, None, agent, status)]
    rows = [
        (trial, name, value, "scored" if value is not None else "errored")
        for name, value in dimensions.items()
    ]
    session = Mock(spec=AsyncSession)
    session.execute.side_effect = [
        facts,
        SimpleNamespace(all=Mock(return_value=rows)),
        [],
        [],
    ]
    return session


async def test_dimension_scores_follow_visible_authoritative_trials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A restricted score belongs to its own run and disappears from a narrower read."""
    team, other = _seed(), _seed()
    scored, empty, unrelated = uuid4(), uuid4(), uuid4()
    evidence = runs._PageTrialProjections(
        trials={team.job.job_id: (empty, scored), other.job.job_id: (unrelated,)}
    )
    monkeypatch.setattr(
        runs, "_trial_evidence_by_job", AsyncMock(return_value=evidence)
    )
    monkeypatch.setattr(runs, "run_preferences", AsyncMock(return_value={}))
    values: dict[str, float | None] = {
        "quality": 0.67,
        "speed": 0,
        "accuracy": 0.67,
        "coverage": 0,
    }
    session = _session(scored, values, "complete", TEAM_HARNESS)
    row, sibling = await runs._hydrate_run_rows(
        session, [team, other], None, all_trials=True
    )
    full = runs.run_public_read(row).model_dump(mode="json")
    assert full.get("has_dimension_scores") is True
    assert full["best_reward"] is full["solved"] is None
    assert full["trial_rewards"] == {str(scored): None}
    assert runs.run_public_read(sibling).has_dimension_scores is False

    grades = await runs.trial_grade_summaries(
        _session(scored, values, "complete", TEAM_HARNESS), [scored]
    )
    assert grades[scored].counted is False
    assert runs.best_of_trials([scored], grades) == (None, None)
    common = runs.subset_run_read(row, [empty], grades, ())
    opened = runs.subset_run_read(row, [scored, empty], grades, ())
    assert common["has_dimension_scores"] is False
    assert (
        runs.subset_run_read(sibling, [scored], grades, ())["has_dimension_scores"]
        is False
    )
    base = {**full, **common, "trial_rewards": {}}
    assert assemble_run(base, [opened])["has_dimension_scores"] is True
    assert assemble_run(base, [])["has_dimension_scores"] is False

    hidden = Mock(spec=AsyncSession)
    hidden.scalars.return_value = SimpleNamespace(all=Mock(return_value=[empty]))
    hidden.execute.side_effect = [
        [],
        SimpleNamespace(all=Mock(return_value=[])),
        [],
        [],
    ]
    [live] = await runs._hydrate_run_rows(hidden, [team], None)
    assert runs.run_public_read(live).has_dimension_scores is False


@pytest.mark.parametrize(
    ("agent", "status", "values", "expected", "reward"),
    [
        (TEAM_HARNESS, "complete", {"speed": 0.0}, True, None),
        (TEAM_HARNESS, "complete", {"speed": 1.0, "reward": 0.0}, False, 0.0),
        (TEAM_HARNESS, "complete", {"speed": 1.0, "reward": None}, False, None),
        (TEAM_HARNESS, "complete", {"speed": 1.0, "quality": None}, False, None),
        (TEAM_HARNESS, "errored", {"speed": 1.0}, False, None),
        (TEAM_HARNESS, "withheld", {"speed": 1.0}, False, None),
        (TEAM_HARNESS, "incomplete", {"speed": 1.0}, False, None),
        (TEAM_HARNESS, None, {"speed": 1.0}, False, None),
        ("codex", "complete", {"speed": 0.5}, False, 0.5),
    ],
)
async def test_only_complete_team_dimensions_supply_the_label(
    agent: str,
    status: str | None,
    values: dict[str, float | None],
    expected: bool,
    reward: float | None,
) -> None:
    """Dimension evidence and the ordinary display scalar remain independent."""
    trial = uuid4()
    grades = await runs.trial_grade_summaries(
        _session(trial, values, status, agent), [trial]
    )
    assert grades[trial].display_reward == reward
    assert grades[trial].has_dimension_scores is expected
