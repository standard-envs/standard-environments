"""STA-177: a job records where its `cost_usd` came from, so the retry ceiling can tell
a gateway-metered cost from a harness's. Mocked."""

from __future__ import annotations

from collections.abc import Sequence
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql

from ge_api.services import cli_run_import, results
from ge_api.services.cli_run_import import _set_one_trial_stats
from ge_api.services.retained_job_metrics import (
    project_retained_job_metrics,
    summed_cost_source,
)
from ge_core.harbor.trajectory_metrics import (
    RETAINED_METRICS_KEY,
    summarize_trajectories,
    trajectory_metrics,
)
from ge_core.models.trial import CostMeasurementSource
from ge_core.ports.gateway_route import GatewayUsage
from ge_core.ports.runner import RunStatus

_HARNESS = CostMeasurementSource.HARBOR_CONTEXT
_ATIF = CostMeasurementSource.ATIF_FINAL_METRICS
_GATEWAY = CostMeasurementSource.MODEL_GATEWAY_SNAPSHOT


@pytest.mark.parametrize(
    ("sources", "expected"),
    [
        ([_GATEWAY], _GATEWAY),
        ([_GATEWAY, _GATEWAY], _GATEWAY),
        ([_ATIF, _ATIF], _ATIF),
        ([_GATEWAY, _HARNESS], _HARNESS),
        ([_ATIF, _HARNESS], _HARNESS),
        ([_GATEWAY, None], None),
        ([], None),
    ],
)
def test_summed_trial_costs_have_one_source(
    sources: list[CostMeasurementSource | None],
    expected: CostMeasurementSource | None,
) -> None:
    """Only an all-gateway sum is gateway-metered; a mix counts as the harness's, and
    a trial with no cost leaves the sum with none."""
    assert summed_cost_source(sources) is expected


async def _projected(
    *,
    job_cost: float | None,
    job_source: CostMeasurementSource | None,
    trials: list[tuple[float | None, CostMeasurementSource | None]],
    gateway_spend: float | None = None,
    previous_cost: float | None = None,
    previous_source: CostMeasurementSource | None = None,
    estimate_costs: Sequence[float] | None = None,
) -> dict[str, Any]:
    """What `project_retained_job_metrics` writes to the job, with every read mocked."""
    summaries: list[dict[str, Any]] = []
    for index in range(len(trials)):
        if estimate_costs is None:
            summaries.append({"total_trajectories": 1})
            continue
        doc = {
            "final_metrics": {
                "total_cost_usd": estimate_costs[index],
                "extra": {"cost_source": "litellm_estimate"},
            }
        }
        summary = summarize_trajectories([doc])
        summary["trajectories"] = [{"metrics": trajectory_metrics(doc)}]
        summaries.append(summary)
    rows = [
        (summaries[index], 10, 0, 2, cost, src)
        for index, (cost, src) in enumerate(trials)
    ]
    recorded = SimpleNamespace(cost_usd=job_cost, cost_measurement_source=job_source)
    session = SimpleNamespace(
        execute=AsyncMock(
            side_effect=[
                SimpleNamespace(all=lambda: rows),
                SimpleNamespace(one=lambda: recorded),
                SimpleNamespace(),
            ]
        )
    )
    candidates = [
        SimpleNamespace(
            result={
                "agent_result": {
                    "cost_usd": (
                        estimate_costs[index] if estimate_costs is not None else cost
                    )
                }
            },
            evidence=SimpleNamespace(
                agent_record=None,
                retained_metrics=(
                    summaries[index] if estimate_costs is not None else None
                ),
            ),
        )
        for index, (cost, _) in enumerate(trials)
    ]
    await project_retained_job_metrics(
        session,  # type: ignore[arg-type]
        uuid4(),
        n_trials=len(trials),
        expected_trials=len(trials),
        n_unreadable=0,
        quarantined=[],
        trial_candidates=candidates,  # type: ignore[arg-type]
        reported_cost=job_cost,
        previous_cost=previous_cost,
        previous_reported_cost=None,
        previous_gateway_cost=None,
        previous_source=previous_source,
        gateway_usage=(
            GatewayUsage(
                requests=3,
                prompt_tokens=10,
                completion_tokens=2,
                spend_usd=gateway_spend,
            )
            if gateway_spend is not None
            else None
        ),
        harbor_replay_costs={},
    )
    update = session.execute.await_args_list[2].args[0]
    params = update.compile().params
    return {
        "cost_usd": params["cost_usd"],
        "cost_measurement_source": params["cost_measurement_source"],
    }


async def test_a_harness_cost_stays_the_harnesss_beside_a_gateway_reading() -> None:
    """The gap: the harness reported the job's cost, so a gateway reading holding the
    shared-key judge's calls is not the job's cost; the source stays the harness's."""
    written = await _projected(
        job_cost=1.0,
        job_source=_HARNESS,
        trials=[(1.0, _HARNESS)],
        gateway_spend=3.0,
    )

    assert written == {"cost_usd": 1.0, "cost_measurement_source": _HARNESS}


async def test_a_gateway_reading_fills_a_cost_the_harness_left_at_zero() -> None:
    """With no harness cost the job's cost is the gateway's meter, judge calls included,
    so the source is the gateway."""
    written = await _projected(
        job_cost=0.0,
        job_source=_HARNESS,
        trials=[(None, None)],
        gateway_spend=3.0,
    )

    assert written == {"cost_usd": 3.0, "cost_measurement_source": _GATEWAY}


async def test_a_recorded_job_cost_keeps_its_source_over_the_trials() -> None:
    """A recorded cost above the trials' sum stays, with the source it was recorded with
    and not the trials'."""
    written = await _projected(
        job_cost=1.5,
        job_source=_GATEWAY,
        trials=[(0.2, _HARNESS)],
    )

    assert written == {"cost_usd": 1.5, "cost_measurement_source": _GATEWAY}


async def test_a_copied_estimate_reconciliation_keeps_the_jobs_prior_source() -> None:
    """Re-ingesting a larger copied harness estimate over a gateway-metered job cost
    restores both the prior cost and its gateway source."""
    written = await _projected(
        job_cost=1.5,
        job_source=_HARNESS,
        trials=[(None, None), (None, None)],
        previous_cost=1.0,
        previous_source=_GATEWAY,
        estimate_costs=[0.75, 0.75],
    )

    assert written == {"cost_usd": 1.0, "cost_measurement_source": _GATEWAY}


async def test_summed_trial_costs_take_their_sources() -> None:
    """With no job-level cost the job sums its trials', and takes their one source."""
    gateway = await _projected(
        job_cost=None,
        job_source=None,
        trials=[(0.5, _GATEWAY), (0.25, _GATEWAY)],
    )
    mixed = await _projected(
        job_cost=None,
        job_source=None,
        trials=[(0.5, _GATEWAY), (0.25, _HARNESS)],
    )

    assert gateway == {"cost_usd": 0.75, "cost_measurement_source": _GATEWAY}
    assert mixed == {"cost_usd": 0.75, "cost_measurement_source": _HARNESS}


@pytest.mark.parametrize(
    ("trial_cost", "trial_source"),
    [(0.5, _GATEWAY), (0.5, _ATIF), (None, None)],
)
async def test_an_imported_job_takes_its_trials_cost_source(
    trial_cost: float | None,
    trial_source: CostMeasurementSource | None,
) -> None:
    """The CLI import replaces the job's cost and source with its one trial's pair, a
    trial with no cost carrying no source."""
    job = SimpleNamespace(cost_usd=9.0, cost_measurement_source=_HARNESS)
    trial = SimpleNamespace(
        n_input_tokens=10,
        n_cache_tokens=0,
        n_output_tokens=2,
        cost_usd=trial_cost,
        cost_measurement_source=trial_source,
        retained_metrics=None,
        started_at=None,
        finished_at=None,
    )
    session = SimpleNamespace(get=AsyncMock(side_effect=[job, trial]))

    await _set_one_trial_stats(
        session,  # type: ignore[arg-type]
        uuid4(),
        RunStatus.SUCCEEDED,
        uuid4(),
    )

    assert (job.cost_usd, job.cost_measurement_source) == (trial_cost, trial_source)


async def test_an_imported_job_takes_its_trials_partial_summary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A trial only some seats priced has no cost; its summary shows what is known."""
    patch = AsyncMock()
    monkeypatch.setattr(cli_run_import, "patch_payload", patch)
    summary = {"total_trajectories": 3, "known_cost_usd": 0.3}
    job = SimpleNamespace(cost_usd=9.0, cost_measurement_source=_HARNESS)
    trial = SimpleNamespace(
        n_input_tokens=None,
        n_cache_tokens=None,
        n_output_tokens=None,
        cost_usd=None,
        cost_measurement_source=None,
        retained_metrics=summary,
        started_at=None,
        finished_at=None,
    )
    session = SimpleNamespace(get=AsyncMock(side_effect=[job, trial]))

    await _set_one_trial_stats(
        session,  # type: ignore[arg-type]
        uuid4(),
        RunStatus.SUCCEEDED,
        uuid4(),
    )

    assert job.cost_usd is None
    patch.assert_awaited_once_with(session, job, {RETAINED_METRICS_KEY: summary})


class _Upserted(Exception):
    """Stops `ingest_job_result` once its job upsert is captured."""


async def _upserted(
    monkeypatch: pytest.MonkeyPatch,
    *,
    previous_source: CostMeasurementSource | None,
    reported: float | None,
    candidates: Sequence[results._TrialCandidate] = (),
    columns: Sequence[str] = ("cost_usd", "cost_measurement_source"),
    **stats: int,
) -> dict[str, Any]:
    """The *columns* `ingest_job_result` upserts beside a recorded 1.5, mocked."""
    previous = SimpleNamespace(
        cost_usd=1.5,
        cost_measurement_source=previous_source,
        judge_cost_usd=None,
        has_ingested_result=True,
        reported_cost=None,
        gateway_cost=None,
        partial_trial_cost=False,
    )
    session = SimpleNamespace(
        scalar=AsyncMock(return_value=SimpleNamespace()),
        execute=AsyncMock(
            side_effect=[SimpleNamespace(one_or_none=lambda: previous), _Upserted()]
        ),
    )
    monkeypatch.setattr(
        results, "_receipt_replay_outcome", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(results, "prelock_trial_identities", AsyncMock())
    if reported is not None:
        stats |= {"cost_usd": reported}  # type: ignore[dict-item]
    with pytest.raises(_Upserted):
        await results.ingest_job_result(
            session,  # type: ignore[arg-type]
            uuid4(),
            {"n_total_trials": 2, "stats": stats},
            _trial_candidates=candidates,
        )
    upsert = session.execute.await_args_list[1].args[0]
    params = upsert.compile(dialect=postgresql.dialect()).params
    return {key: params[key] for key in columns if key in params}


@pytest.mark.parametrize(
    ("previous_source", "reported", "expected"),
    [
        (_GATEWAY, 0.4, {"cost_usd": 1.5, "cost_measurement_source": _GATEWAY}),
        (_ATIF, None, {"cost_usd": 1.5, "cost_measurement_source": _ATIF}),
        (_GATEWAY, 2.0, {"cost_usd": 2.0, "cost_measurement_source": _HARNESS}),
    ],
)
async def test_a_kept_job_cost_keeps_its_source(
    monkeypatch: pytest.MonkeyPatch,
    previous_source: CostMeasurementSource,
    reported: float | None,
    expected: dict[str, Any],
) -> None:
    """A smaller or missing reported cost leaves the recorded cost and its source; a
    larger one replaces both with the harness's."""
    written = await _upserted(
        monkeypatch, previous_source=previous_source, reported=reported
    )

    assert written == expected


@pytest.mark.parametrize(
    ("candidate_count", "classified_estimate", "verified", "reported", "source"),
    [
        (2, True, False, 1.5, _GATEWAY),
        (2, True, False, 1.5000000000000002, _GATEWAY),
        (1, True, False, 1.5, _HARNESS),
        (2, False, False, 1.5, _HARNESS),
        (2, True, True, 1.5000000000000002, _HARNESS),
    ],
    ids=[
        "proved-copy",
        "rounded-copy",
        "missing-candidate",
        "unclassified",
        "verified",
    ],
)
async def test_upsert_keeps_gateway_source_when_candidates_prove_a_copied_cost(
    monkeypatch: pytest.MonkeyPatch,
    candidate_count: int,
    classified_estimate: bool,
    verified: bool,
    reported: float,
    source: CostMeasurementSource,
) -> None:
    """Preserve proven provenance before individual trial writes can fail."""
    document = {
        "final_metrics": {
            "total_cost_usd": 0.75,
            "extra": {"cost_source": "litellm_estimate"},
        }
    }
    retained = summarize_trajectories([document])
    retained["trajectories"] = [{"metrics": trajectory_metrics(document)}]
    candidates = [
        results._TrialCandidate(
            {"id": str(uuid4()), "agent_result": {"cost_usd": 0.75}},
            results._TrialEvidence(
                retained_metrics=retained if classified_estimate else None,
                agent_record={"cost_usd": 0.75} if verified else None,
            ),
        )
        for _ in range(candidate_count)
    ]

    written = await _upserted(
        monkeypatch, previous_source=_GATEWAY, reported=reported, candidates=candidates
    )

    assert written == {
        "cost_usd": 1.5 if source is _GATEWAY else reported,
        "cost_measurement_source": source,
    }


@pytest.mark.parametrize("reported", [1.5, 1.5000000000000002, 2.0])
async def test_upsert_keeps_a_teams_gateway_source_on_an_equal_cost(
    monkeypatch: pytest.MonkeyPatch, reported: float
) -> None:
    """The gateway metered every seat; Harbor's sum may not hold them all, so only a
    higher one replaces it."""
    team = {
        "id": str(uuid4()),
        "agent_info": {"name": "team-harness"},
        "agent_result": {"cost_usd": reported},
    }
    written = await _upserted(
        monkeypatch,
        previous_source=_GATEWAY,
        reported=reported,
        candidates=[results._TrialCandidate(team, results._TrialEvidence())],
    )

    assert written == (
        {"cost_usd": 2.0, "cost_measurement_source": _HARNESS}
        if reported == 2.0
        else {"cost_usd": 1.5, "cost_measurement_source": _GATEWAY}
    )


@pytest.mark.parametrize(
    ("harness", "expected"), [("team-harness", None), ("codex", 500)]
)
async def test_upsert_never_stores_harbors_token_sum_for_a_team(
    monkeypatch: pytest.MonkeyPatch, harness: str, expected: int | None
) -> None:
    """A run with a lost trial keeps what the upsert wrote, and Harbor's sum may miss
    seats of a team, so the upsert clears it; a single agent's stays."""
    tokens = ("n_input_tokens", "n_cache_tokens", "n_output_tokens")
    trial = {"id": str(uuid4()), "agent_info": {"name": harness}}
    written = await _upserted(
        monkeypatch,
        previous_source=None,
        reported=None,
        candidates=[results._TrialCandidate(trial, results._TrialEvidence())],
        columns=tokens,
        **dict.fromkeys(tokens, 500),
    )

    assert written == dict.fromkeys(tokens, expected)
