"""The wire result for a custom benchmark or dataset Analyze status read."""

from collections.abc import Awaitable
from typing import Any, Literal, overload

from fastapi import HTTPException

from ge_api.schemas import (
    AnalyzeBoardPendingRead,
    AnalyzeBoardStatus,
    AnalyzeSetupRefusalRead,
)
from ge_api.services.analyze_stats import (
    AnalyzeSetupTrialsUnavailable,
    AnalyzeStatsUnavailable,
)


@overload
async def analyze_status_read(
    read: Awaitable[dict[str, Any]],
    *,
    include_refusal: bool,
    include_pending: Literal[False] = False,
) -> AnalyzeBoardStatus | AnalyzeSetupRefusalRead:
    """A read that cannot be pending: a status or a covered-trial refusal."""
    ...


@overload
async def analyze_status_read(
    read: Awaitable[dict[str, Any]], *, include_refusal: bool, include_pending: bool
) -> AnalyzeBoardStatus | AnalyzeSetupRefusalRead | AnalyzeBoardPendingRead:
    """A read that asked for a pending answer, which may be one."""
    ...


async def analyze_status_read(
    read: Awaitable[dict[str, Any]],
    *,
    include_refusal: bool,
    include_pending: bool = False,
) -> AnalyzeBoardStatus | AnalyzeSetupRefusalRead | AnalyzeBoardPendingRead:
    """Keep status errors and allow a result for a covered-trial refusal; a pending
    answer passes as such only to a read that asked for one."""
    try:
        found = await read
        if include_pending and found.get("kind") == "pending":
            return AnalyzeBoardPendingRead.model_validate(found)
        return AnalyzeBoardStatus.model_validate(found)
    except AnalyzeStatsUnavailable as exc:
        if include_refusal and isinstance(exc, AnalyzeSetupTrialsUnavailable):
            return AnalyzeSetupRefusalRead(kind="refused", detail=str(exc))
        raise HTTPException(404, detail=str(exc)) from exc
