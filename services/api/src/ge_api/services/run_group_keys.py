"""Each run group's stored keys: who lists a group, as rows a permission list matches.

An account reads a group when its `users.permissions` holds one of the group's keys, the
rule `group_list_visibility` and `can_read_run_group` answer per request.
"""

from __future__ import annotations

from collections.abc import Collection
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.base import uuid_array
from ge_api.db.tables import RunGroup, RunGroupKey
from ge_api.db.tables.custom_benchmarks import CustomBenchmark
from ge_api.services.benchmark_access import private_group, unapproved_group
from ge_api.services.run_visibility import EVIDENCE_KEY, OPEN_BENCHMARK_KEY
from ge_api.services.task_access import public_benchmark

#: Advisory lock class: one writer of group keys at a time, a commit's last lock.
_LOCK_CLASS = 1527


def group_keys() -> sa.CompoundSelect[Any]:
    """Every group's keys, one row each: its submitter's, the operators' unless
    owner-only, and a shared group's benchmark key and, when published, `bench:open`."""
    benchmark = sa.cast(RunGroup.custom_benchmark_id, sa.Text)
    published = (
        sa.exists()
        .where(
            CustomBenchmark.benchmark_id == RunGroup.custom_benchmark_id,
            public_benchmark(),
        )
        .correlate_except(CustomBenchmark)
    )
    # `shared_group`'s terms: a benchmark group no private credential or draft closes.
    shared = (RunGroup.custom_benchmark_id.is_not(None), ~private_group())

    def keyed(key: Any, *clauses: sa.ColumnElement[bool]) -> sa.Select[Any]:
        """Each group meeting *clauses*, with *key*."""
        return sa.select(RunGroup.group_id, key.label("key")).where(*clauses)

    # A dataset group gets no shared key: only its submitter and operators list it.
    return sa.union_all(
        keyed(sa.literal("user:") + RunGroup.submitted_by),
        keyed(sa.literal(EVIDENCE_KEY), RunGroup.owner_only.is_(False)),
        keyed(
            sa.case(
                (unapproved_group(), sa.literal("bench_owner:") + benchmark),
                else_=sa.literal("bench:") + benchmark,
            ),
            *shared,
        ),
        # Every active account that is not an operator holds this key.
        keyed(sa.literal(OPEN_BENCHMARK_KEY), *shared, ~unapproved_group(), published),
    )


async def store_group_keys(session: AsyncSession, group_ids: Collection[UUID]) -> None:
    """Make the stored keys of *group_ids* the calculated ones, writing only the rows
    that differ, so a group whose keys did not move sends Zero nothing."""
    if not group_ids:
        return
    # The statements after the lock read what every earlier writer committed.
    await session.execute(sa.select(sa.func.pg_advisory_xact_lock(_LOCK_CLASS, 0)))
    want = group_keys().subquery("want")
    ids = uuid_array(group_ids)
    await session.execute(
        sa.delete(RunGroupKey).where(
            RunGroupKey.group_id == sa.any_(ids),
            ~sa.exists().where(
                want.c.group_id == RunGroupKey.group_id, want.c.key == RunGroupKey.key
            ),
        )
    )
    await session.execute(
        insert(RunGroupKey)
        .from_select(
            ["group_id", "key"],
            sa.select(want.c.group_id, want.c.key).where(
                want.c.group_id == sa.any_(ids)
            ),
        )
        .on_conflict_do_nothing()
    )
