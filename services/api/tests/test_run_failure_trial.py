"""Fast unit tests for RunRead.failure_trial_id correlation, redaction, and backfill."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

from ge_api.schemas import RunRead
from ge_api.services import run_list_rows, runs
from ge_api.services.runs import (
    DERIVED_RUN_FIELDS,
    FailureTrialEvidence,
    RunRow,
    RunRowSeed,
    matching_failure_trial,
    run_public_read,
    subset_run_read,
)
from ge_core.harbor.attempt_outcome import exception_detail
from ge_core.ports.identity import Principal, Role


def _fake_job(
    *,
    last_error: str | None = None,
    failure_stage: str | None = None,
    failure_reason: str | None = None,
):
    """Minimal JobSubmission stand-in for pure RunRead projection unit tests."""
    return SimpleNamespace(
        job_id=uuid4(),
        kind="harbor_run",
        status="failed" if last_error or failure_stage else "succeeded",
        environment="gcpbatch",
        external_ref=None,
        wait_reason=None,
        terminal_status="failed" if last_error or failure_stage else "succeeded",
        cancel_requested_at=None,
        task_id=uuid4(),
        harbor_job_config={},
        submitted_by="dev-contributor",
        submitted_at=datetime.now(UTC),
        started_at=None,
        finished_at=None,
        purged_at=None,
        attempts=1,
        last_error=last_error,
        failure_stage=failure_stage,
        failure_reason=failure_reason,
        failure_retryable=False if failure_reason else None,
        retry_of_job_id=None,
        retry_of_trial_id=None,
        estimated_usd=None,
        env=[],
    )


def _fake_run_row(
    *,
    trial_ids: tuple,
    failure_trial_id,
    last_error: str | None = "verifier crashed",
) -> RunRow:
    """Minimal RunRow carrying pre-correlated failure_trial_id for subset unit tests."""
    return RunRow(
        job=_fake_job(
            last_error=last_error,
            failure_stage="grader",
            failure_reason="grader_exception",
        ),
        stats=None,
        task=None,
        dataset=None,
        best_reward=None,
        trial_ids=trial_ids,
        evaluation_configurations=(),
        evaluation_configuration_unresolved_count=0,
        evaluation_configuration_unrecorded=(),
        reasoning_efforts=(),
        replaced_by_job_id=None,
        replaced_by_job_status=None,
        failure_trial_id=failure_trial_id,
    )


def test_matching_failure_trial_correlates_multi_trial_and_ambiguous_failures() -> None:
    """Correlate attempt text or exception detail across trials; None when ambiguous."""
    t_ok, t_msg, t_exc = uuid4(), uuid4(), uuid4()
    err_msg = "[grade] NOT SCORED: reference failed"
    exc_text = exception_detail("RewardFileNotFoundError", {"exception_message": "bad"})

    rows = [
        FailureTrialEvidence(t_ok, None, None, None),
        FailureTrialEvidence(t_msg, err_msg, None, None),
        FailureTrialEvidence(t_exc, None, "RewardFileNotFoundError", "bad"),
    ]
    assert matching_failure_trial(rows, err_msg) == t_msg
    assert matching_failure_trial(rows, exc_text) == t_exc
    assert matching_failure_trial(rows, "unrelated transport error") is None

    duplicate = [
        FailureTrialEvidence(t_msg, err_msg, None, None),
        FailureTrialEvidence(t_exc, err_msg, None, None),
    ]
    assert matching_failure_trial(duplicate, err_msg) is None

    sole = [FailureTrialEvidence(t_ok, None, None, None)]
    assert matching_failure_trial(sole, "unrelated transport error") == t_ok
    assert matching_failure_trial(sole, None) == t_ok
    assert matching_failure_trial(rows, None) is None


def test_subset_run_read_keeps_visible_failure_trial_and_hides_private_one() -> None:
    """Viewer subsets keep failure_trial_id only when that trial is visible."""
    t_failed, t_ok = uuid4(), uuid4()
    row = _fake_run_row(trial_ids=(t_failed, t_ok), failure_trial_id=t_failed)

    assert "failure_trial_id" in DERIVED_RUN_FIELDS
    assert run_public_read(row).failure_trial_id == t_failed

    full_subset = subset_run_read(row, [t_failed, t_ok], {}, ())
    assert full_subset["failure_trial_id"] == str(t_failed)

    # Viewer sees only the succeeding trial: never leak t_failed or misattribute t_ok.
    restricted = subset_run_read(row, [t_ok], {}, ())
    assert restricted["failure_trial_id"] is None


async def test_hydrate_run_rows_correlates_and_respects_trial_visibility(
    monkeypatch,
) -> None:
    """_hydrate_run_rows sets failure_trial_id on multi-trial runs and hides unseen."""
    t_ok, t_failed = uuid4(), uuid4()
    err = "RewardFileNotFoundError: missing reward.txt"
    job = _fake_job(
        last_error=err, failure_stage="grader", failure_reason="verifier_not_scored"
    )
    seed = RunRowSeed(job=job, stats=None, task=None, dataset=None, best_reward=None)

    async def fake_execute_results(can_read_failed: bool):
        """Return mocked trial-evidence rows with configurable visibility."""
        trial_rows = [
            (
                job.job_id,
                t_ok,
                None,
                None,
                None,
                None,
                True,
                2,
                True,
                None,
                None,
                None,
            ),
            (
                job.job_id,
                t_failed,
                None,
                None,
                None,
                None,
                True,
                2,
                can_read_failed,
                err,
                None,
                None,
            ),
        ]
        results = iter(
            [
                SimpleNamespace(all=MagicMock(return_value=trial_rows)),
                [],
                [],
                [],
            ]
        )

        async def _exec(_stmt):
            """Yield canned query results for _trial_evidence_by_job and helpers."""
            return next(results)

        return SimpleNamespace(
            execute=AsyncMock(side_effect=_exec),
            scalars=AsyncMock(
                return_value=SimpleNamespace(
                    all=MagicMock(
                        return_value=[t_ok, t_failed] if can_read_failed else [t_ok]
                    )
                )
            ),
        )

    monkeypatch.setattr(runs, "retained_trial_cost_totals", AsyncMock(return_value={}))
    monkeypatch.setattr(runs, "trial_grade_summaries", AsyncMock(return_value={}))
    monkeypatch.setattr(runs, "run_preferences", AsyncMock(return_value={}))

    # Full visibility (stored projector rebuild path, all_trials=True).
    session_all = await fake_execute_results(can_read_failed=True)
    rows_all = await runs._hydrate_run_rows(session_all, [seed], None, all_trials=True)
    assert rows_all[0].failure_trial_id == t_failed

    # Restricted live viewer who cannot see t_failed gets None, never t_ok.
    session_hidden = await fake_execute_results(can_read_failed=False)
    viewer = Principal(user_id="dev-stranger", role=Role.CONTRIBUTOR)
    rows_hidden = await runs._hydrate_run_rows(
        session_hidden, [seed], viewer, all_trials=False
    )
    assert rows_hidden[0].failure_trial_id is None


def test_run_list_projector_shape_and_asks_cover_failure_trial_backfill() -> None:
    """failure_trial_id moves SHAPE for backfill and ASK_TABLES watches its inputs."""
    schema = RunRead.model_json_schema()
    assert "failure_trial_id" in schema["properties"]

    schema_without = {
        **schema,
        "properties": {
            k: v for k, v in schema["properties"].items() if k != "failure_trial_id"
        },
    }
    old_shape = run_list_rows.canonical_run_group_digest(
        [
            run_list_rows.CALCULATION_VERSION,
            run_list_rows.without_prose(schema_without),
            run_list_rows.without_prose(runs.RunOwnerPart.model_json_schema()),
        ]
    )
    assert old_shape != run_list_rows.SHAPE

    watched = {table: set(cols) for table, _sql, cols in run_list_rows.ASK_TABLES}
    assert "last_error" in watched["job_submissions"]
    assert {"exception_type", "harbor_payload", "job_id", "started_at"} <= watched[
        "trials"
    ]


def test_failure_evidence_columns_preserve_whitespace_heavy_multi_trial_match() -> None:
    """SQL projection avoids truncation so whitespace-heavy multi-trial errors match."""
    import sqlalchemy as sa
    from sqlalchemy.dialects import postgresql

    stmt = sa.select(*runs.failure_evidence_columns())
    compiled = str(stmt.compile(dialect=postgresql.dialect()))
    assert "left(" not in compiled
    assert "right(" not in compiled

    whitespace_heavy = "start failure" + (" \n\t" * 2_000) + "tail stderr"
    full_detail = exception_detail(
        "VerifierError", {"exception_message": whitespace_heavy}
    )
    other_trial = uuid4()
    failed_trial = uuid4()
    assert (
        matching_failure_trial(
            [
                FailureTrialEvidence(other_trial, None, None, None),
                FailureTrialEvidence(
                    failed_trial, None, "VerifierError", whitespace_heavy
                ),
            ],
            full_detail,
        )
        == failed_trial
    )
