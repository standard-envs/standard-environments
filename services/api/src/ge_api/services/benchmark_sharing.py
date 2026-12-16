"""Owner-managed, exact-email grants to existing GE accounts."""

from __future__ import annotations

from collections.abc import Sequence
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ge_api.db.tables import CustomBenchmark, CustomBenchmarkTask, Task, User
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.db.tables.identity import OrganizationMember
from ge_api.db.tables.tasks import GENERATED_ORIGIN_UNAPPROVED
from ge_api.services.custom_benchmarks import (
    CustomBenchmarkInvalid,
    CustomBenchmarkNotFound,
    load_owned,
)
from ge_api.services.human_review_access import lock_benchmark_reviews
from ge_api.services.identity import can_sign_in
from ge_api.services.organization_access import own_organizations
from ge_api.services.prompt_discovery import lock_source
from ge_core.ports.identity import Principal


async def require_share_manager(
    session: AsyncSession,
    principal: Principal,
    benchmark_id: UUID,
    *,
    lock: bool = True,
) -> CustomBenchmark:
    """Only owners and existing operators manage recipients, never shared editors; with
    *lock* false, the row is read without `FOR SHARE`."""
    benchmark = await load_owned(
        session, principal, benchmark_id, edit=False, for_share=lock
    )
    if not principal.is_admin and benchmark.owner_id != principal.user_id:
        raise CustomBenchmarkNotFound(f"no custom benchmark {benchmark_id}")
    return benchmark


async def require_grant_change(
    session: AsyncSession, principal: Principal, benchmark_id: UUID
) -> CustomBenchmark:
    """A share manager about to change a grant, once any Prompts write has committed: a
    write holds this lock through commit and reads the grant under it."""
    # Unlocked first, so a refused caller takes no key. The key precedes the row, as in
    # archive, so a review writer commits first or rechecks Edit after this (STA-900).
    await require_share_manager(session, principal, benchmark_id, lock=False)
    await lock_benchmark_reviews(session, benchmark_id)
    await lock_source(session, benchmark_id, shared=True)
    return await require_share_manager(session, principal, benchmark_id)


async def require_approved_members(
    session: AsyncSession, benchmark_id: UUID, *, adding: Sequence[UUID] = ()
) -> None:
    """Refuse sharing while a member, or a version *adding* makes one, is a generated
    task awaiting security approval."""
    members = sa.select(CustomBenchmarkTask.task_id).where(
        CustomBenchmarkTask.benchmark_id == benchmark_id
    )
    unapproved = await session.scalar(
        sa.select(
            sa.exists().where(
                sa.or_(
                    Task.task_id.in_(members),
                    Task.task_id.in_(list(adding)),
                ),
                Task.generated_origin == GENERATED_ORIGIN_UNAPPROVED,
            )
        )
    )
    if unapproved:
        raise CustomBenchmarkInvalid(
            "Generated tasks require security approval before sharing this benchmark."
        )


async def share_candidates(
    session: AsyncSession, principal: Principal, benchmark_id: UUID
) -> list[User]:
    """Accounts in the caller's shared organization that a grant by email would accept:
    a unique email, not the owner, and not already a recipient of this benchmark."""
    benchmark = await require_share_manager(session, principal, benchmark_id)
    await require_approved_members(session, benchmark_id)
    # No directory of other accounts (ADR-0038): anyone outside the caller's shared
    # organization is shared with by typing their exact email.
    teammate = aliased(OrganizationMember)
    team = sa.select(teammate.user_id).where(
        teammate.organization_id.in_(own_organizations(principal.user_id))
    )
    email = sa.func.lower(User.email)
    duplicated = (
        sa.select(email)
        .where(can_sign_in(), User.email.is_not(None))
        .group_by(email)
        .having(sa.func.count() > 1)
    )
    shared = sa.select(CustomBenchmarkShare.user_id).where(
        CustomBenchmarkShare.benchmark_id == benchmark_id
    )
    return list(
        await session.scalars(
            sa.select(User)
            .where(
                can_sign_in(),
                User.email.is_not(None),
                User.email != "",
                User.user_id != benchmark.owner_id,
                User.user_id.not_in(shared),
                email.not_in(duplicated),
                User.user_id.in_(team),
            )
            .order_by(email, User.user_id)
        )
    )


async def grant_benchmark(
    session: AsyncSession,
    principal: Principal,
    benchmark_id: UUID,
    email: str,
    can_edit: bool,
) -> None:
    """Resolve one active account, then upsert its grant without changing GE roles."""
    benchmark = await require_grant_change(session, principal, benchmark_id)
    users = list(
        await session.scalars(
            sa.select(User)
            .where(
                sa.func.lower(User.email) == email.strip().lower(),
                can_sign_in(),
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
    await require_approved_members(session, benchmark_id)
    change = (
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
    # Review finding (new Edit grant should wake the recipient) shown invalid:
    # gaining access is read on the next permission read; this wake covers loss.
    from ge_api.services.canonical_task_counts import queue_benchmark_families

    if can_edit:
        created = await session.scalar(
            change.returning(
                sa.literal_column(
                    "CASE WHEN old.user_id IS NULL "
                    "THEN custom_benchmark_shares.user_id END",
                    type_=sa.Text,
                )
            )
        )
        if created is not None:
            await queue_benchmark_families(session, benchmark_id)
        return
    # PostgreSQL 18 returns the row actually replaced,
    # including after a concurrent grant.
    row = (
        await session.execute(
            change.returning(
                sa.literal_column("old.user_id IS NULL", type_=sa.Boolean),
                sa.literal_column(
                    "CASE WHEN old.can_edit THEN old.user_id END", type_=sa.Text
                ),
            )
        )
    ).one()
    was_created, downgraded_recipient = bool(row[0]), row[1]
    if was_created:
        await queue_benchmark_families(session, benchmark_id)
    if downgraded_recipient is not None:
        from ge_api.services.live_changes import notify_comparison_definition

        await notify_comparison_definition(
            session, benchmark_id, recipients=(downgraded_recipient,)
        )
