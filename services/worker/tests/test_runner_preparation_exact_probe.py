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
    entered: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    release = asyncio.Event()

    async def blocked(*, reference):
        """Require an awaited adapter read before reporting a transport failure."""
        assert reference == digest
        entered.set_result(None)
        await release.wait()
        return "gcpbatch_probe_failed: unavailable"

    runner._probe_mock.side_effect = blocked
    caller = asyncio.create_task(service._prepare_runner_image(session, job))
    try:
        await asyncio.wait((entered, caller), return_when=asyncio.FIRST_COMPLETED)
        if caller.done():
            caller.result()
        assert not caller.done(), "preparation finished before the probe was released"
        release.set()
        assert await caller == HOLD_RETRY
        assert runner._probe_mock.await_count == 1
        assert job.runner_image_digest == digest
        assert job.runner_image_run_id == "exact"
    finally:
        entered.cancel()
        release.set()
        await asyncio.gather(caller, return_exceptions=True)
