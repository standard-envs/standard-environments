"""Keep harness admission held until active worker and storage operations finish."""

import asyncio
from collections.abc import Callable, Coroutine
from typing import Any

from ge_api.services.task_workspace import _await_without_cancelling


async def source_operation[Result](operation: Coroutine[Any, Any, Result]) -> Result:
    """Drain only the current operation before propagating its caller's cancellation."""
    return await _await_without_cancelling(asyncio.create_task(operation))


async def source_thread[Result, **Params](
    function: Callable[Params, Result], /, *args: Params.args, **kwargs: Params.kwargs
) -> Result:
    """Drain the worker before cancellation, without continuing its caller."""
    return await source_operation(asyncio.to_thread(function, *args, **kwargs))
