"""Shared live evidence follows the exact execution grant throughout streaming."""

from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from starlette.requests import Request
from test_custom_benchmark_rounds_api import OWNER, STRANGER, _benchmark, _group, _trial

from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.routers import trials as router
from ge_api.services import task_share_invalidation
from ge_api.services.trial_stream import (
    RelayTrialStream,
    ResolvedTrialStream,
    _may_read_job_stream,
    may_continue_trial_stream,
)
from ge_api.services.trial_stream_auth_cache import TrialStreamAuthorizationCache
from ge_core.live_trajectory import LiveStreamMeta, LiveStreamState, make_stream_ref
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus


async def _shared(session, can_edit=False, retry=False):
    """Persist a shared execution, optionally a retry outside direct group members."""
    benchmark, tasks = await _benchmark(session, 1)
    group = await _group(session, benchmark, tasks)
    job, trial = await _trial(session, group, tasks[0])
    if retry:
        job, trial = await _trial(session, group, tasks[0], retry_of=job, member=False)
    grant = CustomBenchmarkShare(
        benchmark_id=benchmark.benchmark_id,
        user_id=STRANGER,
        can_edit=can_edit,
        granted_by=OWNER,
    )
    session.add(grant)
    await session.flush()
    meta = LiveStreamMeta(
        stream_ref=make_stream_ref(job.job_id, trial.trial_name),
        trial_name=trial.trial_name,
        agent_name="nop",
        model_name="none",
        state=LiveStreamState.RUNNING,
        last_step_id=0,
        trial_id=trial.trial_id,
    )
    resolved = ResolvedTrialStream(
        None, meta, job.job_id, None, job.task_id, trial_name=trial.trial_name
    )
    return job, trial, grant, resolved


@pytest.mark.parametrize("can_edit", [False, True])
@pytest.mark.parametrize("retry", [False, True])
async def test_shared_stream_exact_privacy_and_revocation(
    session, users, can_edit, retry
):
    """View/Edit grants include retry lineage but never override execution privacy."""
    job, trial, grant, resolved = await _shared(session, can_edit, retry)
    recipient = Principal(user_id=STRANGER, role=Role.CONTRIBUTOR)

    async def allowed(principal):
        """Exercise the resolver's authorization boundary before opening artifacts."""
        return (
            await _may_read_job_stream(session, principal, job, trial, trial.trial_name)
        )[0]

    assert await allowed(recipient)
    assert await may_continue_trial_stream(session, recipient, resolved)
    assert not await allowed(Principal(user_id="dev-lab", role=Role.CONTRIBUTOR))
    for private_kind in ("job", "trial"):
        job.harbor_job_config = {"owner_only": private_kind == "job"}
        trial.owner_only = private_kind == "trial"
        await session.flush()
        for principal in (recipient, Principal(user_id="dev-admin", role=Role.ADMIN)):
            assert not await allowed(principal)
            assert not await may_continue_trial_stream(session, principal, resolved)
        assert await allowed(Principal(user_id=OWNER, role=Role.CONTRIBUTOR))
    job.harbor_job_config = {}
    trial.owner_only = False
    await session.delete(grant)
    await session.flush()
    assert not await allowed(recipient)
    assert not await may_continue_trial_stream(session, recipient, resolved)


async def test_open_shared_stream_stops_on_recipient_invalidation(
    session, users, monkeypatch
):
    """A flushed revoke and local invalidation stop the next SSE batch immediately."""
    job, trial, grant, resolved = await _shared(session)
    job.status = RunStatus.RUNNING
    await session.flush()
    cache = TrialStreamAuthorizationCache(ttl_seconds=3600)
    monkeypatch.setattr(
        task_share_invalidation, "trial_stream_authorization_cache", cache
    )

    class Reader:
        """Advance immediately, then end deterministically even under the old bypass."""

        async def steps(self, name, *, after_sequence, after_step):
            """Offer one more preview step on each authorized poll."""
            return [
                {"step_id": after_step + 1, "role": "assistant", "content": "visible"}
            ], after_sequence + 1

        async def meta(self, name):
            """Bound the failing pre-fix stream without sleep or a live provider."""
            return resolved.meta.model_copy(
                update={"state": LiveStreamState.UNSUPPORTED}
            )

    relay = RelayTrialStream(None, Reader(), trial.trial_name)
    object.__setattr__(resolved, "relay", relay)

    async def resolve(*args, **kwargs):
        """Use the persisted execution with an in-memory artifact reader."""
        return resolved

    async def no_close():
        """Keep the fixture transaction available to stream reauthorization."""
        return None

    @asynccontextmanager
    async def factory():
        """Read the same flushed transaction on each authorization poll."""
        yield session

    monkeypatch.setattr(router, "resolve_trial_stream", resolve)
    monkeypatch.setattr(session, "close", no_close)
    state = SimpleNamespace(
        sessionmaker=factory, trial_stream_authorization_cache=cache
    )

    async def receive():
        """Keep the simulated HTTP peer connected."""
        return {"type": "http.request", "body": b""}

    request = Request(
        {"type": "http", "headers": [], "app": SimpleNamespace(state=state)}, receive
    )
    response = await router.stream_trial(
        request,
        Principal(user_id=STRANGER, role=Role.CONTRIBUTOR),
        session,
        None,
        None,
        None,
        None,
        resolved.meta.stream_ref,
    )
    iterator = response.body_iterator
    assert "event: step" in await anext(iterator)
    await session.delete(grant)
    await session.flush()
    await task_share_invalidation.invalidate_user_share_authorization(session, STRANGER)
    remaining = [event async for event in iterator]
    assert not any("event: step" in event for event in remaining)
    assert relay.closed
