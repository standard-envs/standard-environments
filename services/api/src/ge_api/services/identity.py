"""Transactional external-identity mapping to GE-owned principals."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased

from ge_api.db.base import text_array
from ge_api.db.tables.identity import (
    Contributor,
    Identity,
    IdentityDeletion,
    Organization,
    OrganizationInvitation,
    OrganizationMember,
    SessionRevocation,
    User,
    UserCapability,
)
from ge_api.profile_schemas import profile_complete
from ge_api.services.account_profile import (
    ensure_account_profile,
    write_account_profile,
)
from ge_api.services.identity_lifecycle import identity_lock, lock_user_identities
from ge_api.services.workos_http import WorkOSUnavailable
from ge_api.services.workos_users import WorkOSUser, WorkOSUsers
from ge_core.models.user import ContributorStatus
from ge_core.ports.identity import (
    PERSONAL_ORGANIZATION_NAME,
    Capability,
    OrganizationKind,
    OrganizationRole,
    Principal,
    Role,
)


class ProfileRefreshOutcome(StrEnum):
    """Result of refreshing an existing account's profile from WorkOS."""

    SKIPPED = "skipped"
    APPLIED = "applied"
    STALE_EMAIL = "stale_email"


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


async def _identity_state(
    session: AsyncSession, provider: str, subject: str, session_id: str | None
) -> tuple[str | None, bool]:
    """Read the owner and any deletion or revocation, including before first login."""
    owner = (
        sa.select(Identity.user_id)
        .where(Identity.provider == provider, Identity.subject == subject)
        .scalar_subquery()
    )
    refused: sa.ColumnElement[bool] = sa.exists().where(
        IdentityDeletion.provider == provider, IdentityDeletion.subject == subject
    )
    if session_id is not None:
        refused = sa.or_(refused, _session_revoked(provider, session_id))
    user_id, blocked = (await session.execute(sa.select(owner, refused))).one()
    return user_id, blocked


def _session_revoked(provider: str, session_id: str) -> sa.Exists:
    """Build the indexed revocation predicate for identity reads and writes."""
    return sa.exists().where(
        SessionRevocation.provider == provider,
        SessionRevocation.session_id == session_id,
    )


async def ensure_personal_organization(session: AsyncSession, user_id: str) -> None:
    """Idempotently ensure *user_id* has their personal organization and owner row."""
    await session.execute(
        pg_insert(Organization)
        .values(
            organization_id=uuid4(),
            name=PERSONAL_ORGANIZATION_NAME,
            kind=OrganizationKind.PERSONAL,
            created_by=user_id,
        )
        .on_conflict_do_nothing(
            index_elements=[Organization.created_by],
            index_where=sa.text("kind = 'personal'"),
        )
    )
    await session.execute(
        pg_insert(OrganizationMember)
        .from_select(
            ["organization_id", "user_id", "role"],
            sa.select(
                Organization.organization_id,
                sa.literal(user_id, sa.Text()),
                sa.cast(
                    sa.literal(
                        OrganizationRole.OWNER.value,
                        OrganizationMember.role.type,
                    ),
                    OrganizationMember.role.type,
                ),
            ).where(
                Organization.kind == OrganizationKind.PERSONAL,
                Organization.created_by == user_id,
            ),
        )
        .on_conflict_do_nothing(
            index_elements=[
                OrganizationMember.organization_id,
                OrganizationMember.user_id,
            ]
        )
    )


#: How long an organization's invitation can be accepted, the same as WorkOS's own.
ORGANIZATION_INVITATION_LIFETIME = timedelta(days=7)


def invitation_open() -> sa.ColumnElement[bool]:
    """Whether an organization's invitation can still be accepted."""
    return (
        OrganizationInvitation.created_at
        > sa.func.now() - ORGANIZATION_INVITATION_LIFETIME
    )


async def lock_joining_account(session: AsyncSession, user_id: str) -> None:
    """Hold the account before it joins an organization, as a first sign-in does: the
    join stores a key on it last, so two joins taking it last could deadlock."""
    await session.execute(
        sa.select(User.user_id)
        .where(User.user_id == user_id)
        .with_for_update(key_share=True)
    )


async def join_invited_organizations(
    session: AsyncSession,
    user_id: str,
    verified_email: str,
    *,
    invitation_id: UUID | None = None,
) -> list[UUID]:
    """Turn *invitation_id*, or else the email's only open one, into a membership.

    Deleting the row claims it, so a revoke or a second accept finds nothing."""
    if invitation_id is None:
        waiting = await session.scalars(
            sa.select(OrganizationInvitation.invitation_id).where(
                OrganizationInvitation.email == verified_email, invitation_open()
            )
        )
        # A person joins only one, so with several waiting they pick which to accept.
        ids = waiting.all()
        if len(ids) != 1:
            return []
        invitation_id = ids[0]
    await lock_joining_account(session, user_id)
    # Review finding (whoever holds the email later can take its invitation), left as
    # is: it expires after 7 days, only the platform owner can invite a new account
    # (ADR-0010), every member sees pending invitations, and an owner can revoke them.
    taken = sa.delete(OrganizationInvitation).where(
        OrganizationInvitation.email == verified_email,
        OrganizationInvitation.invitation_id == invitation_id,
        invitation_open(),
    )
    invitations = (
        await session.execute(
            taken.returning(
                OrganizationInvitation.organization_id, OrganizationInvitation.role
            )
        )
    ).all()
    if invitations:
        await session.execute(
            pg_insert(OrganizationMember)
            .values(
                [
                    {
                        "organization_id": organization_id,
                        "user_id": user_id,
                        "role": role,
                    }
                    for organization_id, role in invitations
                ]
            )
            .on_conflict_do_nothing(
                index_elements=[
                    OrganizationMember.organization_id,
                    OrganizationMember.user_id,
                ]
            )
        )
    return [organization_id for organization_id, _ in invitations]


def joined_another(refused: IntegrityError) -> bool:
    """Whether a join was refused because the person is in a shared organization."""
    # 23505 is unique_violation: in a join, only `one_shared_organization` raises it.
    return getattr(refused.orig, "sqlstate", None) == "23505"


async def _create_identity(
    session: AsyncSession,
    provider: str,
    subject: str,
    email: str | None,
    *,
    session_revoked: sa.Exists | None = None,
) -> User | None:
    """Create an account and its minimum-privilege rows under the subject lock."""
    values = sa.select(
        sa.literal(str(uuid4())),
        sa.cast(sa.literal(Role.CONTRIBUTOR, User.role.type), User.role.type),
        sa.true(),
        sa.literal(email, sa.Text()),
    )
    if session_revoked is not None:
        values = values.where(~session_revoked)
    user = (
        await session.execute(
            sa.insert(User)
            .from_select(["user_id", "role", "is_active", "email"], values)
            .returning(User)
        )
    ).scalar_one_or_none()
    if user is None:
        return None
    session.add_all(
        [
            Identity(provider=provider, subject=subject, user_id=user.user_id),
            Contributor(
                user_id=user.user_id,
                handle=user.user_id,
                status=ContributorStatus.QUALIFYING,
            ),
        ]
    )
    await session.flush()
    await ensure_personal_organization(session, user.user_id)
    await ensure_account_profile(session, user.user_id)
    return user


def _to_principal(user: User, capabilities: Iterable[Capability]) -> Principal:
    """Build the public principal from the account and its current grants."""
    return Principal(
        user_id=user.user_id,
        role=user.role,
        capabilities=frozenset(capabilities),
        display_name=user.display_name,
        profile_complete=profile_complete(
            user.first_name, user.last_name, user.linkedin_url
        ),
    )


async def _account_with_principal(
    session: AsyncSession, user_id: str, *, session_revoked: sa.Exists | None = None
) -> tuple[User, Principal] | None:
    """Read an authorized account and its grants after the locks have been acquired."""
    statement = (
        sa.select(User, UserCapability.capability)
        .outerjoin(UserCapability, UserCapability.user_id == User.user_id)
        .where(User.user_id == user_id, can_sign_in())
    )
    if session_revoked is not None:
        statement = statement.where(~session_revoked)
    rows = (await session.execute(statement)).all()
    if not rows:
        return None
    user = rows[0][0]
    return user, _to_principal(user, (cap for _, cap in rows if cap is not None))


async def read_principals(
    session: AsyncSession, user_ids: Iterable[str]
) -> dict[str, Principal]:
    """`read_principal` for several accounts in one read; an account that cannot sign
    in (`can_sign_in`) is left out."""
    rows = await session.execute(
        sa.select(User, UserCapability.capability)
        .outerjoin(UserCapability, UserCapability.user_id == User.user_id)
        .where(
            User.user_id == sa.any_(text_array(sorted(set(user_ids)))), can_sign_in()
        )
    )
    users: dict[str, User] = {}
    grants: dict[str, list[Capability]] = {}
    for user, capability in rows:
        users[user.user_id] = user
        if capability is not None:
            grants.setdefault(user.user_id, []).append(capability)
    return {
        uid: _to_principal(user, grants.get(uid, ())) for uid, user in users.items()
    }


#: The account fields a WorkOS lookup fills; one empty or missing makes the account due.
PROFILE_FIELDS = ("email", "first_name", "last_name")


def profile_missing(user: User, *, signed_email: str | None = None) -> bool:
    """Whether the account lacks a profile field; a signed token email counts as one."""
    values = {name: getattr(user, name) for name in PROFILE_FIELDS}
    values["email"] = signed_email or values["email"]
    return not all(values.values())


def missing_profile_fields() -> sa.ColumnElement[bool]:
    """`profile_missing` without a signed email, as SQL for selecting accounts."""
    return sa.or_(
        *(sa.func.coalesce(getattr(User, name), "") == "" for name in PROFILE_FIELDS)
    )


async def _guarded_identity_update(
    session: AsyncSession, statement: sa.Update, session_revoked: sa.Exists | None
) -> bool | None:
    """Return whether a returning update wrote a row, or None for revocation."""
    if session_revoked is None:
        return await session.scalar(statement) is not None
    state = sa.select(session_revoked.label("revoked")).cte("identity_write_session")
    written = statement.where(~sa.select(state.c.revoked).scalar_subquery()).cte(
        "identity_write"
    )
    return await session.scalar(
        sa.select(sa.case((state.c.revoked, None), else_=sa.select(written).exists()))
    )


async def claim_profile_lookup(
    session: AsyncSession,
    provider: str,
    subject: str,
    now: datetime,
    *,
    session_revoked: sa.Exists | None = None,
) -> bool | None:
    """Claim the WorkOS lookup. Return None for revocation or False for no claim."""
    statement = (
        sa.update(Identity)
        .where(
            Identity.provider == provider,
            Identity.subject == subject,
            sa.or_(
                Identity.profile_lookup_at.is_(None),
                Identity.profile_lookup_at <= now - timedelta(minutes=5),
            ),
        )
        .values(profile_lookup_at=now)
        .returning(Identity.subject)
    )
    return await _guarded_identity_update(session, statement, session_revoked)


async def apply_workos_profile(
    session: AsyncSession,
    user_id: str,
    profile: WorkOSUser,
    *,
    token_email: str | None,
    lookup_email: str | None,
    session_revoked: sa.Exists | None = None,
) -> bool:
    """Apply a verified profile in one statement and report whether it changed."""
    # Writers reject empty names and email. Use coalesce to fill only NULL names.
    first = sa.func.coalesce(User.first_name, profile.first_name)
    last = sa.func.coalesce(User.last_name, profile.last_name)
    display = sa.func.coalesce(
        User.display_name,
        sa.func.nullif(sa.func.trim(sa.func.concat_ws(" ", first, last)), ""),
    )
    names_change = sa.or_(
        User.first_name.is_distinct_from(first),
        User.last_name.is_distinct_from(last),
        User.display_name.is_distinct_from(display),
    )
    statement = (
        sa.update(User)
        .where(User.user_id == user_id)
        .values(first_name=first, last_name=last, display_name=display)
    )
    changes = names_change
    if token_email is None:
        verified_email = profile.verified_email
        email_change = sa.and_(
            User.email.is_not_distinct_from(lookup_email),
            User.email.is_distinct_from(verified_email),
        )
        statement = statement.values(
            email=sa.case((email_change, verified_email), else_=User.email)
        )
        changes = sa.or_(names_change, email_change)
    if session_revoked is not None:
        statement = statement.where(~session_revoked)

    # PostgreSQL 18 returns the actual old row after a concurrent update.
    old_display = sa.literal_column("old.display_name", sa.Text())
    written = (
        await session.execute(
            statement.where(changes).returning(
                User.first_name,
                User.last_name,
                User.linkedin_url,
                sa.or_(
                    User.first_name.is_distinct_from(
                        sa.literal_column("old.first_name")
                    ),
                    User.last_name.is_distinct_from(sa.literal_column("old.last_name")),
                    User.display_name.is_distinct_from(old_display),
                ),
                sa.and_(old_display.is_(None), User.display_name.is_not(None)),
            )
        )
    ).one_or_none()
    if written is None:
        return False
    first_name, last_name, linkedin, names_changed, display_added = written
    if names_changed:
        await write_account_profile(
            session,
            user_id,
            first_name=first_name,
            last_name=last_name,
            linkedin_url=linkedin,
        )
    if display_added:
        # Function-local: `live_changes` imports this module through `sync_reads`.
        from ge_api.services.live_changes import notify_leaderboard_pages

        await notify_leaderboard_pages(session, users=[user_id])
    return True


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
        self,
        provider: str,
        subject: str,
        *,
        email: str | None = None,
        session_id: str | None = None,
    ) -> Principal | None:
        """Map the identity to its account, creating one on first sign-in."""
        principal = None
        created = False
        revoked = (
            _session_revoked(provider, session_id) if session_id is not None else None
        )
        async with self._sessions() as session, session.begin():
            user_id, blocked = await _identity_state(
                session, provider, subject, session_id
            )
            if blocked:
                return None
            if user_id is None:
                # First login commits before taking the owner's shared locks.
                await identity_lock(session, f"{provider}\n{subject}")
                user_id, blocked = await _identity_state(
                    session, provider, subject, session_id
                )
                if blocked:
                    return None
                created = user_id is None
                user = (
                    await _create_identity(
                        session, provider, subject, email, session_revoked=revoked
                    )
                    if created
                    else await session.get(User, user_id)
                )
                if user is None:
                    return None
            else:
                await lock_user_identities(session, user_id)
                account = await _account_with_principal(
                    session, user_id, session_revoked=revoked
                )
                if account is None:
                    return None
                user, principal = account
            user_id, lookup_email = user.user_id, user.email
            if email is not None and lookup_email != email:
                statement = (
                    sa.update(User)
                    .where(User.user_id == user_id, User.email.is_distinct_from(email))
                    .values(email=email)
                    .returning(User.user_id)
                )
                if await _guarded_identity_update(session, statement, revoked) is None:
                    return None
            lookup_due = (
                self._workos_users is not None
                and profile_missing(user, signed_email=email)
                and await claim_profile_lookup(
                    session,
                    provider,
                    subject,
                    datetime.now(UTC),
                    session_revoked=revoked,
                )
            )
            if lookup_due is None:
                return None
            if principal is not None and not lookup_due:
                return principal
        profile = (
            await self._workos_users.get(provider, subject)
            if lookup_due and self._workos_users
            else None
        )
        if profile is not None:
            async with self._sessions() as session, session.begin():
                owner, blocked = await _identity_state(
                    session, provider, subject, session_id
                )
                if blocked or owner != user_id:
                    return None
                await apply_workos_profile(
                    session,
                    user_id,
                    profile,
                    token_email=email,
                    lookup_email=lookup_email,
                    session_revoked=revoked,
                )
                # Review finding (join at a later sign-in when this lookup fails), left
                # as is: only a new account joins by itself; others accept.
                if created and profile.verified_email is not None:
                    try:
                        async with session.begin_nested():
                            await join_invited_organizations(
                                session, user_id, profile.verified_email
                            )
                    except IntegrityError as exc:
                        # They joined another meanwhile, so the invitation waits.
                        if not joined_another(exc):
                            raise
        async with self._sessions() as session, session.begin():
            return await self.locked_principal(
                session, user_id, session_revoked=revoked
            )

    async def recover_missing_profiles(self) -> int:
        """Fill missing email and names from WorkOS for accounts that send no requests.

        The identity sync runs this, so an account need not sign in again to be filled.
        """
        if self._workos_users is None:
            return 0
        provider = self._workos_users.provider
        identity = aliased(Identity)
        async with self._sessions() as session:
            subjects = list(
                await session.scalars(
                    sa.select(identity.subject)
                    .join(User, User.user_id == identity.user_id)
                    .where(
                        identity.provider == provider,
                        can_sign_in(),
                        missing_profile_fields(),
                    )
                    .order_by(identity.subject)
                )
            )
        recovered = 0
        failure: WorkOSUnavailable | None = None
        for subject in subjects:
            claimed_at = datetime.now(UTC)
            async with self._sessions() as session, session.begin():
                row = await session.get(Identity, (provider, subject))
                stored = await session.get(User, row.user_id) if row else None
                if stored is None or not profile_missing(stored):
                    continue
                user_id, lookup_email = stored.user_id, stored.email
                if not await claim_profile_lookup(
                    session, provider, subject, claimed_at
                ):
                    continue
            # Serial and unbounded on purpose: on 2026-10-26 production had 4
            # identities and 0 due, each asked at most once per 5-minute cooldown
            # with a 2 s deadline, so the pass cannot hold up deletion polling.
            try:
                profile = await self._workos_users.get(
                    provider, subject, raise_on_error=True
                )
            except WorkOSUnavailable as exc:
                async with self._sessions() as session, session.begin():
                    await session.execute(
                        sa.update(Identity)
                        .where(
                            Identity.provider == provider,
                            Identity.subject == subject,
                            Identity.profile_lookup_at == claimed_at,
                        )
                        .values(profile_lookup_at=None)
                    )
                if failure is None:
                    failure = exc
                continue
            if profile is None:
                continue
            async with self._sessions() as session, session.begin():
                if await session.get(IdentityDeletion, (provider, subject)) is not None:
                    continue
                recovered += await apply_workos_profile(
                    session,
                    user_id,
                    profile,
                    token_email=None,
                    lookup_email=lookup_email,
                )
        if failure is not None:
            raise failure
        return recovered

    async def refresh_existing_profile(
        self, provider: str, subject: str
    ) -> ProfileRefreshOutcome:
        """Refresh an existing active mapping from WorkOS; never create or resurrect."""
        if self._workos_users is None:
            return ProfileRefreshOutcome.SKIPPED
        async with self._sessions() as session:
            if await session.get(IdentityDeletion, (provider, subject)) is not None:
                return ProfileRefreshOutcome.SKIPPED
            row = await session.get(Identity, (provider, subject))
            stored = await session.get(User, row.user_id) if row is not None else None
            if stored is None:
                return ProfileRefreshOutcome.SKIPPED
            user_id, lookup_email = stored.user_id, stored.email
        profile = await self._workos_users.get(provider, subject, raise_on_error=True)
        if profile is None:
            return ProfileRefreshOutcome.SKIPPED
        async with self._sessions() as session, session.begin():
            await identity_lock(session, f"{provider}\n{subject}")
            if await session.get(IdentityDeletion, (provider, subject)) is not None:
                return ProfileRefreshOutcome.SKIPPED
            current = await session.get(Identity, (provider, subject))
            if current is None or current.user_id != user_id:
                return ProfileRefreshOutcome.SKIPPED
            current_user = await session.get(User, user_id, populate_existing=True)
            if current_user is None:
                return ProfileRefreshOutcome.SKIPPED
            if current_user.email not in (lookup_email, profile.verified_email):
                return ProfileRefreshOutcome.STALE_EMAIL
            await apply_workos_profile(
                session,
                user_id,
                profile,
                token_email=None,
                lookup_email=lookup_email,
            )
            return ProfileRefreshOutcome.APPLIED

    async def principal_for_identity(
        self, provider: str, subject: str, *, session_id: str | None = None
    ) -> Principal | None:
        """The account an existing identity maps to, with no first-sign-in branch, so
        a missing identity is refused and nothing is written."""
        async with self._sessions() as session, session.begin():
            owner = sa.select(Identity.user_id).where(
                Identity.provider == provider, Identity.subject == subject
            )
            user_id = await session.scalar(owner)
            if user_id is None:
                return None
            revoked = (
                _session_revoked(provider, session_id)
                if session_id is not None
                else None
            )
            return await self.locked_principal(
                session, user_id, session_revoked=revoked
            )

    async def principal_for(self, user_id: str) -> Principal | None:
        async with self._sessions() as session, session.begin():
            return await self.locked_principal(session, user_id)

    @staticmethod
    async def locked_principal(
        session: AsyncSession, user_id: str, *, session_revoked: sa.Exists | None = None
    ) -> Principal | None:
        """Read the principal after the account and its linked identities are locked."""
        await lock_user_identities(session, user_id)
        if session_revoked is None:
            return await DatabasePrincipalRepository._principal(session, user_id)
        account = await _account_with_principal(
            session, user_id, session_revoked=session_revoked
        )
        return account[1] if account is not None else None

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
        return _to_principal(user, capabilities)
