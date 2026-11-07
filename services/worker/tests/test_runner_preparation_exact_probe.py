"""A phase boundary probes its recovered exact image afresh before using it."""

import asyncio

from ge_core.ports.runner import RunStatus
from ge_worker.service import HOLD_RETRY

pytest_plugins = ["test_worker_runner_preparation"]


async def test_running_recovered_image_awaits_a_fresh_probe(preparation):
    """Running preparation waits for a fresh registry read of its stored digest."""
    service, job, runner, client, session, _ = preparation
    digest = client.runner_image_result.return_value
    job.runner_image_digest = digest
    job.status = RunStatus.RUNNING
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
        assert await caller == HOLD_RETRY
        assert runner._probe_mock.await_count == 1
        assert job.runner_image_digest == digest
        assert job.runner_image_run_id == "exact"
    finally:
        release.set()
        await asyncio.gather(caller, return_exceptions=True)
