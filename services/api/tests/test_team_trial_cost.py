"""STA-1077: a team trial's cost is a total only when every seat is priced. Mocked."""

from __future__ import annotations

import json
import re
from dataclasses import replace
from datetime import UTC, datetime
from itertools import chain, repeat
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock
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
from ge_core.harbor.trajectory_metrics import (
    RETAINED_METRICS_KEY,
    with_measured_trial_cost,
)
from ge_core.models.trial import CostMeasurementSource
from ge_core.ports.gateway_route import GatewayUsage

_HARBOR = CostMeasurementSource.HARBOR_CONTEXT
_GATEWAY = CostMeasurementSource.MODEL_GATEWAY_SNAPSHOT
#: The recorded Roll Call trial's shape (kQaQZJn, 2026-12-16): Harbor adds up native
#: CLIs only, so pi's cost is in its trace alone, and Cursor's calls had no price.
_CLAUDE, _PI = 0.33294919999999995, 0.00070272
_PRICED = {"orchestrator": _CLAUDE, "agent10": _PI, "agent8": None}
_CLIS = {"orchestrator": "claude", "agent10": "pi", "agent8": "cursor-agent"}
_ONE_PRICED = {"orchestrator": _CLAUDE}
_ALL_PRICED = _PRICED | {"agent8": 0.1}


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
    """The mock session, also giving a replay the costs in the stored row's payload."""

    async def execute(self, stmt: Any, params: Any = None) -> Any:
        """Add the two costs which the real query reads from the payload."""
        result = await super().execute(stmt, params)
        previous = getattr(result, "one_or_none", lambda: None)()
        if hasattr(previous, "harbor_root_cost"):
            [stored] = self.trials.values()
            previous.harbor_step_costs = []
            payload = stored["harbor_payload"]
            previous.harbor_root_cost = payload.get("agent_result", {}).get("cost_usd")
            retained = payload.get(RETAINED_METRICS_KEY) or {}
            previous.known_cost = retained.get("known_cost_usd")
        return result


def _candidate(
    root: Path,
    *,
    traces: dict[str, float | None],
    harbor: float | None = _CLAUDE,
    hub: dict[str, Any] | None = None,
    untraced: str | None = None,
    guessed: tuple[str, ...] = (),
) -> results._TrialCandidate:
    """Read one team trial whose seats left *traces*, as the harness writes it, the
    costs of *guessed* ones being token-price estimates."""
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
        metrics: dict[str, Any] = {"total_steps": 1} | (
            {} if cost is None else {"total_cost_usd": cost}
        )
        if name in guessed:
            metrics["extra"] = {"cost_source": "litellm_estimate"}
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
    gateway: GatewayUsage | None = None,
    provider: str | None = None,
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
        _gateway_usage=gateway,
        _canonical_model_provider=provider,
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


def _reads_whole(job: dict[str, Any]) -> bool:
    """Whether a run page shows the job's cost as its total (`run_public_read`)."""
    if PARTIAL_TRIAL_COST_KEY not in job:
        return True
    covered, total = _coverage(summary := job[RETAINED_METRICS_KEY])
    return covered == total and not summary.get("missing_trajectory_inventory")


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


@pytest.mark.parametrize(
    ("trial", "hub", "gateway", "expected", "whole"),
    [
        ({"traces": _PRICED}, (5.0, 0), None, 5.0, True),
        ({"traces": _PRICED}, (0.2, 0), None, _CLAUDE + _PI, False),
        ({"traces": _ALL_PRICED}, (5.0, 0), None, 5.0, True),
        ({"traces": _ALL_PRICED}, (5.0, 7), None, 5.0, False),
        ({"traces": _ALL_PRICED, "harbor": 5.0}, None, None, 5.0, False),
        ({"traces": _PRICED}, None, 5.0, 5.0, True),
        ({"traces": _PRICED}, None, 0.1, _CLAUDE + _PI, False),
    ],
    ids=[
        "hub-above-some-seats",
        "hub-below-some-seats",
        "hub-above-every-trace",
        "unpriced-hub-above-every-trace",
        "harbor-above-every-trace",
        "gateway-above-some-seats",
        "gateway-below-some-seats",
    ],
)
async def test_the_largest_amount_is_whole_only_from_a_source_that_counted_every_seat(
    tmp_path: Path,
    trial: dict[str, Any],
    hub: tuple[float, int] | None,
    gateway: float | None,
    expected: float,
    whole: bool,
) -> None:
    """A source that says it counted all, yet found less than another, did not."""
    usage = None if hub is None else _hub(hub[0], unpriced=hub[1])
    row = await _ingest_row(
        _candidate(tmp_path, hub=usage, **trial),
        gateway=None if gateway is None else GatewayUsage(5, 10, 10, gateway),
    )
    summary = row["harbor_payload"][RETAINED_METRICS_KEY]
    assert summary["known_cost_usd"] == pytest.approx(expected)
    assert row["cost_usd"] == (pytest.approx(expected) if whole else None)
    covered, total = _coverage(summary)
    assert (covered == total) is whole


@pytest.mark.parametrize("unpriced", [7, 0], ids=["partial", "whole"])
async def test_a_replay_drops_a_stored_total_below_what_is_now_known(
    tmp_path: Path, unpriced: int
) -> None:
    """The transcripts' sum looked whole until the hub's file came with more."""
    session = _ReplaySession()
    candidate = _candidate(tmp_path / "a", traces=_ALL_PRICED)
    row = await _ingest_row(candidate, session)
    assert row["cost_usd"] == pytest.approx(sum(_ALL_PRICED.values()))
    hub = _candidate(tmp_path / "b", traces=_ALL_PRICED, hub=_hub(5.0, unpriced))
    row = await _ingest_row(replace(hub, result=candidate.result), session)
    assert row["cost_usd"] == (None if unpriced else 5.0)
    assert row["harbor_payload"][RETAINED_METRICS_KEY]["known_cost_usd"] == 5.0


async def test_a_replay_that_finds_more_keeps_the_larger_amount(tmp_path: Path) -> None:
    """The first read saw one seat's cost; neither had Harbor's sum or a hub file."""
    session = _ReplaySession()
    one = dict.fromkeys(_CLIS) | _ONE_PRICED
    candidate = _candidate(tmp_path / "a", traces=one, harbor=None)
    _, first = await _ingest(candidate, session)
    assert first["known_cost_usd"] == _CLAUDE
    more = _candidate(tmp_path / "b", traces=_PRICED, harbor=None)
    row, summary = await _ingest(replace(more, result=candidate.result), session)
    assert row["cost_usd"] is None
    assert summary["known_cost_usd"] == pytest.approx(_CLAUDE + _PI)


@pytest.mark.parametrize(
    ("traces", "hub"),
    [(_PRICED, None), (_ALL_PRICED, 5.0)],
    ids=["result-only", "without-the-hub-file"],
)
async def test_a_replay_with_fewer_files_keeps_the_known_amount(
    tmp_path: Path, traces: dict[str, float | None], hub: float | None
) -> None:
    """What an earlier read found spent is still spent, and still not shown as all."""
    session = _ReplaySession()
    usage = _hub(hub, unpriced=7) if hub else None
    candidate = _candidate(tmp_path / "a", traces=traces, harbor=None, hub=usage)
    _, first = await _ingest(candidate, session)
    fewer = results._TrialEvidence()
    if hub:
        fewer = _candidate(tmp_path / "b", traces=traces, harbor=None).evidence
    row, summary = await _ingest(candidate, session, fewer)
    assert row["cost_usd"] is None
    assert summary["known_cost_usd"] == pytest.approx(hub or _CLAUDE + _PI)
    assert summary["known_cost_usd"] == first["known_cost_usd"]
    covered, total = _coverage(summary)
    assert covered < total or summary["missing_trajectory_inventory"]


async def test_a_self_hosted_trial_takes_the_gateway_cost_over_an_earlier_guess(
    tmp_path: Path,
) -> None:
    """Its harness only guesses a price, so a lower metered cost is still the whole."""
    session = _ReplaySession()
    candidate = _candidate(tmp_path, traces=_PRICED)
    provider = results.SELF_HOSTED_MODEL_PREFIX
    row = await _ingest_row(candidate, session, provider=provider)
    assert row["cost_usd"] is None
    usage = GatewayUsage(5, 10, 10, 0.1)
    row = await _ingest_row(candidate, session, gateway=usage, provider=provider)
    assert (row["cost_usd"], row["cost_measurement_source"]) == (0.1, _GATEWAY)


async def test_a_replay_never_records_a_stored_copy_of_an_estimate(
    tmp_path: Path,
) -> None:
    """A row stored when a sum of token-price estimates still counted as a cost."""
    total = sum(_ALL_PRICED.values())
    _candidate(tmp_path, traces=_ALL_PRICED, harbor=total)
    for path in tmp_path.rglob("trajectory.json"):
        document = json.loads(path.read_text())
        document["final_metrics"]["extra"] = {"cost_source": "litellm_estimate"}
        path.write_text(json.dumps(document))
    [candidate] = results._read_trial_results(tmp_path / "team").candidates
    session = _ReplaySession()
    await _ingest(candidate, session)
    [stored] = session.trials.values()
    stored |= {"cost_usd": total, "cost_measurement_source": _HARBOR}
    stored["harbor_payload"][RETAINED_METRICS_KEY]["known_cost_usd"] = total
    row, summary = await _ingest(candidate, session)
    assert (row["cost_usd"], summary["known_cost_usd"]) == (None, None)


async def test_a_replay_keeps_a_metered_total_equal_to_the_estimates(
    tmp_path: Path,
) -> None:
    """The gateway charged it, so it is no copy of the token-price estimates."""
    candidate = _candidate(
        tmp_path, traces=_ALL_PRICED, harbor=None, guessed=tuple(_CLIS)
    )
    total = sum(_ALL_PRICED.values())
    session = _ReplaySession()
    usage = GatewayUsage(5, 10, 10, total)
    assert (await _ingest_row(candidate, session, gateway=usage))["cost_usd"] == total
    row = await _ingest_row(candidate, session)
    assert (row["cost_usd"], row["cost_measurement_source"]) == (total, _GATEWAY)


@pytest.mark.parametrize("withheld", ["no-files", "cancelled"])
async def test_a_replay_without_files_still_counts_a_silent_seat(
    tmp_path: Path, withheld: str
) -> None:
    """`result.json` names the seat no trace covers, so the total stored before this
    rule from the other seats' transcripts stays no total."""
    traces = {"orchestrator": 0.3, "agent10": 0.2}
    candidate = _candidate(tmp_path, traces=traces, harbor=None, untraced="agent8")
    session = _ReplaySession()
    await _ingest(candidate, session)
    [stored] = session.trials.values()
    stored |= {
        "cost_usd": 0.5,
        "cost_measurement_source": CostMeasurementSource.ATIF_FINAL_METRICS,
    }
    evidence = results._TrialEvidence()
    if withheld == "cancelled":
        record = cast(dict[str, Any], candidate.result)
        evidence = replace(
            candidate.evidence,
            authority="absent",
            reason="trial_cancelled",
            agent_record=record,
        )
    row, summary = await _ingest(candidate, session, evidence)
    assert row["cost_usd"] is None
    assert summary["known_cost_usd"] == 0.5


async def test_a_trace_the_result_does_not_name_still_covers_its_seat(
    tmp_path: Path,
) -> None:
    """The seat's file was read, so what `result.json` says of it changes nothing."""
    candidate = _candidate(tmp_path, traces=_ALL_PRICED, harbor=None, untraced="agent8")
    row, summary = await _ingest(candidate)
    assert row["cost_usd"] == pytest.approx(sum(_ALL_PRICED.values()))
    assert _coverage(summary) == (3, 3)


@pytest.mark.parametrize(
    ("harbor", "unpriced", "bare", "shown"),
    [(None, 7, False, None), (0.0, 7, True, None), (None, 0, False, 0.0)],
    ids=["hub", "harbor-without-files", "every-call-priced"],
)
async def test_a_known_zero_is_shown_only_as_a_whole_cost(
    tmp_path: Path, harbor: float | None, unpriced: int, bare: bool, shown: float | None
) -> None:
    """The hub logs $0 for a refused call, so beside unpriced calls it says nothing."""
    candidate = _candidate(
        tmp_path, traces=dict.fromkeys(_CLIS), harbor=harbor, hub=_hub(0.0, unpriced)
    )
    row = await _ingest_row(
        candidate, evidence=results._TrialEvidence() if bare else None
    )
    summary = row["harbor_payload"].get(RETAINED_METRICS_KEY) or {}
    assert (row["cost_usd"], summary.get("known_cost_usd")) == (shown, shown)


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
    [(_CLAUDE, True), (_CLAUDE, False), (None, True), (None, False)],
    ids=["harbor-sum", "harbor-sum-result-only", "hub-total", "hub-total-result-only"],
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

    row = await _ingest_row(
        candidate, session, None if files else results._TrialEvidence()
    )
    assert row["cost_usd"] is None
    summary = row["harbor_payload"][RETAINED_METRICS_KEY]
    assert summary["known_cost_usd"] >= (harbor or 0.529025)


@pytest.mark.parametrize(
    ("harbor", "source"),
    [(0.5, _HARBOR), (None, CostMeasurementSource.ATIF_FINAL_METRICS)],
    ids=["harbor-sum", "traces-of-some-seats"],
)
async def test_a_lower_hub_count_does_not_keep_a_false_total_already_stored(
    tmp_path: Path, harbor: float | None, source: CostMeasurementSource
) -> None:
    """The hub says it counted every call, yet found less than the stored total."""
    candidate = _candidate(
        tmp_path,
        traces={"orchestrator": _CLAUDE, "agent10": _PI},
        harbor=harbor,
        hub=_hub(0.2, unpriced=0),
        untraced="agent8",
    )
    session = _ReplaySession()
    await _ingest(candidate, session)
    [stored] = session.trials.values()
    stored["cost_usd"] = harbor or _CLAUDE + _PI
    stored["cost_measurement_source"] = source

    row = await _ingest_row(candidate, session)
    assert row["cost_usd"] is None
    summary = row["harbor_payload"][RETAINED_METRICS_KEY]
    assert summary["known_cost_usd"] == pytest.approx(harbor or _CLAUDE + _PI)


async def test_a_single_agent_replay_keeps_a_stored_harbor_total(
    tmp_path: Path,
) -> None:
    """The team rule leaves it alone: a price filled in later outlives a replay."""
    candidate = _candidate(tmp_path, traces=_ONE_PRICED, harbor=None)
    result = cast(dict[str, Any], candidate.result)
    result["agent_info"]["name"] = "codex"
    del result["agent_result"]["metadata"]
    session = _ReplaySession()
    await _ingest_row(candidate, session, results._TrialEvidence())
    [stored] = session.trials.values()
    stored |= {"cost_usd": 0.5, "cost_measurement_source": _HARBOR}
    row = await _ingest_row(candidate, session, results._TrialEvidence())
    assert (row["cost_usd"], row["cost_measurement_source"]) == (0.5, _HARBOR)


async def _run_update(
    rows: list[tuple[Any, ...]],
    team_costs: dict[UUID, float | None],
    *,
    candidates: list[results._TrialCandidate],
    expected_trials: int,
    reported: float | None = None,
    previous: float | None = None,
    partial: bool = False,
    source: CostMeasurementSource | None = None,
    gateway: float | None = None,
) -> dict[str, Any]:
    """What a team run's row gets from its stored trial *rows*, those in *team_costs*
    being the ones this ingest read."""
    updates: list[Any] = []

    async def _execute(stmt: Any) -> Any:
        """Answer the trial rows, and keep the update."""
        if isinstance(stmt, sa.Update):
            updates.append(stmt)
            return None
        return SimpleNamespace(all=lambda: rows)

    await project_retained_job_metrics(
        cast(AsyncSession, SimpleNamespace(execute=_execute)),
        uuid4(),
        n_trials=len(team_costs),
        expected_trials=expected_trials,
        n_unreadable=expected_trials - len(team_costs),
        quarantined=[],
        trial_candidates=candidates,
        reported_cost=reported,
        previous_cost=previous,
        previous_reported_cost=None,
        previous_gateway_cost=None,
        previous_source=source or (_HARBOR if previous else None),
        gateway_usage=None if gateway is None else GatewayUsage(5, 10, 10, gateway),
        harbor_replay_costs={},
        previous_partial_trial_cost=partial,
        team_costs=team_costs,
    )
    [statement] = updates
    params = statement.compile(dialect=postgresql.dialect()).params
    payload = next((v for v in params.values() if isinstance(v, dict)), {})
    columns = ("cost_usd", "n_input_tokens")
    return {**payload, **{key: params[key] for key in columns if key in params}}


async def _job_update(
    candidate: results._TrialCandidate,
    *,
    split: bool = False,
    expected_trials: int = 1,
    session: _MockIngestSession | None = None,
    unread: tuple[Any, ...] | None = None,
    metered: GatewayUsage | None = None,
    provider: str | None = None,
    **run: Any,
) -> dict[str, Any]:
    """Ingest one team trial, beside the stored row of an *unread* one, and return what
    its job row gets."""
    if split:
        record = cast(dict[str, Any], candidate.result)
        evidence = replace(candidate.evidence, agent_record=record)
        candidate = replace(candidate, evidence=evidence)
    context = results._TrialIngestionContext()
    row = await _ingest_row(
        candidate, session, context=context, gateway=metered, provider=provider
    )
    summary = row["harbor_payload"].get(RETAINED_METRICS_KEY)
    tokens = (row["n_input_tokens"], row["n_cache_tokens"], row["n_output_tokens"])
    stored = (summary, *tokens, row["cost_usd"], row["cost_measurement_source"])
    return await _run_update(
        [stored, *([unread] if unread else [])],
        context.team_costs,
        candidates=[candidate],
        expected_trials=expected_trials,
        **run,
    )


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


@pytest.mark.parametrize(
    ("harbor", "hub", "gateway", "known", "estimate"),
    [
        (None, 5.0, None, 5.0, None),
        (1.0, None, None, 1.0, None),
        (None, None, 4.0, 4.0, None),
        (None, 0.4, None, 0.4, 0.5),
        (None, None, None, 0.3, 0.5),
    ],
    ids=["hub", "harbor-sum", "gateway", "hub-below-estimate", "traces-only"],
)
async def test_an_estimate_below_the_known_amount_is_not_kept(
    tmp_path: Path,
    harbor: float | None,
    hub: float | None,
    gateway: float | None,
    known: float,
    estimate: float | None,
) -> None:
    """Pages show an estimate before a known amount, so a lower one would hide it."""
    candidate = _candidate(
        tmp_path,
        traces={"orchestrator": 0.3, "agent10": 0.2, "agent8": None},
        guessed=("agent10",),
        harbor=harbor,
        hub=_hub(hub, unpriced=7) if hub else None,
    )
    if gateway is None:
        session = _ReplaySession()
        for _ in range(2):
            row, summary = await _ingest(candidate, session)
            assert row["cost_usd"] is None
            assert summary["known_cost_usd"] == known
            assert summary["estimated_cost_usd"] == estimate
            assert summary["estimated_trajectories"] == (2 if estimate else 0)
    job = await _job_update(
        candidate, reported=harbor, gateway=gateway, expected_trials=2
    )
    assert job[RETAINED_METRICS_KEY]["known_cost_usd"] == known
    assert job[RETAINED_METRICS_KEY]["estimated_cost_usd"] == estimate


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


async def test_a_run_never_records_a_sum_of_estimates(tmp_path: Path) -> None:
    """Harbor's sum can copy the seats' token-price estimates, which no one charged."""
    candidate = _candidate(tmp_path, traces=dict.fromkeys(_CLIS), harbor=0.5)
    metrics = {"estimated_cost_usd": 0.5, "extra": {"cost_source": "litellm_estimate"}}
    estimated = {"total_trajectories": 1, "trajectories": [{"metrics": metrics}]}
    evidence = replace(candidate.evidence, retained_metrics=estimated)
    job = await _run_update(
        [_trial_row(0.3), _trial_row(None)],
        {uuid4(): 0.3, uuid4(): None},
        candidates=[replace(candidate, evidence=evidence)] * 2,
        expected_trials=2,
        reported=1.0,
    )
    assert job["cost_usd"] is None
    assert job[RETAINED_METRICS_KEY]["known_cost_usd"] == 0.3


@pytest.mark.parametrize(
    ("source", "cost", "known"),
    [(_HARBOR, None, 0.3), (_GATEWAY, 0.6, 0.6)],
    ids=["harbor-copy", "metered"],
)
async def test_a_run_drops_a_stored_copy_of_its_seats_estimates(
    tmp_path: Path, source: CostMeasurementSource, cost: float | None, known: float
) -> None:
    """A run read first with a trial lost stores Harbor's sum, since no copy can be
    proven yet; one the gateway metered was charged, whatever the seats guessed."""
    candidate = _candidate(
        tmp_path,
        traces={"orchestrator": 0.3, "agent10": 0.2, "agent8": 0.1},
        guessed=("agent10", "agent8"),
        harbor=0.6,
    )
    lost = await _job_update(candidate, reported=0.6, expected_trials=2)
    assert lost["cost_usd"] == 0.6
    job = await _job_update(candidate, reported=0.6, previous=0.6, source=source)
    assert job["cost_usd"] == cost
    assert job[RETAINED_METRICS_KEY]["known_cost_usd"] == known


@pytest.mark.parametrize(
    ("costs", "read", "expected", "cost"),
    [
        ([None], 1, 1, None),
        ([], 0, 1, None),
        ([0.3, None], 2, 2, 0.3),
        ([0.0, 0.0], 0, 2, 0.0),
    ],
    ids=["silent", "lost", "one-silent", "every-trial-metered-zero"],
)
async def test_a_stored_gateway_zero_is_no_total_while_a_trial_has_no_cost(
    costs: list[float | None], read: int, expected: int, cost: float | None
) -> None:
    """A run that lost its result keeps the gateway's reading, $0.00 for calls it had
    no price for; the retry limit still counts the known part once it is there."""
    job = await _run_update(
        [_trial_row(amount) for amount in costs],
        {uuid4(): amount for amount in costs[:read]},
        candidates=[results._TrialCandidate({}, results._TrialEvidence())] * read,
        expected_trials=expected,
        previous=0.0,
        source=_GATEWAY,
    )
    assert job["cost_usd"] == cost
    assert _reads_whole(job) is (PARTIAL_TRIAL_COST_KEY not in job)
    assert (PARTIAL_TRIAL_COST_KEY in job) is bool(cost)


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
    session = _ReplaySession()
    for _ in range(2):
        job = await _job_update(candidate, reported=None, session=session)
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
    assert (job["cost_usd"], _reads_whole(job)) == (_CLAUDE, True)


async def test_an_unread_trials_stored_cost_never_completes_a_run(
    tmp_path: Path,
) -> None:
    """Its row may hold a sum of some seats, stored as all of them before this rule."""
    candidate = _candidate(tmp_path, traces=_ALL_PRICED)
    stored = with_measured_trial_cost({"total_trajectories": 3}, 0.5)
    job = await _job_update(
        candidate,
        reported=_CLAUDE,
        expected_trials=2,
        unread=(stored, *[None] * 3, 0.5, _HARBOR),
    )
    assert job["cost_usd"] == pytest.approx(sum(_ALL_PRICED.values()) + 0.5)
    assert not _reads_whole(job)


def _trial_row(cost: float | None) -> tuple[Any, ...]:
    """A stored team trial's row, whole at *cost*, or with nothing recorded."""
    summary = {"total_trajectories": 3}
    if cost is not None:
        summary = with_measured_trial_cost(summary, cost)
    return (summary, None, None, None, cost, None if cost is None else _HARBOR)


@pytest.mark.parametrize(
    ("costs", "unread", "run", "expected", "whole"),
    [
        ([1.0, None], None, {"previous": 0.8, "source": _GATEWAY}, 1.0, False),
        ([1.0, 1.0], None, {"previous": 0.8, "source": _GATEWAY}, 2.0, True),
        ([0.7], 1.0, {"previous": 0.5, "source": _GATEWAY, "gateway": 0.8}, 1.7, False),
        ([0.7], 1.0, {"previous": 0.5, "source": _GATEWAY, "gateway": 1.8}, 1.8, True),
        ([0.3], 0.5, {"reported": 0.0}, 0.8, False),
        ([0.7, None], None, {"gateway": 0.65}, 0.7, False),
        ([], None, {"reported": 1.0}, 1.0, False),
        ([], None, {"reported": 1.0, "previous": 1.5, "partial": True}, 1.5, False),
        ([], None, {"reported": 1.0, "previous": 1.5, "source": _GATEWAY}, 1.5, True),
        ([], None, {"previous": 1.5, "source": _GATEWAY, "partial": True}, 1.5, False),
    ],
    ids=[
        "stored-gateway-below-one-trial",
        "stored-gateway-below-every-trial",
        "gateway-below-an-unread-trial",
        "gateway-above-an-unread-trial",
        "harbor-zero-and-one-unread",
        "gateway-below-and-one-silent",
        "nothing-read",
        "nothing-read-again",
        "nothing-read-but-metered",
        "nothing-read-and-metered-in-part",
    ],
)
async def test_a_run_cost_is_whole_only_above_every_amount_known(
    costs: list[float | None],
    unread: float | None,
    run: dict[str, Any],
    expected: float,
    whole: bool,
) -> None:
    """The run follows its trials' rule: the largest amount any source found, and the
    whole cost only when a source that counted every trial found it."""
    amounts = [*costs, *([] if unread is None else [unread])]
    candidate = results._TrialCandidate({}, results._TrialEvidence())
    job = await _run_update(
        [_trial_row(cost) for cost in amounts],
        {uuid4(): cost for cost in costs},
        candidates=[candidate] * len(costs),
        expected_trials=max(len(amounts), 1),
        **run,
    )
    assert job["cost_usd"] == pytest.approx(expected)
    assert _reads_whole(job) is whole


@pytest.mark.parametrize(
    ("costs", "unread", "run", "known"),
    [
        ([0.3], 0.5, {}, 0.8),
        ([0.3, None], None, {"reported": 0.0}, 0.3),
        ([0.3], None, {"gateway": 0.9}, 0.9),
        ([0.3, None], None, {}, 0.3),
    ],
    ids=[
        "one-unread",
        "one-silent-and-a-harbor-zero",
        "one-lost-and-a-gateway",
        "one-silent",
    ],
)
async def test_a_run_nothing_was_recorded_for_stores_no_small_part(
    costs: list[float | None],
    unread: float | None,
    run: dict[str, Any],
    known: float,
) -> None:
    """The retry limit counts a run with no cost by its estimate, which may be more."""
    amounts = [*costs, *([] if unread is None else [unread])]
    candidate = results._TrialCandidate({}, results._TrialEvidence())
    job = await _run_update(
        [_trial_row(cost) for cost in amounts],
        {uuid4(): cost for cost in costs},
        candidates=[candidate] * len(costs),
        expected_trials=2,
        **run,
    )
    assert job["cost_usd"] is None
    assert PARTIAL_TRIAL_COST_KEY not in job
    assert job[RETAINED_METRICS_KEY]["known_cost_usd"] == pytest.approx(known)


async def _ingest_run(
    monkeypatch: pytest.MonkeyPatch,
    result: dict[str, Any],
    *,
    harness: str = "team-harness",
    stored: Any = None,
) -> tuple[AsyncMock, AsyncMock]:
    """Ingest a run with no readable trial over its *stored* job row, and return its
    projection's and its statements' mocks."""
    submission = SimpleNamespace(
        source_agent_job_id=None,
        environment="local",
        harbor_job_config={"agents": [{"name": harness}]},
        submitted_at=datetime(2026, 12, 2, tzinfo=UTC),
    )
    one_or_none = Mock(side_effect=chain([stored], repeat(None)))
    session = SimpleNamespace(
        scalar=AsyncMock(side_effect=[submission, None]),
        flush=AsyncMock(),
        execute=AsyncMock(return_value=Mock(one_or_none=one_or_none)),
    )
    session.execute.return_value.all.return_value = []
    session.execute.return_value.tuples.return_value = []
    projected = AsyncMock()
    for name in ("_receipt_replay_outcome", "_agent_route_of"):
        monkeypatch.setattr(results, name, AsyncMock(return_value=None))
    monkeypatch.setattr(results, "prelock_trial_identities", AsyncMock())
    monkeypatch.setattr(results, "project_retained_job_metrics", projected)
    monkeypatch.setattr(results, "record_trial_serving_providers", AsyncMock())
    await results.ingest_job_result(
        cast(AsyncSession, session), uuid4(), result, _trial_candidates=[]
    )
    return projected, session.execute


@pytest.mark.parametrize("team", [True, False], ids=["team", "single-agent"])
async def test_a_run_whose_trials_cannot_be_read_is_still_known_as_a_team(
    monkeypatch: pytest.MonkeyPatch, team: bool
) -> None:
    """Its config names the team harness, so Harbor's sum is not taken for the whole."""
    result = {"n_total_trials": 1, "stats": {"cost_usd": 1.0}}
    harness = "team-harness" if team else "codex"
    projected, _ = await _ingest_run(monkeypatch, result, harness=harness)
    assert projected.await_args is not None
    assert projected.await_args.kwargs["team_costs"] == ({} if team else None)


async def test_a_replay_writes_a_run_stored_as_partial_without_the_marker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The projection adds the marker again only when the run is still partial."""
    stored = SimpleNamespace(
        cost_usd=0.3,
        cost_measurement_source=_HARBOR,
        judge_cost_usd=None,
        has_ingested_result=True,
        reported_cost=None,
        gateway_cost=None,
        partial_trial_cost=True,
    )
    result = {"n_total_trials": 1, "stats": {}, PARTIAL_TRIAL_COST_KEY: True}
    _, execute = await _ingest_run(monkeypatch, result, stored=stored)
    [upsert] = [
        call.args[0].compile(dialect=postgresql.dialect())
        for call in execute.await_args_list
        if isinstance(call.args[0], postgresql.Insert)
    ]
    update = str(upsert).split("DO UPDATE SET")[1]
    [written] = re.findall(r"harbor_payload = %\((\w+)\)s", update)
    assert upsert.params[written] == {"n_total_trials": 1, "stats": {}}


async def test_a_run_total_below_harbors_sum_is_partial(tmp_path: Path) -> None:
    """The limit still counts Harbor's amount, which no source shows to be all."""
    job = await _job_update(_candidate(tmp_path, traces=_ALL_PRICED), reported=5.0)
    assert (job["cost_usd"], _reads_whole(job)) == (5.0, False)
    assert "recorded_cost_scope" not in job[RETAINED_METRICS_KEY]


async def test_a_row_the_run_does_not_expect_keeps_its_sum_partial(
    tmp_path: Path,
) -> None:
    """A trial stored earlier under another id is not one of the trials just read."""
    candidate = _candidate(tmp_path, traces=_ALL_PRICED)
    job = await _job_update(candidate, reported=_CLAUDE, unread=_trial_row(0.5))
    assert job["cost_usd"] == pytest.approx(sum(_ALL_PRICED.values()) + 0.5)
    assert not _reads_whole(job)
    assert "n_input_tokens" not in job  # nor are its tokens added to the run's


async def test_a_regrades_gateway_reading_is_not_the_run_cost(tmp_path: Path) -> None:
    """The key a regrade's gateway metered was its judge's, not the seats'."""
    candidate = _candidate(tmp_path, traces=_PRICED)
    job = await _job_update(candidate, reported=_CLAUDE, split=True, gateway=5.0)
    assert job["cost_usd"] == pytest.approx(_CLAUDE + _PI)
    assert not _reads_whole(job)


@pytest.mark.parametrize(
    ("provider", "cost"),
    [(None, None), (results.SELF_HOSTED_MODEL_PREFIX, 0.0)],
    ids=["no-price", "self-hosted"],
)
async def test_a_zero_gateway_reading_is_a_total_only_for_a_self_hosted_model(
    tmp_path: Path, provider: str | None, cost: float | None
) -> None:
    """The gateway logs $0 for a call it has no price for, too."""
    candidate = _candidate(tmp_path, traces=dict.fromkeys(_CLIS), harbor=None)
    usage = GatewayUsage(5, 10, 10, 0.0)
    job = await _job_update(candidate, metered=usage, provider=provider, gateway=0.0)
    assert job["cost_usd"] == cost


@pytest.mark.parametrize("lost", [False, True], ids=["every-trial", "one-missing"])
@pytest.mark.parametrize(
    ("traces", "gateway", "whole"),
    [
        (_ONE_PRICED, _CLAUDE, True),
        (_ONE_PRICED, _CLAUDE / 2, False),
        (_PRICED, _CLAUDE, False),
    ],
    ids=["equal", "below-harbor", "below-the-trials"],
)
async def test_a_gateway_reading_below_what_is_known_is_not_the_run_total(
    tmp_path: Path,
    traces: dict[str, float | None],
    gateway: float,
    whole: bool,
    lost: bool,
) -> None:
    """An equal reading covers every seat; a lower one missed what another counted."""
    candidate = _candidate(tmp_path, traces={**dict.fromkeys(_CLIS), **traces})
    job = await _job_update(
        candidate,
        reported=_CLAUDE,
        gateway=gateway,
        expected_trials=1 + lost,
        previous=gateway if lost else None,
        source=_GATEWAY if lost else None,
    )
    known = sum(cost for cost in traces.values() if cost)
    assert job["cost_usd"] == pytest.approx(known)
    assert _reads_whole(job) is whole


async def _usage_backfill(
    monkeypatch: pytest.MonkeyPatch,
    candidate: results._TrialCandidate,
    cost: float | None,
    source: CostMeasurementSource | None = _HARBOR,
    run_cost: float | None = None,
    partial: bool = False,
    provider: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """The summaries a replayed receipt gives a trial stored without one, and its run,
    whose rows both hold *cost* unless the run has a *run_cost*, marked if *partial*."""
    patches: list[dict[str, Any]] = []

    async def _patch(_session: Any, _row: Any, owned: dict[str, Any]) -> None:
        """Keep what the backfill writes."""
        patches.append(owned[RETAINED_METRICS_KEY])

    async def _scalars(_stmt: Any) -> list[Any]:
        """No frozen prices, then the trial's new summary."""
        return patches[:1]

    monkeypatch.setattr(results, "patch_payload", _patch)
    measured = source if cost is not None else None
    stored = {"cost_usd": cost, "cost_measurement_source": measured}
    job = SimpleNamespace(
        job_id=uuid4(),
        n_total_trials=1,
        harbor_payload={
            "stats": {
                "cost_usd": cast(dict[str, Any], candidate.result)["agent_result"][
                    "cost_usd"
                ]
            }
        }
        | ({PARTIAL_TRIAL_COST_KEY: True} if partial else {}),
        **stored
        | (
            {"cost_usd": run_cost, "cost_measurement_source": source}
            if run_cost
            else {}
        ),
    )
    trial = SimpleNamespace(
        trial_id=uuid4(),
        harbor_payload={},
        agent_name="team-harness",
        model_name=None,
        model_provider=provider,
        evaluation_config=None,
        evaluation_config_digest=None,
        **stored,
    )
    session = SimpleNamespace(
        scalar=AsyncMock(return_value=None),
        get=AsyncMock(side_effect=[None, trial, None, None]),
        scalars=_scalars,
        flush=AsyncMock(),
    )
    await results._backfill_replayed_usage(
        cast(AsyncSession, session), cast(Any, job), [candidate], None, None
    )
    [trial_summary, job_summary] = patches
    return trial_summary, job_summary


@pytest.mark.parametrize(
    ("team", "cost", "source", "whole"),
    [
        (True, _CLAUDE, _HARBOR, False),
        (True, _CLAUDE, _GATEWAY, False),
        (True, 1.0, _GATEWAY, True),
        (False, _CLAUDE, _HARBOR, True),
    ],
    ids=["team", "team-gateway-below-known", "team-gateway", "single-agent"],
)
async def test_a_usage_backfill_never_completes_a_team_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    team: bool,
    cost: float,
    source: CostMeasurementSource,
    whole: bool,
) -> None:
    """A stored Harbor sum covers a single-agent run, but only some seats of a team."""
    candidate = _candidate(tmp_path, traces=_PRICED)
    if not team:
        cast(dict[str, Any], candidate.result)["agent_info"]["name"] = "codex"
    _, summary = await _usage_backfill(monkeypatch, candidate, cost, source)
    assert (summary.get("recorded_cost_scope") == "job") is whole
    assert _coverage(summary) == ((3, 3) if whole else (2, 3))


@pytest.mark.parametrize(
    ("hub", "cost", "source", "known", "whole"),
    [
        (None, 5.0, _HARBOR, 5.0, False),
        ((5.0, 7), None, None, 5.0, False),
        ((5.0, 0), 5.0, _HARBOR, 5.0, True),
        ((5.0, 0), 0.3, _HARBOR, 5.0, False),
        (None, 5.0, _GATEWAY, 5.0, True),
    ],
    ids=["row", "hub-found-more", "hub-counted-all", "row-is-lower", "metered"],
)
async def test_a_usage_backfill_keeps_the_most_known_for_a_team(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    hub: tuple[float, int] | None,
    cost: float | None,
    source: CostMeasurementSource | None,
    known: float,
    whole: bool,
) -> None:
    """The traces show $0.30 and guess $0.20 more, so neither figure may be shown."""
    candidate = _candidate(
        tmp_path,
        traces={"orchestrator": 0.3, "agent10": 0.2, "agent8": None},
        guessed=("agent10",),
        harbor=None,
        hub=_hub(*hub) if hub else None,
    )
    for summary in await _usage_backfill(monkeypatch, candidate, cost, source):
        assert summary["known_cost_usd"] == known
        assert summary["estimated_cost_usd"] is None
        covered, total = _coverage(summary)
        assert (covered == total) is whole


async def test_a_usage_backfill_keeps_what_only_the_run_knows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run's row holds more than its trial's, whose own estimate stays."""
    candidate = _candidate(
        tmp_path,
        traces={"orchestrator": 0.3, "agent10": 0.2, "agent8": None},
        guessed=("agent10",),
        harbor=None,
    )
    trial, run = await _usage_backfill(monkeypatch, candidate, 0.3, run_cost=5.0)
    assert (trial["known_cost_usd"], trial["estimated_cost_usd"]) == (0.3, 0.5)
    assert (run["known_cost_usd"], run["estimated_cost_usd"]) == (5.0, None)
    assert _coverage(run) == (1, 3)


async def test_a_usage_backfill_keeps_a_run_marked_partial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gateway metered what it could, and an earlier read knew it was not all."""
    candidate = _candidate(tmp_path, traces=_PRICED)
    _, run = await _usage_backfill(
        monkeypatch, candidate, None, _GATEWAY, run_cost=4.0, partial=True
    )
    assert run["known_cost_usd"] == 4.0
    assert "recorded_cost_scope" not in run
    assert _coverage(run)[0] < _coverage(run)[1]


async def test_a_usage_backfill_counts_a_seat_that_left_no_trace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The row holds what the other two seats cost, which is not the whole trial."""
    traced = {"orchestrator": 0.3, "agent10": 0.2}
    candidate = _candidate(
        tmp_path, traces=traced, harbor=0.5, hub=_hub(0.2, 7), untraced="agent8"
    )
    for summary in await _usage_backfill(monkeypatch, candidate, 0.5):
        assert summary["known_cost_usd"] == 0.5
        assert _coverage(summary) == (2, 3)


async def test_a_usage_backfill_never_records_a_copied_estimate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The row's $0.60 is Harbor's copy of a sum with estimates in it."""
    candidate = _candidate(
        tmp_path,
        traces={"orchestrator": 0.3, "agent10": 0.2, "agent8": 0.1},
        guessed=("agent10", "agent8"),
        harbor=0.6,
    )
    for summary in await _usage_backfill(monkeypatch, candidate, 0.6):
        assert summary["known_cost_usd"] == 0.3
        assert summary["estimated_cost_usd"] == pytest.approx(0.6)


@pytest.mark.parametrize(
    ("team", "run_only"),
    [(True, False), (True, True), (False, False)],
    ids=["team", "only-the-run-has-it", "single-agent"],
)
async def test_a_usage_backfill_keeps_a_metered_total_equal_to_the_estimates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, team: bool, run_only: bool
) -> None:
    """The gateway charged a team's $0.60, so it is no copy; a single agent's row reads
    as it did before."""
    candidate = _candidate(
        tmp_path,
        traces={"orchestrator": 0.3, "agent10": 0.2, "agent8": 0.1},
        guessed=("agent10", "agent8"),
        harbor=0.6,
    )
    if not team:
        cast(dict[str, Any], candidate.result)["agent_info"]["name"] = "codex"
    trial, run = await _usage_backfill(
        monkeypatch, candidate, None if run_only else 0.6, _GATEWAY, run_cost=0.6
    )
    for summary, metered in ((trial, team and not run_only), (run, team)):
        assert summary["known_cost_usd"] == (0.6 if metered else 0.3)
        assert (summary["estimated_cost_usd"] is None) is metered
        assert _coverage(summary) == ((3, 3) if metered else (1, 3))


@pytest.mark.parametrize(
    ("unpriced", "source", "provider", "whole"),
    [
        (0, _HARBOR, None, True),
        (7, _HARBOR, None, False),
        (None, _GATEWAY, results.SELF_HOSTED_MODEL_PREFIX, True),
        (None, _HARBOR, results.SELF_HOSTED_MODEL_PREFIX, False),
        (None, _GATEWAY, None, False),
    ],
    ids=["hub-all", "hub-some", "self-hosted", "self-hosted-guess", "other-model"],
)
async def test_a_usage_backfill_takes_zero_for_a_total_only_when_it_is_whole(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    unpriced: int | None,
    source: CostMeasurementSource,
    provider: str | None,
    whole: bool,
) -> None:
    """The row holds $0.00 and the traces guess $0.60; an ingest reads it the same."""
    candidate = _candidate(
        tmp_path,
        traces={"orchestrator": 0.3, "agent10": 0.2, "agent8": 0.1},
        guessed=tuple(_CLIS),
        harbor=None,
        hub=None if unpriced is None else _hub(0.0, unpriced),
    )
    for summary in await _usage_backfill(
        monkeypatch, candidate, 0.0, source, provider=provider
    ):
        assert summary["known_cost_usd"] == (0.0 if whole else None)
        assert summary["estimated_cost_usd"] == (None if whole else pytest.approx(0.6))
        assert _coverage(summary) == ((3, 3) if whole else (0, 3))


async def test_a_usage_backfill_takes_the_metered_cost_of_a_self_hosted_trial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its harness only guesses a price, so a lower metered cost is still the whole."""
    candidate = _candidate(tmp_path, traces=_PRICED)
    provider = results.SELF_HOSTED_MODEL_PREFIX
    for summary in await _usage_backfill(
        monkeypatch, candidate, 0.1, _GATEWAY, provider=provider
    ):
        assert summary["known_cost_usd"] == 0.1
        assert _coverage(summary) == (3, 3)


@pytest.mark.parametrize("cost", [0.6, None], ids=["row-agrees", "row-has-none"])
async def test_a_usage_backfill_keeps_a_fully_priced_team_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cost: float | None
) -> None:
    """Every seat's trace has its cost, and nothing else found more."""
    traces = {"orchestrator": 0.3, "agent10": 0.2, "agent8": 0.1}
    candidate = _candidate(tmp_path, traces=traces, harbor=None)
    for summary in await _usage_backfill(monkeypatch, candidate, cost):
        assert _coverage(summary) == (3, 3)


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


@pytest.mark.parametrize(
    ("untraced", "hub", "known"),
    [("agent8", None, 0), (None, 5.0, 0), (None, None, 5.0), (None, None, 0)],
    ids=["silent-seat", "hub-found-more", "ingest-knew-more", "whole"],
)
async def test_the_cost_backfill_never_totals_a_team_missing_a_seat(
    tmp_path: Path, untraced: str | None, hub: float | None, known: float
) -> None:
    """The traces left are all priced, but a seat left none or more is known spent."""
    traces: dict[str, float | None] = {"orchestrator": _CLAUDE, "agent10": _PI}
    if untraced is None:
        traces["agent8"] = 0.1
    usage = _hub(hub, unpriced=7) if hub else None
    candidate = _candidate(tmp_path, traces=traces, untraced=untraced, hub=usage)
    payload = cast(dict[str, Any], candidate.result)
    payload[RETAINED_METRICS_KEY] = {"known_cost_usd": known}
    trial = SimpleNamespace(
        trial_id=uuid4(),
        job_id=uuid4(),
        submitted_by=None,
        model_name="m",
        credential_source=None,
        trial_uri=(tmp_path / "team" / "roll-call__t1").as_uri(),
        harbor_payload=payload,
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
    if not (untraced or hub or known):
        assert trial.cost_usd == pytest.approx(_CLAUDE + _PI + 0.1)
        assert report.updated == 1
    else:
        assert trial.cost_usd is None
        assert (report.updated, report.skipped_no_cost) == (0, 1)
