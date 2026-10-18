"""Run the worker's real startup schema gate (ge_worker/schema_gate.py:53) once."""

import asyncio

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from ge_api.db.schema_revision import ALEMBIC_HEAD
from ge_worker.schema_gate import DatabaseSchemaMismatch, assert_database_schema_current


async def main():
    """Run the worker schema gate against the scratch database and print the result."""
    eng = create_async_engine(
        "postgresql+asyncpg://ge:ge@127.0.0.1:62754/ge_test_rampup_apipath"
    )
    try:
        await assert_database_schema_current(async_sessionmaker(eng))
        print(f"gate: OK (code ALEMBIC_HEAD={ALEMBIC_HEAD} == database)")
    except DatabaseSchemaMismatch as e:
        print(f"gate: REFUSES TO START -> {e}")


asyncio.run(main())
