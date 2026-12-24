"""Work that has ended before its caller goes on, also when it fails or is cancelled."""

import asyncio
from collections.abc import Awaitable, Callable, Iterable


async def joined[T](work: asyncio.Future[T]) -> T:
    """*work*'s result, which a cancel of the caller, however often repeated, waits for
    before it propagates."""
    try:
        return await asyncio.shield(work)
    finally:
        while not work.done():
            try:
                await asyncio.shield(work)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not work.cancelled():
            work.exception()


async def gather_to_end[T](works: Iterable[Awaitable[T]]) -> list[T]:
    """Each work's result; the first failure by time is raised once all have ended. A
    cancel of the caller is passed on to every work and waits for them too."""
    tasks = [asyncio.ensure_future(work) for work in works]
    try:
        return await asyncio.gather(*tasks)
    except BaseException:
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


async def shielded_thread[**P, T](
    function: Callable[P, T], *args: P.args, **kwargs: P.kwargs
) -> T:
    """Run off-loop and drain the worker before propagating caller cancellation."""
    return await joined(
        asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
    )
