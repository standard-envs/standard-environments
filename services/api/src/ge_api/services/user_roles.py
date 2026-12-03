"""Changing an account's role: one set of checks for the operator CLI and People."""

from __future__ import annotations

import secrets

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables.identity import Contributor, User
from ge_api.db.tables.task_qa import TaskQaSession
from ge_api.services.access_looks import mark_access_looks
from ge_api.services.board_keys import lock_board_keys, store_account_board_keys
from ge_api.services.identity import DatabasePrincipalRepository
from ge_core.models.user import ContributorStatus
from ge_core.ports.identity import ADMIN_ROLES, Role

#: Roles that author tasks, so a promotion gives them contributor standing.
_AUTHORING_ROLES = frozenset({Role.CONTRIBUTOR, Role.DEV})
#: The roles People moves accounts between; the owner and lab accounts keep theirs.
PEOPLE_ROLES = frozenset({Role.CONTRIBUTOR, Role.DEV})


class RoleChangeRefused(Exception):
    """The account cannot take a new role; the message says why."""


class NoSuchUser(RoleChangeRefused):
    """No account has that id."""


async def provision_contributor(session: AsyncSession, user_id: str) -> None:
    """Mirrors first-login provisioning. Retries under a savepoint because
    `handle` is unique on its own and independent of `user_id` (Codex, PR 276)."""
    handle = user_id
    for _ in range(3):
        try:
            async with session.begin_nested():
                await session.execute(
                    pg_insert(Contributor)
                    .values(
                        user_id=user_id,
                        handle=handle,
                        status=ContributorStatus.QUALIFYING,
                    )
                    .on_conflict_do_nothing(index_elements=["user_id"])
                )
            return
        except sa.exc.IntegrityError as exc:
            if getattr(exc.orig, "sqlstate", None) != "23505":
                raise
            handle = f"{user_id}-{secrets.token_hex(2)}"
    raise RuntimeError(f"could not allocate a contributor handle for {user_id!r}")


async def set_role(session: AsyncSession, user_id: str, role: Role) -> Role:
    """Give an active, undeleted account `role` and return the role it had."""
    user = await session.get(User, user_id)
    if user is None:
        raise NoSuchUser(f"no user {user_id!r}")
    if not user.is_active:
        raise RoleChangeRefused(f"user {user_id!r} is inactive")
    # A tombstone leaves `is_active` untouched; the locked read on this same
    # session serialises with reconcile() and never starves the pool (PR 276).
    if await DatabasePrincipalRepository.locked_principal(session, user_id) is None:
        raise RoleChangeRefused(
            f"{user_id!r} has a deleted identity and cannot be granted a role"
        )
    before = user.role
    # Locked before the role is written: a narrowed list drops the account's keys in
    # that statement, rows a key write in flight may be about to delete.
    await lock_board_keys(session)
    user.role = role
    # An Admins-only chat of theirs stops at its next look, which no status change sets;
    # a role set to what it was costs their live chats one recheck.
    await mark_access_looks(session, chats=TaskQaSession.owner_id == user_id)
    if role in _AUTHORING_ROLES:
        await provision_contributor(session, user_id)
    # The board rule reads the role, so the account's own boards are asked again in this
    # commit: a demoted operator's key leaves a board it no longer reads whole.
    await session.flush()
    await store_account_board_keys(session, user_id)
    if (before in ADMIN_ROLES) != (role in ADMIN_ROLES):
        from ge_api.services.canonical_task_counts import (
            refresh_user_canonical_task_counts,
        )

        await refresh_user_canonical_task_counts(session, user_id)
    return before


async def set_people_role(session: AsyncSession, user_id: str, role: Role) -> Role:
    """People's role change: only between contributor and dev."""
    user = await session.get(User, user_id)
    if user is not None and (user.role not in PEOPLE_ROLES or role not in PEOPLE_ROLES):
        raise RoleChangeRefused(
            f"People moves accounts only between contributor and dev; "
            f"{user_id!r} is {user.role.value}"
        )
    return await set_role(session, user_id, role)
