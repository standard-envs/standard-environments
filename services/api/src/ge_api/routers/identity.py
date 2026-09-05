"""Current authenticated GE account, without provider/session secrets."""

from fastapi import APIRouter, Response

from ge_api.deps import CurrentUser
from ge_core.ports.identity import Principal

router = APIRouter(prefix="/identity", tags=["identity"])


@router.get("/current", response_model=Principal)
async def get_current_identity(principal: CurrentUser, response: Response) -> Principal:
    response.headers["Cache-Control"] = "no-store"
    return principal
