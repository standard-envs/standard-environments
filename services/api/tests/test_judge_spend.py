"""STA-101 follow-up: a gateway judge's metered spend is recorded apart from the agent's
and counted in the automatic retry's spend. Mocked, no database."""

from __future__ import annotations

import importlib.util
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import make_transient_to_detached

from ge_api.db.tables import Job, JobSubmission, RunGroupAttemptSlot, Trial
from ge_api.services import results, retained_job_metrics, run_group_retries
from ge_api.services.results import _judge_cost_values
from ge_api.services.run_group_retries import (
    HARBOR_RUN_KIND,
    _build_frozen_grading_replacement,
    _build_frozen_replacement,
    _build_version_regrade_retry,
    _recoverable_result_clause,
    _retained_group_spend,
)
from ge_core.harbor.trajectory_metrics import RETAINED_METRICS_KEY
from ge_core.models.market import CredentialSource
from ge_core.models.trial import CostMeasurementSource
from ge_core.ports.gateway_route import GatewayUsage


def _usage(requests: int, spend_usd: float) -> GatewayUsage:
    """The judge key's spend log as the gateway reports it."""
    return GatewayUsage(
        requests=requests, prompt_tokens=30, completion_tokens=6, spend_usd=spend_usd
    )


def test_a_judge_key_that_answered_calls_records_its_spend() -> None:
    """The job row gets the judge key's spend in its own column, not `cost_usd`."""
    assert _judge_cost_values(_usage(4, 0.31)) == {"judge_cost_usd": 0.31}


def test_a_judge_key_with_no_reading_or_no_calls_records_nothing() -> None:
    """No reading, or a key that served no call, leaves any stored judge spend as is."""
    assert _judge_cost_values(None) == {}
    assert _judge_cost_values(_usage(0, 0.0)) == {}


def test_a_re_ingest_that_reads_less_keeps_the_stored_judge_spend() -> None:
    """A later, shorter read never lowers the judge spend, as with the agent's cost;
    a larger one replaces it."""
    assert _judge_cost_values(_usage(2, 0.30), previous=0.50) == {
        "judge_cost_usd": 0.50
    }
    assert _judge_cost_values(_usage(6, 0.70), previous=0.50) == {
        "judge_cost_usd": 0.70
    }
    assert _judge_cost_values(_usage(2, 0.30), previous=None) == {
        "judge_cost_usd": 0.30
    }


def test_recovery_only_excludes_jobs_with_ingested_results() -> None:
    """The recovery query excludes completed ingest and permits spend-only rows."""
    selected = _recoverable_result_clause().compile(dialect=postgresql.dialect())
    assert "jobs.harbor_payload !=" in str(selected)
    assert {"_ge_terminal_spend_only": True} in selected.params.values()
    assert Job(harbor_payload={}).has_ingested_result
    assert not Job(harbor_payload={"_ge_terminal_spend_only": True}).has_ingested_result


async def test_recovery_excludes_ingested_jobs_only_for_the_current_submission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Compile the recovery entry point's correlated PostgreSQL subquery."""
    session: Any = SimpleNamespace(
        scalars=AsyncMock(return_value=()),
        flush=AsyncMock(),
    )
    principal: Any = SimpleNamespace()
    monkeypatch.setattr(
        run_group_retries, "_locked_run_group", AsyncMock(return_value=object())
    )
    monkeypatch.setattr(
        run_group_retries, "can_read_run_group", Mock(return_value=True)
    )

    outcome = await run_group_retries.recover_run_group_results(
        session, uuid4(), principal
    )

    assert outcome.recovered_job_ids == ()
    selected = session.scalars.await_args.args[0].compile(dialect=postgresql.dialect())
    sql = " ".join(str(selected).split())
    assert (
        "NOT (EXISTS (SELECT * FROM jobs WHERE jobs.job_id = job_submissions.job_id "
        "AND jobs.harbor_payload !=" in sql
    )
    assert {"_ge_terminal_spend_only": True} in selected.params.values()


def test_platform_spend_marker_stays_out_of_the_ingested_result() -> None:
    """The result reader strips reserved metadata before storing Harbor's fields."""
    payload = {"id": "harbor-result", "_ge_terminal_spend_only": True}
    assert results._strip_job_payload(payload) == {"id": "harbor-result"}


async def test_a_spend_only_row_does_not_make_first_ingest_a_receipt_replay() -> None:
    """Stored costs by themselves carry no protected result identity."""
    row = Job(harbor_payload={"_ge_terminal_spend_only": True}, cost_usd=0.25)
    session: Any = SimpleNamespace(get=AsyncMock(return_value=row))
    candidate = results._TrialCandidate(
        result={"id": str(uuid4())},
        evidence=results._TrialEvidence(receipt_digest="digest"),
    )

    outcome = await results._receipt_replay_outcome(
        session,
        job_id=uuid4(),
        job_payload={"id": "result"},
        job_replay_hmac="new-receipt",
        candidates=[candidate],
        n_unreadable=0,
        scrub=str,
    )

    assert outcome is None


@pytest.mark.parametrize(
    ("latest_spend", "expected"), [(None, 0.25), (0.20, 0.25), (0.50, 0.50)]
)
async def test_a_copied_harness_estimate_keeps_the_largest_gateway_reading(
    monkeypatch: pytest.MonkeyPatch,
    latest_spend: float | None,
    expected: float,
) -> None:
    """An equal reported estimate does not erase earlier metered agent spend."""
    session: Any = SimpleNamespace(
        execute=AsyncMock(
            side_effect=[
                Mock(
                    all=Mock(
                        return_value=[
                            (
                                {"total_trajectories": 1},
                                None,
                                None,
                                None,
                                0.05,
                                CostMeasurementSource.HARBOR_CONTEXT,
                            )
                        ]
                    )
                ),
                Mock(
                    one=Mock(
                        return_value=SimpleNamespace(
                            cost_usd=0.25,
                            cost_measurement_source=CostMeasurementSource.HARBOR_CONTEXT,
                        )
                    )
                ),
                None,
            ]
        ),
    )
    monkeypatch.setattr(
        retained_job_metrics, "copied_harness_estimate_cost", Mock(return_value=True)
    )

    await retained_job_metrics.project_retained_job_metrics(
        session,
        uuid4(),
        n_trials=1,
        expected_trials=1,
        n_unreadable=0,
        quarantined=[],
        trial_candidates=[],
        reported_cost=0.25,
        previous_cost=0.25,
        previous_reported_cost=None,
        previous_gateway_cost=0.25,
        previous_source=CostMeasurementSource.MODEL_GATEWAY_SNAPSHOT,
        gateway_usage=_usage(4, latest_spend) if latest_spend is not None else None,
        harbor_replay_costs={},
    )

    update = session.execute.await_args.args[0].compile(dialect=postgresql.dialect())
    assert update.params["cost_usd"] == expected
    assert (
        update.params["cost_measurement_source"]
        is CostMeasurementSource.MODEL_GATEWAY_SNAPSHOT
    )


@pytest.mark.parametrize(
    ("latest_spend", "expected_spend"), [(None, 0.0), (0.25, 0.25)]
)
async def test_recovered_metered_zero_has_a_cost_source(
    latest_spend: float | None, expected_spend: float
) -> None:
    """A measured zero survives missing trial costs and can take a larger reading."""
    source = CostMeasurementSource.MODEL_GATEWAY_SNAPSHOT
    recorded = SimpleNamespace(cost_usd=0.0, cost_measurement_source=source)
    rows = [({"total_trajectories": 1}, None, None, None, None, None)]
    session: Any = SimpleNamespace(
        execute=AsyncMock(
            side_effect=[
                Mock(all=Mock(return_value=rows)),
                Mock(one=Mock(return_value=recorded)),
                None,
            ]
        )
    )
    candidate = results._TrialCandidate(
        {"id": str(uuid4()), "agent_result": {}}, results._TrialEvidence()
    )

    await retained_job_metrics.project_retained_job_metrics(
        session,
        uuid4(),
        n_trials=1,
        expected_trials=1,
        n_unreadable=0,
        quarantined=[],
        trial_candidates=[candidate],
        reported_cost=None,
        previous_cost=0.0,
        previous_reported_cost=None,
        previous_gateway_cost=0.0,
        previous_source=source,
        gateway_usage=_usage(4, latest_spend) if latest_spend is not None else None,
        harbor_replay_costs={},
    )

    written = session.execute.await_args.args[0].compile(dialect=postgresql.dialect())
    assert written.params["cost_usd"] == expected_spend
    assert written.params["cost_measurement_source"] is source


async def test_reimporting_a_recovered_result_keeps_metered_agent_spend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Re-import keeps the measured job amount after ingest removes the spend marker."""
    job_id = uuid4()
    source = CostMeasurementSource.MODEL_GATEWAY_SNAPSHOT
    candidate = results._TrialCandidate(
        {"id": str(uuid4()), "agent_result": {"cost_usd": 0.25}},
        results._TrialEvidence(
            retained_metrics={
                "total_trajectories": 1,
                "trajectories": [
                    {
                        "metrics": {
                            "estimated_cost_usd": 0.25,
                            "extra": {"cost_source": "litellm_estimate"},
                        }
                    }
                ],
            }
        ),
    )
    submission = SimpleNamespace(
        source_agent_job_id=None,
        environment="local",
        harbor_job_config={},
        submitted_at=datetime(2026, 12, 2, tzinfo=UTC),
    )
    result = {"n_total_trials": 1, "stats": {"cost_usd": 0.25}}
    retained_trial = (
        {"total_trajectories": 1},
        None,
        None,
        None,
        0.05,
        CostMeasurementSource.HARBOR_CONTEXT,
    )
    reported_job = SimpleNamespace(
        cost_usd=0.25, cost_measurement_source=CostMeasurementSource.HARBOR_CONTEXT
    )
    monkeypatch.setattr(
        results, "_receipt_replay_outcome", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(results, "prelock_trial_identities", AsyncMock())
    monkeypatch.setattr(results, "_agent_route_of", AsyncMock(return_value=None))
    monkeypatch.setattr(
        results, "ingest_trial_result", AsyncMock(return_value=(0, False))
    )
    monkeypatch.setattr(results, "record_trial_serving_providers", AsyncMock())
    monkeypatch.setattr(results, "notify_leaderboard_pages", AsyncMock())

    @asynccontextmanager
    async def savepoint() -> AsyncIterator[None]:
        """Keep the trial write isolated in the mock transaction."""
        yield

    async def ingest(previous: SimpleNamespace) -> SimpleNamespace:
        """Return the row from the normal ingest and projection writes."""
        session: Any = SimpleNamespace(
            scalar=AsyncMock(side_effect=[submission, None]),
            begin_nested=savepoint,
            flush=AsyncMock(),
            execute=AsyncMock(
                side_effect=[
                    Mock(one_or_none=Mock(return_value=previous)),
                    None,
                    Mock(tuples=Mock(return_value=[])),
                    Mock(one_or_none=Mock(return_value=None)),
                    Mock(all=Mock(return_value=[])),
                    Mock(all=Mock(return_value=[retained_trial])),
                    Mock(one=Mock(return_value=reported_job)),
                    None,
                ]
            ),
        )
        await results.ingest_job_result(
            session, job_id, result, _trial_candidates=[candidate]
        )
        dialect = postgresql.dialect()
        upsert = session.execute.await_args_list[1].args[0].compile(dialect=dialect)
        update = session.execute.await_args.args[0].compile(dialect=dialect)
        payload = upsert.params["harbor_payload"]
        return SimpleNamespace(
            cost_usd=update.params["cost_usd"],
            cost_measurement_source=update.params["cost_measurement_source"],
            judge_cost_usd=None,
            has_ingested_result=Job(harbor_payload=payload).has_ingested_result,
            reported_cost=payload["stats"]["cost_usd"],
            gateway_cost=payload.get(results.GATEWAY_USAGE_KEY, {}).get("spend_usd"),
            partial_trial_cost=False,
        )

    recovered = await ingest(
        SimpleNamespace(
            cost_usd=0.25,
            cost_measurement_source=source,
            judge_cost_usd=None,
            has_ingested_result=False,
            reported_cost=None,
            gateway_cost=None,
            partial_trial_cost=False,
        )
    )
    assert recovered.has_ingested_result
    assert recovered.gateway_cost is None
    assert (recovered.cost_usd, recovered.cost_measurement_source) == (0.25, source)

    replayed = await ingest(recovered)

    assert (replayed.cost_usd, replayed.cost_measurement_source) == (0.25, source)


@pytest.mark.parametrize(
    (
        "expected_trials",
        "reported_cost",
        "latest_spend",
        "trial_costs",
        "previous_subtotal",
        "expected",
    ),
    [
        (1, 0.0, None, (None,), None, 0.0),
        (1, 0.0, 0.0, (None,), None, 0.0),
        (1, 0.0, 0.50, (None,), None, 0.50),
        (1, 0.0, None, (0.75,), None, 0.75),
        (2, 0.0, None, (0.75,), None, 0.75),
        (2, None, None, (0.75,), None, 0.75),
        (2, 0.0, None, (None,), None, 0.0),
        (2, 0.30, None, (None,), None, 0.30),
        (2, None, None, (0.75, 0.50), 0.75, 1.25),
        (3, 0.0, None, (0.75, 0.50), 0.75, 1.25),
    ],
)
async def test_recovery_can_replace_an_earlier_metered_zero(
    monkeypatch: pytest.MonkeyPatch,
    expected_trials: int,
    reported_cost: float | None,
    latest_spend: float | None,
    trial_costs: tuple[float | None, ...],
    previous_subtotal: float | None,
    expected: float,
) -> None:
    """Recovery keeps metered zero until a gateway, trial or Harbor reports spend."""
    job_id = uuid4()
    source = CostMeasurementSource.MODEL_GATEWAY_SNAPSHOT
    trial_source = CostMeasurementSource.ATIF_FINAL_METRICS
    previous = SimpleNamespace(
        cost_usd=previous_subtotal or 0.0,
        cost_measurement_source=trial_source if previous_subtotal else source,
        judge_cost_usd=None,
        has_ingested_result=previous_subtotal is not None,
        reported_cost=0.0 if previous_subtotal else None,
        gateway_cost=None,
        partial_trial_cost=previous_subtotal is not None,
    )
    submission = SimpleNamespace(
        source_agent_job_id=None,
        environment="local",
        harbor_job_config={},
        submitted_at=datetime(2026, 12, 2, tzinfo=UTC),
    )
    retained_trials: list[tuple[Any, ...]] = []
    for cost in trial_costs:
        metrics: dict[str, float] = {
            "total_trajectories": 1,
            "observed_trajectories": 1,
        }
        if cost is not None:
            metrics.update(known_cost_usd=cost, cost_usd_covered_trajectories=1)
        retained_trials.append(
            (
                metrics,
                None,
                None,
                None,
                cost,
                trial_source if cost is not None else None,
            )
        )
    complete = len(retained_trials) == expected_trials

    @asynccontextmanager
    async def savepoint() -> AsyncIterator[None]:
        """Wrap the mocked trial ingest."""
        yield

    def recorded_job() -> SimpleNamespace:
        """Return the exact currency values sent by the preceding upsert."""
        upsert = (
            session.execute.await_args_list[1]
            .args[0]
            .compile(dialect=postgresql.dialect())
        )
        return SimpleNamespace(
            cost_usd=upsert.params["cost_usd"],
            cost_measurement_source=upsert.params["cost_measurement_source"],
        )

    session: Any = SimpleNamespace(
        scalar=AsyncMock(side_effect=[submission, None]),
        begin_nested=savepoint,
        flush=AsyncMock(),
        execute=AsyncMock(
            side_effect=[
                Mock(one_or_none=Mock(return_value=previous)),
                None,
                Mock(tuples=Mock(return_value=[])),
                Mock(one_or_none=Mock(return_value=None)),
                Mock(all=Mock(return_value=[])),
                Mock(
                    all=Mock(
                        return_value=retained_trials
                        if complete
                        else [(row[0], row[4], row[5]) for row in retained_trials]
                    )
                ),
                *([Mock(one=Mock(side_effect=recorded_job))] if complete else []),
                None,
            ]
        ),
    )
    monkeypatch.setattr(
        results, "_receipt_replay_outcome", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(results, "prelock_trial_identities", AsyncMock())
    monkeypatch.setattr(results, "_agent_route_of", AsyncMock(return_value=None))
    monkeypatch.setattr(
        results, "ingest_trial_result", AsyncMock(return_value=(0, False))
    )
    monkeypatch.setattr(results, "record_trial_serving_providers", AsyncMock())
    monkeypatch.setattr(results, "notify_leaderboard_pages", AsyncMock())

    stats = {"cost_usd": reported_cost} if reported_cost is not None else {}
    summary = await results.ingest_job_result(
        session,
        job_id,
        {"n_total_trials": expected_trials, "stats": stats},
        _trial_candidates=[
            results._TrialCandidate({"id": str(uuid4())}, results._TrialEvidence())
            for _ in retained_trials
        ],
        gateway_usage=_usage(2, latest_spend) if latest_spend is not None else None,
    )

    assert summary.n_trials == len(retained_trials)
    written = next(
        call.args[0].compile(dialect=postgresql.dialect())
        for call in reversed(session.execute.await_args_list)
        if isinstance(call.args[0], (sa.Insert, sa.Update))
        and cast(sa.Table, call.args[0].table).name == "jobs"
    )
    assert written.params["cost_usd"] == expected
    if reported_cost:
        expected_source = CostMeasurementSource.HARBOR_CONTEXT
    else:
        expected_source = trial_source if any(trial_costs) else source
    assert written.params["cost_measurement_source"] is expected_source
    if not complete and expected_source is trial_source:
        (partial,) = [
            value
            for value in written.params.values()
            if isinstance(value, dict) and RETAINED_METRICS_KEY in value
        ]
        assert partial[retained_job_metrics.PARTIAL_TRIAL_COST_KEY] is True
        retained = partial[RETAINED_METRICS_KEY]
        assert retained["known_cost_usd"] == expected
        assert retained["missing_trajectory_inventory"] is True
        assert "recorded_cost_scope" not in retained


def test_partial_trial_cost_has_a_label_without_trajectory_metadata() -> None:
    """An observed subtotal keeps its partial label on a cost-only receipt."""
    from ge_api.schemas import RunTrialSummaryRead
    from ge_api.services.public_run_labels import cost_label
    from ge_api.services.retained_metrics import retained_metrics_read

    values = retained_job_metrics._partial_trial_cost_values(
        [(None, 0.75, CostMeasurementSource.HARBOR_CONTEXT)], 2
    )
    patch = values["harbor_payload"].compile(dialect=postgresql.dialect())
    (stored,) = [value for value in patch.params.values() if isinstance(value, dict)]
    usage = RunTrialSummaryRead(
        agent="codex",
        cost_usd=values["cost_usd"],
        retained_metrics=retained_metrics_read(stored.get(RETAINED_METRICS_KEY)),
    )

    assert cost_label(usage) == "$0.7500 recorded · partial"
    assert usage.retained_metrics is not None
    assert usage.retained_metrics.total_trajectories == 0


_PARTIAL_TRIAL_SUMMARY = {
    "total_trajectories": 1,
    "observed_trajectories": 1,
    "known_prompt_tokens": 30,
    "prompt_tokens_covered_trajectories": 1,
}


_GATEWAY = CostMeasurementSource.MODEL_GATEWAY_SNAPSHOT
_HARBOR = CostMeasurementSource.HARBOR_CONTEXT


@pytest.mark.parametrize(
    (
        "previous_source",
        "usage",
        "reported_cost",
        "verified",
        "summaries",
        "stored_agent_phase",
        "expected",
    ),
    [
        (
            _GATEWAY,
            _usage(2, 0.50),
            None,
            False,
            [_PARTIAL_TRIAL_SUMMARY],
            False,
            (0.50, _GATEWAY),
        ),
        (
            _GATEWAY,
            _usage(2, 0.20),
            None,
            False,
            [_PARTIAL_TRIAL_SUMMARY],
            False,
            (0.25, _GATEWAY),
        ),
        (
            _GATEWAY,
            _usage(0, 0.50),
            None,
            False,
            [_PARTIAL_TRIAL_SUMMARY],
            False,
            (0.25, _GATEWAY),
        ),
        (
            _GATEWAY,
            _usage(2, 0.50),
            0.30,
            False,
            [_PARTIAL_TRIAL_SUMMARY],
            False,
            (0.30, _HARBOR),
        ),
        (
            _GATEWAY,
            _usage(2, 0.50),
            0.25,
            False,
            [_PARTIAL_TRIAL_SUMMARY],
            False,
            (0.50, _GATEWAY),
        ),
        (
            _GATEWAY,
            _usage(2, 0.50),
            0.20,
            False,
            [_PARTIAL_TRIAL_SUMMARY],
            False,
            (0.50, _GATEWAY),
        ),
        (_GATEWAY, _usage(2, 0.50), None, False, [], False, (0.50, _GATEWAY)),
        (
            _GATEWAY,
            _usage(2, 0.50),
            None,
            True,
            [_PARTIAL_TRIAL_SUMMARY],
            False,
            (0.25, _GATEWAY),
        ),
        (
            _HARBOR,
            _usage(2, 0.50),
            None,
            False,
            [_PARTIAL_TRIAL_SUMMARY],
            False,
            (0.25, _HARBOR),
        ),
        (
            _GATEWAY,
            _usage(2, 0.50),
            None,
            False,
            [_PARTIAL_TRIAL_SUMMARY],
            True,
            (0.25, _GATEWAY),
        ),
    ],
    ids=[
        "newer",
        "shorter",
        "unmetered",
        "harbor-cost",
        "equal-harbor-cost",
        "lower-harbor-cost",
        "no-retained-summaries",
        "verified",
        "harbor-prior-cost",
        "stored-agent-phase",
    ],
)
async def test_partial_recovery_keeps_newer_metered_agent_spend(
    monkeypatch: pytest.MonkeyPatch,
    previous_source: CostMeasurementSource,
    usage: GatewayUsage,
    reported_cost: float | None,
    verified: bool,
    summaries: list[dict[str, int]],
    stored_agent_phase: bool,
    expected: tuple[float, CostMeasurementSource],
) -> None:
    """A partial result can refresh job metering without complete trial coverage."""
    job_id = uuid4()
    candidate = results._TrialCandidate(
        {"id": str(uuid4())},
        results._TrialEvidence(agent_record={"cost_usd": 0.25} if verified else None),
    )
    previous = SimpleNamespace(
        cost_usd=0.25,
        cost_measurement_source=previous_source,
        judge_cost_usd=None,
        has_ingested_result=False,
        reported_cost=None,
        gateway_cost=None,
        partial_trial_cost=False,
    )
    submission = SimpleNamespace(
        source_agent_job_id=None,
        environment="local",
        harbor_job_config={},
        submitted_at=datetime(2026, 12, 2, tzinfo=UTC),
    )

    @asynccontextmanager
    async def savepoint() -> AsyncIterator[None]:
        """Isolate the mocked trial write."""
        yield

    agent_trial_name = "agent-trial" if stored_agent_phase else None
    session: Any = SimpleNamespace(
        scalar=AsyncMock(side_effect=[submission, None]),
        begin_nested=savepoint,
        flush=AsyncMock(),
        execute=AsyncMock(
            side_effect=[
                Mock(one_or_none=Mock(return_value=previous)),
                None,
                Mock(tuples=Mock(return_value=[])),
                Mock(one_or_none=Mock(return_value=None)),
                Mock(all=Mock(return_value=[])),
                Mock(
                    all=Mock(
                        return_value=[(row, agent_trial_name) for row in summaries]
                    )
                ),
                None,
            ]
        ),
    )
    monkeypatch.setattr(
        results, "_receipt_replay_outcome", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(results, "prelock_trial_identities", AsyncMock())
    monkeypatch.setattr(results, "_agent_route_of", AsyncMock(return_value=None))
    monkeypatch.setattr(
        results, "ingest_trial_result", AsyncMock(return_value=(0, False))
    )
    monkeypatch.setattr(results, "record_trial_serving_providers", AsyncMock())
    monkeypatch.setattr(results, "notify_leaderboard_pages", AsyncMock())

    stats = {"cost_usd": reported_cost} if reported_cost is not None else {}
    summary = await results.ingest_job_result(
        session,
        job_id,
        {"n_total_trials": 2, "stats": stats},
        _trial_candidates=[candidate],
        gateway_usage=usage,
    )

    assert summary.n_trials == 1
    writes: dict[str, Any] = {}
    for call in session.execute.await_args_list:
        statement = call.args[0]
        if (
            isinstance(statement, (sa.Insert, sa.Update))
            and cast(sa.Table, statement.table).name == "jobs"
        ):
            written = statement.compile(dialect=postgresql.dialect())
            writes.update(written.params)
    assert (writes["cost_usd"], writes["cost_measurement_source"]) == expected
    if expected[0] == 0.50 or stored_agent_phase:
        query = (
            session.execute.await_args_list[5]
            .args[0]
            .compile(dialect=postgresql.dialect())
        )
        assert results.AGENT_TRIAL_NAME_KEY in query.params.values()
        assert job_id in query.params.values()
    else:
        assert session.execute.await_count == 5
    retained = [
        value[RETAINED_METRICS_KEY]
        for value in writes.values()
        if isinstance(value, dict) and RETAINED_METRICS_KEY in value
    ]
    if expected[0] == 0.50 and summaries:
        (written,) = retained
        assert written["known_cost_usd"] == 0.50
        assert written["recorded_cost_scope"] == "job"
        assert written["missing_trajectory_inventory"] is True
        assert written["known_prompt_tokens"] == 30
    elif expected[0] == 0.50:
        # Only cost and source are written: with no trial summary there is no
        # retained inventory to claim, as in the job reconcile in `results.py`.
        assert retained == []


async def test_partial_reingest_keeps_the_stored_agent_phase(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep the measured $0.25 when a repeat ingest lacks its agent phase."""

    class CapturedTrialWrite(Exception):
        """Stop the mocked trial write once PostgreSQL's parameters are available."""

    job_id, trial_id = uuid4(), uuid4()
    previous = SimpleNamespace(
        job_id=job_id,
        agent_trial_name="persisted-agent-phase",
        has_members=False,
        credential_source=CredentialSource.OWNER_KEYS,
        cost_usd=0.25,
        cost_measurement_source=CostMeasurementSource.ATIF_FINAL_METRICS,
        harbor_step_costs=None,
        harbor_step_count=0,
        harbor_root_cost=None,
        ledger_trial_id=None,
    )
    trial_params: dict[str, Any] = {}

    async def capture_upsert(statement):
        """Capture the payload that would replace the stored trial."""
        assert isinstance(statement, sa.Insert) and statement.table.name == "trials"
        trial_params.update(statement.compile(dialect=postgresql.dialect()).params)
        raise CapturedTrialWrite

    writer: Any = SimpleNamespace(
        execute=AsyncMock(
            side_effect=[
                Mock(one_or_none=Mock(return_value=None)),
                Mock(one_or_none=Mock(return_value=previous)),
            ]
        ),
        scalar=AsyncMock(side_effect=capture_upsert),
    )
    monkeypatch.setattr(results, "_intern_agent", AsyncMock(return_value=None))
    monkeypatch.setattr(results, "_intern_model", AsyncMock(return_value=None))
    candidate = results._TrialCandidate({"id": str(trial_id)}, results._TrialEvidence())

    assert isinstance(candidate.result, dict)
    with pytest.raises(CapturedTrialWrite):
        await results.ingest_trial_result(
            writer,
            candidate.result,
            job_id=job_id,
            _evidence=candidate.evidence,
            _quality_run=None,
            _judge_env={},
            _gateway_quantizations=(None, None),
            _uses_gateway_route=False,
            _agent_route=(None, False),
            _agent_credential_provider=None,
            _judge_credential_source=None,
            _judge_credential_provider=None,
            _judge_credential_exposed=False,
            _judge_isolation_unproven=False,
            _judge_model_exposed=False,
        )

    phase = trial_params["harbor_payload"].get(results.AGENT_TRIAL_NAME_KEY)
    projection: Any = SimpleNamespace(
        execute=AsyncMock(
            side_effect=[
                Mock(all=Mock(return_value=[({"total_trajectories": 1}, phase)])),
                None,
            ]
        )
    )
    await retained_job_metrics.project_retained_job_metrics(
        projection,
        job_id,
        n_trials=1,
        expected_trials=2,
        n_unreadable=1,
        quarantined=[],
        trial_candidates=[candidate],
        reported_cost=0.0,
        previous_cost=0.25,
        previous_reported_cost=None,
        previous_gateway_cost=0.25,
        previous_source=CostMeasurementSource.MODEL_GATEWAY_SNAPSHOT,
        gateway_usage=_usage(2, 0.50),
        harbor_replay_costs={},
    )

    recorded = 0.25
    for call in projection.execute.await_args_list:
        statement = call.args[0]
        if isinstance(statement, sa.Update):
            recorded = statement.compile(dialect=postgresql.dialect()).params[
                "cost_usd"
            ]
    assert recorded == 0.25
    assert phase == "persisted-agent-phase"


@pytest.mark.parametrize(
    "matching", [True, False], ids=["same-result", "changed-result"]
)
async def test_a_partial_subtotal_allows_authenticated_receipt_bootstrap(
    monkeypatch: pytest.MonkeyPatch, matching: bool
) -> None:
    """Keep a matching receipt when the job also holds a derived subtotal."""
    job_id, trial_id = uuid4(), uuid4()
    raw_job = {"n_total_trials": 2, "stats": {"cost_usd": 0.0}}
    payload = {**raw_job, retained_job_metrics.PARTIAL_TRIAL_COST_KEY: True}
    stored = Job(
        job_id=job_id,
        harbor_payload=payload,
        cost_usd=0.75,
        cost_measurement_source=CostMeasurementSource.ATIF_FINAL_METRICS,
    )
    trial = SimpleNamespace(
        harbor_payload={results._EVIDENCE_AUTHORITY: "host_attested"}
    )
    rows = {Job: stored, Trial: trial}
    session: Any = SimpleNamespace(
        get=AsyncMock(side_effect=lambda model, *_a, **_k: rows[model]),
        scalar=AsyncMock(
            side_effect=[
                object(),
                {**payload, results._EVIDENCE_JOB_HMAC: "receipt"},
                0,
                0,
            ]
        ),
    )
    monkeypatch.setattr(results, "_backfill_replayed_usage", AsyncMock())
    candidate = results._TrialCandidate(
        result={"id": str(trial_id)},
        evidence=results._TrialEvidence(
            authority="host_attested",
            receipt_digest="digest",
            replay_payload_hmac=lambda _payload: "receipt",
        ),
    )

    incoming = raw_job if matching else {**raw_job, "n_total_trials": 3}
    outcome = await results.ingest_job_result(
        session, job_id, incoming, _trial_candidates=[candidate]
    )

    if matching:
        assert outcome.n_trials == 1 and outcome.quarantined == ()
        assert stored.harbor_payload[results._EVIDENCE_JOB_HMAC] == "receipt"
        assert (
            stored.harbor_payload[retained_job_metrics.PARTIAL_TRIAL_COST_KEY] is True
        )
    else:
        assert [(item.trial_id, item.reason) for item in outcome.quarantined] == [
            (trial_id, "receipt_payload_conflict")
        ]
        assert results._EVIDENCE_JOB_HMAC not in stored.harbor_payload


@pytest.mark.parametrize(
    ("expected_trials", "incomplete"),
    [(1, False), (2, True)],
    ids=["complete-inventory", "incomplete-inventory"],
)
async def test_metered_zero_recovery_preserves_partial_trajectory_cost(
    expected_trials: int, incomplete: bool
) -> None:
    """Keep a multi-trajectory trial's positive known_cost_usd over metered zero."""
    job_id = uuid4()
    partial_trial_summary = {
        "total_trajectories": 2,
        "observed_trajectories": 2,
        "known_cost_usd": 0.25,
        "cost_usd_covered_trajectories": 1,
    }
    if incomplete:
        side_effect: list[Any] = [
            Mock(all=Mock(return_value=[(partial_trial_summary, None, None)])),
            None,
        ]
    else:
        side_effect = [
            Mock(
                all=Mock(
                    return_value=[
                        (partial_trial_summary, 10, 0, 5, None, None),
                    ]
                )
            ),
            Mock(
                one=Mock(
                    return_value=SimpleNamespace(
                        cost_usd=0.0, cost_measurement_source=_HARBOR
                    )
                )
            ),
            None,
        ]
    session: Any = SimpleNamespace(execute=AsyncMock(side_effect=side_effect))

    await retained_job_metrics.project_retained_job_metrics(
        session,
        job_id,
        n_trials=1,
        expected_trials=expected_trials,
        n_unreadable=1 if incomplete else 0,
        quarantined=[],
        trial_candidates=[],
        reported_cost=0.0,
        previous_cost=0.0,
        previous_reported_cost=None,
        previous_gateway_cost=0.0,
        previous_source=_GATEWAY,
        gateway_usage=None,
        harbor_replay_costs={},
    )

    update = session.execute.await_args_list[-1].args[0]
    params = update.compile(dialect=postgresql.dialect()).params
    (patch_doc,) = [v for v in params.values() if isinstance(v, dict)]
    assert params["cost_usd"] == 0.25
    assert params["cost_measurement_source"] is _HARBOR
    assert patch_doc[retained_job_metrics.PARTIAL_TRIAL_COST_KEY] is True
    written = patch_doc[RETAINED_METRICS_KEY]
    assert written["known_cost_usd"] == 0.25
    assert written["cost_usd_covered_trajectories"] == 1
    assert written["total_trajectories"] == 2
    assert "recorded_cost_scope" not in written


async def test_metered_zero_recovery_complete_inventory_keeps_partial_subtotal() -> (
    None
):
    """Two retained trials, one measured and one costless, keep a partial subtotal."""
    job_id = uuid4()
    measured_summary = {
        "total_trajectories": 1,
        "observed_trajectories": 1,
        "known_cost_usd": 0.25,
        "cost_usd_covered_trajectories": 1,
    }
    costless_summary = {
        "total_trajectories": 1,
        "observed_trajectories": 1,
        "cost_usd_covered_trajectories": 0,
    }
    session: Any = SimpleNamespace(
        execute=AsyncMock(
            side_effect=[
                Mock(
                    all=Mock(
                        return_value=[
                            (measured_summary, 10, 0, 5, 0.25, _GATEWAY),
                            (costless_summary, 8, 0, 4, None, None),
                        ]
                    )
                ),
                Mock(
                    one=Mock(
                        return_value=SimpleNamespace(
                            cost_usd=0.0, cost_measurement_source=_HARBOR
                        )
                    )
                ),
                None,
            ]
        )
    )

    await retained_job_metrics.project_retained_job_metrics(
        session,
        job_id,
        n_trials=2,
        expected_trials=2,
        n_unreadable=0,
        quarantined=[],
        trial_candidates=[],
        reported_cost=0.0,
        previous_cost=0.0,
        previous_reported_cost=None,
        previous_gateway_cost=0.0,
        previous_source=_GATEWAY,
        gateway_usage=None,
        harbor_replay_costs={},
    )

    update = session.execute.await_args_list[-1].args[0]
    params = update.compile(dialect=postgresql.dialect()).params
    (patch_doc,) = [v for v in params.values() if isinstance(v, dict)]
    assert params["cost_usd"] == 0.25
    assert params["cost_measurement_source"] is _GATEWAY
    assert patch_doc[retained_job_metrics.PARTIAL_TRIAL_COST_KEY] is True
    written = patch_doc[RETAINED_METRICS_KEY]
    assert written["known_cost_usd"] == 0.25
    assert written["cost_usd_covered_trajectories"] == 1
    assert written["total_trajectories"] == 2
    assert "recorded_cost_scope" not in written


async def test_a_protected_replay_raises_the_judge_spend_but_never_lowers_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """STA-180 #5: a matching receipt keeps the agent's costs, but judge spend is the
    gateway's reading, so a replay takes a larger one and never a smaller one."""
    job_id, trial_id = uuid4(), uuid4()
    stored = Job(
        job_id=job_id,
        n_total_trials=1,
        harbor_payload={results._EVIDENCE_JOB_HMAC: "receipt"},
        cost_usd=0.25,
        judge_cost_usd=0.02,
    )
    make_transient_to_detached(stored)
    trial = SimpleNamespace(
        harbor_payload={results._EVIDENCE_AUTHORITY: "host_attested"}
    )
    rows = {Job: stored, Trial: trial}
    session: Any = SimpleNamespace(
        get=AsyncMock(side_effect=lambda model, *_a, **_k: rows[model]),
        scalar=AsyncMock(return_value=0),
    )
    monkeypatch.setattr(results, "_backfill_replayed_usage", AsyncMock())
    candidate = results._TrialCandidate(
        result={"id": str(trial_id)},
        evidence=results._TrialEvidence(
            authority="host_attested",
            receipt_digest="digest",
            replay_payload_hmac=lambda _payload: "receipt",
        ),
    )

    async def replay(usage: GatewayUsage | None) -> results.IngestSummary:
        """Ingest the matching receipt again with *usage* as the judge key's reading."""
        return await results.ingest_job_result(
            session,
            job_id,
            {"id": str(uuid4())},
            _trial_candidates=[candidate],
            judge_usage=usage,
        )

    outcome = await replay(_usage(3, 0.07))
    assert outcome.n_trials == 1 and outcome.quarantined == ()
    assert stored.judge_cost_usd == 0.07
    # A session-loaded Job persists this tracked change in the ingest transaction.
    assert sa.inspect(stored).attrs.judge_cost_usd.history.has_changes()
    await replay(_usage(1, 0.01))
    await replay(None)
    assert stored.judge_cost_usd == 0.07
    assert stored.cost_usd == 0.25


async def test_a_conflicting_replay_never_raises_the_judge_spend() -> None:
    """A replay quarantined for a changed receipt leaves the stored judge spend as it
    was, however large its judge reading, since that spend feeds the retry ceiling."""
    trial_id = uuid4()
    stored = Job(
        harbor_payload={results._EVIDENCE_JOB_HMAC: "receipt"}, judge_cost_usd=0.02
    )
    session: Any = SimpleNamespace(
        get=AsyncMock(return_value=stored), scalar=AsyncMock(return_value=0)
    )
    candidate = results._TrialCandidate(
        result={"id": str(trial_id)},
        evidence=results._TrialEvidence(
            authority="host_attested",
            receipt_digest="digest",
            replay_payload_hmac=lambda _payload: "changed",
        ),
    )
    outcome = await results.ingest_job_result(
        session,
        uuid4(),
        {"id": str(uuid4())},
        _trial_candidates=[candidate],
        judge_usage=_usage(3, 0.07),
    )
    assert [(q.trial_id, q.reason) for q in outcome.quarantined] == [
        (trial_id, "receipt_payload_conflict")
    ]
    assert stored.judge_cost_usd == 0.02


#: Judge selectors as `job_env` stores them: one the platform pays per token, one on
#: the caller's own endpoint and one on the caller's own key.
_PAID_JUDGE = "openai/cheaperinference/glm-5.3-flash"
_SELF_HOSTED_JUDGE = "openai/sh-a08ef901-judge-model"
_OWN_KEY_JUDGE = "openai/byok/google/gemini-3.1-pro"


def _lineage(
    *rows: tuple[
        float | None, float | None, Decimal | None, float | None, int, str | None
    ],
    judge_key: bool = True,
    cost_source: CostMeasurementSource | None = None,
    partial: bool | None = None,
) -> Any:
    """A lineage read of (cost, judge cost, estimate, share, attempt, selector) rows,
    each route keyed to a judge or not, each cost from one source and *partial*."""
    keyed = tuple((*row, judge_key, cost_source, partial) for row in rows)
    return SimpleNamespace(
        execute=AsyncMock(return_value=SimpleNamespace(tuples=lambda: keyed))
    )


async def test_retained_spend_counts_each_measured_jobs_judge_spend() -> None:
    """A measured job's spend is its agent's plus its judge key's; a job with no judge
    spend counts as before, and an unmeasured retry still counts its estimate."""
    session = _lineage(
        (1.0, 0.25, Decimal("2"), None, 0, _PAID_JUDGE),
        (0.5, None, Decimal("1"), None, 1, _PAID_JUDGE),
        (None, None, Decimal("0.75"), None, 2, _PAID_JUDGE),
        (None, None, Decimal("3"), None, 0, None),
    )

    total = await _retained_group_spend(session, uuid4())

    assert total == Decimal("2.5")
    selected = session.execute.await_args.args[0].selected_columns
    assert "judge_cost_usd" in {column.name for column in selected}


async def test_the_launch_baseline_counts_its_own_judge_spend() -> None:
    """The automatic ceiling's baseline, the launch's own attempts, counts judge spend
    too, so the extra ceiling and the spend held against it count the same costs."""
    session = _lineage(
        (1.0, 0.25, Decimal("2"), None, 0, _PAID_JUDGE),
        (0.5, 0.1, Decimal("1"), None, 1, _PAID_JUDGE),
    )

    assert await _retained_group_spend(session, uuid4(), initial_only=True) == Decimal(
        "1.25"
    )


async def test_retained_spend_counts_only_judge_spend_the_platform_pays_for() -> None:
    """The ceiling budgets only a platform-paid judge, so a self-hosted or own-key
    judge's metered spend stays out of the spend held against it."""
    session = _lineage(
        (1.0, 0.25, Decimal("2"), None, 0, _SELF_HOSTED_JUDGE),
        (0.5, 0.1, Decimal("1"), None, 1, _OWN_KEY_JUDGE),
        (0.5, 0.2, Decimal("1"), None, 1, _PAID_JUDGE),
    )

    assert await _retained_group_spend(session, uuid4()) == Decimal("2.2")
    statement = session.execute.await_args.args[0]
    sql = str(statement.compile(compile_kwargs={"literal_binds": True}))
    assert "job_env.name = 'REWARDKIT_JUDGE'" in sql


async def test_a_paid_judge_with_no_reading_counts_its_budgeted_share() -> None:
    """Rjqi/RqFT: a one-shot judge read can find nothing, so a measured job with a paid
    judge counts at least its launch's judge share, in the sum and the baseline."""
    rows = (
        (1.0, None, Decimal("2"), 0.4, 0, _PAID_JUDGE),
        (0.5, None, Decimal("1"), 0.2, 1, _PAID_JUDGE),
    )

    assert await _retained_group_spend(_lineage(*rows), uuid4()) == Decimal("2.1")
    assert await _retained_group_spend(
        _lineage(*rows), uuid4(), initial_only=True
    ) == Decimal("1.4")
    selected = _lineage(*rows)
    await _retained_group_spend(selected, uuid4())
    columns = selected.execute.await_args.args[0].selected_columns
    assert "judge_estimated_usd" in {column.name for column in columns}


async def test_a_short_judge_reading_counts_the_larger_budgeted_share() -> None:
    """A judge reading below the budgeted share counts the share; one above it counts
    itself, and an unpaid judge's share stays out as its spend does."""
    session = _lineage(
        (1.0, 0.1, Decimal("2"), 0.4, 0, _PAID_JUDGE),
        (0.5, 0.6, Decimal("1"), 0.2, 1, _PAID_JUDGE),
        (0.5, 0.1, Decimal("1"), 0.3, 1, _OWN_KEY_JUDGE),
    )

    assert await _retained_group_spend(session, uuid4()) == Decimal("3.0")


async def test_a_judge_only_launch_job_stays_out_of_the_sum_and_its_baseline() -> None:
    """Rjqc: a launch job with judge spend but no agent spend drops out of both, so
    the extra ceiling above the baseline is unchanged."""
    rows = (
        (None, 0.4, Decimal("2"), 0.4, 0, _PAID_JUDGE),
        (1.0, 0.25, Decimal("2"), None, 0, _PAID_JUDGE),
    )

    assert await _retained_group_spend(_lineage(*rows), uuid4()) == Decimal("1.25")
    assert await _retained_group_spend(
        _lineage(*rows), uuid4(), initial_only=True
    ) == Decimal("1.25")


async def test_a_judge_on_the_agents_key_adds_no_share() -> None:
    """TN0b: a judge riding the agent's key is in that key's metered `cost_usd`, so its
    share is not added again; with a judge-only key the share still floors it."""
    rows = ((1.0, None, Decimal("2"), 0.5, 1, _PAID_JUDGE),)

    shared = await _retained_group_spend(_lineage(*rows, judge_key=False), uuid4())
    assert shared == Decimal("1.0")
    assert await _retained_group_spend(_lineage(*rows), uuid4()) == Decimal("1.5")


async def test_an_unmeasured_retry_counts_judge_spend_above_its_share() -> None:
    """TLVb/TN0j: an unmeasured retry's estimate holds its judge share, so a paid judge
    reading above it adds the excess; with no stored share it counts as before."""
    rows = (
        (None, 0.7, Decimal("1"), 0.4, 1, _PAID_JUDGE),
        (None, 0.1, Decimal("1"), 0.4, 2, _PAID_JUDGE),
        (None, 0.5, Decimal("1"), None, 3, _PAID_JUDGE),
    )

    assert await _retained_group_spend(_lineage(*rows), uuid4()) == Decimal("3.3")
    shared = await _retained_group_spend(_lineage(*rows, judge_key=False), uuid4())
    assert shared == Decimal("3")


@pytest.mark.parametrize(
    ("judge", "selector", "judge_key", "expected"),
    [
        (1.5, _PAID_JUDGE, True, "1.5"),
        (0.7, _PAID_JUDGE, True, "1"),
        (1.5, _PAID_JUDGE, False, "1"),
        (1.5, _OWN_KEY_JUDGE, True, "1"),
    ],
)
async def test_an_unmeasured_retry_with_no_stored_share_counts_at_least_its_judge(
    judge: float, selector: str, judge_key: bool, expected: str
) -> None:
    """STA-180 #1: a pre-share retry's estimate holds an unknown share, so a paid judge
    reading past the whole estimate counts in its place."""
    rows = ((None, judge, Decimal("1"), None, 1, selector),)
    assert await _retained_group_spend(
        _lineage(*rows, judge_key=judge_key), uuid4()
    ) == Decimal(expected)


async def test_the_ceiling_joins_hold_their_predicates() -> None:
    """TLVU: the judge selector and the judge-key route join on the job, the selector
    by its name, so neither filter can drift into the WHERE clause or vanish."""
    session = _lineage((1.0, None, Decimal("2"), None, 0, _PAID_JUDGE))

    await _retained_group_spend(session, uuid4())

    statement = session.execute.await_args.args[0]
    sql = " ".join(
        str(statement.compile(compile_kwargs={"literal_binds": True})).split()
    )
    assert (
        "LEFT OUTER JOIN job_env ON job_env.job_id = job_submissions.job_id "
        "AND job_env.name = 'REWARDKIT_JUDGE'"
    ) in sql
    assert (
        "LEFT OUTER JOIN job_gateway_routes "
        "ON job_gateway_routes.job_id = job_submissions.job_id"
    ) in sql


async def test_a_shared_key_judge_counts_its_share_over_a_harness_cost() -> None:
    """STA-177: the agent key's metered cost holds a shared-key judge's calls (TN0b), a
    harness-reported one does not, and a cost with no recorded source adds nothing."""
    rows = ((1.0, None, Decimal("2"), 0.5, 0, _PAID_JUDGE),)
    harness = (
        CostMeasurementSource.HARBOR_CONTEXT,
        CostMeasurementSource.ATIF_FINAL_METRICS,
    )

    source: CostMeasurementSource | None
    for source in harness:
        session = _lineage(*rows, judge_key=False, cost_source=source)
        assert await _retained_group_spend(session, uuid4()) == Decimal("1.5")
        session = _lineage(*rows, judge_key=False, cost_source=source)
        assert await _retained_group_spend(session, uuid4(), initial_only=True) == (
            Decimal("1.5")
        )
    for source in (CostMeasurementSource.MODEL_GATEWAY_SNAPSHOT, None):
        session = _lineage(*rows, judge_key=False, cost_source=source)
        assert await _retained_group_spend(session, uuid4()) == Decimal("1.0")


async def test_a_shared_key_judge_with_a_harness_cost_counts_what_it_read() -> None:
    """A read above the share counts as read, and a judge the platform does not pay for
    adds nothing whatever the cost's source."""
    harness = CostMeasurementSource.HARBOR_CONTEXT
    paid = ((1.0, 0.75, Decimal("2"), 0.5, 1, _PAID_JUDGE),)
    own_key = ((1.0, None, Decimal("2"), 0.5, 1, _OWN_KEY_JUDGE),)

    session = _lineage(*paid, judge_key=False, cost_source=harness)
    assert await _retained_group_spend(session, uuid4()) == Decimal("1.75")
    session = _lineage(*own_key, judge_key=False, cost_source=harness)
    assert await _retained_group_spend(session, uuid4()) == Decimal("1.0")


async def test_the_ceiling_reads_the_jobs_cost_source() -> None:
    """The ceiling's existing query reads the source from the job's own row."""
    session = _lineage((1.0, None, Decimal("2"), None, 0, _PAID_JUDGE))

    await _retained_group_spend(session, uuid4())

    statement = session.execute.await_args.args[0]
    (source,) = [
        column
        for column in statement.selected_columns
        if column.name == "cost_measurement_source"
    ]
    assert source.table.name == "jobs"


@pytest.mark.parametrize(
    ("cost", "estimate", "attempt", "partial", "expected"),
    [
        (0.3, Decimal("1"), 1, True, "1"),
        (1.4, Decimal("1"), 1, True, "1.4"),
        (0.3, None, 1, True, "0.3"),
        (0.3, Decimal("1"), 0, True, "0.3"),
        (0.3, Decimal("1"), 1, None, "0.3"),
    ],
    ids=["below-estimate", "above-estimate", "no-estimate", "launch", "whole"],
)
async def test_a_partial_cost_counts_at_least_the_retrys_estimate(
    cost: float,
    estimate: Decimal | None,
    attempt: int,
    partial: bool | None,
    expected: str,
) -> None:
    """Calls with no price must not free budget for one more retry; a whole cost and a
    launch's part, which is on both sides of the ceiling, count as they are."""
    rows = ((cost, None, estimate, None, attempt, None),)

    spent = await _retained_group_spend(_lineage(*rows, partial=partial), uuid4())
    assert spent == Decimal(expected)
    baseline = await _retained_group_spend(
        _lineage(*rows, partial=partial), uuid4(), initial_only=True
    )
    assert baseline == (spent if attempt == 0 else 0)


@pytest.mark.parametrize(("cost", "expected"), [(0.3, "1.3"), (1.2, "1.9")])
async def test_a_partial_cost_and_its_estimate_each_count_their_judge(
    cost: float, expected: str
) -> None:
    """The estimate holds the judge's 0.4 share, so only the 0.3 it read past that share
    is added there, and all 0.7 to the cost; the larger sum counts, never both."""
    rows = ((cost, 0.7, Decimal("1"), 0.4, 1, _PAID_JUDGE),)
    session = _lineage(*rows, partial=True)
    assert await _retained_group_spend(session, uuid4()) == Decimal(expected)


async def test_the_ceiling_reads_the_partial_mark_the_projection_writes() -> None:
    """The mark is the one a run page reads, from the job's own stored row."""
    session = _lineage((1.0, None, Decimal("2"), None, 0, _PAID_JUDGE))

    await _retained_group_spend(session, uuid4())

    compiled = session.execute.await_args.args[0].compile(dialect=postgresql.dialect())
    assert "AS partial_trial_cost" in str(compiled)
    assert retained_job_metrics.PARTIAL_TRIAL_COST_KEY in compiled.params.values()


async def test_the_share_floor_needs_a_minted_judge_key() -> None:
    """U-4d: a route a pre-STA-101 worker claimed mid-deploy has a judge secret but no
    judge token, so only a minted `judge_token_id` marks a judge on its own key."""
    session = _lineage((1.0, None, Decimal("2"), None, 0, _PAID_JUDGE))

    await _retained_group_spend(session, uuid4())

    statement = session.execute.await_args.args[0]
    (judge_key,) = [c for c in statement.selected_columns if c.name == "judge_key"]
    assert str(judge_key.element) == "job_gateway_routes.judge_token_id IS NOT NULL"


def test_a_job_submissions_judge_share_is_checked_nonnegative_like_its_estimate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """STA-180 #4: the migration adds the model's nonnegative CHECK on the judge share,
    and a rerun after a failed VALIDATE first drops the unvalidated one it left."""
    checks = {
        constraint.name: str(constraint.sqltext)
        for constraint in cast(sa.Table, JobSubmission.__table__).constraints
        if isinstance(constraint, sa.CheckConstraint)
    }
    name = "ck_job_submissions_judge_estimated_usd_non_negative"
    assert checks[name] == "judge_estimated_usd IS NULL OR judge_estimated_usd >= 0"
    spec = importlib.util.spec_from_file_location("judge_share_check", _MIGRATION)
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    calls: list[tuple[Any, ...]] = []
    op = SimpleNamespace(
        f=lambda text: text,
        execute=lambda sql: calls.append(("execute", str(sql))),
        create_check_constraint=lambda *args, **kwargs: calls.append(
            ("check", *args, kwargs)
        ),
        get_context=lambda: SimpleNamespace(autocommit_block=lambda: _commit(calls)),
    )
    monkeypatch.setattr(migration, "op", op)

    migration.upgrade()

    assert calls == [
        ("execute", f"ALTER TABLE job_submissions DROP CONSTRAINT IF EXISTS {name}"),
        (
            "check",
            name,
            "job_submissions",
            checks[name],
            {"postgresql_not_valid": True},
        ),
        ("commit",),
        ("execute", f"ALTER TABLE job_submissions VALIDATE CONSTRAINT {name}"),
    ]


_MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "migrations/versions/20261202_judge_share_non_negative.py"
)


@contextmanager
def _commit(calls: list[tuple[Any, ...]]) -> Iterator[None]:
    """An autocommit block that records where the add's transaction commits."""
    calls.append(("commit",))
    yield


def _frozen_source(**columns: Any) -> JobSubmission:
    """A run-group source with two targets of two attempts each, four slots."""
    return JobSubmission(
        job_id=uuid4(),
        kind=HARBOR_RUN_KIND,
        submitted_by="dev-contributor",
        harbor_job_config={
            "agents": [{"name": "nop"}, {"name": "goose"}],
            "n_attempts": 2,
        },
        retained_output_ref="cas:sha256:" + "d" * 64,
        **columns,
    )


def test_a_slot_replacement_stores_one_slots_judge_share() -> None:
    """A replacement runs one of the source's four slots, so it stores a quarter of
    the judge share, as it does of the estimate; a source with no share gives none."""
    slot = RunGroupAttemptSlot(task_id=uuid4(), target_ordinal=1)

    shared = _build_frozen_replacement(
        _frozen_source(estimated_usd=4.0, judge_estimated_usd=0.8), slot, 0, None
    )
    unshared = _build_frozen_replacement(
        _frozen_source(estimated_usd=4.0), slot, 0, None
    )

    assert (shared.estimated_usd, shared.judge_estimated_usd) == (1.0, 0.2)
    assert unshared.judge_estimated_usd is None


def test_a_regrade_retry_keeps_its_sources_judge_share() -> None:
    """A grading replacement and a version regrade rerun the source's judge on one
    slot, so each keeps the source's whole judge share."""
    source = _frozen_source(estimated_usd=1.0, judge_estimated_usd=0.3)
    slot = RunGroupAttemptSlot(task_id=uuid4(), target_ordinal=0)

    grading = _build_frozen_grading_replacement(source, slot, ())
    version = _build_version_regrade_retry(source, ())

    assert grading.judge_estimated_usd == 0.3
    assert version.judge_estimated_usd == 0.3
