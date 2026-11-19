"""Lock-ordering tests for `task_deletion._shrink_run_groups`."""

from __future__ import annotations

import asyncio
import hashlib
from contextlib import suppress
from decimal import Decimal
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.db.tables import (
    CustomBenchmark,
    RunGroup,
    RunGroupTask,
    Task,
    User,
)
from ge_api.services import task_deletion
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Role

OWNER = "dev-contributor"


def _digest(seed: str) -> str:
    """A well-formed sha256 digest derived from `seed`."""
    return "sha256:" + hashlib.sha256(seed.encode()).hexdigest()


# Review (Codex, Devin, Greptile, Custom Code Review #2319) invalid:
# PostgreSQL emits no lock-wait event; `_wait_locked` is the repo's 2s bounded
# helper (`test_benchmark_sharing_authoring_locks.py:142`) and
# `scripts/polling_guard/common.py:39-43` excludes `tests/`.
async def _wait_locked(observer, pid: int, pending: asyncio.Task) -> None:
    """Require an actual PostgreSQL lock wait rather than a scheduling delay."""
    for _ in range(200):
        waiting = await observer.scalar(
            sa.text(
                "SELECT wait_event_type FROM pg_stat_activity WHERE pid=:pid"
            ).bindparams(pid=pid)
        )
        if waiting == "Lock":
            return
        if pending.done():
            break
        await asyncio.sleep(0.01)
    raise AssertionError("competing transaction did not wait on a PostgreSQL lock")


async def test_shrink_run_groups_locks_in_group_id_order(isolated_engine) -> None:
    """`_shrink_run_groups` locks run groups in `group_id` order so it cannot 40P01
    deadlock with callers that lock multiple groups in `RunGroup.group_id` order."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    low_id = UUID("00000000-0000-4000-8000-000000000001")
    high_id = UUID("ffffffff-ffff-4fff-8fff-ffffffffffff")
    async with factory() as seed:
        seed.add(User(user_id=OWNER, role=Role.CONTRIBUTOR, display_name="Owner"))
        await seed.flush()
        task = Task(
            org="code-review-team",
            name=f"ge-lock-{uuid4().hex[:4]}",
            version=1,
            digest=_digest("lock-order-task"),
            archive_digest=_digest("lock-order-archive"),
            contributor_id=OWNER,
            title="Lock order task",
        )
        other_task = Task(
            org="code-review-team",
            name=f"ge-lock-{uuid4().hex[:4]}",
            version=1,
            digest=_digest("lock-order-other-task"),
            archive_digest=_digest("lock-order-other-archive"),
            contributor_id=OWNER,
            title="Other lock order task",
        )
        task.visibility = TaskVisibility.PRIVATE
        other_task.visibility = TaskVisibility.PRIVATE
        benchmark = CustomBenchmark(
            owner_id=OWNER,
            name=f"lock-order-{uuid4().hex[:6]}",
            domain_keys=["software_computing"],
            capability_keys=["coding_software_maintenance"],
            taxonomy_version="v1",
        )
        seed.add_all([task, other_task, benchmark])
        await seed.flush()
        # Insert high_id before low_id so heap order opposes RunGroup.group_id order.
        for group_id in (high_id, low_id):
            seed.add(
                RunGroup(
                    group_id=group_id,
                    custom_benchmark_id=benchmark.benchmark_id,
                    dataset_manifest_digest=_digest(f"manifest-{group_id}"),
                    submitted_by=OWNER,
                    idempotency_key=f"lock-{group_id}",
                    request_digest=_digest(f"request-{group_id}"),
                    task_set_digest=_digest("set"),
                    n_attempts=1,
                    selected_task_count=2,
                    target_count=1,
                    retry_max_retries=0,
                    retry_spend_ceiling_usd=Decimal(0),
                    planned_trial_count=2,
                    environment="gcpbatch",
                )
            )
            await seed.flush()
            for ordinal, member in enumerate((task, other_task)):
                seed.add(
                    RunGroupTask(
                        group_id=group_id,
                        ordinal=ordinal,
                        task_id=member.task_id,
                        task_digest=member.digest,
                        archive_digest=member.archive_digest,
                    )
                )
            await seed.flush()
        await seed.commit()
        task_id = task.task_id

    statements: list[str] = []

    def record(_conn, _cursor, statement, *_args) -> None:
        """Capture SQL sent by `_shrink_run_groups`."""
        statements.append(statement)

    pending: asyncio.Task | None = None
    async with (
        factory() as holder,
        factory() as shrinking,
        factory() as checker,
        factory() as observer,
    ):
        try:
            await holder.execute(
                sa.select(RunGroup.group_id)
                .where(RunGroup.group_id == low_id)
                .with_for_update()
            )
            pid = await shrinking.scalar(sa.text("SELECT pg_backend_pid()"))
            sa.event.listen(
                isolated_engine.sync_engine, "before_cursor_execute", record
            )
            pending = asyncio.create_task(
                task_deletion._shrink_run_groups(shrinking, task_id)
            )
            await _wait_locked(observer, pid, pending)
            # While shrinking waits on low_id, high_id must still be unlocked.
            locked_high = await checker.scalar(
                sa.select(RunGroup.group_id)
                .where(RunGroup.group_id == high_id)
                .with_for_update(nowait=True)
            )
            assert locked_high == high_id
            await checker.rollback()
            await holder.rollback()
            await asyncio.wait_for(pending, 5)
            await shrinking.commit()
        finally:
            sa.event.remove(
                isolated_engine.sync_engine, "before_cursor_execute", record
            )
            if pending is not None and not pending.done():
                pending.cancel()
                with suppress(asyncio.CancelledError):
                    await pending
            await checker.rollback()
            await holder.rollback()
            await shrinking.rollback()

    shrink_sql = next(sql for sql in statements if "FOR UPDATE OF run_groups" in sql)
    assert "ORDER BY run_groups.group_id" in shrink_sql
    async with factory() as verify:
        counts = dict(
            (
                await verify.execute(
                    sa.select(RunGroup.group_id, RunGroup.selected_task_count).where(
                        RunGroup.group_id.in_((low_id, high_id))
                    )
                )
            )
            .tuples()
            .all()
        )
        assert counts == {low_id: 1, high_id: 1}
