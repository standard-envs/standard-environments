"""Follow-origin SQL resolution and owner-only writes: each write is one UPDATE
with no advisory lock, no SELECT FOR UPDATE, and no read before it."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal, cast
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ge_api.db.tables import CustomBenchmark, CustomBenchmarkTask, Task, User
from ge_api.services.benchmark_access import benchmark_access
from ge_api.services.custom_benchmarks import PUBLISHED_LOCKED
from ge_api.services.visibility import visible_to
from ge_core.ports.identity import Principal

FollowOriginMode = Literal["manual", "auto"]
DEFAULT_FOLLOW_ORIGIN: FollowOriginMode = "manual"


class FollowOriginMissing(LookupError):
    """The target fork, benchmark, or account row does not exist or is not visible."""


class FollowOriginForbidden(PermissionError):
    """The caller can read the fork or benchmark, but only its owner changes this."""


class FollowOriginRefused(ValueError):
    """The target row cannot change its follow-origin setting in its current state."""


@dataclass(frozen=True, slots=True)
class FollowOriginState:
    """Stored override (`None` when inherited) paired with the resolved mode."""

    follow_origin: FollowOriginMode | None
    effective_follow_origin: FollowOriginMode


def resolved_user_follow_origin(*, user: Any = User) -> sa.ColumnElement[str]:
    """Effective follow-origin mode for *user*: stored setting, else `'manual'`."""
    return sa.func.coalesce(user.follow_origin, DEFAULT_FOLLOW_ORIGIN)


def resolved_benchmark_follow_origin(
    *, benchmark: Any = CustomBenchmark
) -> sa.ColumnElement[str]:
    """Effective mode for *benchmark*: benchmark, owner, then `'manual'`."""
    owner = aliased(User)
    owner_mode = (
        sa.select(owner.follow_origin)
        .where(owner.user_id == benchmark.owner_id)
        .correlate_except(owner)
        .scalar_subquery()
    )
    return sa.func.coalesce(benchmark.follow_origin, owner_mode, DEFAULT_FOLLOW_ORIGIN)


def resolved_follow_origin(
    benchmark_id: UUID | sa.ColumnElement[UUID] | None = None,
    *,
    task: Any = Task,
) -> sa.ColumnElement[str]:
    """Effective follow-origin mode for *task*: task, supplied live member benchmark,
    owner, then `'manual'`."""
    owner = aliased(User)
    owner_mode = (
        sa.select(owner.follow_origin)
        .where(owner.user_id == task.contributor_id)
        .correlate_except(owner)
        .scalar_subquery()
    )
    if benchmark_id is None:
        return sa.func.coalesce(task.follow_origin, owner_mode, DEFAULT_FOLLOW_ORIGIN)
    benchmark = aliased(CustomBenchmark)
    member = aliased(CustomBenchmarkTask)
    benchmark_mode = (
        sa.select(benchmark.follow_origin)
        .join(member, member.benchmark_id == benchmark.benchmark_id)
        .where(
            benchmark.benchmark_id == benchmark_id,
            benchmark.archived_at.is_(None),
            benchmark.deletion_started_at.is_(None),
            member.task_id == task.task_id,
        )
        .correlate_except(benchmark, member)
        .scalar_subquery()
    )
    return sa.func.coalesce(
        task.follow_origin, benchmark_mode, owner_mode, DEFAULT_FOLLOW_ORIGIN
    )


def _to_state(stored: str | None, effective: str) -> FollowOriginState:
    """Wrap raw database strings as typed `FollowOriginState`."""
    return FollowOriginState(
        follow_origin=cast(FollowOriginMode | None, stored),
        effective_follow_origin=cast(FollowOriginMode, effective),
    )


async def read_user_follow_origin(
    session: AsyncSession, principal: Principal
) -> FollowOriginState:
    """Read the signed-in caller's stored and effective follow-origin setting."""
    row = (
        await session.execute(
            sa.select(User.follow_origin, resolved_user_follow_origin()).where(
                User.user_id == principal.user_id
            )
        )
    ).one_or_none()
    if row is None:
        raise FollowOriginMissing("this account has no profile")
    return _to_state(row[0], row[1])


async def write_user_follow_origin(
    session: AsyncSession,
    principal: Principal,
    follow_origin: FollowOriginMode | None,
) -> FollowOriginState:
    """Update the caller's follow-origin setting in one UPDATE, with no advisory
    lock and no SELECT FOR UPDATE."""
    updated = (
        await session.execute(
            sa.update(User)
            .where(User.user_id == principal.user_id)
            .values(follow_origin=follow_origin)
            .returning(User.follow_origin, resolved_user_follow_origin())
        )
    ).one_or_none()
    if updated is None:
        raise FollowOriginMissing("this account has no profile")
    return _to_state(updated[0], updated[1])


async def write_benchmark_follow_origin(
    session: AsyncSession,
    principal: Principal,
    benchmark_id: UUID,
    follow_origin: FollowOriginMode | None,
) -> FollowOriginState:
    """Owner-only conditional UPDATE on a benchmark, separating 404, 403, and 409."""
    updated = (
        await session.execute(
            sa.update(CustomBenchmark)
            .where(
                CustomBenchmark.benchmark_id == benchmark_id,
                CustomBenchmark.owner_id == principal.user_id,
                CustomBenchmark.archived_at.is_(None),
                CustomBenchmark.deletion_started_at.is_(None),
                sa.true()
                if principal.is_admin
                else CustomBenchmark.published_at.is_(None),
            )
            .values(follow_origin=follow_origin, updated_at=sa.func.now())
            .returning(
                CustomBenchmark.follow_origin,
                resolved_benchmark_follow_origin(),
            )
        )
    ).one_or_none()
    if updated is not None:
        return _to_state(updated[0], updated[1])
    row = (
        await session.execute(
            sa.select(
                CustomBenchmark.owner_id,
                CustomBenchmark.deletion_started_at,
                CustomBenchmark.archived_at,
                CustomBenchmark.published_at,
            ).where(
                CustomBenchmark.benchmark_id == benchmark_id,
                benchmark_access(principal),
            )
        )
    ).one_or_none()
    if row is None:
        raise FollowOriginMissing(f"no custom benchmark {benchmark_id}")
    if row.owner_id != principal.user_id:
        raise FollowOriginForbidden(
            "only the benchmark's owner may change its follow-origin setting"
        )
    if row.deletion_started_at is not None:
        raise FollowOriginRefused("this custom benchmark deletion has started")
    if row.archived_at is not None:
        raise FollowOriginRefused("this custom benchmark is archived")
    if row.published_at is not None and not principal.is_admin:
        raise FollowOriginRefused(PUBLISHED_LOCKED)
    raise FollowOriginRefused("this custom benchmark changed while saving; try again")


async def write_fork_follow_origin(
    session: AsyncSession,
    principal: Principal,
    fork_task_id: UUID,
    follow_origin: FollowOriginMode | None,
) -> FollowOriginState:
    """Owner-only conditional UPDATE on a current fork, separating 404, 403, and 409."""
    updated = (
        await session.execute(
            sa.update(Task)
            .where(
                Task.task_id == fork_task_id,
                Task.contributor_id == principal.user_id,
                Task.forked_from_digest.is_not(None),
                Task.superseded_by_task_id.is_(None),
            )
            .values(follow_origin=follow_origin)
            .returning(Task.follow_origin, resolved_follow_origin())
        )
    ).one_or_none()
    if updated is not None:
        return _to_state(updated[0], updated[1])
    row = (
        await session.execute(
            sa.select(
                Task.contributor_id,
                Task.forked_from_digest,
                Task.superseded_by_task_id,
            ).where(Task.task_id == fork_task_id, visible_to(principal))
        )
    ).one_or_none()
    if row is None:
        raise FollowOriginMissing(f"no task {fork_task_id}")
    if row.contributor_id != principal.user_id:
        raise FollowOriginForbidden(
            "only the fork's owner may change its follow-origin setting"
        )
    if row.forked_from_digest is None:
        raise FollowOriginRefused("this task is not a fork")
    raise FollowOriginRefused("a newer version of this fork exists; change that one")
