"""Transactional external-identity mapping to GE-owned principals."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables.identity import (
    Contributor,
    Identity,
    IdentityDeletion,
    User,
    UserCapability,
)
from ge_api.profile_schemas import profile_complete
from ge_api.services.identity_lifecycle import identity_lock
from ge_api.services.workos_users import WorkOSUsers
from ge_core.models.user import ContributorStatus
from ge_core.ports.identity import Principal, Role


def tombstoned(user_id: sa.ColumnExpressionArgument[str]) -> sa.Exists:
    """Whether a provider deletion has tombstoned any identity of that user."""
    return sa.exists().where(
        Identity.user_id == user_id,
        Identity.provider == IdentityDeletion.provider,
        Identity.subject == IdentityDeletion.subject,
    )


def can_sign_in() -> sa.ColumnElement[bool]:
    """The accounts `_principal` resolves: active, with no tombstoned identity."""
    return sa.and_(User.is_active.is_(True), ~tombstoned(User.user_id))


class DatabasePrincipalRepository:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        *,
        workos_users: WorkOSUsers | None = None,
    ) -> None:
        """Keep account storage and optional authoritative WorkOS profile recovery."""
        self._sessions = sessions
        self._workos_users = workos_users

    async def resolve(
        self, provider: str, subject: str, *, email: str | None = None
    ) -> Principal | None:
        """Map the identity to its account, creating one on first sign-in."""
        # Keep transaction ownership visible: claim recovery with account writes,
        # commit before HTTP, and reopen only to persist a returned profile.
        # A recovery helper owning a transaction would add a checkout to this path.
        lookup_due = False
        lookup_email = None
        async with self._sessions() as session, session.begin():
            if await session.get(IdentityDeletion, (provider, subject)) is not None:
                return None
            identity = await session.get(Identity, (provider, subject))
            if identity is None:
                await identity_lock(session, f"{provider}\n{subject}")
                if await session.get(IdentityDeletion, (provider, subject)) is not None:
                    return None
                identity = await session.get(Identity, (provider, subject))
            if identity is None:
                user = User(user_id=str(uuid4()), role=Role.CONTRIBUTOR, is_active=True)
                session.add(user)
                await session.flush()
                identity = Identity(
                    provider=provider, subject=subject, user_id=user.user_id
                )
                session.add_all(
                    [
                        identity,
                        Contributor(
                            user_id=user.user_id,
                            handle=user.user_id,
                            status=ContributorStatus.QUALIFYING,
                        ),
                    ]
                )
                await session.flush()
            user_id = identity.user_id
            if email is not None:
                # The signed token supplies the account email before optional recovery.
                await session.execute(
                    sa.update(User)
                    .where(User.user_id == user_id, User.email.is_distinct_from(email))
                    .values(email=email)
                )
            if self._workos_users:
                stored = await session.get(User, user_id)
                if stored is None:
                    return None
                if not (
                    (email or stored.email) and stored.first_name and stored.last_name
                ):
                    lookup_email = stored.email
                    now = datetime.now(UTC)
                    lookup_due = (
                        await session.scalar(
                            sa.update(Identity)
                            .where(
                                Identity.provider == provider,
                                Identity.subject == subject,
                                sa.or_(
                                    Identity.profile_lookup_at.is_(None),
                                    Identity.profile_lookup_at
                                    <= now - timedelta(minutes=5),
                                ),
                            )
                            .values(profile_lookup_at=now)
                            .returning(Identity.subject)
                        )
                        is not None
                    )
        profile = (
            await self._workos_users.get(provider, subject)
            if lookup_due and self._workos_users
            else None
        )
        if profile is None:
            return await self.principal_for(user_id)
        async with self._sessions() as session, session.begin():
            if await session.get(IdentityDeletion, (provider, subject)) is not None:
                return None
            if email is None:
                await session.execute(
                    sa.update(User)
                    .where(
                        User.user_id == user_id,
                        User.email.is_distinct_from(profile.email),
                        User.email.is_not_distinct_from(lookup_email),
                    )
                    .values(email=profile.email)
                )
            first = sa.func.coalesce(User.first_name, profile.first_name)
            last = sa.func.coalesce(User.last_name, profile.last_name)
            display = sa.func.coalesce(
                User.display_name,
                sa.func.nullif(sa.func.trim(sa.func.concat_ws(" ", first, last)), ""),
            )
            await session.execute(
                sa.update(User)
                .where(
                    User.user_id == user_id,
                    sa.or_(
                        User.first_name.is_distinct_from(first),
                        User.last_name.is_distinct_from(last),
                        User.display_name.is_distinct_from(display),
                    ),
                )
                .values(first_name=first, last_name=last, display_name=display)
            )
        return await self.principal_for(user_id)

    async def principal_for(self, user_id: str) -> Principal | None:
        async with self._sessions() as session, session.begin():
            return await self.locked_principal(session, user_id)

    @staticmethod
    async def locked_principal(session: AsyncSession, user_id: str) -> Principal | None:
        """`_principal` under the users key-share lock and each identity's shared
        advisory lock, so a concurrent reconcile() tombstone serialises with it."""
        await session.execute(
            sa.select(User.user_id)
            .where(User.user_id == user_id)
            .with_for_update(read=True, key_share=True)
        )
        identities = await session.scalars(
            sa.select(Identity)
            .where(Identity.user_id == user_id)
            .order_by(Identity.provider, Identity.subject)
        )
        for identity in identities:
            await identity_lock(
                session, f"{identity.provider}\n{identity.subject}", shared=True
            )
        return await DatabasePrincipalRepository._principal(session, user_id)

    @staticmethod
    async def read_principal(session: AsyncSession, user_id: str) -> Principal | None:
        """`_principal` without its locks, for a check in a transaction that goes on to
        call out and must not hold off a concurrent tombstone meanwhile."""
        return await DatabasePrincipalRepository._principal(session, user_id)

    @staticmethod
    async def _principal(session: AsyncSession, user_id: str) -> Principal | None:
        user = await session.get(User, user_id)
        if user is None or not user.is_active:
            return None
        deleted = await session.scalar(sa.select(tombstoned(sa.literal(user_id))))
        if deleted:
            return None
        capabilities = await session.scalars(
            sa.select(UserCapability.capability).where(
                UserCapability.user_id == user_id
            )
        )
        return Principal(
            user_id=user.user_id,
            role=user.role,
            capabilities=frozenset(capabilities),
            display_name=user.display_name,
            profile_complete=profile_complete(
                user.first_name, user.last_name, user.linkedin_url
            ),
        )
