"""A public trial can have a visible grade without contributing to others' totals."""

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from selected_reads_support import bound
from session_reads_support import Rows
from test_package_team_scoring import _payload
from test_run_failure_trial import _fake_run_row

from ge_api.services import run_list_rows as rows
from ge_api.services import run_totals
from ge_api.services.evaluation_config import TeamScoring, evaluate_configuration
from ge_core.models.market import CredentialSource
from ge_core.ports.identity import Principal, Role


@pytest.mark.parametrize("role", [Role.CONTRIBUTOR, Role.ADMIN])
async def test_family_totals_check_public_team_admission(role: Role) -> None:
    """Signed-in totals check the same grade proof as the public listing."""
    viewer = Principal(user_id="viewer", role=role)
    session = AsyncMock()
    session.execute.return_value = []
    await run_totals._configuration_totals(
        session, viewer, [uuid4()], [("org", "task")]
    )
    statement = session.execute.await_args.args[0]
    assert "team_public" in bound(statement)


@pytest.mark.parametrize("submitter", ["owner", None])
async def test_public_team_outcome_preserves_grade_but_limits_totals(
    monkeypatch: pytest.MonkeyPatch, submitter: str | None
) -> None:
    """A grade opened by an org or admin key cannot grant the owner's eligibility."""
    trial, grade = uuid4(), uuid4()
    row = _fake_run_row(trial_ids=(trial,), failure_trial_id=None, last_error=None)
    job = row.job.job_id
    model = "anthropic/claude-haiku-5-5"
    setup = evaluate_configuration(
        _payload(trial, model),
        team_seats={"lead": {"cli": "claude", "model": model}},
        team_scoring=TeamScoring(CredentialSource.BYO_API_KEY, {}, {}),
    )
    assert isinstance(setup, tuple)
    config, digest = setup
    judge = config["judge"]
    assert isinstance(judge, dict) and judge["team_public"] is False
    outcome = SimpleNamespace(
        trial_id=trial,
        task_id=row.job.task_id,
        root_trial_id=trial,
        submitted_by=submitter,
        evaluation_config=config,
        evaluation_config_digest=digest,
        public_team_score=judge["team_public"],
        eligible=True,
        score_reward=1.0,
        display_reward=1.0,
        solved=True,
    )
    fact = SimpleNamespace(
        job_id=job,
        trial_id=trial,
        submitted_by=submitter,
        authoritative=True,
        counted=True,
        public=True,
        purged=False,
    )
    restricted = SimpleNamespace(
        job_id=job,
        trial_id=grade,
        run_trial_id=trial,
        submitted_by="grader",
        public=False,
        purged=False,
        owner_only=False,
        open=True,
    )
    org = "org_member:example"
    run = SimpleNamespace(
        job_id=job,
        live_check=False,
        grouped=False,
        graded=True,
        status_rank=1,
        search_fields=[],
    )

    async def read(statement: Any) -> Rows:
        """A public trial and an additional restricted grade of that trial."""
        columns = statement.selected_columns
        if "status_rank" in columns:
            return Rows([run])
        if "score_reward" in columns:
            assert "team_public" in bound(statement)
            return Rows([outcome])
        if "run_trial_id" in columns:
            return Rows([restricted])
        if "authoritative" in columns:
            return Rows([fact]) if [job] in bound(statement) else Rows()
        return Rows([(job, org)])

    session = AsyncMock()
    session.execute.side_effect = read
    for name, value in (
        ("visitor_run_rows", [row]),
        ("regrade_sources", []),
        ("trial_grade_summaries", {trial: outcome}),
        ("launch_preferences", {}),
        ("trial_subset_evidence", {}),
        ("failure_trials", {}),
    ):
        monkeypatch.setattr(rows, name, AsyncMock(return_value=value))
    values, _, parts = (await rows.calculate_runs(session, [job]))[job]
    public = values["row"]["trial_outcomes"][str(trial)]
    assert public["reward"] == 1.0 and public["configuration"]
    assert public["eligible"] is False
    assert public["individual"] is True
    held = {
        key: body["trial_outcomes"][str(trial)]
        for _, key, body in parts
        if "trial_outcomes" in body
    }
    for key in (org, rows.EVIDENCE_KEY, "user:grader"):
        assert held[key] == {"grades": [str(grade)]}
    assert "user:None" not in held
    if submitter:
        assert held["user:owner"]["eligible"] is True
        assert not held["user:owner"].get("individual")
