"""Cancellation-safe lifetime for async work that owns retained resources."""

import asyncio


async def complete_owned_work[T](task: asyncio.Task[T]) -> T:
    """Drain owned work before cancellation can release its retained resources."""
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if task.done() and not task.cancelled():
            task.exception()
        raise
