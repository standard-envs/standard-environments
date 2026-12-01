"""Shared live evidence follows the exact execution grant throughout streaming."""

from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from custom_benchmark_rounds_api_support import (
    OWNER,
    STRANGER,
    _benchmark,
    _group,
    _trial,
)
from starlette.requests import Request

from ge_api.db.tables import RunGroup, RunGroupJob
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.routers import trials as router
from ge_api.services.task_qa_commands import COMMAND_CHANNEL, command_wakes
from ge_api.services.trial_stream import (
    RelayTrialStream,
    ResolvedTrialStream,
    _may_read_job_stream,
    may_continue_trial_stream,
)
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


async def test_an_idle_shared_stream_stops_on_a_revoking_hint(
    session, users, monkeypatch
):
    """A revoked grant ends an idle stream through the hint its trigger sends, with no
    timer between the revocation and the close, and nothing more is delivered."""
    import asyncio
    import sys

    job, trial, grant, resolved = await _shared(session)
    job.status = RunStatus.RUNNING
    await session.flush()
    sleeps: list[float] = []
    original_sleep = asyncio.sleep

    async def spy(delay, *args):
        """Record every delay the trials router asks for."""
        if delay > 0 and "routers/trials.py" in sys._getframe(1).f_code.co_filename:
            sleeps.append(delay)
        return await original_sleep(delay, *args)

    monkeypatch.setattr(asyncio, "sleep", spy)

    class Reader:
        """One step at the first read, then an idle bucket."""

        def __init__(self):
            """Start with no reads."""
            self.reads = 0

        async def steps(self, name, *, after_sequence, after_step):
            """Offer one step once."""
            self.reads += 1
            if self.reads > 1:
                return [], after_sequence
            return [
                {"step_id": after_step + 1, "role": "assistant", "content": "visible"}
            ], after_sequence + 1

        async def meta(self, name):
            """The VM still reports a running trial."""
            return resolved.meta

    reader = Reader()
    relay = RelayTrialStream(None, reader, trial.trial_name)
    object.__setattr__(resolved, "relay", relay)

    async def resolve(*args, **kwargs):
        """Use the persisted execution with an in-memory artifact reader."""
        return resolved

    async def no_close():
        """Keep the fixture transaction available to stream reauthorization."""
        return None

    @asynccontextmanager
    async def factory():
        """Read the same flushed transaction on each authorization."""
        yield session

    monkeypatch.setattr(router, "resolve_trial_stream", resolve)
    monkeypatch.setattr(session, "close", no_close)
    state = SimpleNamespace(sessionmaker=factory)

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
    assert "event: state" in await anext(iterator)
    await session.delete(grant)
    await session.flush()
    # The flushed fixture session never commits, so the `custom_benchmark_shares`
    # trigger's hint is delivered by hand (committed triggers: test_trial_stream_hints).
    group_benchmark = await session.scalar(
        sa.select(RunGroup.custom_benchmark_id)
        .join(RunGroupJob, RunGroupJob.group_id == RunGroup.group_id)
        .where(RunGroupJob.job_id == job.job_id)
    )
    command_wakes.receive(None, 0, COMMAND_CHANNEL, f"benchmark:{group_benchmark}")
    remaining = [event async for event in iterator]
    assert not any("event: step" in event for event in remaining)
    assert relay.closed
    assert sleeps == []


@pytest.mark.parametrize("retry", [False, True])
async def test_the_stream_scopes_its_hints_to_what_its_grant_rests_on(
    session, users, retry
):
    """The viewer, the job and (for a retry) the job it descends from, their group and
    benchmark and task, in the vocabulary the `AUTH_TABLES` triggers emit."""
    from ge_api.services.trial_stream import trial_stream_subjects

    job, trial, grant, resolved = await _shared(session, retry=retry)
    recipient = Principal(user_id=STRANGER, role=Role.CONTRIBUTOR)
    group = await session.scalar(
        sa.select(RunGroupJob.group_id).where(
            RunGroupJob.job_id == (job.retry_of_job_id or job.job_id)
        )
    )

    subjects = await trial_stream_subjects(session, recipient, resolved)

    assert {
        f"user:{STRANGER}",
        f"job:{job.job_id}",
        f"trial:{trial.trial_id}",
        f"group:{group}",
        f"benchmark:{grant.benchmark_id}",
        f"task:{job.task_id}",
    } <= subjects
    if retry:
        assert f"job:{job.retry_of_job_id}" in subjects
    unrelated = {s for s in subjects if s.startswith(("job:", "group:"))}
    assert all(
        s in {f"job:{job.job_id}", f"job:{job.retry_of_job_id}", f"group:{group}"}
        for s in unrelated
    )
