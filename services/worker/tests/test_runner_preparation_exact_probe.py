"""Queued exact-digest checks share probes without borrowing another image's proof."""

import asyncio
from copy import copy
from types import SimpleNamespace

import pytest

from ge_core.ports.runner import RunStatus

pytest_plugins = ["test_worker_runner_preparation"]


@pytest.mark.parametrize("recovered", [True, False])
async def test_queued_exact_preparation_releases_callers_before_io(
    preparation, recovered
):
    """Recovered and published images leave one registry task and no held activity."""
    service, job, runner, client, session, _ = preparation
    digest = client.runner_image_result.return_value
    job.runner_image_digest = digest if recovered else None
    entered, release = asyncio.Event(), asyncio.Event()

    async def blocked(*, refresh):
        """Block the actual adapter's exact probe until all queued callers return."""
        assert refresh is True
        entered.set()
        await release.wait()
        return None

    if not recovered:
        runner._probe_mock.side_effect = None
        runner._probe_mock.return_value = "runner_image_behind_contract: old"
        assert await service._runner_image_reasons(runner, queued=True) == (
            ["runner_image_behind_contract: old"],
            None,
        )
        runner._probe_mock.reset_mock()
    runner._probe_mock.side_effect = blocked
    calls = [
        asyncio.create_task(service._prepare_runner_image(session, copy(job)))
        for _ in range(100)
    ]
    await asyncio.wait_for(entered.wait(), 2)
    try:
        done, pending = await asyncio.wait(calls, timeout=0.2)
        assert len(done) == 100 and not pending
        assert all(task.result() == 10 for task in done)
        assert runner._probe_mock.await_count == 1
        assert len(service._runner_probe_tasks) == 1
        assert runner._prepared_runner_image is None
        release.set()
        await asyncio.gather(*service._runner_probe_tasks.values())
        assert await service._prepare_runner_image(session, job) is None
        assert job.runner_image_digest == digest
        assert job.runner_image_run_id == "exact"
        assert job.runner_image_started_at is None
        assert runner._prepared_runner_image is None
        if recovered:
            client.runner_image_result.assert_not_awaited()
        client.start_runner_image.assert_not_awaited()
    finally:
        release.set()
        await asyncio.gather(*calls, return_exceptions=True)
        await asyncio.gather(
            *getattr(service, "_runner_probe_tasks", {}).values(),
            return_exceptions=True,
        )


async def test_exact_probe_evidence_isolated_from_other_digests_and_default(
    preparation,
):
    """Each digest and the configured tag retain their own task-local verdict."""
    service, _, runner, _, _, request = preparation
    digests = [request.repository + "@sha256:" + char * 64 for char in "de"]
    entered = {reference: asyncio.Event() for reference in [None, *digests]}
    release = {reference: asyncio.Event() for reference in [None, *digests]}
    inspected = []

    async def inspect(reference=None):
        """Return distinct evidence while each independent reference is blocked."""
        inspected.append(reference)
        entered[reference].set()
        await release[reference].wait()
        return ([], digests[0]) if reference == digests[0] else (["unhealthy"], None)

    runner.inspect_runner_image = inspect
    try:
        for reference in [None, *digests]:
            reasons, verified = await service._runner_image_reasons(
                runner, queued=True, reference=reference
            )
            assert "probe_failed" in reasons[0] and verified is None
            await entered[reference].wait()
        assert len(service._runner_probe_tasks) == 3
        release[digests[0]].set()
        await service._runner_probe_tasks[(id(runner), digests[0])]
        assert await service._runner_image_reasons(
            runner, queued=True, reference=digests[0]
        ) == ([], digests[0])
        for reference in [None, digests[1]]:
            reasons, verified = await service._runner_image_reasons(
                runner, queued=True, reference=reference
            )
            assert "probe_failed" in reasons[0] and verified is None
            release[reference].set()
        await asyncio.gather(*service._runner_probe_tasks.values())
        for reference in [None, digests[1]]:
            assert await service._runner_image_reasons(
                runner, queued=True, reference=reference
            ) == (["unhealthy"], None)
        assert inspected == [None, *digests]
    finally:
        for event in release.values():
            event.set()
        await asyncio.gather(
            *getattr(service, "_runner_probe_tasks", {}).values(),
            return_exceptions=True,
        )


async def test_running_recovered_image_awaits_a_fresh_probe(preparation):
    """Running preparation waits for fresh metadata despite queued cached success."""
    service, job, runner, client, session, _ = preparation
    digest = client.runner_image_result.return_value
    job.runner_image_digest = digest
    job.status = RunStatus.RUNNING
    service._runner_probe_verdicts = {
        (id(runner), digest): (asyncio.get_running_loop().time() + 1, [], digest)
    }
    entered, release = asyncio.Event(), asyncio.Event()

    async def blocked(*, refresh):
        """Require an awaited adapter read before reporting a transport failure."""
        assert refresh is True
        entered.set()
        await release.wait()
        return "gcpbatch_probe_failed: unavailable"

    runner._probe_mock.side_effect = blocked
    caller = asyncio.create_task(service._prepare_runner_image(session, job))
    try:
        await entered.wait()
        assert not caller.done()
        release.set()
        assert await caller == 10
        assert runner._probe_mock.await_count == 1
        assert job.runner_image_digest == digest
        assert job.runner_image_run_id == "exact"
    finally:
        release.set()
        await asyncio.gather(caller, return_exceptions=True)


async def test_close_gathers_recovered_exact_probe_before_runner_close(preparation):
    """The exact-image watcher is cancelled before its shared transport closes."""
    service, job, runner, client, session, _ = preparation
    job.runner_image_digest = client.runner_image_result.return_value
    entered, stopped = asyncio.Event(), asyncio.Event()

    async def blocked(*, refresh):
        """Keep the registry task alive until shutdown cancels and gathers it."""
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    async def close_runner():
        """Assert transport teardown follows completion of the exact probe task."""
        assert stopped.is_set()

    runner._probe_mock.side_effect = blocked
    runner.close = close_runner
    service._services.runner = runner
    service._services.secrets = SimpleNamespace()
    service._studio_load_jobs = {}
    service._bundle_sweep_later = None
    caller = asyncio.create_task(service._prepare_runner_image(session, job))
    try:
        await entered.wait()
        done, pending = await asyncio.wait([caller], timeout=0.2)
        assert done == {caller} and not pending
        assert caller.result() == 10
        await service.close()
        assert stopped.is_set()
        assert service._runner_probe_tasks == {}
    finally:
        caller.cancel()
        tasks = list(getattr(service, "_runner_probe_tasks", {}).values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(caller, *tasks, return_exceptions=True)
