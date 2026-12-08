"""The organizations whose private tasks and benchmarks an account may use."""

from __future__ import annotations

from typing import Any
from uuid import UUID

import sqlalchemy as sa

from ge_api.db.tables.identity import Organization, OrganizationMember
from ge_core.ports.identity import OrganizationKind


def shared_organization(organization_id: Any) -> sa.Exists:
    """Whether the organization is one people are invited to; a personal one has no
    other member, and the internal one opens nothing to its members."""
    return (
        sa.exists()
        .where(
            Organization.organization_id == organization_id,
            Organization.kind == OrganizationKind.SHARED,
        )
        .correlate_except(Organization)
    )


def own_organizations(user_id: Any) -> sa.Select[tuple[UUID]]:
    """The shared organizations the account is in now."""
    return (
        sa.select(OrganizationMember.organization_id)
        .where(
            OrganizationMember.user_id == user_id,
            shared_organization(OrganizationMember.organization_id),
        )
        .correlate_except(OrganizationMember)
    )
