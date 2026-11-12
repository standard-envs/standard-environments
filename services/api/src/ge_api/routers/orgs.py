"""Orgs: who may publish tasks under an `org`, managed from Settings.
Changes take a browser session, since membership outlives an API key (TM-01)."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, status

from ge_api.deps import Contributor, DbSession, SessionUser
from ge_api.schemas import (
    OrgCreate,
    OrgGithubLink,
    OrgMemberAdd,
    OrgRead,
    OrgsRead,
)
from ge_api.services.orgs import (
    OrgNotFound,
    OrgRefused,
    OrgView,
    add_member,
    create_org,
    delete_org,
    github_organizations,
    link_github,
    list_orgs,
    remove_member,
)

router = APIRouter(prefix="/orgs", tags=["orgs"])


def _read(view: OrgView) -> OrgRead:
    """The service view as the API schema."""
    return OrgRead.model_validate(view)


def _refused(exc: OrgNotFound | OrgRefused) -> HTTPException:
    """404 for an org the caller is not in, 409 for a change they may not make."""
    code = (
        status.HTTP_404_NOT_FOUND
        if isinstance(exc, OrgNotFound)
        else status.HTTP_409_CONFLICT
    )
    return HTTPException(status_code=code, detail=str(exc))


@router.get("")
async def read_orgs(session: DbSession, principal: Contributor) -> OrgsRead:
    """The caller's orgs and the GitHub Organizations they could link one to."""
    return OrgsRead(
        orgs=[_read(view) for view in await list_orgs(session, principal.user_id)],
        github_organizations=await github_organizations(session, principal.user_id),
    )


@router.post("", status_code=status.HTTP_201_CREATED)
async def claim_org(
    body: OrgCreate, session: DbSession, principal: Contributor, _session: SessionUser
) -> OrgRead:
    """Claim an unused org name for the caller, who becomes its owner."""
    try:
        view = await create_org(
            session, principal.user_id, body.name, body.display_name
        )
    except OrgRefused as exc:
        raise _refused(exc) from exc
    await session.commit()
    return _read(view)


@router.post("/{org}/members")
async def add_org_member(
    org: str,
    body: OrgMemberAdd,
    session: DbSession,
    principal: Contributor,
    _session: SessionUser,
) -> OrgRead:
    """Add a member by email; an owner's act."""
    try:
        view = await add_member(session, principal.user_id, org, body.email)
    except (OrgNotFound, OrgRefused) as exc:
        raise _refused(exc) from exc
    await session.commit()
    return _read(view)


# Review note (PR 811): `user_id` is a WorkOS user id (`user_...`) or a dev preset id,
# neither of which holds `/`, so the path segment always matches.
@router.delete("/{org}/members/{user_id}")
async def remove_org_member(
    org: str,
    user_id: str,
    session: DbSession,
    principal: Contributor,
    _session: SessionUser,
) -> OrgRead:
    """Remove a named member; an owner's act."""
    try:
        view = await remove_member(session, principal.user_id, org, user_id)
    except (OrgNotFound, OrgRefused) as exc:
        raise _refused(exc) from exc
    await session.commit()
    return _read(view)


@router.delete("/{org}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_owned_org(
    org: str,
    session: DbSession,
    principal: Contributor,
    _session: SessionUser,
) -> None:
    """Delete the org and its members; an owner's act. Its tasks stay published."""
    try:
        await delete_org(session, principal.user_id, org)
    except (OrgNotFound, OrgRefused) as exc:
        raise _refused(exc) from exc
    await session.commit()


@router.put("/{org}/github")
async def link_org_github(
    org: str,
    body: OrgGithubLink,
    session: DbSession,
    principal: Contributor,
    _session: SessionUser,
) -> OrgRead:
    """Link the org to a GitHub Organization in the owner's grants, or unlink it."""
    try:
        view = await link_github(session, principal.user_id, org, body.github_login)
    except (OrgNotFound, OrgRefused) as exc:
        raise _refused(exc) from exc
    await session.commit()
    return _read(view)
