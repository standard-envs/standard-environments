"""Fast unit tests for RunRead.failure_trial_id correlation, redaction, and backfill."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy import true

from ge_api.db.tables.harbor import Job
from ge_api.schemas import RunRead
from ge_api.services import run_list_reads, run_list_rows, runs
from ge_api.services.public_run_labels import cost_label
from ge_api.services.retained_job_metrics import PARTIAL_TRIAL_COST_KEY
from ge_api.services.run_group_summaries import without_prose
from ge_api.services.run_groups import canonical_run_group_digest
from ge_api.services.runs import (
    DERIVED_RUN_FIELDS,
    FailureTrialEvidence,
    RunOwnerPart,
    RunRow,
    RunRowSeed,
    matching_failure_trial,
    run_public_read,
    subset_run_read,
)
from ge_core.harbor.attempt_outcome import exception_detail
from ge_core.harbor.trajectory_metrics import RETAINED_METRICS_KEY
from ge_core.models.trial import CostMeasurementSource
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
        imported_history=None,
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


@pytest.mark.parametrize("cost", [0.0, 0.25])
def test_run_public_read_distinguishes_spend_from_result_counters(cost: float) -> None:
    """A spend-only row preserves billed cost and leaves result counters unknown."""
    row = _fake_run_row(trial_ids=(), failure_trial_id=None)
    fields = (
        "n_total_trials",
        "n_completed_trials",
        "n_errored_trials",
        "n_running_trials",
        "n_pending_trials",
        "n_cancelled_trials",
    )
    stats = Job(
        job_id=row.job.job_id, cost_usd=cost, harbor_payload=Job.spend_only_payload()
    )
    for field in fields:
        setattr(stats, field, 0)
    unknown = run_public_read(row)
    spend = run_public_read(replace(row, stats=stats))
    assert spend.cost_usd == cost
    assert [getattr(spend, field) for field in fields] == [None] * len(fields)
    assert [getattr(unknown, field) for field in fields] == [None] * len(fields)

    stats.harbor_payload = {"n_total_trials": 0}
    ingested = run_public_read(replace(row, stats=stats))
    assert [getattr(ingested, field) for field in fields] == [0] * len(fields)


@pytest.mark.parametrize(
    ("stored", "provisional", "complete", "retained_cost", "expected_cost", "label"),
    [
        (0.0, False, True, 1.25, 1.25, "$1.25"),
        (0.75, True, True, 1.25, 1.25, "$1.25"),
        (0.0, True, True, 0.0, 0.0, "$0.00"),
        (0.75, True, False, 1.25, None, "$1.2500 recorded · partial"),
        (1.50, False, True, 1.25, 1.50, "$1.50"),
    ],
    ids=[
        "stale-zero",
        "replayed-subtotal",
        "replayed-complete-zero",
        "still-partial",
        "existing-job-total",
    ],
)
def test_runs_cost_after_matching_receipt_backfill(
    stored: float,
    provisional: bool,
    complete: bool,
    retained_cost: float,
    expected_cost: float | None,
    label: str,
) -> None:
    """Use newly recovered coverage while preserving an independent job total."""
    row = _fake_run_row(trial_ids=(), failure_trial_id=None)
    retained = {
        "total_trajectories": 2,
        "observed_trajectories": 2,
        "known_cost_usd": retained_cost,
        "cost_usd_covered_trajectories": 2 if complete else 1,
        "missing_trajectory_inventory": not complete,
    }
    if complete:
        retained["recorded_cost_scope"] = "job"
    payload = {"n_total_trials": 2, RETAINED_METRICS_KEY: retained}
    if provisional:
        payload[PARTIAL_TRIAL_COST_KEY] = True
    stats = Job(
        job_id=row.job.job_id,
        cost_usd=stored,
        cost_measurement_source=(
            CostMeasurementSource.ATIF_FINAL_METRICS
            if provisional
            else CostMeasurementSource.HARBOR_CONTEXT
        ),
        harbor_payload=payload,
    )

    read = run_public_read(replace(row, stats=stats, retained_metrics=retained))

    assert cost_label(read) == label
    assert read.cost_usd == expected_cost
    assert stats.cost_usd == stored


def test_runs_cost_ignores_zero_trajectory_inventory_on_replay() -> None:
    """An empty trajectory inventory cannot replace a stored zero as complete cost."""
    row = _fake_run_row(trial_ids=(), failure_trial_id=None)
    retained = {
        "total_trajectories": 0,
        "observed_trajectories": 0,
        "known_cost_usd": 1.25,
        "cost_usd_covered_trajectories": 0,
        "missing_trajectory_inventory": False,
    }
    stats = Job(
        job_id=row.job.job_id,
        cost_usd=0.0,
        cost_measurement_source=CostMeasurementSource.HARBOR_CONTEXT,
        harbor_payload={"n_total_trials": 2, RETAINED_METRICS_KEY: retained},
    )

    read = run_public_read(replace(row, stats=stats, retained_metrics=retained))

    assert read.cost_usd == 0.0
    assert stats.cost_usd == 0.0


@pytest.mark.parametrize(
    ("stored", "provisional", "expected_cost"),
    [(0.75, True, None), (0.0, False, 0.0)],
    ids=["provisional", "zero-cost"],
)
def test_runs_cost_requires_every_trajectory_covered_when_inventory_is_complete(
    stored: float, provisional: bool, expected_cost: float | None
) -> None:
    """Partial trajectory coverage keeps provisional cost None and zero cost at zero."""
    row = _fake_run_row(trial_ids=(), failure_trial_id=None)
    retained = {
        "total_trajectories": 2,
        "observed_trajectories": 2,
        "known_cost_usd": 1.25,
        "cost_usd_covered_trajectories": 1,
        "missing_trajectory_inventory": False,
    }
    payload = {"n_total_trials": 2, RETAINED_METRICS_KEY: retained}
    if provisional:
        payload[PARTIAL_TRIAL_COST_KEY] = True
    stats = Job(
        job_id=row.job.job_id,
        cost_usd=stored,
        cost_measurement_source=(
            CostMeasurementSource.ATIF_FINAL_METRICS
            if provisional
            else CostMeasurementSource.HARBOR_CONTEXT
        ),
        harbor_payload=payload,
    )

    read = run_public_read(replace(row, stats=stats, retained_metrics=retained))

    assert read.cost_usd == expected_cost
    assert stats.cost_usd == stored


@pytest.mark.parametrize("stored_version", [6, 7])
async def test_run_list_refreshes_stored_cost_after_receipt_replay(
    monkeypatch: pytest.MonkeyPatch, stored_version: int
) -> None:
    """An unchanged legacy projection falls back to its current measured cost."""
    row = _fake_run_row(trial_ids=(), failure_trial_id=None)
    job_id = row.job.job_id
    stats = Job(job_id=job_id, cost_usd=0.0, harbor_payload={"n_total_trials": 2})
    source = replace(row, stats=stats)
    old_shape = canonical_run_group_digest(
        [
            stored_version,
            without_prose(RunRead.model_json_schema()),
            without_prose(RunOwnerPart.model_json_schema()),
        ]
    )
    stored = SimpleNamespace(
        job_id=job_id,
        row={**run_public_read(source).model_dump(mode="json"), "trial_rewards": {}},
        shape=old_shape,
        asked=False,
        owner=None,
        unlocked=[],
    )
    measured = {
        "total_trajectories": 2,
        "observed_trajectories": 2,
        "known_cost_usd": 1.25,
        "cost_usd_covered_trajectories": 2,
        "recorded_cost_scope": "job",
    }
    live = run_public_read(replace(source, retained_metrics=measured))
    load_live = AsyncMock(return_value={job_id: live})
    monkeypatch.setattr(run_list_reads, "live_run_reads", load_live)

    reads = await run_list_reads._read(
        MagicMock(), run_list_reads.Viewer(None, [], []), [stored], true()
    )

    assert [cost_label(read) for read in reads] == ["$1.25"]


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


def test_preserved_singleton_makes_version_six_run_rows_stale() -> None:
    """Stored version 6 rows miss the preserved singleton failure link."""
    stored_at_six = run_list_rows.canonical_run_group_digest(
        [
            6,
            run_list_rows.without_prose(RunRead.model_json_schema()),
            run_list_rows.without_prose(runs.RunOwnerPart.model_json_schema()),
        ]
    )
    assert stored_at_six != run_list_rows.SHAPE


def test_the_stored_row_keeps_a_hydrated_singleton_failure_trial() -> None:
    """No calculated match preserves the row's hydrated id; a match replaces it."""
    matched = uuid4()
    read: dict[str, object] = {"failure_trial_id": "hydrated"}
    assert (
        run_list_rows._with_failure_trial(read, None)["failure_trial_id"] == "hydrated"
    )
    assert run_list_rows._with_failure_trial(read, matched)["failure_trial_id"] == str(
        matched
    )


def test_split_whitespace_clip_makes_version_five_run_rows_stale() -> None:
    """Stored run-list rows from version 5 miss a trial the new clip can match."""
    stored_at_five = run_list_rows.canonical_run_group_digest(
        [
            5,
            run_list_rows.without_prose(RunRead.model_json_schema()),
            run_list_rows.without_prose(runs.RunOwnerPart.model_json_schema()),
        ]
    )
    assert stored_at_five != run_list_rows.SHAPE


# Review note: Tests rule 9 (STA-107) keeps new tests pure-mock and under 1s rather
# than adding DB-backed tests where SQL compilation and unit assertions cover the logic.
# The sqlalchemy imports stay inside the test, as the other SQL-compile tests here do.
def test_failure_evidence_columns_normalize_and_bound_to_max_message_chars() -> None:
    """SQL projection collapses whitespace before trimming and keeps full step text."""
    import re

    import sqlalchemy as sa
    from sqlalchemy.dialects import postgresql

    from ge_core.harbor.attempt_outcome import MAX_MESSAGE_CHARS

    stmt = sa.select(*runs.failure_evidence_columns())
    compiled = str(
        stmt.compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )
    assert (
        "(trials.harbor_payload['_ge_attempt_failure']) ->> 'message' "
        "AS attempt_failure_message"
    ) in compiled
    assert "btrim(regexp_replace(" in compiled
    assert "char_length(" in compiled
    assert f"> {MAX_MESSAGE_CHARS}" in compiled
    assert f", {MAX_MESSAGE_CHARS})" in compiled

    def _sql_project(raw: str) -> str:
        """Mirror `_bounded_exception_message_sql` in Python."""
        norm = re.sub(r"\s+", " ", raw).strip(" ")
        if len(norm) > MAX_MESSAGE_CHARS:
            return norm[:MAX_MESSAGE_CHARS] + " " + norm[-MAX_MESSAGE_CHARS:]
        return norm

    other_trial = uuid4()
    failed_trial = uuid4()
    for raw in (
        "\n\tstart failure" + (" \n\t" * 2_000) + "tail stderr\t\n",
        "start failure " + ("x" * 10_000) + " tail stderr",
    ):
        projected = _sql_project(raw)
        assert len(projected) <= 2 * MAX_MESSAGE_CHARS + 1
        assert not projected.startswith(" ") and not projected.endswith(" ")
        full_detail = exception_detail("VerifierError", {"exception_message": raw})
        assert (
            matching_failure_trial(
                [
                    FailureTrialEvidence(other_trial, None, None, None),
                    FailureTrialEvidence(
                        failed_trial, None, "VerifierError", projected
                    ),
                ],
                full_detail,
            )
            == failed_trial
        )

    long_step_error = f"step grade: {'x' * MAX_MESSAGE_CHARS} (2 steps failed)"
    assert len(long_step_error) > MAX_MESSAGE_CHARS
    assert (
        matching_failure_trial(
            [
                FailureTrialEvidence(other_trial, None, None, None),
                FailureTrialEvidence(failed_trial, long_step_error, None, None),
            ],
            long_step_error,
        )
        == failed_trial
    )


def _project_bounded_exception(raw: str, pattern: str, limit: int) -> str:
    """Apply the compiled SQL whitespace pattern, then the same head/tail clip."""
    if pattern == r"\s+":
        space = set(" \t\n\r\v\f")
    elif pattern.startswith("[") and pattern.endswith("]+"):
        space = set(pattern[1:-2])
    else:
        raise AssertionError(f"unexpected regexp pattern {pattern!r}")
    parts: list[str] = []
    token: list[str] = []
    for ch in raw:
        if ch in space:
            if token:
                parts.append("".join(token))
                token = []
        else:
            token.append(ch)
    if token:
        parts.append("".join(token))
    norm = " ".join(parts)
    if len(norm) > limit:
        return norm[:limit] + " " + norm[-limit:]
    return norm


# Review note: the projector applies the pattern and limit the compiled statement
# binds. A database is barred; the match fails if the class regresses to POSIX \s.
def test_bounded_exception_sql_collapses_python_split_whitespace_before_clip() -> None:
    """A no-break-space run Python collapses still correlates after the SQL bound."""
    import sqlalchemy as sa
    from sqlalchemy.dialects import postgresql

    from ge_core.harbor.attempt_outcome import MAX_MESSAGE_CHARS

    pad = "\u00a0" * (MAX_MESSAGE_CHARS + 1)
    raw = f"head{pad}MIDDLE{pad}tail"
    detail = exception_detail("VerifierError", {"exception_message": raw})
    assert "MIDDLE" in detail
    compiled = sa.select(*runs.failure_evidence_columns()).compile(
        dialect=postgresql.dialect()
    )
    pattern = compiled.params["regexp_replace_1"]
    limit = compiled.params["char_length_1"]
    assert compiled.params["left_1"] == limit == compiled.params["right_1"]
    projected = _project_bounded_exception(raw, pattern, limit)
    other_trial, failed_trial = uuid4(), uuid4()
    assert (
        matching_failure_trial(
            [
                FailureTrialEvidence(other_trial, None, None, None),
                FailureTrialEvidence(failed_trial, None, "VerifierError", projected),
            ],
            detail,
        )
        == failed_trial
    )
    split_ws = {chr(cp) for cp in range(0x10000) if chr(cp).isspace()}
    assert pattern.startswith("[") and pattern.endswith("]+")
    assert set(pattern[1:-2]) == split_ws


async def test_trial_evidence_by_job_skips_failure_columns_for_non_failed_runs(
    monkeypatch,
) -> None:
    """Non-failed pages omit JSONB exception extraction; mixed pages gate it in SQL."""
    from sqlalchemy.dialects import postgresql

    executed: list[tuple[str, tuple[object, ...]]] = []

    class _EmptyResult:
        """Minimal SQLAlchemy result supporting both `.all()` and iteration."""

        def all(self) -> list[object]:
            """Return no rows."""
            return []

        def __iter__(self):
            """Yield no rows."""
            return iter(())

    async def _capture(stmt):
        """Compile *stmt* for Postgres and yield an empty result set."""
        compiled = stmt.compile(dialect=postgresql.dialect())
        executed.append((str(compiled), tuple(compiled.params.values())))
        return _EmptyResult()

    monkeypatch.setattr(runs, "retained_trial_cost_totals", AsyncMock(return_value={}))
    session = SimpleNamespace(execute=AsyncMock(side_effect=_capture))
    ok_job = uuid4()
    failed_job = uuid4()

    await runs._trial_evidence_by_job(session, [ok_job], failed_job_ids=frozenset())
    sql_ok, params_ok = executed[0]
    assert "regexp_replace" not in sql_ok
    assert "exception_info" not in params_ok
    assert "_ge_attempt_failure" not in params_ok

    executed.clear()
    await runs._trial_evidence_by_job(
        session, [ok_job, failed_job], failed_job_ids=frozenset({failed_job})
    )
    sql_mixed, params_mixed = executed[0]
    assert "CASE WHEN" in sql_mixed
    assert "regexp_replace" in sql_mixed
    assert "exception_info" in params_mixed
    assert "_ge_attempt_failure" in params_mixed
