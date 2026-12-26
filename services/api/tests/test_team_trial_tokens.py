"""STA-1077: a team trial's tokens are a total only when all seats count. Mocked."""

from __future__ import annotations

import json
from collections.abc import Collection
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from test_team_ingest_and_rubrics import _team_payload
from test_team_trial_cost import (
    _CLIS,
    _ingest_row,
    _job_update,
    _no_lookups,  # noqa: F401 - the autouse fixture skips the other ingest writes
    _replay,
    _ReplaySession,
    _run_update,
)

from ge_api.services import results
from ge_api.services.cost_metrics_backfill import backfill_cost_metrics
from ge_api.services.retained_job_metrics import PARTIAL_TRIAL_COST_KEY
from ge_core.harbor.trajectory_metrics import (
    RETAINED_METRICS_KEY,
    summarize_trajectories,
)
from ge_core.ports.gateway_route import GatewayUsage

_FIELDS = ("n_input_tokens", "n_cache_tokens", "n_output_tokens")
_KINDS = ("prompt_tokens", "cached_tokens", "completion_tokens")
#: Input, cached and output of each seat, as the recorded Roll Call trial splits them:
#: Harbor adds up Claude's alone, and Cursor's trace holds no counts.
_SEATS = {
    "orchestrator": (500, 300, 60),
    "agent10": (40, 10, 5),
    "agent8": (200, 100, 20),
}
_ALL, _TRACED = (740, 410, 85), (540, 310, 65)
#: No trace holds counts, and the hub saw one seat's calls without any tokens.
_UNCOUNTED = {"counted": (), "hub": ("agent8",), "without_tokens": "agent8"}


def _sum(seats: Collection[str]) -> tuple[int, ...]:
    """Input, cached and output tokens of *seats* together."""
    return tuple(sum(_SEATS[name][i] for name in seats) for i in range(3))


def _candidate(
    root: Path,
    *,
    counted: Collection[str] = ("orchestrator", "agent10"),
    hub: Collection[str] | None = tuple(_SEATS),
    untraced: Collection[str] = (),
    harbor: tuple[int | None, ...] | None = _SEATS["orchestrator"],
    without_tokens: str | None = None,
    hub_off: int = 0,
    uncached: str | None = None,
    idle: bool = False,
    cost: float | None = None,
) -> results._TrialCandidate:
    """Read one team trial: *counted* seats' traces hold counts, *hub* saw its seats,
    with *hub_off* more input than each counted trace. *uncached*'s lacks cached."""
    if idle:
        hub, harbor = None, (0, 0, 0)
    trial = root / "team" / "roll-call__t1"
    trial.mkdir(parents=True)
    payload = _team_payload(
        seats={
            name: {
                "cli": cli,
                "model": "m",
                "exit": 0,
                "trajectory": None if name in untraced else f"{name}/trajectory.json",
            }
            for name, cli in _CLIS.items()
        }
    )
    payload["agent_result"] |= dict(
        zip(_FIELDS, harbor or (None, None, None), strict=True), cost_usd=None
    )
    payload["verifier_result"] = {"rewards": {"reward": 1.0}}
    for name in _SEATS.keys() - set(untraced):
        seat = trial / "agent" / name
        seat.mkdir(parents=True)
        counts = {
            f"total_{kind}": 0 if idle else value
            for kind, value in zip(_KINDS, _SEATS[name], strict=True)
            if name in counted and (name, kind) != (uncached, "cached_tokens")
        }
        document = {
            "agent": {"name": _CLIS[name], "version": "1", "model_name": "m"},
            "steps": [{"step_id": 1, "source": "agent", "message": "hi"}],
            "final_metrics": {"total_steps": 1, "total_cost_usd": cost} | counts,
        }
        (seat / "trajectory.json").write_text(json.dumps(document))
    if hub is not None:

        def usage(seats: Collection[str]) -> dict[str, Any]:
            """The hub's entry for *seats*, whose calls it could not price."""
            prompt, cached, output = _sum([s for s in seats if s != without_tokens])
            prompt += hub_off * len(set(seats) & set(counted))
            tokens = {"input": prompt - cached, "cache_read": cached, "output": output}
            calls = 7 * len(seats)
            return {"requests": calls, "usd": 0.0, "unpriced": calls, "tokens": tokens}

        (trial / "agent" / "hub").mkdir(parents=True)
        document = {
            "total": usage(hub),
            "agents": {name: usage([name]) for name in hub},
        }
        (trial / "agent" / "hub" / "usage.json").write_text(json.dumps(document))
    (trial / "result.json").write_text(json.dumps(payload))
    [candidate] = results._read_trial_results(root / "team").candidates
    return candidate


def _tokens(row: dict[str, Any]) -> tuple[Any, tuple[Any, ...], set[Any]]:
    """The stored totals, the known amounts, and how many of the seats each covers."""
    summary = row["harbor_payload"][RETAINED_METRICS_KEY]
    covered = {
        (summary[f"{kind}_covered_trajectories"], summary["total_trajectories"])
        for kind in _KINDS
    }
    known = tuple(summary[f"known_{kind}"] for kind in _KINDS)
    return tuple(row[field] for field in _FIELDS), known, covered


@pytest.mark.parametrize(
    ("trial", "total", "known", "covered"),
    [
        ({}, _ALL, _ALL, 3),
        ({"counted": tuple(_SEATS), "hub": None}, _ALL, _ALL, 3),
        ({"hub": None}, None, _TRACED, 2),
        ({"hub": ("orchestrator", "agent10")}, None, _TRACED, 2),
        (
            {"hub": ("orchestrator", "agent10"), "untraced": ("agent8",)},
            None,
            _TRACED,
            2,
        ),
        ({"hub": None, "untraced": ("agent8",)}, None, _TRACED, 2),
        ({"without_tokens": "agent8"}, None, _TRACED, 2),
        ({"hub_off": 30}, _ALL, _ALL, 3),
        ({"hub_off": -30}, _ALL, _ALL, 3),
        ({"counted": (), "hub": ("agent8",)}, None, _SEATS["orchestrator"], 0),
        ({"harbor": (900, 300, 60)}, None, (900, 410, 85), 2),
        (
            {"counted": tuple(_SEATS), "hub": None, "harbor": (900, 300, 60)},
            None,
            (900, 410, 85),
            2,
        ),
        ({"harbor": None}, _ALL, _ALL, 3),
        ({"counted": tuple(_SEATS), "idle": True}, (0, 0, 0), (0, 0, 0), 3),
        (_UNCOUNTED | {"hub": None, "harbor": (500, 0, 60)}, None, (500, 0, 60), 0),
        (_UNCOUNTED | {"harbor": None}, None, (None, None, None), 0),
        (_UNCOUNTED | {"harbor": (500, None, 60)}, None, (500, None, 60), 0),
    ],
    ids=[
        "hub-counts-every-seat",
        "every-trace-has-counts",
        "no-hub",
        "hub-misses-a-traced-seat",
        "login-seat-without-a-trace",
        "silent-seat-and-no-hub",
        "calls-without-tokens",
        "hub-logged-calls-no-trace-has",
        "hub-missed-calls-a-trace-has",
        "hub-saw-one-seat",
        "harbor-counted-more",
        "harbor-counted-more-than-every-trace",
        "harbor-counted-nothing",
        "every-trace-counts-zero",
        "harbor-counted-no-cached-tokens",
        "hub-counted-nothing",
        "hub-counted-nothing-beside-harbor",
    ],
)
async def test_a_team_token_total_counts_every_seat_or_stays_known(
    tmp_path: Path,
    trial: dict[str, Any],
    total: tuple[int, ...] | None,
    known: tuple[int | None, ...],
    covered: int,
) -> None:
    """Harbor's sum of some seats is never the total, and no total mixes two sources.
    A source's 0 is known only beside a count of its own."""
    row = await _ingest_row(_candidate(tmp_path, **trial))
    expected = total or (None, None, None)
    assert _tokens(row) == (expected, known, {(covered, 3)})


@pytest.mark.parametrize(
    ("metered", "total", "known"),
    [
        ((740, 85), (740, None, 85), (740, 310, 85)),
        ((300, 30), (None, None, None), _TRACED),
    ],
    ids=["every-seat", "below-the-transcripts"],
)
async def test_a_gateways_count_is_a_team_total_only_from_the_known_amount_up(
    tmp_path: Path,
    metered: tuple[int, int],
    total: tuple[int | None, ...],
    known: tuple[int, ...],
) -> None:
    """The gateway reports no cached tokens, so those stay known and never a total."""
    row = await _ingest_row(
        _candidate(tmp_path, hub=None), gateway=GatewayUsage(9, *metered, 0.9)
    )
    assert _tokens(row)[:2] == (total, known)


@pytest.mark.parametrize(
    ("hub", "files", "known"),
    [(None, True, _TRACED), (None, False, _TRACED), (tuple(_SEATS), False, _ALL)],
    ids=["replay", "result-only", "whole-then-result-only"],
)
async def test_a_replay_that_shows_no_whole_count_keeps_the_most_known(
    tmp_path: Path, hub: Collection[str] | None, files: bool, known: tuple[int, ...]
) -> None:
    """A stored total goes when its result comes again without every seat's count, and
    what the first read knew stays, files or not."""
    candidate = _candidate(tmp_path, hub=hub)
    session = _ReplaySession()
    await _ingest_row(candidate, session)
    [stored] = session.trials.values()
    stored.update(zip(_FIELDS, _SEATS["orchestrator"], strict=True))
    row = await _ingest_row(
        candidate, session, None if files else results._TrialEvidence()
    )
    assert tuple(row[field] for field in _FIELDS) == (None, None, None)
    summary = row["harbor_payload"][RETAINED_METRICS_KEY]
    assert tuple(summary[f"known_{kind}"] for kind in _KINDS) == known


@pytest.mark.parametrize(
    ("again", "total", "known", "covered"),
    [
        ({}, _ALL, _ALL, 3),
        ({"hub": ("orchestrator", "agent10")}, None, (800, 400, 95), 2),
        (
            {"hub": ("orchestrator", "agent10"), "untraced": ("agent8",)},
            None,
            (800, 400, 95),
            2,
        ),
        ({"harbor": (900, 300, 60)}, None, (900, 410, 95), 2),
    ],
    ids=["every-seat", "one-without-counts", "one-not-seen", "harbor-counted-more"],
)
async def test_only_a_read_of_every_seat_lowers_a_stored_total(
    tmp_path: Path,
    again: dict[str, Any],
    total: tuple[int, ...] | None,
    known: tuple[int, ...],
    covered: int,
) -> None:
    """A row from when the hub's total counted holds calls that are in no trace. A read
    that misses a seat, or that Harbor counted more in, keeps the larger amounts."""
    candidate = _candidate(tmp_path / "a")
    session = _ReplaySession()
    await _ingest_row(candidate, session)
    [stored] = session.trials.values()
    larger = (800, 400, 95)
    stored.update(zip(_FIELDS, larger, strict=True))
    stored["harbor_payload"][RETAINED_METRICS_KEY].update(
        zip((f"known_{kind}" for kind in _KINDS), larger, strict=True)
    )
    read = _candidate(tmp_path / "b", **again)
    result = {**cast(dict[str, Any], read.result), "id": candidate.result["id"]}
    row = await _ingest_row(replace(read, result=result), session)
    expected = total or (None, None, None)
    assert _tokens(row) == (expected, known, {(covered, 3)})


@pytest.mark.parametrize(
    ("uncached", "cached", "known"),
    [(None, 410, 410), ("agent8", None, 310)],
    ids=["every-count", "one-without-a-cached-count"],
)
async def test_an_upload_of_traces_alone_has_its_seats_added_up(
    tmp_path: Path, uncached: str | None, cached: int | None, known: int
) -> None:
    """An upload gives ingest the seats' figures and no summary of the traces. What the
    other seats cached stays known when one names no cached count."""
    candidate = _candidate(tmp_path, counted=tuple(_SEATS), hub=None, uncached=uncached)
    read = candidate.evidence
    evidence = results._TrialEvidence(
        team_members=read.team_members,
        team_usage=read.team_usage,
        team_evidence_authoritative=True,
    )
    row = await _ingest_row(candidate, evidence=evidence)
    assert _tokens(row)[:2] == ((740, cached, 85), (740, known, 85))


@pytest.mark.parametrize(
    ("hub", "files", "known"),
    [
        (tuple(_SEATS), True, _ALL),
        (None, True, _TRACED),
        (None, False, _SEATS["orchestrator"]),
    ],
    ids=["whole", "partial", "result-only"],
)
async def test_a_run_adds_up_its_trials_tokens_only_when_each_is_whole(
    tmp_path: Path, hub: Collection[str] | None, files: bool, known: tuple[int, ...]
) -> None:
    """The run's figures come from its trials, never from Harbor's sum of some seats."""
    candidate = _candidate(tmp_path, hub=hub)
    if not files:
        candidate = replace(candidate, evidence=results._TrialEvidence())
    job = await _job_update(candidate, reported=None)
    assert tuple(job[field] for field in _FIELDS) == (_ALL if hub else (None,) * 3)
    summary = job[RETAINED_METRICS_KEY]
    assert tuple(summary[f"known_{kind}"] for kind in _KINDS) == known


async def test_a_metered_run_without_transcripts_keeps_the_gateways_cost(
    tmp_path: Path,
) -> None:
    """Its trial keeps a summary of the known tokens, so the run is not unpriced."""
    candidate = _candidate(tmp_path, hub=None, untraced=tuple(_SEATS))
    job = await _job_update(candidate, reported=None, gateway=0.9)
    assert (job.get("cost_usd"), PARTIAL_TRIAL_COST_KEY in job) == (0.9, False)


async def test_a_run_never_adds_a_trial_it_did_not_read_to_its_tokens(
    tmp_path: Path,
) -> None:
    """The other trial's stored row may hold a sum of some seats from an older read."""
    unread = ({"total_trajectories": 3}, *_SEATS["orchestrator"], None, None)
    job = await _job_update(_candidate(tmp_path), expected_trials=2, unread=unread)
    assert [job[field] for field in _FIELDS] == [None, None, None]


async def test_a_run_has_no_token_total_beside_a_trial_without_one() -> None:
    """Both trials were read, and the seats of one were not all counted."""
    rows = [
        ({"total_trajectories": 3}, *tokens, None, None)
        for tokens in (_ALL, (None, None, None))
    ]
    job = await _run_update(rows, 2, candidates=[], expected_trials=2)
    assert [job[field] for field in _FIELDS] == [None, None, None]


async def test_a_team_run_that_read_no_trial_has_no_token_total() -> None:
    """The run's row holds Harbor's sum by then, which may miss seats."""
    job = await _run_update([], 0, candidates=[], expected_trials=1)
    assert [job[field] for field in _FIELDS] == [None, None, None]


async def test_files_that_come_later_add_tokens_and_leave_the_cost_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read without them knew Harbor's tokens and no cost, which is not $0. The row
    has no total, so no summary may cover every seat, which a board reads as one."""
    candidate = _candidate(
        tmp_path, counted=tuple(_SEATS), hub=None, harbor=(500, 300, 90)
    )
    first = await _ingest_row(replace(candidate, evidence=results._TrialEvidence()))
    trial, run = await _replay(monkeypatch, candidate, first["harbor_payload"])
    for summary in (trial, run):
        assert summary["known_cost_usd"] is None
        assert [summary[f"known_{kind}"] for kind in _KINDS] == [740, 410, 90]
        assert {summary[f"{kind}_covered_trajectories"] for kind in _KINDS} == {2}


async def test_the_cost_backfill_leaves_a_teams_tokens_as_ingested(
    tmp_path: Path,
) -> None:
    """Ingest found no whole count, so filling the cost must not fill the tokens from
    the transcripts alone."""
    candidate = _candidate(
        tmp_path, counted=tuple(_SEATS), hub=None, harbor=(900, 300, 60), cost=0.1
    )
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
        retained_metrics=None,
        **dict.fromkeys(_FIELDS),
    )
    session = SimpleNamespace(
        scalars=AsyncMock(side_effect=[[trial], []]),
        get=AsyncMock(return_value=None),
        add=lambda _row: None,
    )
    await backfill_cost_metrics(cast(AsyncSession, session), agent_name="team-harness")
    assert trial.cost_usd == pytest.approx(0.3)
    assert [getattr(trial, field) for field in _FIELDS] == [None, None, None]


@pytest.mark.parametrize(
    ("counted", "total"),
    [(2, (900, None, 95)), (1, (None, None, None))],
    ids=["every-step", "a-step-without-counts"],
)
async def test_the_team_rule_leaves_a_trial_of_several_steps_alone(
    tmp_path: Path, counted: int, total: tuple[int | None, ...]
) -> None:
    """A single agent's trial takes the gateway's counts, and no total from any source
    while a step's own count is missing."""
    candidate = _candidate(tmp_path, harbor=None)
    result = cast(dict[str, Any], candidate.result)
    result["agent_info"]["name"] = "codex"
    del result["agent_result"]["metadata"]
    step = {f"total_{k}": n for k, n in zip(_KINDS, _SEATS["agent8"], strict=True)}
    summary = summarize_trajectories([{}, {}], [step] * counted + [{}] * (2 - counted))
    row = await _ingest_row(
        candidate,
        evidence=results._TrialEvidence(retained_metrics=summary),
        gateway=GatewayUsage(5, 900, 95, 0.0),
    )
    assert tuple(row[field] for field in _FIELDS) == total
