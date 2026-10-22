"""Queued jobs share a completed runner probe until it is twenty seconds old."""

import asyncio
from types import SimpleNamespace

import pytest

pytest_plugins = ["test_worker_runner_preparation"]


@pytest.fixture
def probe_clock(monkeypatch):
    """Control only the worker's probe clock without changing event-loop scheduling."""
    clock = [100.0]
    worker_asyncio = SimpleNamespace(**vars(asyncio))
    worker_asyncio.get_running_loop = lambda: SimpleNamespace(time=lambda: clock[0])
    monkeypatch.setattr("ge_worker.service.asyncio", worker_asyncio)
    return clock


@pytest.mark.parametrize("exact", [False, True])
@pytest.mark.parametrize("healthy", [False, True])
async def test_abandoned_completed_probe_expires(
    preparation, probe_clock, exact, healthy
):
    """A completed result older than twenty seconds triggers fresh registry I/O."""
    service, _, runner, client, _, _ = preparation
    digest = client.runner_image_result.return_value
    reference = digest if exact else None
    key = (id(runner), reference)
    release = asyncio.Event()

    async def probe(*, refresh):
        """Hold each real adapter inspection until the test releases its response."""
        assert refresh is True
        await release.wait()
        return None if healthy else "gcpbatch_probe_failed: unavailable"

    runner._probe_mock.side_effect = probe
    try:
        reasons, verified = await service._runner_image_reasons(
            runner, queued=True, reference=reference
        )
        assert reasons and "inspection pending" in reasons[0] and verified is None
        first = service._runner_probe_tasks[key]
        release.set()
        await first
        await asyncio.sleep(0)
        release.clear()
        probe_clock[0] += 22
        reasons, verified = await service._runner_image_reasons(
            runner, queued=True, reference=reference
        )
        assert reasons and "inspection pending" in reasons[0] and verified is None
        assert runner._probe_mock.await_count == 2
        assert service._runner_probe_tasks[key] is not first
        assert runner._prepared_runner_image is None
    finally:
        release.set()
        await asyncio.gather(
            *service._runner_probe_tasks.values(), return_exceptions=True
        )


@pytest.mark.parametrize("exact", [False, True])
async def test_normal_look_consumes_once_then_sharing_ttl_expires(
    preparation, probe_clock, exact
):
    """A ten-second look consumes completion; the verdict expires twenty seconds on."""
    service, _, runner, client, _, _ = preparation
    digest = client.runner_image_result.return_value
    reference = digest if exact else None
    key = (id(runner), reference)
    release = asyncio.Event()

    async def probe(*, refresh):
        """Return the actual adapter's captured digest after a bounded registry wait."""
        assert refresh is True
        await release.wait()
        return None

    runner._probe_mock.side_effect = probe
    try:
        reasons, verified = await service._runner_image_reasons(
            runner, queued=True, reference=reference
        )
        assert reasons and "inspection pending" in reasons[0] and verified is None
        release.set()
        await service._runner_probe_tasks[key]
        await asyncio.sleep(0)
        assert service._runner_probe_verdicts[key][0] == probe_clock[0] + 20
        probe_clock[0] += 10
        assert await service._runner_image_reasons(
            runner, queued=True, reference=reference
        ) == ([], digest)
        assert runner._probe_mock.await_count == 1
        assert key not in service._runner_probe_tasks
        expires_at = service._runner_probe_verdicts[key][0]
        assert expires_at == probe_clock[0] + 10
        release.clear()
        probe_clock[0] += 9.5
        assert await service._runner_image_reasons(
            runner, queued=True, reference=reference
        ) == ([], digest)
        assert service._runner_probe_verdicts[key][0] == expires_at
        assert runner._probe_mock.await_count == 1
        probe_clock[0] += 1
        reasons, verified = await service._runner_image_reasons(
            runner, queued=True, reference=reference
        )
        assert reasons and "inspection pending" in reasons[0] and verified is None
        assert runner._probe_mock.await_count == 2
    finally:
        release.set()
        await asyncio.gather(
            *service._runner_probe_tasks.values(), return_exceptions=True
        )


async def test_unexpected_completed_probe_failure_still_propagates(
    preparation, probe_clock
):
    """Expiry never turns an unexpected inspection exception into retry evidence."""
    service, _, runner, client, _, _ = preparation
    digest = client.runner_image_result.return_value
    release = asyncio.Event()

    async def probe(*, refresh):
        """Fail through the real adapter after the queued activity has returned."""
        await release.wait()
        raise RuntimeError("unexpected inspection failure")

    runner._probe_mock.side_effect = probe
    await service._runner_image_reasons(runner, queued=True, reference=digest)
    task = service._runner_probe_tasks[(id(runner), digest)]
    release.set()
    with pytest.raises(RuntimeError, match="unexpected inspection failure"):
        await task
    await asyncio.sleep(0)
    probe_clock[0] += 22
    with pytest.raises(RuntimeError, match="unexpected inspection failure"):
        await service._runner_image_reasons(runner, queued=True, reference=digest)
    assert runner._probe_mock.await_count == 1
    assert service._runner_probe_tasks == {}
    assert service._runner_probe_verdicts == {}


async def test_late_completion_callback_cannot_republish_consumed_probe(
    preparation, probe_clock
):
    """An immediately consumed task keeps its twenty-second TTL after its callback."""
    service, _, runner, client, _, _ = preparation
    digest = client.runner_image_result.return_value
    key = (id(runner), digest)
    runner._probe_mock.side_effect = None
    runner._probe_mock.return_value = None
    assert await service._runner_image_reasons(
        runner, queued=True, reference=digest
    ) == ([], digest)
    assert service._runner_probe_tasks == {}
    expires_at = service._runner_probe_verdicts[key][0]
    assert expires_at == probe_clock[0] + 20
    await asyncio.sleep(0)
    assert service._runner_probe_tasks == {}
    assert service._runner_probe_verdicts[key][0] == expires_at


@pytest.mark.parametrize("exact", [False, True])
async def test_queued_jobs_share_a_completed_probe_for_its_whole_window(
    preparation, probe_clock, exact
):
    """A second queued job reads a consumed verdict instead of restarting inspection."""
    service, _, runner, client, _, _ = preparation
    digest = client.runner_image_result.return_value
    reference = digest if exact else None
    key = (id(runner), reference)
    release = asyncio.Event()

    async def probe(*, refresh):
        """Answer the shared inspection once the test releases it."""
        await release.wait()
        return None

    runner._probe_mock.side_effect = probe
    try:
        await service._runner_image_reasons(runner, queued=True, reference=reference)
        release.set()
        await service._runner_probe_tasks[key]
        await asyncio.sleep(0)
        probe_clock[0] += 10
        assert await service._runner_image_reasons(
            runner, queued=True, reference=reference
        ) == ([], digest)
        release.clear()
        probe_clock[0] += 2
        assert await service._runner_image_reasons(
            runner, queued=True, reference=reference
        ) == ([], digest)
        assert runner._probe_mock.await_count == 1
    finally:
        release.set()
        await asyncio.gather(
            *service._runner_probe_tasks.values(), return_exceptions=True
        )
