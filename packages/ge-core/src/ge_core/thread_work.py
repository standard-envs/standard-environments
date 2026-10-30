"""Cancellation-safe filesystem work shared by plugin runtime lifecycles."""

import asyncio
from collections.abc import Callable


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


async def shielded_thread[**P, T](
    function: Callable[P, T], *args: P.args, **kwargs: P.kwargs
) -> T:
    """Run off-loop and drain the worker before propagating caller cancellation."""
    return await joined(
        asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
    )
