"""Current authenticated GE account, without provider/session secrets."""

from typing import Annotated

from fastapi import APIRouter, Query, Request, Response

from ge_api.authoring_schemas import AuthenticationErrorRead
from ge_api.deps import CurrentUser, DbSession, presented_api_key
from ge_api.profile_schemas import PersonNameRead
from ge_api.services.account_moments import (
    CHOICE_HEADER,
    AccountMoment,
    note_moment,
    note_sign_up,
)
from ge_api.services.profile import person_names
from ge_core.ports.identity import Principal

router = APIRouter(prefix="/identity", tags=["identity"])


@router.get(
    "/current",
    response_model=Principal,
    responses={
        401: {
            "model": AuthenticationErrorRead,
            "description": "Authentication required",
            "headers": {"WWW-Authenticate": {"schema": {"type": "string"}}},
        }
    },
)
async def get_current_identity(
    request: Request, principal: CurrentUser, response: Response
) -> Principal:
    """The caller's account; the web asks as a page opens, the CLI as it signs in."""
    response.headers["Cache-Control"] = "no-store"
    sessions = getattr(request.app.state, "sessionmaker", None)
    if presented_api_key(request) is not None:
        note_moment(principal.user_id, AccountMoment.CLI_CONNECTED, sessions)
    else:
        # Read off the request, as the dev header is, so it never reaches OpenAPI.
        # Review finding shown invalid: reading the row first costs the same checkout,
        # and once signed up this UPDATE matches no row, so it takes no row lock.
        note_sign_up(principal.user_id, request.headers.get(CHOICE_HEADER), sessions)
    return principal


@router.get(
    "/names",
    response_model=list[PersonNameRead],
    summary="Name and role for up to 100 account ids",
)
async def get_person_names(
    principal: CurrentUser,
    session: DbSession,
    user_id: Annotated[list[str] | None, Query(max_length=100)] = None,
) -> list[PersonNameRead]:
    """Any signed-in member may read these; ids that are no account are left out."""
    # Security check, 2026-10-07: every member reading any account's name and role is
    # the rule the principal set (names credit shared work). It returns no email, no
    # links and no ids the caller did not send, and it needs a signed-in caller.
    del principal
    return await person_names(session, user_id or [])
