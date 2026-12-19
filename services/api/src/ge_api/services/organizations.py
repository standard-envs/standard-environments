"""Shared billing organizations: their members, roles and pending invitations.
Not the task-publishing `orgs` (`okf/architectures/organizations.md`)."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ge_api.db.tables import (
    Identity,
    Organization,
    OrganizationBilling,
    OrganizationInvitation,
    OrganizationMember,
    User,
)
from ge_api.schemas import (
    OrganizationBalanceRead,
    OrganizationInvitationRead,
    OrganizationMemberRead,
    OrganizationMembersRead,
    OrganizationRead,
    OrganizationsRead,
    ReceivedInvitationRead,
)
from ge_api.services.board_keys import lock_board_keys
from ge_api.services.identity import (
    can_sign_in,
    invitation_open,
    join_invited_organizations,
    joined_another,
    lock_joining_account,
)
from ge_core.ports.identity import OrganizationKind, OrganizationRole


class OrganizationNotFound(LookupError):
    """No such organization, member or invitation that the caller may see."""


class OrganizationRefused(ValueError):
    """The caller may not make that change; the message says why."""


def _membership(organization_id: UUID, user_id: str) -> tuple[Any, ...]:
    """The conditions that pick one user's membership of one organization."""
    return (
        OrganizationMember.organization_id == organization_id,
        OrganizationMember.user_id == user_id,
    )


def _sent_to(user_id: str) -> tuple[Any, ...]:
    """The conditions that pick the open invitations to one user's stored email."""
    return (
        OrganizationInvitation.email == sa.func.lower(User.email),
        User.user_id == user_id,
        invitation_open(),
    )


def _organizations_of(user_id: str, *, internal: bool = False) -> sa.Select[Any]:
    """Each organization the user is in, with their role.

    *internal* alone decides whether the internal one is listed, not a member row."""
    usable = sa.and_(
        Organization.kind != OrganizationKind.INTERNAL,
        OrganizationMember.role.is_not(None),
    )
    if internal:
        usable = sa.or_(usable, Organization.kind == OrganizationKind.INTERNAL)
    return (
        sa.select(
            Organization.organization_id,
            Organization.name,
            Organization.kind,
            OrganizationMember.role,
        )
        .outerjoin(
            OrganizationMember,
            sa.and_(
                OrganizationMember.organization_id == Organization.organization_id,
                OrganizationMember.user_id == user_id,
            ),
        )
        .where(usable)
    )


def _kind(organization_id: UUID) -> sa.Select[tuple[OrganizationKind]]:
    """The read of one organization's kind."""
    return sa.select(Organization.kind).where(
        Organization.organization_id == organization_id
    )


async def _role(
    session: AsyncSession, user_id: str, organization_id: UUID
) -> OrganizationRole | None:
    """The user's role in the organization, or None when they are not a member."""
    return await session.scalar(
        sa.select(OrganizationMember.role).where(*_membership(organization_id, user_id))
    )


async def _shared_role(
    session: AsyncSession, user_id: str, organization_id: UUID, *, lock: bool = True
) -> OrganizationRole:
    """The caller's role in a shared organization; *lock* keeps its row until commit.

    The lock comes first, so of two changes at once the second reads the first's."""
    kind = _kind(organization_id)
    if lock:
        # NO KEY UPDATE, which does not block the foreign key check of a launch.
        kind = kind.with_for_update(key_share=True)
    found = await session.scalar(kind)
    role = await _role(session, user_id, organization_id)
    if found is None or role is None:
        raise OrganizationNotFound("no such organization")
    if found is not OrganizationKind.SHARED:
        raise OrganizationRefused("only a shared organization's members can change")
    return role


async def _require_owner(
    session: AsyncSession, user_id: str, organization_id: UUID, *, lock: bool = True
) -> None:
    """Refuse a caller who is not an owner of that shared organization."""
    role = await _shared_role(session, user_id, organization_id, lock=lock)
    if role is not OrganizationRole.OWNER:
        raise OrganizationRefused("only an owner of the organization can do that")


async def require_owner_to_read(
    session: AsyncSession, user_id: str, organization_id: UUID
) -> None:
    """Refuse a reader who is not an owner of that shared organization."""
    await _require_owner(session, user_id, organization_id, lock=False)


async def require_billing_owner(
    session: AsyncSession, user_id: str, organization_id: UUID
) -> None:
    """Refuse a caller who does not own that personal or shared organization; the
    internal one is never billed (ADR-0043)."""
    kind = await session.scalar(_kind(organization_id))
    role = await _role(session, user_id, organization_id)
    if kind is None or role is None:
        raise OrganizationNotFound("no such organization")
    if kind is OrganizationKind.INTERNAL:
        raise OrganizationRefused("the internal organization is not billed")
    if role is not OrganizationRole.OWNER:
        raise OrganizationRefused("only an owner of the organization can do that")


async def organization_balance(
    session: AsyncSession, user_id: str, organization_id: UUID
) -> OrganizationBalanceRead:
    """An organization's plan and balance, for its owners; it holds no cost."""
    await require_billing_owner(session, user_id, organization_id)
    row = await session.execute(
        sa.select(
            OrganizationBilling.organization_id,
            OrganizationBilling.plan,
            OrganizationBilling.balance_cents,
        ).where(OrganizationBilling.organization_id == organization_id)
    )
    return OrganizationBalanceRead.model_validate(row.one())


async def _keep_an_owner(
    session: AsyncSession, organization_id: UUID, leaving: str
) -> None:
    """Refuse when nobody but *leaving* could sign in as an owner."""
    other = sa.exists().where(
        OrganizationMember.organization_id == organization_id,
        OrganizationMember.user_id != leaving,
        OrganizationMember.role == OrganizationRole.OWNER,
        OrganizationMember.user_id == User.user_id,
        can_sign_in(),
    )
    if not await session.scalar(sa.select(other)):
        raise OrganizationRefused("the organization needs at least one owner")


async def _is_alone(session: AsyncSession, organization_id: UUID, user_id: str) -> bool:
    """Whether the user is the only member, once any join already under way is done.

    A join deletes its invitation first, so locking the invitations waits for it."""
    await session.execute(
        sa.select(OrganizationInvitation.invitation_id)
        .where(OrganizationInvitation.organization_id == organization_id)
        .with_for_update()
    )
    # A separate statement, so under READ COMMITTED it sees who joined during the wait.
    other = sa.exists().where(
        OrganizationMember.organization_id == organization_id,
        OrganizationMember.user_id != user_id,
    )
    return not await session.scalar(sa.select(other))


async def list_organizations(
    session: AsyncSession, user_id: str, *, internal: bool
) -> OrganizationsRead:
    """The caller's organizations, and the invitations sent to their email."""
    mine = await session.execute(
        _organizations_of(user_id, internal=internal).order_by(
            Organization.created_at, Organization.organization_id
        )
    )
    inviter = aliased(User, name="inviter")
    received = await session.execute(
        sa.select(
            OrganizationInvitation.invitation_id,
            OrganizationInvitation.organization_id,
            Organization.name.label("organization_name"),
            inviter.display_name.label("invited_by_name"),
            OrganizationInvitation.role,
            OrganizationInvitation.created_at,
        )
        .join(
            Organization,
            Organization.organization_id == OrganizationInvitation.organization_id,
        )
        .join(inviter, inviter.user_id == OrganizationInvitation.invited_by)
        .join(User, sa.and_(*_sent_to(user_id)))
        .order_by(OrganizationInvitation.created_at)
    )
    return OrganizationsRead(
        organizations=[OrganizationRead.model_validate(row) for row in mine],
        invitations=[ReceivedInvitationRead.model_validate(row) for row in received],
    )


@contextmanager
def _joining() -> Iterator[None]:
    """Refuse the caller's second shared organization, which a trigger stops."""
    try:
        yield
    except IntegrityError as exc:
        if not joined_another(exc):
            raise
        raise OrganizationRefused("you can be in only one shared organization") from exc


async def create_organization(
    session: AsyncSession, user_id: str, name: str
) -> OrganizationRead:
    """Create a shared organization owned by the caller."""
    await lock_joining_account(session, user_id)
    organization_id = uuid4()
    await session.execute(
        sa.insert(Organization).values(
            organization_id=organization_id,
            name=name,
            kind=OrganizationKind.SHARED,
            created_by=user_id,
        )
    )
    with _joining():
        await session.execute(
            sa.insert(OrganizationMember).values(
                organization_id=organization_id,
                user_id=user_id,
                role=OrganizationRole.OWNER,
            )
        )
    return OrganizationRead(
        organization_id=organization_id,
        name=name,
        kind=OrganizationKind.SHARED,
        role=OrganizationRole.OWNER,
    )


async def list_members(
    session: AsyncSession, user_id: str, organization_id: UUID
) -> OrganizationMembersRead:
    """Who is in an organization the caller belongs to, and who is invited.

    Never the internal one, since a role change does not update its member rows."""
    kind = await session.scalar(_kind(organization_id))
    role = await _role(session, user_id, organization_id)
    if kind is OrganizationKind.INTERNAL or role is None:
        raise OrganizationNotFound("no such organization")
    members = await session.execute(
        sa.select(User.user_id, User.display_name, OrganizationMember.role)
        .join(OrganizationMember, OrganizationMember.user_id == User.user_id)
        .where(OrganizationMember.organization_id == organization_id)
        .order_by(OrganizationMember.created_at, User.user_id)
    )
    invitations = await session.scalars(
        sa.select(OrganizationInvitation)
        .where(
            OrganizationInvitation.organization_id == organization_id,
            invitation_open(),
        )
        .order_by(OrganizationInvitation.created_at)
    )
    return OrganizationMembersRead(
        members=[OrganizationMemberRead.model_validate(row) for row in members],
        invitations=[
            OrganizationInvitationRead.model_validate(row) for row in invitations
        ],
    )


async def check_invite(
    session: AsyncSession, user_id: str, organization_id: UUID, email: str
) -> bool:
    """Whether *email* has an account; refuses an invitation that cannot be made.

    It locks nothing, so WorkOS can be called before `invite` takes the lock."""
    await _require_owner(session, user_id, organization_id, lock=False)
    invited = sa.exists().where(
        OrganizationInvitation.email == email,
        OrganizationInvitation.organization_id == organization_id,
        invitation_open(),
    )
    if await session.scalar(sa.select(invited)):
        raise OrganizationRefused("that email is already invited")
    return await _refuse_a_member(session, organization_id, email)


async def _refuse_a_member(
    session: AsyncSession, organization_id: UUID, email: str
) -> bool:
    """Whether *email* has an account; refuses one already in the organization."""
    joined = sa.exists().where(
        OrganizationMember.organization_id == organization_id,
        OrganizationMember.user_id == User.user_id,
    )
    accounts = (
        await session.scalars(
            sa.select(joined)
            .select_from(User)
            .where(sa.func.lower(User.email) == email, can_sign_in())
        )
    ).all()
    if any(accounts):
        raise OrganizationRefused("that person is already a member")
    return bool(accounts)


async def invite(
    session: AsyncSession,
    user_id: str,
    organization_id: UUID,
    email: str,
    role: OrganizationRole,
) -> OrganizationInvitationRead:
    """Record one pending invitation for a lowercased email; an owner's act."""
    await _require_owner(session, user_id, organization_id)
    # An expired one still holds the email's place in the unique index.
    await session.execute(
        sa.delete(OrganizationInvitation).where(
            OrganizationInvitation.organization_id == organization_id,
            OrganizationInvitation.email == email,
            sa.not_(invitation_open()),
        )
    )
    invitation = await session.scalar(
        pg_insert(OrganizationInvitation)
        .values(
            organization_id=organization_id,
            email=email,
            role=role,
            invited_by=user_id,
        )
        .on_conflict_do_nothing(
            index_elements=[
                OrganizationInvitation.email,
                OrganizationInvitation.organization_id,
            ]
        )
        .returning(OrganizationInvitation)
    )
    if invitation is None:
        raise OrganizationRefused("that email is already invited")
    # A separate read after the insert, which waited for any accept claiming this
    # email's invitation, so someone who joined since `check_invite` is refused.
    await _refuse_a_member(session, organization_id, email)
    return OrganizationInvitationRead.model_validate(invitation)


async def revoke_invitation(
    session: AsyncSession, user_id: str, organization_id: UUID, invitation_id: UUID
) -> None:
    """Withdraw a pending invitation; an owner's act."""
    await _require_owner(session, user_id, organization_id)
    # Review finding (refuse an expired one), shown invalid: a page opened before it
    # expired still offers Withdraw, and deleting the row is what the owner asked for.
    revoked = await session.scalar(
        sa.delete(OrganizationInvitation)
        .where(
            OrganizationInvitation.organization_id == organization_id,
            OrganizationInvitation.invitation_id == invitation_id,
        )
        .returning(OrganizationInvitation.invitation_id)
    )
    if revoked is None:
        raise OrganizationNotFound("no such invitation")


async def check_invitation(
    session: AsyncSession, user_id: str, invitation_id: UUID
) -> None:
    """Refuse an invitation not sent to the caller, so it costs no WorkOS request."""
    pending = sa.exists().where(
        OrganizationInvitation.invitation_id == invitation_id, *_sent_to(user_id)
    )
    if not await session.scalar(sa.select(pending)):
        raise OrganizationNotFound("no such invitation")


async def identity_subject(
    session: AsyncSession, user_id: str, provider: str
) -> str | None:
    """The subject the user signs in with at that provider."""
    return await session.scalar(
        sa.select(Identity.subject).where(
            Identity.user_id == user_id, Identity.provider == provider
        )
    )


async def accept_invitation(
    session: AsyncSession, user_id: str, invitation_id: UUID, verified_email: str
) -> OrganizationRead:
    """Join the organization that invited the caller's WorkOS-verified email."""
    with _joining():
        joined = await join_invited_organizations(
            session, user_id, verified_email, invitation_id=invitation_id
        )
    if not joined:
        raise OrganizationNotFound("no such invitation")
    mine = _organizations_of(user_id).where(Organization.organization_id == joined[0])
    return OrganizationRead.model_validate((await session.execute(mine)).one())


async def decline_invitation(
    session: AsyncSession, invitation_id: UUID, verified_email: str
) -> None:
    """Delete an open invitation to the caller's verified email; nothing is joined."""
    declined = await session.scalar(
        sa.delete(OrganizationInvitation)
        .where(
            OrganizationInvitation.email == verified_email,
            OrganizationInvitation.invitation_id == invitation_id,
            invitation_open(),
        )
        .returning(OrganizationInvitation.invitation_id)
    )
    if declined is None:
        raise OrganizationNotFound("no such invitation")


async def set_member_role(
    session: AsyncSession,
    user_id: str,
    organization_id: UUID,
    member_id: str,
    role: OrganizationRole,
) -> None:
    """Make a member an owner or a plain member; an owner's act."""
    await _require_owner(session, user_id, organization_id)
    current = await _role(session, member_id, organization_id)
    if current is None:
        raise OrganizationNotFound("no such member")
    if current is OrganizationRole.OWNER and role is not OrganizationRole.OWNER:
        await _keep_an_owner(session, organization_id, member_id)
    await session.execute(
        sa.update(OrganizationMember)
        .where(*_membership(organization_id, member_id))
        .values(role=role)
    )


async def remove_member(
    session: AsyncSession, user_id: str, organization_id: UUID, member_id: str
) -> None:
    """Remove a member, an owner's act, or leave when the caller names themself.

    An only member may leave; invitations go too, or a newcomer would have no owner."""
    role = await _shared_role(session, user_id, organization_id)
    if member_id != user_id and role is not OrganizationRole.OWNER:
        raise OrganizationRefused("only an owner of the organization can do that")
    removed = await _role(session, member_id, organization_id)
    if removed is None:
        raise OrganizationNotFound("no such member")
    if removed is OrganizationRole.OWNER:
        # Review finding (an account can create and leave organizations without limit,
        # with names of any length) stands as decided: a cap needs a real incident, and
        # there has been none. A left one's row stays because runs and bills name it.
        if await _is_alone(session, organization_id, member_id):
            await session.execute(
                sa.delete(OrganizationInvitation).where(
                    OrganizationInvitation.organization_id == organization_id
                )
            )
        else:
            await _keep_an_owner(session, organization_id, member_id)
    # Locked before the membership goes, as a revoked benchmark share does: a board key
    # write that read it commits first, so this statement's trigger drops that key too.
    await lock_board_keys(session)
    await session.execute(
        sa.delete(OrganizationMember).where(*_membership(organization_id, member_id))
    )
