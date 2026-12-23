"""Billing organizations: the caller's own list, for a browser session only (TM-01).
A build that creates and manages shared ones registers its own routes."""

from __future__ import annotations

from fastapi import APIRouter

from ge_api.deps import DbSession, SessionUser
from ge_api.schemas import OrganizationsRead
from ge_api.services import organizations

router = APIRouter(prefix="/organizations", tags=["organizations"])


@router.get("")
async def read_organizations(
    session: DbSession, principal: SessionUser
) -> OrganizationsRead:
    """The caller's organizations, with no invitations: nothing here sends one."""
    return await organizations.list_organizations(
        session, principal.user_id, internal=principal.is_admin
    )
