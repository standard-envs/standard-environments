"""Final usage survives retries and cannot be rewritten through the database."""

from uuid import uuid4

import pytest
import sqlalchemy as sa

from ge_api.db.tables import AnalysisUsageFinalization
from ge_api.services.analysis_usage import retain_final_usage


async def test_first_known_usage_is_retained_without_inventing_unknown_counts(session):
    """Known counts cannot be replaced; absent usage creates no row."""
    key = uuid4()
    await retain_final_usage(session, key, None)
    assert await session.get(AnalysisUsageFinalization, key) is None
    await retain_final_usage(session, key, {"output_tokens": 0})
    await retain_final_usage(session, key, {"output_tokens": 99, "input_tokens": 12})
    row = await session.get(AnalysisUsageFinalization, key)
    assert row is not None
    assert (row.input_tokens, row.cached_input_tokens, row.output_tokens) == (
        None,
        None,
        0,
    )


@pytest.mark.parametrize("operation", ["update", "delete"])
async def test_final_usage_is_immutable(session, operation):
    """Direct SQL cannot change or remove a retained final observation."""
    key = uuid4()
    await retain_final_usage(session, key, {"input_tokens": 20})
    statement = (
        sa.update(AnalysisUsageFinalization).values(input_tokens=1)
        if operation == "update"
        else sa.delete(AnalysisUsageFinalization)
    )
    with pytest.raises(sa.exc.DBAPIError, match="final usage is immutable"):
        async with session.begin_nested():
            await session.execute(
                statement.where(AnalysisUsageFinalization.analysis_id == key)
            )


@pytest.mark.parametrize("count", [-1, 2**63, "5", 1.5])
async def test_invalid_usage_does_not_block_cleanup(session, count):
    """Unsupported or out-of-range counts cannot reach a bigint column."""
    key = uuid4()
    await retain_final_usage(session, key, {"output_tokens": count})
    assert await session.get(AnalysisUsageFinalization, key) is None
