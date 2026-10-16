"""Shared evidence authorization stays bounded and fresh for batched reads."""

import pytest
import sqlalchemy as sa
from test_custom_benchmark_rounds_api import OWNER, STRANGER, _benchmark, _group

from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.services.run_groups import RunGroupNotFound, read_run_groups
from ge_core.ports.identity import Principal, Role


async def test_shared_batch_authorization_is_bounded_and_fresh(session, users):
    """Multiple shared groups use one grant lookup and observe subsequent revocation."""
    benchmark, tasks = await _benchmark(session, 1)
    groups = [await _group(session, benchmark, tasks) for _ in range(3)]
    ids = [group.group_id for group in groups]
    grant = CustomBenchmarkShare(
        benchmark_id=benchmark.benchmark_id,
        user_id=STRANGER,
        granted_by=OWNER,
        can_edit=False,
    )
    session.add(grant)
    await session.flush()
    principal = Principal(user_id=STRANGER, role=Role.CONTRIBUTOR)
    statements = []

    def count(_conn, _cursor, statement, *_args):
        """Record actual grant SQL issued by evidence reads."""
        if "custom_benchmark_shares" in statement:
            statements.append(statement)

    engine = session.bind.sync_engine
    sa.event.listen(engine, "before_cursor_execute", count)
    try:
        one = await read_run_groups(session, ids[:1], principal)
        assert [group.group_id for group in one] == ids[:1]
        assert len(statements) == 1
        statements.clear()
        requested = [ids[2], ids[0], ids[1], ids[2]]
        batch = await read_run_groups(session, requested, principal)
        assert [group.group_id for group in batch] == requested
        assert len(statements) == 1
        statements.clear()
        await read_run_groups(
            session, ids, Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
        )
        await read_run_groups(session, [], principal)
        assert not statements
    finally:
        sa.event.remove(engine, "before_cursor_execute", count)
    await session.delete(grant)
    await session.flush()
    with pytest.raises(RunGroupNotFound):
        await read_run_groups(session, ids, principal)
