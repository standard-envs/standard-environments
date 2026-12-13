"""Drain active source workers and storage operations before cancellation propagates."""

import asyncio
from collections.abc import AsyncIterator, Callable, Coroutine
from typing import IO, Any

from ge_api.async_tasks import await_without_cancelling
from ge_api.services.bundle_stream import ARCHIVE_READERS, stream_into


async def source_operation[Result](operation: Coroutine[Any, Any, Result]) -> Result:
    """Drain only the current operation before propagating its caller's cancellation."""
    return await await_without_cancelling(asyncio.create_task(operation))


async def source_thread[Result, **Params](
    function: Callable[Params, Result], /, *args: Params.args, **kwargs: Params.kwargs
) -> Result:
    """Drain the worker before cancellation, without continuing its caller."""
    return await source_operation(asyncio.to_thread(function, *args, **kwargs))


async def source_stream[Result](
    function: Callable[[IO[bytes]], Result], body: AsyncIterator[bytes]
) -> Result:
    """Parse *body* on an archive reader as it arrives, then read the rest of it."""

    def parse_all(reader: IO[bytes]) -> Result:
        """Leave no byte unread, so the sender finishes before anything is stored."""
        result = function(reader)
        while reader.read(1 << 16):
            pass
        return result

    async def parse(reader: IO[bytes]) -> Result:
        """Run the parser off the loop and the default pool."""
        # Review note: no bound on readers here, on purpose (STA-489): no dated incident
        # asks for one (CLAUDE.md Code rules 12 and 14). The two pushes take no slot;
        # the import and tree-browsing routes still hold `source_slot` (STA-892).
        work = asyncio.get_running_loop().run_in_executor(
            ARCHIVE_READERS, parse_all, reader
        )
        return await await_without_cancelling(work)

    return await stream_into(parse, body)
