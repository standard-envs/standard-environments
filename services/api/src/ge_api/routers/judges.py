"""Judge catalog display and the endpoint re-probe it requests."""

from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Request

from ge_api.deps import (
    CoreServices,
    CurrentUser,
    DbSession,
    ModelCatalogs,
    reprobe_after_response,
)
from ge_api.services.credentials import list_credentials
from ge_api.services.judge_catalogs import OWNERS_JUDGE_REASON as OWNERS_JUDGE_REASON
from ge_api.services.judge_catalogs import JudgeCatalogRead, build_judge_catalogs

router = APIRouter(prefix="/judges", tags=["judges"])


@router.get(
    "/models",
    response_model=JudgeCatalogRead,
    summary="Judge catalogs and source metadata, from the provider table",
)
async def judge_model_catalogs(
    principal: CurrentUser,
    session: DbSession,
    catalogs: ModelCatalogs,
    services: CoreServices,
    request: Request,
    background: BackgroundTasks,
    credential_id: UUID | None = None,
) -> JudgeCatalogRead:
    """Each judge source's catalog; stale public endpoints are re-probed only after
    the response is sent."""
    await reprobe_after_response(principal, session, services, request, background)
    credentials = await list_credentials(session, user_id=principal.user_id)
    proxy = services.litellm_proxy
    built = await build_judge_catalogs(
        session,
        catalogs,
        principal,
        credentials,
        settings=services.settings,
        gateway_available=services.gateway_route_lifecycle is not None,
        gateway_id=proxy.base_url if proxy is not None else None,
        credential_ids={credential_id} if credential_id is not None else set(),
    )
    return built.for_credential(credential_id)
