"""Batch draining preserves exception aggregation and cancellation ownership."""

import asyncio

import pytest

from ge_api.async_tasks import gather_without_cancelling


async def test_batch_returns_child_failures_without_cancelling_siblings():
    """Values, errors and child cancellation retain ordered gather result semantics."""
    failure = ValueError("invalid stored object")

    async def child(kind):
        """Return or fail independently as a real asyncio child operation."""
        await asyncio.sleep(0)
        if kind == "failed":
            raise failure
        if kind == "cancelled":
            raise asyncio.CancelledError
        return 7

    results = await gather_without_cancelling(
        [child(kind) for kind in ("value", "failed", "cancelled")]
    )
    assert results[0] == 7 and results[1] is failure
    assert isinstance(results[2], asyncio.CancelledError)


@pytest.mark.parametrize("child_fails", [False, True])
async def test_cancelled_batch_drains_children_and_preserves_first_cancellation(
    child_fails,
):
    """Repeated parent cancellation waits for owned work, even when a child fails."""
    entered, release = asyncio.Event(), asyncio.Event()
    finished = []

    async def child():
        """Hold active work until the caller has received repeated cancellation."""
        entered.set()
        await release.wait()
        finished.append(True)
        if child_fails:
            raise ValueError("late child failure")
        return 3

    request = asyncio.create_task(gather_without_cancelling([child()]))
    try:
        await entered.wait()
        request.cancel("first")
        await asyncio.sleep(0)
        request.cancel("second")
        await asyncio.sleep(0)
        assert not request.done() and finished == []
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError) as cancelled:
            await request
    assert cancelled.value.args == ("first",)
    assert finished == [True]
