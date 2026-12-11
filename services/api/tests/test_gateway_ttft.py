"""A gateway-routed job's calls to its own model become per-trial first-token delays:
each call goes to the one trial whose agent window holds it (ADR-0033)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

from score_projection_support import array_binds
from session_reads_support import Rows

from ge_api.services.gateway_ttft import (
    GatewayCall,
    TrialTtft,
    agent_windows,
    place_calls,
    trial_ttft,
)
from ge_cli_core.models.model_shapes import login_deployment_alias, serves_model

T1 = UUID("00000000-0000-0000-0000-0000000000a1")
T2 = UUID("00000000-0000-0000-0000-0000000000a2")
JOB = UUID("00000000-0000-0000-0000-0000000000b1")
BASE = datetime(2026, 12, 11, 10, 0, tzinfo=UTC)


def _at(seconds: float) -> datetime:
    """A moment *seconds* after 10:00 UTC."""
    return BASE + timedelta(seconds=seconds)


def _call(seconds: float, ttft_ms: float | None = 500, **fields: str) -> GatewayCall:
    """A call started at *seconds*, its first token *ttft_ms* later, or none."""
    first = None if ttft_ms is None else _at(seconds) + timedelta(milliseconds=ttft_ms)
    return GatewayCall(_at(seconds), first, **fields)


def _phase(start: float, end: float) -> dict[str, str]:
    """A Harbor `TimingInfo` from *start* to *end* seconds, as the payload stores it."""
    return {"started_at": _at(start).isoformat(), "finished_at": _at(end).isoformat()}


def test_a_call_goes_to_the_trial_whose_window_holds_it_ends_included():
    """Calls at a window's first and last instant are its trial's; a call in no
    window, such as a verifier's after the agent, is no trial's."""
    windows = {T1: [(_at(0), _at(10))], T2: [(_at(20), _at(30))]}
    calls = [_call(0), _call(10), _call(25), _call(15), _call(40)]
    placed = place_calls(windows, calls)
    assert placed == {T1: [calls[0], calls[1]], T2: [calls[2]]}


def test_a_call_in_overlapping_windows_follows_its_sessions_other_calls():
    """Where two trials run at once, a call goes to the trial its session's calls
    outside the overlap sit in, and stays unplaced without such a session."""
    windows = {T1: [(_at(0), _at(20))], T2: [(_at(10), _at(30))]}
    own = _call(5, session="s1")
    shared = _call(15, session="s1")
    nobody = _call(16)
    other = _call(25, session="s2")
    placed = place_calls(windows, [own, shared, nobody, other])
    assert placed == {T1: [own, shared], T2: [other]}


def test_a_session_seen_in_two_trials_places_no_shared_call():
    """A session whose clear calls sit in both trials decides nothing."""
    windows = {T1: [(_at(0), _at(20))], T2: [(_at(10), _at(30))]}
    calls = [_call(5, session="s"), _call(15, session="s"), _call(25, session="s")]
    placed = place_calls(windows, calls)
    assert placed == {T1: [calls[0]], T2: [calls[2]]}


def test_a_call_that_names_a_trial_goes_to_it():
    """A call carrying a trial id of the job is that trial's, even where another
    trial's window also holds it."""
    windows = {T1: [(_at(0), _at(20))], T2: [(_at(10), _at(30))]}
    named = _call(15, trial_id=str(T2).upper())
    assert place_calls(windows, [named]) == {T2: [named]}


def test_agent_windows_read_the_phase_else_each_agent_step():
    """The whole agent phase wins; without it each step that started an agent counts,
    and a skipped, malformed or unordered timing is no window."""
    assert agent_windows(_phase(0, 9), None) == [(_at(0), _at(9))]
    steps = [
        {"agent_execution": _phase(0, 5)},
        {"agent_execution": _phase(6, 7), "agent_skipped": True},
        {"agent_execution": _phase(9, 8)},
        {"agent_execution": _phase(10, 12)},
        "not a step",
    ]
    assert agent_windows(None, steps) == [(_at(0), _at(5)), (_at(10), _at(12))]
    naive = {"started_at": "2026-12-11T10:00:00", "finished_at": "2026-12-11T10:00:01"}
    assert agent_windows(naive, None) == [(_at(0), _at(1))]
    assert agent_windows("nope", "nope") == []


async def test_only_calls_to_the_jobs_own_model_become_delays():
    """A call to another model, such as the judge's, is not counted; a call that
    streamed no first token is counted as a call with no delay."""
    job = str(JOB)
    session: Any = SimpleNamespace(
        execute=AsyncMock(
            side_effect=[
                Rows([SimpleNamespace(job_id=JOB, model="agent-model")]),
                Rows(
                    [
                        SimpleNamespace(
                            job_id=job,
                            model=model,
                            started_at=_at(seconds),
                            first_token_at=first,
                            session=None,
                            trial_id=None,
                        )
                        for model, seconds, first in [
                            ("agent-model", 1, _at(1.25)),
                            ("agent-model", 2, None),
                            ("judge-model", 3, _at(3.1)),
                        ]
                    ]
                ),
                Rows(
                    [
                        SimpleNamespace(
                            trial_id=T1,
                            job_id=JOB,
                            agent_execution=_phase(0, 10),
                            step_results=None,
                        )
                    ]
                ),
            ]
        )
    )
    assert await trial_ttft(session, {JOB}) == {T1: TrialTtft((250.0,), 2)}
    assert (job,) in array_binds(session.execute.await_args_list[1].args[0])


async def test_a_login_routed_call_counts_under_its_deployment_alias():
    """The gateway stores a login-routed call under the login's alias for the model, as
    33 calls of 2 routed benchmark jobs were (2026-12-11); another model's is not."""
    model = "openrouter/deepseek/deepseek-v4.1-flash-1017"
    login = UUID("817dec7b-266a-4235-b146-8ca159b42464")
    calls = [
        (login_deployment_alias(login, model), 1, _at(1.5)),
        (login_deployment_alias(login, "openrouter/judge"), 2, _at(2.1)),
    ]
    session: Any = SimpleNamespace(
        execute=AsyncMock(
            side_effect=[
                Rows([SimpleNamespace(job_id=JOB, model=model)]),
                Rows(
                    [
                        SimpleNamespace(
                            job_id=str(JOB),
                            model=stored,
                            started_at=_at(seconds),
                            first_token_at=first,
                            session=None,
                            trial_id=None,
                        )
                        for stored, seconds, first in calls
                    ]
                ),
                Rows(
                    [
                        SimpleNamespace(
                            trial_id=T1,
                            job_id=JOB,
                            agent_execution=_phase(0, 10),
                            step_results=None,
                        )
                    ]
                ),
            ]
        )
    )
    assert await trial_ttft(session, {JOB}) == {T1: TrialTtft((500.0,), 1)}


def test_a_stored_model_serves_the_route_model_by_name_or_login_alias_only():
    """Neither another model's alias nor a malformed one is the route's model."""
    login = UUID("817dec7b-266a-4235-b146-8ca159b42464")
    alias = login_deployment_alias(login, "m")
    assert [serves_model(s, "m") for s in ("m", alias)] == [True, True]
    others = [
        login_deployment_alias(login, "n"),
        alias.replace("ge-own-", "ge-x-"),
        "mm",
    ]
    assert [serves_model(s, "m") for s in others] == [False, False, False]


async def test_a_job_with_no_gateway_route_reads_no_call_record():
    """Jobs that did not run through the gateway stop at the route read."""
    session: Any = SimpleNamespace(execute=AsyncMock(return_value=Rows([])))
    assert await trial_ttft(session, {JOB}) == {}
    session.execute.assert_awaited_once()
    assert (JOB,) in array_binds(session.execute.await_args.args[0])
