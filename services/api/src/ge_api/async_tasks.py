"""Task lifetime handling for work that must finish before releasing resources."""

import asyncio
from contextlib import suppress


async def await_without_cancelling[Result](
    task: asyncio.Task[Result],
) -> Result:
    """Drain the task before re-raising the caller's first cancellation."""
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError as cancelled:
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except BaseException:
                break
        with suppress(BaseException):
            task.result()
        raise cancelled
