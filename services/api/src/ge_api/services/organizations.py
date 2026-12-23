"""The billing organizations a person is in, with their role in each.
Not the task-publishing `orgs` (`okf/architectures/organizations.md`)."""

from __future__ import annotations

from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import Organization, OrganizationMember
from ge_api.schemas import OrganizationRead, OrganizationsRead
from ge_core.ports.identity import OrganizationKind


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


async def list_organizations(
    session: AsyncSession, user_id: str, *, internal: bool
) -> OrganizationsRead:
    """The caller's organizations, oldest first, with no invitations."""
    mine = await session.execute(
        _organizations_of(user_id, internal=internal).order_by(
            Organization.created_at, Organization.organization_id
        )
    )
    return OrganizationsRead(
        organizations=[OrganizationRead.model_validate(row) for row in mine],
        invitations=[],
    )
