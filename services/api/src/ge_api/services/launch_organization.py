"""Organization attribution for launches derived from an existing run."""

from typing import Protocol
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import Organization, OrganizationMember
from ge_core.ports.identity import OrganizationKind

OrganizationCache = dict[tuple[str, UUID | None], UUID | None]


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


async def _retry_payer(
    session: AsyncSession, user_id: str, organization_id: UUID | None
) -> UUID | None:
    """*organization_id* while *user_id* may launch under it now, else their launch
    organization, in one read."""
    launch = sa.func.launch_organization(user_id, type_=sa.Uuid)
    if organization_id is None:
        return await session.scalar(sa.select(launch))
    member = sa.exists().where(
        OrganizationMember.organization_id == Organization.organization_id,
        OrganizationMember.user_id == user_id,
    )
    allowed = (
        sa.select(Organization.organization_id)
        .where(
            Organization.organization_id == organization_id,
            sa.or_(
                Organization.organization_id == launch,
                sa.and_(Organization.kind != OrganizationKind.INTERNAL, member),
            ),
        )
        .scalar_subquery()
    )
    return await session.scalar(sa.select(sa.func.coalesce(allowed, launch)))


async def retry_organization(
    session: AsyncSession,
    source: LaunchSource,
    submitted_by: str | None,
    *,
    cache: OrganizationCache | None = None,
) -> UUID | None:
    """Keep the source payer while its submitter may still use it, else their launch
    organization, read here so the row stores it instead of the insert trigger."""
    if submitted_by is None:
        return None
    kept = source.organization_id if source.submitted_by == submitted_by else None
    key = (submitted_by, kept)
    if cache is not None and key in cache:
        return cache[key]
    organization_id = await _retry_payer(session, submitted_by, kept)
    if cache is not None:
        cache[key] = organization_id
    return organization_id
