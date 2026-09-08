"""Current authenticated GE account, without provider/session secrets."""

from fastapi import APIRouter, Response

from ge_api.authoring_schemas import AuthenticationErrorRead
from ge_api.deps import CurrentUser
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
async def get_current_identity(principal: CurrentUser, response: Response) -> Principal:
    response.headers["Cache-Control"] = "no-store"
    return principal
