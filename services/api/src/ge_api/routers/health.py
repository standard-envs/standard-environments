"""Liveness, readiness, and "who am I".

Two health endpoints because they answer different questions. `/health` says the
process is up and touches nothing -- a load balancer polling it every second
must not generate a database query every second. `/health/ready` actually
exercises Postgres and object storage, which is what a deploy gate needs.

`/health/whoami` exists because of D2: with a header-trusted identity the single
most common confusion is acting as the wrong fixture user, and the fix is being
able to ask.

`/health/capabilities` is admin-only: what this deployment cannot do and why.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta

import sqlalchemy as sa
from fastapi import APIRouter

from ge_api.deps import (
    Admin,
    ApiConfig,
    CoreServices,
    CurrentUser,
    DbSession,
    HarnessRegistry,
    ModelCatalogs,
    Storage,
)
from ge_api.schemas import (
    CapabilityReportRead,
    DeploymentCapabilityRead,
    HealthRead,
    PrincipalRead,
)
from ge_api.services.capabilities import (
    live_capabilities,
    registry_capability,
    static_capabilities,
)
from ge_api.services.temporal_control import dataset_workflow_client
from ge_core.config import get_settings

router = APIRouter(tags=["health"])
_temporal_check: asyncio.Task[bool] | None = None


@router.get("/health", response_model=HealthRead)
async def health(settings: ApiConfig) -> HealthRead:
    """Liveness. Deliberately dependency-free apart from settings."""
    return HealthRead(status="ok", version=settings.version)


@router.get("/health/ready", response_model=HealthRead)
async def ready(
    settings: ApiConfig, session: DbSession, storage: Storage
) -> HealthRead:
    """Readiness: can we actually reach what we depend on?

    Failures are reported in the body rather than raised, so a probe gets the
    detail instead of a 500 with a stack trace. The caller decides what to do
    with "database: down".
    """
    database = "ok"
    try:
        await session.execute(sa.text("SELECT 1"))
    except Exception as exc:  # noqa: BLE001 -- a probe reports, it does not crash
        database = f"error: {type(exc).__name__}"

    object_storage = "ok"
    try:
        # A digest that certainly does not exist: `exists` is the cheapest call
        # that proves credentials and connectivity without writing anything.
        await storage.exists("sha256:" + "0" * 64)
    except Exception as exc:  # noqa: BLE001
        object_storage = f"error: {type(exc).__name__}"

    return HealthRead(
        status="ok" if database == "ok" and object_storage == "ok" else "degraded",
        version=settings.version,
        database=database,
        object_storage=object_storage,
    )


async def _check_temporal() -> bool:
    """Check the shared Temporal client once within the existing deadline."""
    try:
        async with asyncio.timeout(3):
            client = await dataset_workflow_client(
                get_settings().job_temporal
            )._client()
            return await client.service_client.check_health(
                timeout=timedelta(seconds=3)
            )
    except Exception:  # noqa: BLE001 -- a failed probe is degraded
        return False


def _forget_temporal_check(task: asyncio.Task[bool]) -> None:
    """Forget a completed probe and observe any otherwise unhandled exception."""
    global _temporal_check
    if _temporal_check is task:
        _temporal_check = None
    if not task.cancelled():
        task.exception()


@router.get("/health/temporal", include_in_schema=False)
async def temporal_health() -> dict[str, str]:
    """Share concurrent checks without retaining a completed health result."""
    global _temporal_check
    if _temporal_check is None or _temporal_check.done():
        _temporal_check = asyncio.create_task(_check_temporal())
        _temporal_check.add_done_callback(_forget_temporal_check)
    healthy = await asyncio.shield(_temporal_check)
    return {"status": "ok" if healthy else "degraded"}


@router.get("/health/whoami", response_model=PrincipalRead)
async def whoami(principal: CurrentUser) -> PrincipalRead:
    """The principal the identity provider resolved for this request."""
    return PrincipalRead(
        user_id=principal.user_id,
        role=principal.role,
        capabilities=sorted(principal.capabilities, key=lambda c: c.value),
        display_name=principal.display_name,
    )


@router.get("/health/capabilities", response_model=CapabilityReportRead)
async def capabilities(
    principal: Admin,
    settings: ApiConfig,
    services: CoreServices,
    catalogs: ModelCatalogs,
    registry: HarnessRegistry,
    session: DbSession,
) -> CapabilityReportRead:
    """The startup capability report recomputed now, plus the harness registry
    check the startup log skips; admins only (R10)."""
    del principal
    core = services.settings
    items = [
        *static_capabilities(core, settings),
        *await live_capabilities(services, catalogs, session),
        registry_capability(registry),
    ]
    return CapabilityReportRead(
        environment=core.environment_name,
        deployment=core.deployment,
        capabilities=[
            DeploymentCapabilityRead(
                name=item.name,
                enables=item.enables,
                state=item.state,
                reason=item.reason,
            )
            for item in items
        ],
    )
