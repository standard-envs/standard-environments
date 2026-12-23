"""STA-1077: a team trial's cost is a total only when every seat is priced. Mocked."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession
from test_team_ingest_and_rubrics import (
    _direct_ingest_kwargs,
    _MockIngestSession,
    _team_payload,
)

from ge_api.services import results
from ge_api.services.cost_metrics_backfill import backfill_cost_metrics
from ge_api.services.retained_job_metrics import (
    PARTIAL_TRIAL_COST_KEY,
    project_retained_job_metrics,
)
from ge_core.harbor.trajectory_metrics import RETAINED_METRICS_KEY
from ge_core.models.trial import CostMeasurementSource
from ge_core.ports.gateway_route import GatewayUsage

_HARBOR = CostMeasurementSource.HARBOR_CONTEXT
#: The recorded Roll Call trial's shape (kQaQZJn, 2026-12-16): Harbor adds up native
#: CLIs only, so pi's cost is in its trace alone, and Cursor's calls had no price.
_CLAUDE, _PI = 0.33294919999999995, 0.00070272
_PRICED = {"orchestrator": _CLAUDE, "agent10": _PI, "agent8": None}
_CLIS = {"orchestrator": "claude", "agent10": "pi", "agent8": "cursor-agent"}
_ONE_PRICED = {"orchestrator": _CLAUDE}


@pytest.fixture(autouse=True)
def _no_lookups(monkeypatch: pytest.MonkeyPatch) -> None:
    """Skip the agent, model, effort and leaderboard writes ingest also makes."""
    monkeypatch.setattr(results, "_intern_agent", AsyncMock(return_value=None))
    monkeypatch.setattr(results, "_intern_model", AsyncMock(return_value=None))
    monkeypatch.setattr(
        results, "record_default_efforts", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(results, "notify_leaderboard_pages", AsyncMock())


class _ReplaySession(_MockIngestSession):
    """The mock session, also returning the stored row's Harbor total on a replay."""

    async def execute(self, stmt: Any, params: Any = None) -> Any:
        """Add `harbor_root_cost`, which the real query reads from the payload."""
        result = await super().execute(stmt, params)
        previous = getattr(result, "one_or_none", lambda: None)()
        if hasattr(previous, "harbor_root_cost"):
            [stored] = self.trials.values()
            previous.harbor_step_costs = []
            previous.harbor_root_cost = (
                stored["harbor_payload"].get("agent_result", {}).get("cost_usd")
            )
        return result


def _candidate(
    root: Path,
    *,
    traces: dict[str, float | None],
    harbor: float | None = _CLAUDE,
    hub: dict[str, Any] | None = None,
    untraced: str | None = None,
) -> results._TrialCandidate:
    """Read one team trial whose seats left *traces*, as the harness writes it."""
    trial = root / "team" / "roll-call__t1"
    seats: dict[str, dict[str, Any]] = {
        name: {
            "cli": _CLIS[name],
            "model": "m",
            "exit": 0,
            "trajectory": None if name == untraced else f"{name}/trajectory.json",
        }
        for name in _CLIS
    }
    payload = _team_payload(seats=seats)
    payload["agent_result"]["cost_usd"] = harbor
    payload["agent_result"]["metadata"]["team"]["usage"] = hub
    payload["verifier_result"] = {"rewards": {"reward": 1.0}}
    for name, cost in traces.items():
        seat = trial / "agent" / name
        seat.mkdir(parents=True)
        metrics = {"total_steps": 1} | (
            {} if cost is None else {"total_cost_usd": cost}
        )
        document = {
            "agent": {"name": _CLIS[name], "version": "1", "model_name": "m"},
            "steps": [{"step_id": 1, "source": "agent", "message": "hi"}],
            "final_metrics": metrics,
        }
        (seat / "trajectory.json").write_text(json.dumps(document))
    if hub is not None:
        (trial / "agent" / "hub").mkdir(parents=True)
        (trial / "agent" / "hub" / "usage.json").write_text(json.dumps(hub))
    (trial / "result.json").write_text(json.dumps(payload))
    [candidate] = results._read_trial_results(root / "team").candidates
    return candidate


def _hub(usd: float, unpriced: int, requests: int = 21) -> dict[str, Any]:
    """The hub's `usage.json` for three seats, *unpriced* calls being Cursor's."""
    agents = {
        name: {
            "requests": 7,
            "usd": 0.0,
            "unpriced": unpriced if name == "agent8" else 0,
        }
        for name in _CLIS
    }
    total = {"requests": requests, "usd": usd, "unpriced": unpriced, "tokens": {}}
    return {"total": total, "agents": agents}


async def _ingest_row(
    candidate: results._TrialCandidate,
    session: _MockIngestSession | None = None,
    evidence: results._TrialEvidence | None = None,
    context: results._TrialIngestionContext | None = None,
) -> dict[str, Any]:
    """Ingest *candidate* and return its stored trial row."""
    session = session or _MockIngestSession()
    result = cast(dict[str, Any], candidate.result)
    await results.ingest_trial_result(
        cast(AsyncSession, session),
        result,
        job_id=uuid4(),
        _evidence=evidence or candidate.evidence,
        _context=context,
        **_direct_ingest_kwargs(),
    )
    trial_id = UUID(result["id"])
    row = session.trials[trial_id]
    # No cost row is written for a trial with neither tokens nor a total.
    assert session.costs.get(trial_id, {}).get("cost_usd") == row["cost_usd"]
    assert (row["cost_usd"] is None) == (row["cost_measurement_source"] is None)
    return row


async def _ingest(
    candidate: results._TrialCandidate,
    session: _MockIngestSession | None = None,
    evidence: results._TrialEvidence | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Ingest *candidate* and return its stored trial row and retained summary."""
    row = await _ingest_row(candidate, session, evidence)
    return row, row["harbor_payload"][RETAINED_METRICS_KEY]


def _coverage(summary: dict[str, Any]) -> tuple[int, int]:
    """How many of the expected seat traces the summary says are priced."""
    return summary["cost_usd_covered_trajectories"], summary["total_trajectories"]


async def test_a_team_cost_missing_a_seat_is_kept_as_known(tmp_path: Path) -> None:
    """The recorded trial's fault: Harbor's sum of some seats read as the whole cost."""
    row, summary = await _ingest(
        _candidate(tmp_path, traces=_PRICED, hub=_hub(0.2, unpriced=7))
    )
    assert row["cost_usd"] is None
    assert summary["known_cost_usd"] == pytest.approx(_CLAUDE + _PI)
    assert _coverage(summary) == (2, 3)


async def test_a_full_set_of_priced_traces_is_the_team_total(tmp_path: Path) -> None:
    """Every seat's own cost counts, those Harbor's native-CLI sum leaves out too."""
    row, summary = await _ingest(
        _candidate(
            tmp_path, traces={**_PRICED, "agent8": 0.1}, hub=_hub(0.2, unpriced=7)
        )
    )
    assert row["cost_usd"] == pytest.approx(_CLAUDE + _PI + 0.1)
    assert _coverage(summary) == (3, 3)


async def test_a_partly_priced_hub_total_is_kept_as_known(tmp_path: Path) -> None:
    """The hub's total skips the calls it had no price for, so it is no trial total."""
    row, summary = await _ingest(
        _candidate(
            tmp_path,
            traces=dict.fromkeys(_CLIS),
            harbor=None,
            hub=_hub(0.529025, unpriced=7),
        )
    )
    assert row["cost_usd"] is None
    assert summary["known_cost_usd"] == 0.529025
    assert _coverage(summary) == (0, 3)


@pytest.mark.parametrize(("usd", "expected"), [(0.5, 0.5), (0.2, _CLAUDE + _PI)])
async def test_a_fully_priced_hub_total_is_never_below_the_known_amount(
    tmp_path: Path, usd: float, expected: float
) -> None:
    """The hub priced every call, so the cost is whole, and the retry limit holds."""
    row, summary = await _ingest(
        _candidate(tmp_path, traces=_PRICED, hub=_hub(usd, unpriced=0))
    )
    assert row["cost_usd"] == pytest.approx(expected)
    assert _coverage(summary) == (3, 3)


@pytest.mark.parametrize("harbor", [_CLAUDE, None], ids=["harbor-sum", "traces-only"])
async def test_a_seat_with_calls_and_no_trace_is_missing(
    tmp_path: Path, harbor: float | None
) -> None:
    """A seat whose trace was never written cannot make the other seats look whole, nor
    can the total its run stored before this rule."""
    traced = {"orchestrator": _CLAUDE, "agent10": _PI}
    hub = _hub(0.2, unpriced=7)
    candidate = _candidate(
        tmp_path, traces=traced, harbor=harbor, hub=hub, untraced="agent8"
    )
    session = _ReplaySession()
    for _ in range(2):
        row, summary = await _ingest(candidate, session)
        assert row["cost_usd"] is None
        assert summary["known_cost_usd"] == pytest.approx(_CLAUDE + _PI)
        assert _coverage(summary) == (2, 3)
        [stored] = session.trials.values()
        stored["cost_usd"] = _CLAUDE + _PI
        stored["cost_measurement_source"] = CostMeasurementSource.ATIF_FINAL_METRICS


async def test_a_regrade_without_seat_files_keeps_the_copied_cost_partial(
    tmp_path: Path,
) -> None:
    """A regrade copies Harbor's sum and holds no traces that could complete it."""
    row, summary = await _ingest(
        _candidate(tmp_path, traces=_PRICED), evidence=results._TrialEvidence()
    )
    assert row["cost_usd"] is None
    assert summary["known_cost_usd"] == _CLAUDE
    assert summary["missing_trajectory_inventory"] is True


@pytest.mark.parametrize(
    ("harbor", "files"),
    [(_CLAUDE, True), (_CLAUDE, False), (None, True)],
    ids=["harbor-sum", "harbor-sum-result-only", "hub-total"],
)
async def test_a_replay_clears_a_false_total_already_stored(
    tmp_path: Path, harbor: float | None, files: bool
) -> None:
    """A row stored before this rule loses its total when its result comes again."""
    hub = _hub(0.529025, unpriced=7)
    candidate = _candidate(tmp_path, traces=_PRICED, harbor=harbor, hub=hub)
    session = _ReplaySession()
    await _ingest(candidate, session)
    [stored] = session.trials.values()
    stored["cost_usd"] = harbor or 0.529025
    stored["cost_measurement_source"] = _HARBOR

    row, summary = await _ingest(
        candidate, session, None if files else results._TrialEvidence()
    )
    assert row["cost_usd"] is None
    assert summary["known_cost_usd"] >= (harbor or 0.529025)


async def _job_update(
    candidate: results._TrialCandidate,
    *,
    reported: float | None,
    split: bool = False,
    expected_trials: int = 1,
    previous: float | None = None,
    partial: bool = False,
    source: CostMeasurementSource | None = None,
    gateway: float | None = None,
    session: _MockIngestSession | None = None,
) -> dict[str, Any]:
    """Ingest one team trial and return what its job row gets, every read mocked; an
    empty mapping when the row is left as the job's own upsert wrote it."""
    if split:
        record = cast(dict[str, Any], candidate.result)
        evidence = replace(candidate.evidence, agent_record=record)
        candidate = replace(candidate, evidence=evidence)
    context = results._TrialIngestionContext()
    row = await _ingest_row(candidate, session, context=context)
    summary = row["harbor_payload"].get(RETAINED_METRICS_KEY)
    cost = (row["cost_usd"], row["cost_measurement_source"])
    tokens = (row["n_input_tokens"], row["n_cache_tokens"], row["n_output_tokens"])
    recorded = reported if previous is None or partial else max(reported or 0, previous)
    updates: list[Any] = []

    async def _execute(stmt: Any) -> Any:
        """Answer the job's cost or the trial rows, and keep the update."""
        if isinstance(stmt, sa.Update):
            updates.append(stmt)
            return None
        columns = len(stmt.selected_columns)
        if columns == 2:
            job = SimpleNamespace(cost_usd=recorded, cost_measurement_source=_HARBOR)
            return SimpleNamespace(one=lambda: job)
        trial = (summary, *tokens, *cost) if columns == 6 else (summary, *cost)
        return SimpleNamespace(all=lambda: [trial])

    await project_retained_job_metrics(
        cast(AsyncSession, SimpleNamespace(execute=_execute)),
        uuid4(),
        n_trials=1,
        expected_trials=expected_trials,
        n_unreadable=expected_trials - 1,
        quarantined=[],
        trial_candidates=[candidate],
        reported_cost=reported,
        previous_cost=previous,
        previous_reported_cost=None,
        previous_gateway_cost=None,
        previous_source=source or (_HARBOR if previous else None),
        gateway_usage=GatewayUsage(5, 10, 10, gateway) if gateway else None,
        harbor_replay_costs={},
        previous_partial_trial_cost=partial,
        team_costs=context.team_costs,
    )
    if not updates:
        return {}
    [statement] = updates
    params = statement.compile(dialect=postgresql.dialect()).params
    payload = next((v for v in params.values() if isinstance(v, dict)), {})
    return {**payload, "cost_usd": params["cost_usd"]}


@pytest.mark.parametrize("expected_trials", [1, 2], ids=["all-trials", "one-missing"])
@pytest.mark.parametrize("split", [False, True], ids=["one-phase", "grader-copy"])
async def test_a_run_never_repeats_harbors_sum_as_its_total(
    tmp_path: Path, split: bool, expected_trials: int
) -> None:
    """The run keeps the known amount for the retry limit, marked partial for pages."""
    candidate = _candidate(tmp_path, traces=_PRICED, hub=_hub(0.2, unpriced=7))
    job = await _job_update(
        candidate, reported=_CLAUDE, split=split, expected_trials=expected_trials
    )
    assert job["cost_usd"] == pytest.approx(_CLAUDE + _PI)
    assert job["cost_usd"] >= _CLAUDE
    assert job[PARTIAL_TRIAL_COST_KEY] is True
    assert "recorded_cost_scope" not in job[RETAINED_METRICS_KEY]


async def test_a_partly_priced_hub_total_stays_partial_on_the_run(
    tmp_path: Path,
) -> None:
    """Harbor reported nothing, yet the retry limit still counts what the hub priced."""
    candidate = _candidate(
        tmp_path,
        traces=dict.fromkeys(_CLIS),
        harbor=None,
        hub=_hub(0.529025, unpriced=7),
    )
    job = await _job_update(candidate, reported=None)
    assert job["cost_usd"] == 0.529025
    assert job[PARTIAL_TRIAL_COST_KEY] is True


async def test_a_fully_priced_team_run_takes_its_trials_total(tmp_path: Path) -> None:
    """Harbor's native-CLI sum never replaces the trial's whole cost on the run."""
    candidate = _candidate(tmp_path, traces={**_PRICED, "agent8": 0.1})
    job = await _job_update(candidate, reported=_CLAUDE)
    assert job["cost_usd"] == pytest.approx(_CLAUDE + _PI + 0.1)
    assert PARTIAL_TRIAL_COST_KEY not in job
    assert job[RETAINED_METRICS_KEY]["recorded_cost_scope"] == "job"


async def test_a_replay_that_lost_its_files_keeps_the_run_amount(
    tmp_path: Path,
) -> None:
    """The retry limit goes on counting what an earlier read of the run had priced."""
    candidate = _candidate(tmp_path, traces=dict.fromkeys(_CLIS), harbor=None)
    job = await _job_update(candidate, reported=None, previous=0.529025, partial=True)
    assert job["cost_usd"] == 0.529025
    assert job[PARTIAL_TRIAL_COST_KEY] is True


async def test_a_run_with_only_one_priced_trace_stores_no_cost(tmp_path: Path) -> None:
    """Storing pi's $0.0007 would replace the larger estimate the retry limit counts."""
    traces = {"orchestrator": None, "agent10": _PI, "agent8": None}
    candidate = _candidate(tmp_path, traces=traces, harbor=None)
    job = await _job_update(candidate, reported=None)
    assert job[RETAINED_METRICS_KEY]["known_cost_usd"] == _PI
    assert job["cost_usd"] is None
    assert PARTIAL_TRIAL_COST_KEY not in job


@pytest.mark.parametrize(
    "source",
    [None, CostMeasurementSource.MODEL_GATEWAY_SNAPSHOT],
    ids=["new", "gateway"],
)
async def test_a_harbor_zero_is_not_a_total_when_a_trial_is_missing(
    tmp_path: Path, source: CostMeasurementSource | None
) -> None:
    """Harbor writes $0.00 for seats it saw no cost from, which is not a free run."""
    candidate = _candidate(tmp_path, traces=dict.fromkeys(_CLIS), harbor=0.0)
    job = await _job_update(candidate, reported=0.0, expected_trials=2, source=source)
    assert job["cost_usd"] is None


async def test_a_result_only_replay_keeps_a_whole_run_total(tmp_path: Path) -> None:
    """The stored trial total was proven by its traces, so the run keeps it as whole."""
    candidate = _candidate(tmp_path, traces={**_PRICED, "agent8": 0.1})
    session = _ReplaySession()
    row, _ = await _ingest(candidate, session)
    bare = replace(candidate, evidence=results._TrialEvidence())
    job = await _job_update(
        bare, reported=_CLAUDE, previous=row["cost_usd"], session=session
    )
    assert job["cost_usd"] == pytest.approx(_CLAUDE + _PI + 0.1)
    assert PARTIAL_TRIAL_COST_KEY not in job


@pytest.mark.parametrize(
    "reported", [_CLAUDE, _CLAUDE * (1 + 1e-15), None], ids=["equal", "rounded", "none"]
)
async def test_a_lost_trial_leaves_a_metered_run_cost_whole(
    tmp_path: Path, reported: float | None
) -> None:
    """The gateway metered every seat, so Harbor's equal sum changes nothing."""
    candidate = _candidate(tmp_path, traces={**dict.fromkeys(_CLIS), **_ONE_PRICED})
    job = await _job_update(
        candidate,
        reported=reported,
        expected_trials=2,
        previous=_CLAUDE,
        source=CostMeasurementSource.MODEL_GATEWAY_SNAPSHOT,
    )
    assert job == {}


@pytest.mark.parametrize(("gateway", "whole"), [(_CLAUDE, True), (_CLAUDE / 2, False)])
async def test_a_gateway_reading_no_lower_than_harbors_sum_is_the_run_total(
    tmp_path: Path, gateway: float, whole: bool
) -> None:
    """An equal reading covers every seat; a lower one missed what Harbor counted."""
    candidate = _candidate(tmp_path, traces={**dict.fromkeys(_CLIS), **_ONE_PRICED})
    job = await _job_update(candidate, reported=_CLAUDE, gateway=gateway)
    assert job["cost_usd"] == _CLAUDE
    assert (PARTIAL_TRIAL_COST_KEY not in job) is whole


@pytest.mark.parametrize("team", [True, False], ids=["team", "single-agent"])
async def test_a_usage_backfill_never_completes_a_team_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, team: bool
) -> None:
    """A stored Harbor sum covers a single-agent run, but only some seats of a team."""
    candidate = _candidate(tmp_path, traces=_PRICED)
    if not team:
        cast(dict[str, Any], candidate.result)["agent_info"]["name"] = "codex"
    patches: list[dict[str, Any]] = []

    async def _patch(_session: Any, _row: Any, owned: dict[str, Any]) -> None:
        """Keep what the backfill writes."""
        patches.append(owned)

    monkeypatch.setattr(results, "patch_payload", _patch)
    retained = candidate.evidence.retained_metrics
    monkeypatch.setattr(
        results, "estimate_retained_cost", AsyncMock(return_value=retained)
    )
    job = SimpleNamespace(
        job_id=uuid4(),
        cost_usd=_CLAUDE,
        cost_measurement_source=_HARBOR,
        n_total_trials=1,
        harbor_payload={"stats": {"cost_usd": _CLAUDE}},
    )
    trial = SimpleNamespace(
        trial_id=uuid4(),
        harbor_payload={},
        agent_name="team-harness",
        model_name=None,
        model_provider=None,
        evaluation_config=None,
        evaluation_config_digest=None,
    )
    session = SimpleNamespace(
        scalar=AsyncMock(return_value=None),
        get=AsyncMock(side_effect=[None, trial, None]),
        scalars=AsyncMock(return_value=[retained]),
        flush=AsyncMock(),
    )
    await results._backfill_replayed_usage(
        cast(AsyncSession, session), cast(Any, job), [candidate], None, None
    )
    summary = patches[-1][RETAINED_METRICS_KEY]
    assert (summary.get("recorded_cost_scope") == "job") is not team
    assert _coverage(summary) == ((2, 3) if team else (3, 3))


@pytest.mark.parametrize("with_hub", [True, False], ids=["hub", "no-hub"])
async def test_a_login_seat_that_left_no_trace_keeps_the_cost_partial(
    tmp_path: Path, with_hub: bool
) -> None:
    """Its calls pass no hub, so a hub total with every price is still not the whole."""
    hub = _hub(0.5, unpriced=0)
    del hub["agents"]["agent8"]
    traces = {"orchestrator": _CLAUDE, "agent10": _PI}
    row, summary = await _ingest(
        _candidate(
            tmp_path, traces=traces, hub=hub if with_hub else None, untraced="agent8"
        )
    )
    assert row["cost_usd"] is None
    assert summary["known_cost_usd"] == pytest.approx(
        0.5 if with_hub else _CLAUDE + _PI
    )
    assert _coverage(summary) == (2, 3)


@pytest.mark.parametrize("untraced", ["agent8", None], ids=["silent-seat", "whole"])
async def test_the_cost_backfill_never_totals_a_team_missing_a_seat(
    tmp_path: Path, untraced: str | None
) -> None:
    """The traces left behind are all priced, but one seat that worked left none."""
    traces: dict[str, float | None] = {"orchestrator": _CLAUDE, "agent10": _PI}
    if untraced is None:
        traces["agent8"] = 0.1
    candidate = _candidate(tmp_path, traces=traces, untraced=untraced)
    trial = SimpleNamespace(
        trial_id=uuid4(),
        job_id=uuid4(),
        submitted_by=None,
        model_name="m",
        credential_source=None,
        trial_uri=(tmp_path / "team" / "roll-call__t1").as_uri(),
        harbor_payload=candidate.result,
        agent_name="team-harness",
        cost_usd=None,
        cost_measurement_source=None,
        n_input_tokens=None,
        n_cache_tokens=None,
        n_output_tokens=None,
        retained_metrics=None,
    )
    session = SimpleNamespace(
        scalars=AsyncMock(return_value=[trial]),
        get=AsyncMock(return_value=None),
        add=lambda _row: None,
    )
    report = await backfill_cost_metrics(
        cast(AsyncSession, session), agent_name="team-harness"
    )
    if untraced is None:
        assert trial.cost_usd == pytest.approx(_CLAUDE + _PI + 0.1)
        assert report.updated == 1
    else:
        assert trial.cost_usd is None
        assert (report.updated, report.skipped_no_cost) == (0, 1)
