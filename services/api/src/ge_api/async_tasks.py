"""Task lifetime handling for work that must finish before releasing resources."""

import asyncio
from collections.abc import Awaitable, Sequence
from contextlib import suppress


async def await_without_cancelling[Result](
    task: asyncio.Future[Result],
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


async def gather_without_cancelling[Result](
    operations: Sequence[Awaitable[Result]],
) -> list[Result | BaseException]:
    """Drain every owned operation and aggregate child failures before releasing."""
    return await await_without_cancelling(
        asyncio.gather(*operations, return_exceptions=True)
    )
