"""The wire result for a custom benchmark or dataset Analyze status read."""

from collections.abc import Awaitable
from typing import Any

from fastapi import HTTPException

from ge_api.schemas import AnalyzeBoardStatus, AnalyzeSetupRefusalRead
from ge_api.services.analyze_stats import (
    AnalyzeSetupTrialsUnavailable,
    AnalyzeStatsUnavailable,
)


async def analyze_status_read(
    read: Awaitable[dict[str, Any]], *, include_refusal: bool
) -> AnalyzeBoardStatus | AnalyzeSetupRefusalRead:
    """Keep status errors and allow a result for a covered-trial refusal."""
    try:
        return AnalyzeBoardStatus.model_validate(await read)
    except AnalyzeStatsUnavailable as exc:
        if include_refusal and isinstance(exc, AnalyzeSetupTrialsUnavailable):
            return AnalyzeSetupRefusalRead(kind="refused", detail=str(exc))
        raise HTTPException(404, detail=str(exc)) from exc
