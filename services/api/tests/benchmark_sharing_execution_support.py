"""Helpers other tests import, kept after STA-107 deleted this file's tests."""

from uuid import UUID

from custom_benchmarks_api_support import OWNER, STRANGER

from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare


async def _grant(session, benchmark_id, can_edit):
    """Persist a benchmark grant with the same fields as the sharing service."""
    share = CustomBenchmarkShare(
        benchmark_id=UUID(str(benchmark_id)),
        user_id=STRANGER,
        can_edit=can_edit,
        granted_by=OWNER,
    )
    session.add(share)
    await session.flush()
    return share
