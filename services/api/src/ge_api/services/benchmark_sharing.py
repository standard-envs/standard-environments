"""Owner-managed, exact-email grants to existing GE accounts."""

from __future__ import annotations

from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import CustomBenchmark, CustomBenchmarkTask, User
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.db.tables.skill2env import Skill2EnvTaskOrigin
from ge_api.services.custom_benchmarks import (
    CustomBenchmarkInvalid,
    CustomBenchmarkNotFound,
    load_owned,
)
from ge_api.services.task_share_invalidation import invalidate_user_share_authorization
from ge_core.ports.identity import Principal


async def require_share_manager(
    session: AsyncSession, principal: Principal, benchmark_id: UUID
) -> CustomBenchmark:
    """Only owners and existing operators manage recipients, never shared editors."""
    benchmark = await load_owned(
        session, principal, benchmark_id, edit=False, for_share=True
    )
    if not principal.is_admin and benchmark.owner_id != principal.user_id:
        raise CustomBenchmarkNotFound(f"no custom benchmark {benchmark_id}")
    return benchmark


async def grant_benchmark(
    session: AsyncSession,
    principal: Principal,
    benchmark_id: UUID,
    email: str,
    can_edit: bool,
) -> None:
    """Resolve one active account, then upsert its grant without changing GE roles."""
    benchmark = await require_share_manager(session, principal, benchmark_id)
    users = list(
        await session.scalars(
            sa.select(User)
            .where(
                sa.func.lower(User.email) == email.strip().lower(),
                User.is_active.is_(True),
            )
            .limit(2)
        )
    )
    if len(users) != 1:
        raise CustomBenchmarkInvalid(
            "Use the exact email of one active GE account. The recipient must sign in "
            "first; duplicate emails need an administrator to resolve them."
        )
    if users[0].user_id == benchmark.owner_id:
        raise CustomBenchmarkInvalid("The benchmark owner already has access.")
    unapproved = await session.scalar(
        sa.select(
            sa.exists().where(
                CustomBenchmarkTask.benchmark_id == benchmark_id,
                Skill2EnvTaskOrigin.task_id == CustomBenchmarkTask.task_id,
                Skill2EnvTaskOrigin.security_approved_at.is_(None),
            )
        )
    )
    if unapproved:
        raise CustomBenchmarkInvalid(
            "Generated tasks require security approval before sharing this benchmark."
        )
    await invalidate_user_share_authorization(session, users[0].user_id)
    await session.execute(
        insert(CustomBenchmarkShare)
        .values(
            benchmark_id=benchmark_id,
            user_id=users[0].user_id,
            can_edit=can_edit,
            granted_by=principal.user_id,
        )
        .on_conflict_do_update(
            index_elements=["benchmark_id", "user_id"],
            set_={"can_edit": can_edit, "granted_by": principal.user_id},
        )
    )
