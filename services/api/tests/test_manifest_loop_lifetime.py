"""Contended manifest admission must not retain completed event loop lifetimes."""

import asyncio
import gc
from weakref import ref

from ge_api.services import task_tree


def test_contended_manifest_slots_do_not_retain_closed_loops():
    """Real decode waiters bind semaphores without extending closed loop lifetime."""

    async def contend():
        """Contend the actual shared decoder slot and finish its waiter normally."""
        _, decoder = task_tree._manifest_semaphores_for_loop()
        async with decoder:
            waiter = asyncio.create_task(decoder.acquire())
            await asyncio.sleep(0)
            assert not waiter.done()
        await waiter
        decoder.release()

    closed = []
    for _ in range(3):
        with asyncio.Runner() as runner:
            closed.append(ref(runner.get_loop()))
            runner.run(contend())
    del runner
    gc.collect()
    assert all(loop() is None for loop in closed)
