"""People: the owner lists accounts and moves friends between contributor and dev."""

from __future__ import annotations

from datetime import UTC, datetime

from fastapi import APIRouter, HTTPException, status

from ge_api.db.tables.identity import User
from ge_api.deps import ApiConfig, CoreServices, DbSession, Owner
from ge_api.schemas import PeopleRead, PersonRead, PersonRoleUpdate
from ge_api.services.people import deletion_sync, list_people
from ge_api.services.user_roles import NoSuchUser, RoleChangeRefused, set_people_role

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
    user_id: str, body: PersonRoleUpdate, principal: Owner, session: DbSession
) -> PersonRead:
    del principal
    try:
        await set_people_role(session, user_id, body.role)
    except NoSuchUser as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except RoleChangeRefused as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    await session.flush()
    return PersonRead.model_validate(await session.get(User, user_id))
