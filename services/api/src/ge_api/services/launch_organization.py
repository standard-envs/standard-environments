"""Which billing organization a launch may run under."""

from typing import Protocol
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import Organization, OrganizationMember
from ge_api.services.account_profile import write_account_profile
from ge_api.services.organizations import OrganizationNotFound
from ge_core.ports.identity import OrganizationKind

OrganizationCache = dict[tuple[str | None, UUID], UUID | None]


class LaunchSource(Protocol):
    """The stored ownership and billing organization of a source launch."""

    @property
    def submitted_by(self) -> str | None:
        """The submitter recorded on the source."""
        ...

    @property
    def organization_id(self) -> UUID | None:
        """The organization recorded on the source."""
        ...


async def _allowed_organization(
    session: AsyncSession, user_id: str | None, organization_id: UUID
) -> UUID | None:
    """The organization, or None when the user may not launch under it now."""
    member = sa.exists().where(
        OrganizationMember.organization_id == Organization.organization_id,
        OrganizationMember.user_id == user_id,
    )
    return await session.scalar(
        sa.select(Organization.organization_id).where(
            Organization.organization_id == organization_id,
            sa.or_(
                Organization.organization_id == sa.func.launch_organization(user_id),
                sa.and_(Organization.kind != OrganizationKind.INTERNAL, member),
            ),
        )
    )


async def chosen_organization(
    session: AsyncSession, user_id: str, organization_id: UUID | None
) -> UUID | None:
    """The organization a launch names, refused unless the user may launch under it."""
    if organization_id is None:
        return None
    if await _allowed_organization(session, user_id, organization_id) is None:
        raise OrganizationNotFound("no such organization")
    return organization_id


async def remember_organization(
    session: AsyncSession, user_id: str, chosen: UUID | None
) -> None:
    """Store the organization a new launch chose as the account's last used."""
    if chosen is not None:
        await write_account_profile(
            session, user_id, last_launch_organization_id=chosen
        )


async def retry_organization(
    session: AsyncSession,
    source: LaunchSource,
    submitted_by: str | None,
    *,
    cache: OrganizationCache | None = None,
) -> UUID | None:
    """Keep the source payer only while its submitter may still use it."""
    organization_id = source.organization_id
    if source.submitted_by != submitted_by or organization_id is None:
        return None
    key = (submitted_by, organization_id)
    if cache is not None and key in cache:
        return cache[key]
    allowed = await _allowed_organization(session, submitted_by, organization_id)
    if cache is not None:
        cache[key] = allowed
    return allowed
