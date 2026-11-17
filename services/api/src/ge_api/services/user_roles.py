"""Changing an account's role: one set of checks for the operator CLI and People."""

from __future__ import annotations

import secrets

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables.identity import Contributor, User
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.run_access import Scope, mark_lost_access
from ge_core.models.user import ContributorStatus
from ge_core.ports.identity import Role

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
    user.role = role
    if role in _AUTHORING_ROLES:
        await provision_contributor(session, user_id)
    # A plugin switch that admits Admins only reads this role, so a session may stop.
    # The scan reads only this user's live sessions, so a promotion costs a few reads;
    # skipping it would restate that switch's rule here.
    await mark_lost_access(session, scope=Scope(users=frozenset({user_id})))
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
