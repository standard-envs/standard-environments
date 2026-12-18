"""Billing organizations: create a shared one, invite people to it and set their roles.
Every route takes a browser session, since membership outlives an API key (TM-01)."""

from __future__ import annotations

from typing import Any
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, status

from ge_api.deps import (
    ApiConfig,
    CoreServices,
    DbSession,
    SessionUser,
    WorkOSProfiles,
    get_workos_invitations,
)
from ge_api.routers.people import workos_call
from ge_api.schemas import (
    OrganizationCreate,
    OrganizationInvitationCreate,
    OrganizationInvitationRead,
    OrganizationMembersRead,
    OrganizationMemberUpdate,
    OrganizationRead,
    OrganizationsRead,
)
from ge_api.services import organizations
from ge_api.services.organizations import OrganizationNotFound, OrganizationRefused
from ge_api.services.people import invitation_pending, store_invitation
from ge_api.services.workos_invitations import (
    Invitation,
    InvitationRefused,
    WorkOSInvitations,
)

router = APIRouter(prefix="/organizations", tags=["organizations"])

_NOT_FOUND: dict[int | str, dict[str, Any]] = {
    404: {"description": "The caller is not in that organization, or it does not exist"}
}
_REFUSALS: dict[int | str, dict[str, Any]] = {
    **_NOT_FOUND,
    409: {"description": "The caller may not make that change; the detail says why"},
}


def _refused(exc: OrganizationNotFound | OrganizationRefused) -> HTTPException:
    """404 for what the caller may not see, 409 for a change they may not make."""
    code = (
        status.HTTP_404_NOT_FOUND
        if isinstance(exc, OrganizationNotFound)
        else status.HTTP_409_CONFLICT
    )
    return HTTPException(status_code=code, detail=str(exc))


@router.get("")
async def read_organizations(
    session: DbSession, principal: SessionUser
) -> OrganizationsRead:
    """The caller's organizations, and the invitations they can accept."""
    return await organizations.list_organizations(
        session, principal.user_id, internal=principal.is_admin
    )


@router.post("", status_code=status.HTTP_201_CREATED, responses={409: _REFUSALS[409]})
async def create_organization(
    body: OrganizationCreate, session: DbSession, principal: SessionUser
) -> OrganizationRead:
    """Create a shared organization, which the caller owns."""
    # Review finding (limit the name's size and how many one person creates) shown
    # invalid: Code rule 12 needs a dated incident for a new cap, and none is
    # recorded. Every API request through the app already has one body limit.
    try:
        return await organizations.create_organization(
            session, principal.user_id, body.name
        )
    except OrganizationRefused as exc:
        raise _refused(exc) from exc


@router.get("/{organization_id}/members", responses=_NOT_FOUND)
async def read_organization_members(
    organization_id: UUID, session: DbSession, principal: SessionUser
) -> OrganizationMembersRead:
    """The organization's members and pending invitations; any member's read."""
    try:
        return await organizations.list_members(
            session, principal.user_id, organization_id
        )
    except OrganizationNotFound as exc:
        raise _refused(exc) from exc


async def _send_signup(client: WorkOSInvitations, email: str) -> Invitation | None:
    """Existing WorkOS users need no sign-up to receive an organization invite."""
    try:
        return await client.send(email)
    except InvitationRefused as exc:
        # Send Invitation documents no error code for this case. Use the exact
        # message seen on Staging only when WorkOS supplies no code.
        if exc.code == "user_already_exists" or (
            exc.code is None and str(exc) == "User already exists."
        ):
            return None
        raise


@router.post(
    "/{organization_id}/invitations",
    status_code=status.HTTP_201_CREATED,
    responses={
        **_REFUSALS,
        400: {"description": "WorkOS refused to invite that email"},
        503: {
            "description": "WorkOS is unreachable, unconfigured or rejected GE's key"
        },
    },
)
async def invite_to_organization(
    organization_id: UUID,
    body: OrganizationInvitationCreate,
    request: Request,
    session: DbSession,
    principal: SessionUser,
    services: CoreServices,
    api: ApiConfig,
) -> OrganizationInvitationRead:
    """Invite any email: the 201 is the same with or without an account, a member's is
    a 409. The platform owner's invite of one with none has WorkOS email a sign-up."""
    caller = principal.user_id
    try:
        if (
            not await organizations.check_invite(
                session, caller, organization_id, body.email
            )
            and principal.is_owner
            # Review finding (two requests at once can both send), left as is: only the
            # platform owner sends, it costs a second email or a 400 to retry, and a
            # lock would hold a database connection while WorkOS is asked.
            and not await invitation_pending(session, body.email)
        ):
            client = get_workos_invitations(request)
            # The connection goes back to the pool while WorkOS is asked.
            await session.commit()
            signup = await workos_call(_send_signup(client, body.email))
            if signup is not None:
                await store_invitation(
                    session,
                    signup,
                    identity=services.settings.identity,
                    interval_seconds=api.identity_sync_interval_seconds,
                )
                # The email has gone out, so a refusal below must not undo its record.
                # Review finding (that leaves the WorkOS invitation open), left as is:
                # it is the platform owner's own, People can revoke it, and a retry
                # sends no second email.
                await session.commit()
        # Review finding (invitations are unbounded), left as is: no measured incident
        # calls for a count cap, a purge would be a new recurring timer, and only a
        # signed-in owner of a shared organization invites, the exposure every
        # authenticated write already has.
        return await organizations.invite(
            session, caller, organization_id, body.email, body.role
        )
    except (OrganizationNotFound, OrganizationRefused) as exc:
        raise _refused(exc) from exc


@router.delete(
    "/{organization_id}/invitations/{invitation_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=_REFUSALS,
)
async def revoke_organization_invitation(
    organization_id: UUID,
    invitation_id: UUID,
    session: DbSession,
    principal: SessionUser,
) -> None:
    """Withdraw an invitation; its WorkOS invitation, if any, stays with People."""
    try:
        await organizations.revoke_invitation(
            session, principal.user_id, organization_id, invitation_id
        )
    except (OrganizationNotFound, OrganizationRefused) as exc:
        raise _refused(exc) from exc


_ANSWERING: dict[int | str, dict[str, Any]] = {
    403: {"description": "WorkOS has not verified the caller's email"},
    404: {"description": "No such invitation to the caller's verified email"},
    503: {"description": "WorkOS is unreachable or unconfigured"},
}


async def _verified_email(
    invitation_id: UUID,
    session: DbSession,
    principal: SessionUser,
    workos: WorkOSProfiles,
    doing: str,
) -> str:
    """The email WorkOS says is verified now, not one stored or in a token.

    One not sent to the caller's stored email is a 404 before WorkOS is asked."""
    try:
        await organizations.check_invitation(session, principal.user_id, invitation_id)
    except OrganizationNotFound as exc:
        raise _refused(exc) from exc
    subject = await organizations.identity_subject(
        session, principal.user_id, workos.provider
    )
    # The connection goes back to the pool while WorkOS is asked.
    await session.commit()
    profile = await workos.get(workos.provider, subject) if subject else None
    if profile is None:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "WorkOS could not confirm your email"
        )
    if profile.verified_email is None:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, f"verify your email before {doing}"
        )
    # Review finding (the list reads the stored email, this the WorkOS one), left as is:
    # they differ only after a WorkOS email change mid-session, when the 404 is right
    # (the invitation went to an address the caller no longer verifies); the next
    # sign-in writes the new email back to the user, and the list follows it.
    return profile.verified_email


@router.post(
    "/invitations/{invitation_id}/accept",
    responses={**_ANSWERING, 409: _REFUSALS[409]},
)
async def accept_organization_invitation(
    invitation_id: UUID,
    session: DbSession,
    principal: SessionUser,
    workos: WorkOSProfiles,
) -> OrganizationRead:
    """Join the organization an invitation to the caller's verified email names."""
    email = await _verified_email(invitation_id, session, principal, workos, "joining")
    try:
        return await organizations.accept_invitation(
            session, principal.user_id, invitation_id, email
        )
    except (OrganizationNotFound, OrganizationRefused) as exc:
        raise _refused(exc) from exc


@router.post(
    "/invitations/{invitation_id}/decline",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=_ANSWERING,
)
async def decline_organization_invitation(
    invitation_id: UUID,
    session: DbSession,
    principal: SessionUser,
    workos: WorkOSProfiles,
) -> None:
    """Turn down an invitation to the caller's verified email; nothing is joined."""
    email = await _verified_email(
        invitation_id, session, principal, workos, "declining"
    )
    try:
        await organizations.decline_invitation(session, invitation_id, email)
    except OrganizationNotFound as exc:
        raise _refused(exc) from exc


@router.put(
    "/{organization_id}/members/{user_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=_REFUSALS,
)
async def set_organization_member_role(
    organization_id: UUID,
    user_id: str,
    body: OrganizationMemberUpdate,
    session: DbSession,
    principal: SessionUser,
) -> None:
    """Make a member an owner or a plain member; an owner's act."""
    try:
        await organizations.set_member_role(
            session, principal.user_id, organization_id, user_id, body.role
        )
    except (OrganizationNotFound, OrganizationRefused) as exc:
        raise _refused(exc) from exc


@router.delete(
    "/{organization_id}/members/{user_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=_REFUSALS,
)
async def remove_organization_member(
    organization_id: UUID,
    user_id: str,
    session: DbSession,
    principal: SessionUser,
) -> None:
    """Remove a member, an owner's act, or leave by naming yourself."""
    try:
        await organizations.remove_member(
            session, principal.user_id, organization_id, user_id
        )
    except (OrganizationNotFound, OrganizationRefused) as exc:
        raise _refused(exc) from exc
