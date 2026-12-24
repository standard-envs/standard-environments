"""A team holds one lane for each of its agents on every self-hosted server it uses
(TEAM-SELF-HOSTED-SEATS); a job with no team takes and waits for lanes as before."""

from __future__ import annotations

from collections.abc import Sequence
from types import SimpleNamespace
from typing import Any, NamedTuple
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from ge_api.db.tables import EndpointModel
from ge_core.models.self_hosted import ServerKind
from ge_worker import studio_admission
from ge_worker.studio_admission import StudioTickAdmission, studio_admission_for_tick

OLD, NEW, OTHER = UUID(int=1), UUID(int=2), UUID(int=3)


class Server(NamedTuple):
    """One llama.cpp server and the model it has loaded."""

    endpoint_id: UUID
    label: str
    slots: int
    loaded: bool = True
    alias: str = "sh-0a1b2c3d-qwen"


A = Server(UUID(int=10), "A", 4)
B = Server(UUID(int=11), "B", 2)
#: More models on A: one the server gives two lanes, one four and one eight.
A_SMALL = A._replace(alias="sh-0a1b2c3d-small", slots=2)
A_SAME = A._replace(alias="sh-0a1b2c3d-same")
A_WIDE = A._replace(alias="sh-0a1b2c3d-wide", slots=8)


class Job(NamedTuple):
    """One job and the server each of its models is on; `seats` are a team's agents."""

    job_id: UUID
    models: tuple[Server, ...] = ()
    seats: tuple[Server, ...] = ()
    config: dict[str, Any] = {}  # noqa: RUF012  # never written

    def uses(self) -> list[tuple[Server, bool]]:
        """Its rows of `JOB_MODELS`: the model's server, and whether a seat uses it."""
        return [(s, False) for s in self.models] + [(s, True) for s in self.seats]


def _rows(rows: list[tuple[Any, ...]]) -> SimpleNamespace:
    """A result read through `.tuples()`."""
    return SimpleNamespace(tuples=lambda: rows)


async def _tick(
    monkeypatch: pytest.MonkeyPatch, *, running: Sequence[Job] = (), waiting: list[Job]
) -> StudioTickAdmission:
    """Admit *waiting* jobs, oldest first, beside the *running* ones."""
    held = [
        (job.job_id, job.config, None, None, s.endpoint_id, s.alias, s.slots, seat)
        for job in running
        for s, seat in job.uses()
    ]
    models = {
        s: EndpointModel(endpoint_id=s.endpoint_id, gateway_alias=s.alias)
        for job in waiting
        for s, _ in job.uses()
    }
    queued = [
        (
            job.job_id,
            job.config,
            "harbor_run",
            s.endpoint_id,
            s.slots,
            s.loaded,
            s.alias,
            "qwen",
            s.label,
            ServerKind.LLAMACPP,
            models[s],
            seat,
        )
        for job in waiting
        for s, seat in job.uses()
    ]
    session: Any = SimpleNamespace(
        scalars=AsyncMock(return_value=[]),
        execute=AsyncMock(side_effect=[_rows(held), _rows(queued), []]),
    )
    monkeypatch.setattr(studio_admission, "_record_held_speed_settings", AsyncMock())
    return await studio_admission_for_tick(session)


@pytest.mark.parametrize(
    "agents, others, starts",
    [(3, 1, True), (3, 2, False), (6, 0, True), (6, 1, False)],
    ids=["fits", "one lane short", "more agents than lanes", "server not empty"],
)
async def test_a_team_starts_only_with_a_lane_for_each_agent(
    monkeypatch: pytest.MonkeyPatch, agents: int, others: int, starts: bool
) -> None:
    """Its agents call at once, so a free lane fewer keeps it waiting; more agents than
    the server has lanes need all of them, and no more."""
    team = Job(OLD, seats=(A,) * agents)
    busy = [Job(OTHER, models=(A,), config={"n_concurrent_trials": others})]
    result = await _tick(monkeypatch, running=busy if others else [], waiting=[team])
    assert (OLD in result.reservations) is starts
    if not starts:
        assert result.wait_reasons == {OLD: f"waiting for {min(agents, 4)} lanes on A"}


async def test_a_running_team_is_charged_a_lane_for_each_agent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Three agents leave one of four lanes, though the team is one trial."""
    running = [Job(OTHER, seats=(A, A, A), config={"n_concurrent_trials": 1})]
    waiting = [Job(OLD, models=(A,)), Job(NEW, models=(A,))]
    result = await _tick(monkeypatch, running=running, waiting=waiting)
    assert result.reservations == {OLD: 1}
    assert result.blocked_job_ids == [NEW]


async def test_an_admitted_team_leaves_newer_jobs_what_it_does_not_use(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The stamp stays one trial; the lanes are charged on each server it uses."""
    waiting = [
        Job(OLD, seats=(A, A, A, B)),
        Job(NEW, models=(A,), config={"n_attempts": 5}),
        Job(OTHER, models=(B,), config={"n_attempts": 5}),
    ]
    result = await _tick(monkeypatch, waiting=waiting)
    assert result.reservations == {OLD: 1, NEW: 1, OTHER: 1}


async def test_newer_jobs_do_not_pass_a_team_on_the_server_it_waits_for(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One lane is free on A and the team needs three, so a newer job may not take it.
    B has room, and the team holds nothing there: a newer job on B starts in full."""
    running = [Job(UUID(int=4), models=(A,), config={"n_concurrent_trials": 3})]
    waiting = [
        Job(OLD, seats=(A, A, A, B)),
        Job(NEW, models=(A,)),
        Job(OTHER, models=(B,), config={"n_attempts": 5}),
    ]
    result = await _tick(monkeypatch, running=running, waiting=waiting)
    assert result.blocked_job_ids == [OLD, NEW]
    assert result.reservations == {OTHER: 2}
    assert result.wait_reasons[OLD] == "waiting for 3 lanes on A"


@pytest.mark.parametrize("small_first", [False, True])
async def test_each_model_of_a_server_is_asked_for_all_the_teams_agents_there(
    monkeypatch: pytest.MonkeyPatch, small_first: bool
) -> None:
    """A server's lanes are counted together, so both agents need a free lane on each
    model: the small one has only one of its two free."""
    busy = [Job(OTHER, models=(A,), config={"n_concurrent_trials": 1})]
    seats = (A_SMALL, A) if small_first else (A, A_SMALL)
    result = await _tick(monkeypatch, running=busy, waiting=[Job(OLD, seats=seats)])
    assert result.reservations == {}
    assert result.wait_reasons == {OLD: "waiting for 2 lanes on A"}


@pytest.mark.parametrize("same_first", [False, True])
@pytest.mark.parametrize("busy", [0, 1])
async def test_a_team_on_two_models_larger_than_the_server_needs_all_its_lanes(
    monkeypatch: pytest.MonkeyPatch, busy: int, same_first: bool
) -> None:
    """Three agents on each of two models want six of four lanes: the team starts on an
    empty server, waits beside one busy lane, and newer jobs get no lane either way."""
    seats = (A,) * 3 + (A_SAME,) * 3
    team = Job(OLD, seats=seats[::-1] if same_first else seats)
    other = Job(OTHER, models=(A,), config={"n_concurrent_trials": busy})
    result = await _tick(
        monkeypatch,
        running=[other] if busy else [],
        waiting=[team, Job(NEW, models=(A,))],
    )
    assert result.reservations == ({} if busy else {OLD: 1})
    if busy:
        assert result.wait_reasons[OLD] == "waiting for 4 lanes on A"
    assert NEW in result.blocked_job_ids


@pytest.mark.parametrize("small_first", [False, True])
async def test_a_team_on_two_models_of_a_server_holds_both_models_lanes(
    monkeypatch: pytest.MonkeyPatch, small_first: bool
) -> None:
    """Three agents and one take A's four lanes, in whatever order the rows are read."""
    seats = (A, A, A, A_SMALL)
    team = Job(OLD, seats=seats[::-1] if small_first else seats)
    result = await _tick(monkeypatch, waiting=[team, Job(NEW, models=(A,))])
    assert result.reservations == {OLD: 1}
    assert result.blocked_job_ids == [NEW]


@pytest.mark.parametrize("small_first", [False, True])
async def test_a_team_short_on_one_of_two_models_keeps_the_servers_free_lanes(
    monkeypatch: pytest.MonkeyPatch, small_first: bool
) -> None:
    """Two of A's lanes are free, and none of the small model's: the two stay free."""
    seats = (A, A, A, A_SMALL)
    busy = [Job(OTHER, models=(A,), config={"n_concurrent_trials": 2})]
    team = Job(OLD, seats=seats[::-1] if small_first else seats)
    result = await _tick(
        monkeypatch, running=busy, waiting=[team, Job(NEW, models=(A,))]
    )
    assert result.blocked_job_ids == [OLD, NEW]


@pytest.mark.parametrize("wide_first", [False, True])
async def test_a_waiting_team_keeps_the_free_lanes_of_its_other_model_too(
    monkeypatch: pytest.MonkeyPatch, wide_first: bool
) -> None:
    """The team is short on A's first model only; a newer job on the wide one would hold
    the server's lanes, and so keep the team waiting."""
    seats = (A, A, A, A_WIDE)
    busy = [Job(OTHER, models=(A,), config={"n_concurrent_trials": 3})]
    team = Job(OLD, seats=seats[::-1] if wide_first else seats)
    result = await _tick(
        monkeypatch, running=busy, waiting=[team, Job(NEW, models=(A_WIDE,))]
    )
    assert result.blocked_job_ids == [OLD, NEW]


@pytest.mark.parametrize("started", [False, True])
async def test_a_team_is_charged_the_same_before_and_after_it_starts(
    monkeypatch: pytest.MonkeyPatch, started: bool
) -> None:
    """Three agents on each of two models hold six lanes, so a third model with eight
    has two left."""
    team = Job(OLD, seats=(A,) * 3 + (A_SAME,) * 3)
    newer = Job(NEW, models=(A_WIDE,), config={"n_attempts": 9})
    result = await _tick(
        monkeypatch,
        running=[team] if started else [],
        waiting=[newer] if started else [team, newer],
    )
    assert result.reservations[NEW] == 2


async def test_a_team_waiting_for_a_model_to_load_holds_nobody_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A model may never load, so the team keeps no place where it is short of lanes."""
    running = [Job(UUID(int=4), models=(A,), config={"n_concurrent_trials": 3})]
    waiting = [
        Job(OLD, seats=(A, A, B._replace(loaded=False))),
        Job(NEW, models=(A,)),
    ]
    result = await _tick(monkeypatch, running=running, waiting=waiting)
    assert result.wait_reasons == {OLD: "model not loaded on B"}
    assert result.reservations == {NEW: 1}


async def test_a_job_without_a_team_takes_lanes_as_before(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An agent and judge on one model are one lane, a job takes what is free up to its
    trials, and one that finds none waits without holding the next job back."""
    running = [Job(UUID(int=4), models=(A, A), config={"n_concurrent_trials": 1})]
    waiting = [
        Job(OLD, models=(A, A), config={"n_attempts": 9}),
        Job(NEW, models=(A,)),
        Job(OTHER, models=(B,)),
    ]
    result = await _tick(monkeypatch, running=running, waiting=waiting)
    assert result.reservations == {OLD: 3, OTHER: 1}
    assert result.wait_reasons == {NEW: "waiting for a lane on A"}


async def test_a_team_on_a_changed_model_is_refused_before_it_starts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every seat's frozen model is checked against its endpoint, as a job route is."""
    bindings = [None, {"model": "m"}, {"harness": "pi", "self_hosted": {"entry": "e"}}]
    session: Any = SimpleNamespace(
        execute=AsyncMock(return_value=SimpleNamespace(one_or_none=lambda: None)),
        scalar=AsyncMock(return_value="alice"),
        scalars=AsyncMock(return_value=bindings),
    )
    asked = []

    async def refusal(_: Any, binding: Any, **checks: Any) -> str | None:
        """Refuse the self-hosted seat and note how it was asked."""
        asked.append(checks)
        return "changed" if binding and "self_hosted" in binding else None

    monkeypatch.setattr(studio_admission, "self_hosted_seat_refusal", refusal)
    assert await studio_admission._frozen_route_refusal(session, OLD) == "changed"
    assert asked == [{"user_id": "alice", "require_live": False}] * 3
