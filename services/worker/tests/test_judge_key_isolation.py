"""STA-101 (TM-26): a gateway-judged run's agent key never reaches the judge alias;
the verifier gets a judge-only key of its own. Mocked, no database."""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from judge_gateway_stubs import (
    JUDGE_MODEL,
    KeyMinter,
    _job,
    _launchable,
    _route,
    _service,
)

import ge_worker.service as worker_service
from ge_core.ports.gateway_route import (
    GatewayRoute,
    GatewayRouteRequest,
)
from ge_core.run_plugins import JUDGE_ROLE, role_route_id
from ge_worker import store
from ge_worker.service import _forget_agent_token_without_judge_key


async def test_the_verifier_gets_a_judge_only_key_minted_beside_the_agents() -> None:
    """The judge key is a second key, named by the job's judge role, whose only
    model is the judge alias; the verifier runtime is that key, not the agent's."""
    gateway = KeyMinter()
    job_id = uuid4()
    route = _route(gateway, job_id)
    judge_id = role_route_id(job_id, JUDGE_ROLE)

    runtime = await _service(gateway)._judge_gateway_runtime(
        None, _job(route), None, None
    )

    assert gateway.prepared == [
        GatewayRouteRequest(
            job_id=judge_id, user_id="dev-contributor", model=JUDGE_MODEL
        )
    ]
    assert route.judge_token_id == f"token-{judge_id}"
    assert runtime is not None
    assert runtime.key == f"sk-{judge_id}"
    assert runtime.key != f"sk-{job_id}"


async def test_a_relaunch_reuses_the_minted_judge_key() -> None:
    """A judge key already minted is read back, never minted twice."""
    gateway = KeyMinter()
    job_id = uuid4()
    judge_id = role_route_id(job_id, JUDGE_ROLE)
    route = _route(gateway, job_id, judge_token_id=f"token-{judge_id}")

    runtime = await _service(gateway)._judge_gateway_runtime(
        None, _job(route), None, None
    )

    assert gateway.prepared == []
    assert runtime is not None and runtime.key == f"sk-{judge_id}"


async def test_a_judge_key_minted_under_another_name_is_revoked_and_refused() -> None:
    """A gateway that answers with a key other than the route's is not trusted."""

    class Stray(KeyMinter):
        """Mints under an alias the route never named."""

        async def prepare(self, request: GatewayRouteRequest) -> GatewayRoute:
            """Mint, then answer with a stray alias."""
            route = await super().prepare(request)
            return replace(route, key_alias="ge-job-stray")

    gateway = Stray()
    route = _route(gateway, uuid4())

    try:
        await _service(gateway)._judge_gateway_runtime(None, _job(route), None, None)
    except RuntimeError as exc:
        assert "disagreed" in str(exc)
    else:
        raise AssertionError("a stray judge key was accepted")
    assert [released.key_alias for released in gateway.released] == ["ge-job-stray"]
    assert route.judge_token_id is None


@pytest.mark.parametrize("key", ["agent", "judge"])
async def test_a_job_writes_no_key_where_its_stored_route_names_none(key: str) -> None:
    """Its route is stored before launch and names one gateway's refs, so a key on any
    other gateway would be a secret the cleanup may delete."""
    gateway = KeyMinter()
    route = _route(gateway, uuid4())
    route.gateway_id, route.token_id = "gateway-before", None
    service = _service(gateway)

    with pytest.raises(RuntimeError, match="gateway route manager is unavailable"):
        if key == "agent":
            await service._gateway_runtime(None, _job(route))
        else:
            await service._judge_gateway_runtime(None, _job(route), None, None)

    assert gateway.prepared == []


async def test_a_route_without_a_judge_key_gives_the_verifier_none() -> None:
    """A route that names no judge key gets no judge-only key minted for it."""
    gateway = KeyMinter()
    route = _route(gateway, uuid4(), judge_key=False)

    runtime = await _service(gateway)._judge_gateway_runtime(
        None, _job(route), None, None
    )

    assert runtime is None
    assert gateway.prepared == []


async def test_release_revokes_the_judge_key_with_the_agents() -> None:
    """A finished job revokes both keys before its route is marked released."""
    gateway = KeyMinter()
    job_id = uuid4()
    judge_id = role_route_id(job_id, JUDGE_ROLE)
    route = _route(gateway, job_id, judge_token_id=f"token-{judge_id}")

    released = await _service(gateway)._release_gateway_route(_job(route))

    assert released is True
    assert [(r.key_alias, r.token_id) for r in gateway.released] == [
        (f"ge-job-{job_id}", f"token-{job_id}"),
        (f"ge-job-{judge_id}", f"token-{judge_id}"),
    ]
    assert route.released_at is not None


async def test_a_failed_agent_revoke_still_revokes_the_judge_key() -> None:
    """A failed agent revoke still revokes the judge key, and the route stays for the
    cleanup pass to retry."""
    gateway = KeyMinter(failed_releases=1)
    job_id = uuid4()
    judge_id = role_route_id(job_id, JUDGE_ROLE)
    route = _route(gateway, job_id, judge_token_id="token-judge")
    route.release_attempts = 0

    released = await _service(gateway)._release_gateway_route(_job(route))

    assert released is False
    assert [r.key_alias for r in gateway.released] == [
        f"ge-job-{job_id}",
        f"ge-job-{judge_id}",
    ]
    assert route.released_at is None
    assert route.release_attempts == 1


class JudgeCleanupFails(KeyMinter):
    """A gateway that revokes the judge key, then fails its cleanup, every time."""

    async def release(self, route: GatewayRoute) -> None:
        """Record *route*'s revoke; raise for a judge key, never for an agent's."""
        self.released.append(route)
        if route.key_alias != f"ge-job-{self.agent_job_id}":
            raise OSError("secret delete failed")


async def test_a_judge_cleanup_that_keeps_failing_still_revokes_the_agent_key() -> None:
    """A hostile run holds the agent's key, so a judge release that fails on every
    retry must not leave that key live."""
    gateway = JudgeCleanupFails()
    job_id = uuid4()
    gateway.agent_job_id = job_id
    route = _route(gateway, job_id, judge_token_id="token-judge")
    route.release_attempts = 0

    released = await _service(gateway)._release_gateway_route(_job(route))

    assert released is False
    assert f"ge-job-{job_id}" in [r.key_alias for r in gateway.released]
    assert route.released_at is None
    assert route.release_attempts == 1


def test_a_failed_launch_forgets_an_agent_token_minted_without_its_judge_key() -> None:
    """The relaunch then mints both keys behind the agent mint's own lock; a route
    with both keys, or with no judge key, keeps its token."""
    gateway = KeyMinter()
    job_id = uuid4()
    half = _route(gateway, job_id)
    both = _route(gateway, job_id, judge_token_id="token-judge")
    legacy = _route(gateway, job_id, judge_key=False)

    for route in (half, both, legacy, None):
        _forget_agent_token_without_judge_key(route)

    assert half.token_id is None
    assert both.token_id == f"token-{job_id}"
    assert legacy.token_id == f"token-{job_id}"


class OrderedMinter(KeyMinter):
    """Records each mint in *events*; fails the judge mint *failed_judge_mints* times
    before minting it."""

    def __init__(self, events: list[str], *, failed_judge_mints: int = 0) -> None:
        """Share *events* with the session, so lock and mint order can be read."""
        super().__init__()
        self.events = events
        self.failed_judge_mints = failed_judge_mints

    async def prepare(self, request: GatewayRouteRequest) -> GatewayRoute:
        """Record the mint, then mint, or fail it while the judge's mints fail."""
        self.events.append(f"mint {request.job_id}")
        if request.model == JUDGE_MODEL and self.failed_judge_mints:
            self.failed_judge_mints -= 1
            raise OSError("proxy unavailable")
        return await super().prepare(request)


def _locking_session(job: SimpleNamespace, events: list[str]) -> SimpleNamespace:
    """A session that answers the locked job read, then the route re-read, recording
    a FOR UPDATE read as "lock"; it has no commit, so none can run between mints."""
    rows = iter([job, job.gateway_route])

    async def scalar(statement: Any) -> Any:
        """Record whether *statement* locks, and answer the next row."""
        events.append("lock" if statement._for_update_arg is not None else "read")
        return next(rows)

    return SimpleNamespace(scalar=scalar)


async def _launch(service: Any, job: SimpleNamespace, session: Any) -> Any:
    """The launch's gateway step, as `claim_and_launch` calls it."""
    return await service._launch_gateway_runtimes(
        session,
        job,
        pledge_quote=None,
        judge_credential_id=None,
        judge_selector=None,
    )


async def test_a_launch_mints_the_judge_key_behind_the_agent_mints_lock() -> None:
    """A fresh route takes the job-row lock, then mints the agent's key and the
    judge's in that one transaction."""
    events: list[str] = []
    gateway = OrderedMinter(events)
    job_id = uuid4()
    judge_id = role_route_id(job_id, JUDGE_ROLE)
    job = _job(_route(gateway, job_id, token_id=None, protocol="openai_compatible"))
    job.workflow_run_id = "run-owner"

    agent, judge = await _launch(_service(gateway), job, _locking_session(job, events))

    assert events == ["lock", "read", f"mint {job_id}", f"mint {judge_id}"]
    assert agent.key == f"sk-{job_id}"
    assert judge.key == f"sk-{judge_id}"
    assert job.gateway_route.token_id == f"token-{job_id}"
    assert job.gateway_route.judge_token_id == f"token-{judge_id}"


async def test_a_failed_judge_mint_never_leaves_a_launch_on_the_fallback() -> None:
    """A launch whose judge mint fails keeps no agent token, so its relaunch takes
    the lock and mints both keys instead of judging on the agent's key."""
    events: list[str] = []
    gateway = OrderedMinter(events, failed_judge_mints=1)
    job_id = uuid4()
    judge_id = role_route_id(job_id, JUDGE_ROLE)
    job = _job(_route(gateway, job_id, token_id=None, protocol="openai_compatible"))
    job.workflow_run_id = "run-owner"
    service = _service(gateway)

    try:
        await _launch(service, job, _locking_session(job, events))
    except OSError:
        pass
    else:
        raise AssertionError("the failed judge mint was not raised")
    assert job.gateway_route.token_id is None
    events.clear()

    agent, judge = await _launch(service, job, _locking_session(job, events))

    assert events == ["lock", "read", f"mint {job_id}", f"mint {judge_id}"]
    assert agent.key == f"sk-{job_id}"
    assert judge is not None and judge.key == f"sk-{judge_id}"


async def test_a_route_with_an_agent_key_and_no_judge_key_gets_the_judge_key() -> None:
    """A route that names a judge key but holds only an agent token gets the judge key
    minted, never a verifier left on the agent's key."""
    events: list[str] = []
    gateway = OrderedMinter(events)
    route = _route(gateway, uuid4(), protocol="openai_compatible")
    judge_id = role_route_id(route.job_id, JUDGE_ROLE)
    job = _job(route)
    job.workflow_run_id = "run-owner"

    agent, judge = await _launch(_service(gateway), job, _locking_session(job, events))

    assert agent.key == f"sk-{route.job_id}"
    assert judge is not None and judge.key == f"sk-{judge_id}"
    assert events == [f"mint {judge_id}"]
    assert route.judge_token_id == f"token-{judge_id}"


async def test_a_partial_release_is_finished_by_the_next_release() -> None:
    """A release that revoked only the judge key leaves the route unreleased; the next
    try asks for both keys again and then marks the route released."""
    gateway = KeyMinter(failed_releases=1)
    job_id = uuid4()
    judge_id = role_route_id(job_id, JUDGE_ROLE)
    route = _route(gateway, job_id, judge_token_id=f"token-{judge_id}")
    route.release_attempts = 0
    service = _service(gateway)

    assert await service._release_gateway_route(_job(route)) is False
    assert route.released_at is None and route.release_error is not None
    gateway.released.clear()

    assert await service._release_gateway_route(_job(route)) is True
    assert [r.key_alias for r in gateway.released] == [
        f"ge-job-{job_id}",
        f"ge-job-{judge_id}",
    ]
    assert route.released_at is not None and route.release_error is None


async def test_the_runner_gets_the_judge_only_key_for_the_verifier_at_launch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`claim_and_launch` on a fresh gateway-judged route submits a spec whose
    verifier runtime is the judge-only key and whose agent runtime is the agent's."""
    gateway = KeyMinter()
    job_id = uuid4()
    judge_id = role_route_id(job_id, JUDGE_ROLE)
    route = _route(gateway, job_id, token_id=None, protocol="openai_compatible")
    job = _launchable(_job(route))
    service = _service(gateway)
    service._services.settings.bundle_root = None
    service._services.storage = None
    runner = SimpleNamespace(submit=AsyncMock(side_effect=store.StaleRun("stop")))
    answers: dict[str, Any] = {
        "_stopped_before_launch": False,
        "_owner_suspended": False,
        "_prepare_pledge_quote": None,
        "_capture_log_redaction_context": None,
        "_bound_bundle_cache": None,
        "_task_secret_names": (),
        "_task_secrets": ({}, ()),
        "_require_launch_owner": None,
        "_prepared_launch_runner": runner,
    }
    for name, value in answers.items():
        setattr(service, name, AsyncMock(return_value=value))
    service._runner_for = lambda _job: runner
    service._placement_observer = lambda _job, _runner: None
    monkeypatch.setattr(worker_service, "prepare_task_job", AsyncMock())
    monkeypatch.setattr(worker_service, "prepare_grading_retry", AsyncMock())
    rows = iter(
        [job, job, route]
    )  # the claim re-read, then the mint's lock and re-read
    session = SimpleNamespace(
        scalar=AsyncMock(side_effect=lambda _statement: next(rows)), commit=AsyncMock()
    )

    with pytest.raises(store.StaleRun):
        await service.claim_and_launch(session, claimed_job=job, run_id="run-owner")

    spec = runner.submit.await_args.args[0]
    assert spec.gateway_runtime.key == f"sk-{job_id}"
    assert spec.judge_gateway_runtime.key == f"sk-{judge_id}"
