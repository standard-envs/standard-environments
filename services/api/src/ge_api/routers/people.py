"""People: the owner lists accounts and moves friends between contributor and dev."""

from __future__ import annotations

from collections.abc import Awaitable
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, HTTPException, status

from ge_api.deps import (
    ApiConfig,
    CoreServices,
    DbSession,
    FreshOwner,
    Invitations,
    Owner,
)
from ge_api.schemas import (
    InvitationCreate,
    InvitationRead,
    PeopleRead,
    PersonRead,
    PersonRoleUpdate,
)
from ge_api.services.people import (
    deletion_sync,
    invitation_epoch,
    list_people,
    store_invitation,
    store_pending_list,
)
from ge_api.services.user_roles import NoSuchUser, RoleChangeRefused, set_people_role
from ge_api.services.workos_invitations import (
    InvitationRefused,
    InvitationsUnavailable,
)

router = APIRouter(prefix="/admin/people", tags=["admin"])


@router.get("", response_model=PeopleRead)
async def read_people(
    principal: Owner, session: DbSession, services: CoreServices, api: ApiConfig
) -> PeopleRead:
    del principal
    return PeopleRead(
        people=await list_people(session),
        deletion_sync=await deletion_sync(
            session,
            services.settings.identity,
            api.identity_sync_interval_seconds,
            datetime.now(UTC),
        ),
    )


@router.put(
    "/{user_id}/role",
    response_model=PersonRead,
    responses={
        404: {"description": "No account has that id"},
        409: {"description": "The account cannot take that role; the detail says why"},
    },
)
async def update_person_role(
    user_id: str, body: PersonRoleUpdate, principal: FreshOwner, session: DbSession
) -> PersonRead:
    """Move one account between contributor and dev; return its People row."""
    del principal
    try:
        await set_people_role(session, user_id, body.role)
    except NoSuchUser as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except RoleChangeRefused as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    await session.flush()
    (person,) = await list_people(session, user_id)
    return person


_INVITATION_ERRORS: dict[int | str, dict[str, Any]] = {
    400: {"description": "WorkOS refused the request; the detail is its message"},
    503: {"description": "WorkOS is unreachable, unconfigured or rejected GE's key"},
}


async def workos_call[T](call: Awaitable[T]) -> T:
    """WorkOS's answer, or its refusal as a 400 and its outage as a 503."""
    try:
        return await call
    except InvitationRefused as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    except InvitationsUnavailable as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc


@router.get(
    "/invitations", response_model=list[InvitationRead], responses=_INVITATION_ERRORS
)
async def read_invitations(
    principal: Owner,
    invitations: Invitations,
    session: DbSession,
    services: CoreServices,
    api: ApiConfig,
) -> list[InvitationRead]:
    """List WorkOS's pending invitations and store that list for the replica."""
    del principal
    captured = await invitation_epoch(session)
    pending = await workos_call(invitations.pending())
    await store_pending_list(
        session,
        services.settings.identity,
        api.identity_sync_interval_seconds,
        pending,
        captured,
    )
    await session.flush()
    return [InvitationRead.model_validate(each) for each in pending]


@router.post(
    "/invitations",
    response_model=InvitationRead,
    status_code=status.HTTP_201_CREATED,
    responses=_INVITATION_ERRORS,
)
async def send_invitation(
    body: InvitationCreate,
    principal: Owner,
    invitations: Invitations,
    session: DbSession,
    services: CoreServices,
    api: ApiConfig,
) -> InvitationRead:
    """Send one invitation and store it so the owner's replica shows it."""
    del principal
    sent = await workos_call(invitations.send(body.email.strip()))
    await store_invitation(
        session,
        sent,
        identity=services.settings.identity,
        interval_seconds=api.identity_sync_interval_seconds,
    )
    await session.flush()
    return InvitationRead.model_validate(sent)


@router.post(
    "/invitations/{invitation_id}/resend",
    response_model=InvitationRead,
    responses=_INVITATION_ERRORS,
)
async def resend_invitation(
    invitation_id: str,
    principal: Owner,
    invitations: Invitations,
    session: DbSession,
    services: CoreServices,
    api: ApiConfig,
) -> InvitationRead:
    """Resend one invitation and store the row WorkOS returned."""
    del principal
    sent = await workos_call(invitations.resend(invitation_id))
    await store_invitation(
        session,
        sent,
        identity=services.settings.identity,
        interval_seconds=api.identity_sync_interval_seconds,
    )
    await session.flush()
    return InvitationRead.model_validate(sent)


@router.post(
    "/invitations/{invitation_id}/revoke",
    response_model=InvitationRead,
    responses=_INVITATION_ERRORS,
)
async def revoke_invitation(
    invitation_id: str,
    principal: Owner,
    invitations: Invitations,
    session: DbSession,
    services: CoreServices,
    api: ApiConfig,
) -> InvitationRead:
    """Revoke one invitation and drop it from the stored pending list."""
    del principal
    sent = await workos_call(invitations.revoke(invitation_id))
    await store_invitation(
        session,
        sent,
        identity=services.settings.identity,
        interval_seconds=api.identity_sync_interval_seconds,
    )
    await session.flush()
    return InvitationRead.model_validate(sent)
