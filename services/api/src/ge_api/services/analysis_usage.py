"""Immutable first observations of final analysis token counts."""

from uuid import UUID

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import AnalysisUsageFinalization

TOKEN_COLUMNS = ("input_tokens", "cached_input_tokens", "output_tokens")


async def retain_final_usage(
    session: AsyncSession, analysis_id: UUID, usage: dict[str, int] | None
) -> None:
    """Retain known final counts once; unknown stays null."""
    counts = {
        name: value
        for name in TOKEN_COLUMNS
        if isinstance(value := (usage or {}).get(name), int) and 0 <= value <= 2**63 - 1
    }
    if counts:
        await session.execute(
            insert(AnalysisUsageFinalization)
            .values(analysis_id=analysis_id, **counts)
            .on_conflict_do_nothing(
                index_elements=[AnalysisUsageFinalization.analysis_id]
            )
        )
