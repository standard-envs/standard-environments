"""Keep harness admission held while synchronous source work finishes."""

import asyncio
from collections.abc import Callable

from ge_api.services.task_workspace import _await_without_cancelling


async def source_thread[Result, **Params](
    function: Callable[Params, Result], /, *args: Params.args, **kwargs: Params.kwargs
) -> Result:
    """Drain the worker before cancellation, without continuing its caller."""
    worker = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
    return await _await_without_cancelling(worker)
