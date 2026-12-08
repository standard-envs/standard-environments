"""Each run group's stored keys: an account lists a group when `users.permissions` holds
one, the rule `group_list_visibility` and `can_read_run_group` answer per request."""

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
from ge_api.services.benchmark_access import (
    open_group,
    private_group,
    unapproved_group,
)
from ge_api.services.organization_access import shared_organization
from ge_api.services.run_visibility import (
    EVIDENCE_KEY,
    MEMBER_KEY,
    OPEN_BENCHMARK_KEY,
)
from ge_api.services.task_access import public_benchmark

#: Advisory lock class: one writer of stored groups' keys at a time, taken last.
_LOCK_CLASS = 1527


def group_keys() -> sa.CompoundSelect[Any]:
    """Every group's keys, one row each: its submitter's, the operators' unless
    owner-only, and where shared its benchmark's, `bench:open` and its members'."""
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

    return sa.union_all(
        keyed(sa.literal("user:") + RunGroup.submitted_by),
        keyed(sa.literal(EVIDENCE_KEY), RunGroup.owner_only.is_(False)),
        # Review finding (approving a task leaves a queued, trial-less group owner-only)
        # shown invalid: a launch writes an execution for every group task, by which
        # `ask_run_groups_for_task` finds a job with no trial (`75f64c52890d`); held by
        # `test_approving_a_generated_task_rekeys_a_group_that_has_no_trial_yet`.
        keyed(
            sa.case(
                (unapproved_group(), sa.literal("bench_owner:") + benchmark),
                else_=sa.literal("bench:") + benchmark,
            ),
            *shared,
        ),
        # Every active account that is not an operator holds this key.
        keyed(sa.literal(OPEN_BENCHMARK_KEY), *shared, ~unapproved_group(), published),
        # `organization_group`'s terms, for the key its organization's members hold.
        keyed(
            sa.literal(MEMBER_KEY) + sa.cast(RunGroup.organization_id, sa.Text),
            shared_organization(RunGroup.organization_id),
            open_group(),
        ),
    )


async def store_group_keys(
    session: AsyncSession,
    group_ids: Collection[UUID] | None = None,
    *,
    created: bool = False,
) -> set[UUID]:
    """Make the stored keys of *group_ids*, every group when None, the calculated ones,
    *created* naming groups this transaction made; returns the groups it rewrote."""
    if group_ids is not None and not group_ids:
        return set()
    # A launch's groups are unseen until its commit, so it takes no lock to hold through
    # its join; under the lock, each statement reads what earlier writers committed.
    if not created:
        await session.execute(sa.select(sa.func.pg_advisory_xact_lock(_LOCK_CLASS, 0)))
    # Review finding (a launch past the start's write stays unkeyed) shown invalid: one
    # key in an empty table would make its source's list look complete with one group,
    # the table is empty only until worker start, and the launch's ask has the pass key
    # it (`test_a_launch_into_an_empty_key_table_leaves_its_group_for_the_pass`).
    elif not await session.scalar(sa.select(sa.exists(sa.select(RunGroupKey.key)))):
        return set()
    want = group_keys().subquery("want")

    def named(column: Any) -> sa.ColumnElement[bool]:
        """Whether *column* is one of the groups asked for."""
        if group_ids is None:
            return sa.true()
        return column == sa.any_(uuid_array(group_ids))

    dropped = sa.delete(RunGroupKey).where(
        named(RunGroupKey.group_id),
        ~sa.exists().where(
            want.c.group_id == RunGroupKey.group_id, want.c.key == RunGroupKey.key
        ),
    )
    added = (
        insert(RunGroupKey)
        .from_select(
            ["group_id", "key"],
            sa.select(want.c.group_id, want.c.key).where(named(want.c.group_id)),
        )
        .on_conflict_do_nothing()
    )
    moved: set[UUID] = set()
    for write in (dropped, added):
        moved.update(await session.scalars(write.returning(RunGroupKey.group_id)))
    return moved
