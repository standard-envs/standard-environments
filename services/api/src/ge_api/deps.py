"""Request dependencies -- the identity seam and everything hanging off it.

**Every route depends on `get_current_user`.** That is the SPEC 7 requirement,
and the point of it is what routes are *not* allowed to know: which header
carried the identity, whether it was a token or an API key, who the provider is.
A route that branches on how the caller authenticated is a route that needs
rewriting when the provider changes, which is exactly how rl-studio ended up
with Clerk in 20 frontend files and 17 foreign keys (SPEC 1.3).

So the resolution order is entirely inside `ge_core`'s `IdentityProvider`, and
this module only turns "no principal" into a 401 and "wrong role" into a 403.

Authorization is three small dependencies rather than a framework:

    require_roles(...)        role check
    require_capability(...)   capability check, admin-implies-everything
    CurrentUser              the principal itself

`can_review` is a capability, not a role (SPEC 6.2). It is earned by
contributors through the benchmark's talent filter, so making it a role would
resurrect the subrole system it exists to delete.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from time import monotonic as _monotonic
from typing import Annotated, Final, cast

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.session import get_sessionmaker
from ge_api.services.cli_evidence_storage import build_private_evidence_storage
from ge_api.services.job_logs import (
    lane_output_storage_for,
    live_relay_store_for,
)
from ge_api.services.run_outputs import LaneOutputStorage, LiveRelayStore
from ge_api.services.sandbox import ImageLiveness, ImagePublishStarter
from ge_api.services.workos_invitations import WorkOSInvitations
from ge_api.settings import ApiSettings, get_api_settings, resolved_catalog_keys
from ge_core.adapters.factory import Services, build_object_storage, build_services
from ge_core.adapters.model_catalogs import (
    ModelCatalogService,
    build_model_catalog_service,
)
from ge_core.config import Settings, get_settings
from ge_core.harbor.harness_registry import (
    HarnessRegistryView,
    refresh_harness_registry,
)
from ge_core.ports.identity import Capability, Principal, Role
from ge_core.ports.storage import ObjectStorage

logger = logging.getLogger(__name__)

HARNESS_REGISTRY_FRESH_CACHE_SECONDS: Final[float] = 60.0
HARNESS_REGISTRY_RETRY_SECONDS: Final[float] = 30.0
_HARNESS_REGISTRY_CACHE_STATE: Final[str] = "_harness_registry_cache"


@dataclass(slots=True)
class _HarnessRegistryCache:
    view: HarnessRegistryView | None = None
    refresh_after: float = 0.0
    refresh_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


async def get_session(request: Request) -> AsyncIterator[AsyncSession]:
    """A session per request, committed on success.

    Commit here rather than in each handler so a handler that forgets cannot
    silently discard a write, and rollback on exception so a failed request
    never leaves a partial one. Handlers that need a savepoint open one
    explicitly.
    """
    factory = getattr(request.app.state, "sessionmaker", None) or get_sessionmaker()
    async with factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


def get_core_settings() -> Settings:
    return get_settings()


def get_api_config(request: Request) -> ApiSettings:
    return getattr(request.app.state, "api_settings", None) or get_api_settings()


def get_services(request: Request) -> Services:
    """Every `ge_core` port, built once at startup.

    Read off app state rather than rebuilt per request: `build_services` opens
    a storage root and reads configuration, and doing that on every request
    would be both slow and a second place backends get chosen.
    """
    services = getattr(request.app.state, "services", None)
    services = services or build_services()
    from ge_api.services.temporal_control import configure_runner_publications

    configure_runner_publications(services)
    return services


def get_object_storage(request: Request) -> ObjectStorage:
    return get_services(request).storage


def get_artifact_storage(request: Request) -> ObjectStorage:
    """Storage adapter whose materialisation slots belong only to trace reads."""
    storage = getattr(request.app.state, "artifact_storage", None)
    if storage is None:
        storage = build_object_storage(get_services(request).settings)
        request.app.state.artifact_storage = storage
    return cast(ObjectStorage, storage)


def get_lane_output_storage(request: Request) -> LaneOutputStorage:
    """445: read-side storage of a batch phase's output bucket."""
    cached = getattr(request.app.state, "lane_output_storage", None)
    if cached is not None:
        return cast(LaneOutputStorage, cached)
    services = get_services(request)
    lane_output_storage = lane_output_storage_for(
        services.settings, services.secrets, services.storage
    )
    request.app.state.lane_output_storage = lane_output_storage
    return lane_output_storage


def get_live_relay_store(request: Request) -> LiveRelayStore:
    """445: the bucket a batch phase's VM pushes its live stream to."""
    cached = getattr(request.app.state, "live_relay_store", None)
    if cached is not None:
        return cast(LiveRelayStore, cached)
    services = get_services(request)
    live_relay_store = live_relay_store_for(services.settings, services.secrets)
    request.app.state.live_relay_store = live_relay_store
    return live_relay_store


def get_original_artifact_storage(request: Request) -> ObjectStorage:
    """Use the configured retained-original store, defaulting to existing storage."""
    storage = getattr(request.app.state, "original_artifact_storage", None)
    if storage is None:
        storage = build_private_evidence_storage(
            get_services(request).settings,
            get_api_config(request),
            get_artifact_storage(request),
        )
        request.app.state.original_artifact_storage = storage
    return cast(ObjectStorage, storage)


def get_model_catalogs(request: Request) -> ModelCatalogService:
    """The one catalog service both model-listing surfaces read (138.A).

    Built once per app: adapter state must not be per-request (Devin, PR 103).
    """
    service = getattr(request.app.state, "model_catalogs", None)
    if service is None:
        services = get_services(request)
        api = getattr(request.app.state, "api_settings", None) or get_api_settings()
        service = build_model_catalog_service(
            services.model_gateway,
            secret_store=services.secrets,
            catalog_refresh_seconds=api.catalog_refresh_seconds,
            catalog_keys=resolved_catalog_keys(api),
            cli_home_root=services.settings.cli_home_root,
        )
        request.app.state.model_catalogs = service
    return service


def _harness_registry_cache(request: Request) -> _HarnessRegistryCache:
    cache = getattr(request.app.state, _HARNESS_REGISTRY_CACHE_STATE, None)
    if cache is None:
        cache = _HarnessRegistryCache()
        setattr(request.app.state, _HARNESS_REGISTRY_CACHE_STATE, cache)
    return cast(_HarnessRegistryCache, cache)


def _failed_harness_registry_view(
    retained: HarnessRegistryView | None, error: str
) -> HarnessRegistryView:
    if retained is not None and retained.freshness != "unavailable":
        return HarnessRegistryView(
            rows=retained.rows,
            freshness="stale",
            error=error,
            generated_at=retained.generated_at,
        )
    return HarnessRegistryView.unavailable(error)


async def get_harness_registry(request: Request) -> HarnessRegistryView:
    """Return the app-scoped registry view, refreshing it outside the event loop."""
    cache = _harness_registry_cache(request)
    observed = _monotonic()
    if cache.view is not None and observed < cache.refresh_after:
        return cache.view
    if cache.view is not None and cache.refresh_lock.locked():
        return cache.view

    async with cache.refresh_lock:
        observed = _monotonic()
        if cache.view is not None and observed < cache.refresh_after:
            return cache.view

        settings = get_settings()
        path = settings.data_dir / "registry" / "harnesses.json"
        try:
            refresh = await asyncio.to_thread(
                refresh_harness_registry,
                path,
                seed_proof_path=settings.registry.smoke_proof_seed,
            )
            view = refresh.view()
        except Exception as exc:
            logger.exception("harness registry unavailable")
            error = f"{type(exc).__name__}: {exc}"
            view = _failed_harness_registry_view(cache.view, error)
        cache.view = view
        lifetime = (
            HARNESS_REGISTRY_FRESH_CACHE_SECONDS
            if view.freshness == "fresh"
            else HARNESS_REGISTRY_RETRY_SECONDS
        )
        cache.refresh_after = _monotonic() + lifetime
        return view


async def reset_harness_registry_cache(request: Request) -> None:
    """Clear one app's cached registry view after any active refresh completes."""
    cache = _harness_registry_cache(request)
    async with cache.refresh_lock:
        cache.view = None
        cache.refresh_after = 0.0


async def get_current_user(request: Request) -> Principal:
    """The authenticated caller, or 401; None from the provider means unauthenticated.

    The dev header is read off `request.headers` (403), so it never reaches OpenAPI."""
    services = get_services(request)
    principal = await services.identity.authenticate(dict(request.headers))
    if principal is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="no valid identity on request",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return principal


async def get_optional_user(request: Request) -> Principal | None:
    """The caller, or None for a visitor with no credential; a bad credential is 401."""
    services = get_services(request)
    principal = await services.identity.authenticate(dict(request.headers))
    presented = ("authorization", services.settings.identity.dev_header.lower())
    if principal is None and any(name.lower() in presented for name in request.headers):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="no valid identity on request",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return principal


CurrentUser = Annotated[Principal, Depends(get_current_user)]
#: Only the benchmark reads a visitor may make take this; every other route is 401.
OptionalUser = Annotated[Principal | None, Depends(get_optional_user)]
DbSession = Annotated[AsyncSession, Depends(get_session)]
Storage = Annotated[ObjectStorage, Depends(get_object_storage)]
CoreServices = Annotated[Services, Depends(get_services)]


def get_image_publisher(request: Request) -> ImagePublishStarter | None:
    """Starts `DatasetImagesWorkflow` for a dataset (ticket 312); None when unset."""
    configured = getattr(request.app.state, "image_publisher", None)
    if configured is not None:
        return cast(ImagePublishStarter, configured)
    from ge_api.services.temporal_control import TemporalDatasetWorkflowClient

    client = TemporalDatasetWorkflowClient(get_settings().temporal)

    async def start(dataset: str) -> tuple[str, str | None] | None:
        # `run_id` binds a later await to the exact run this call started (or
        # joined), never a subsequent reuse of the same workflow id (PR 230, 422).
        started = await client.start_images(dataset)
        return started.workflow_id, started.run_id

    request.app.state.image_publisher = start
    return start


ImagePublisher = Annotated[ImagePublishStarter | None, Depends(get_image_publisher)]


def get_image_liveness(request: Request) -> ImageLiveness | None:
    """A submit-time registry liveness check; None unless enabled, and fail-open
    if the publisher cannot be built, so it never breaks submission (179)."""
    configured = getattr(request.app.state, "image_liveness", None)
    if configured is not None:
        return cast(ImageLiveness, configured)
    api = getattr(request.app.state, "api_settings", None) or get_api_settings()
    from ge_api.services.dataset_images import image_liveness_from_settings

    # App-scoped core settings, not the process-global get_settings(): an
    # embedded/test app resolves its sandbox from these (179; PR 230 review).
    checker = image_liveness_from_settings(api, get_services(request).settings)
    if checker is None:
        return None
    request.app.state.image_liveness = checker
    return checker


ImageLivenessDep = Annotated[ImageLiveness | None, Depends(get_image_liveness)]
ApiConfig = Annotated[ApiSettings, Depends(get_api_config)]
ArtifactStorage = Annotated[ObjectStorage, Depends(get_artifact_storage)]
LaneOutputs = Annotated[LaneOutputStorage, Depends(get_lane_output_storage)]
LiveRelays = Annotated[LiveRelayStore, Depends(get_live_relay_store)]
OriginalArtifactStorage = Annotated[
    ObjectStorage, Depends(get_original_artifact_storage)
]
ModelCatalogs = Annotated[ModelCatalogService, Depends(get_model_catalogs)]
HarnessRegistry = Annotated[HarnessRegistryView, Depends(get_harness_registry)]


def require_roles(*roles: Role) -> Callable[[Principal], Principal]:
    """Allow only these roles. Admin always passes.

    Admin bypassing the check is stated once, here, rather than as an extra
    role in every call site -- the alternative is a list that someone
    eventually forgets to extend, producing a page admins cannot open.
    """
    allowed = frozenset(roles)

    def dependency(principal: CurrentUser) -> Principal:
        if principal.is_admin or principal.role in allowed:
            return principal
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                f"role {principal.role.value!r} may not access this resource; "
                f"requires one of {sorted(r.value for r in allowed)}"
            ),
        )

    return dependency


def require_capability(capability: Capability) -> Callable[[Principal], Principal]:
    """Require a capability flag. `Principal.has` already grants admins
    everything, so that rule lives in one place rather than two."""

    def dependency(principal: CurrentUser) -> Principal:
        if principal.has(capability):
            return principal
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"missing capability {capability.value!r}",
        )

    return dependency


#: Common gates, named so routers read as intent rather than as configuration.
Contributor = Annotated[Principal, Depends(require_roles(Role.CONTRIBUTOR))]
Lab = Annotated[Principal, Depends(require_roles(Role.LAB))]
Admin = Annotated[Principal, Depends(require_roles(Role.ADMIN))]


def require_owner(principal: CurrentUser) -> Principal:
    """The owner alone; a dev's admin reach stops here."""
    if principal.is_owner:
        return principal
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="only the owner may access this resource",
    )


Owner = Annotated[Principal, Depends(require_owner)]


def get_workos_invitations(request: Request) -> WorkOSInvitations:
    """People's WorkOS client, built from `WORKOS_API_KEY`; 503 when it is unset."""
    injected = getattr(request.app.state, "workos_invitations", None)
    if injected is not None:
        return cast(WorkOSInvitations, injected)
    key = get_api_config(request).workos_api_key
    if key is None or not key.get_secret_value():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="WorkOS invitations are not configured on this deployment",
        )
    return WorkOSInvitations(key.get_secret_value())


Invitations = Annotated[WorkOSInvitations, Depends(get_workos_invitations)]
Reviewer = Annotated[Principal, Depends(require_capability(Capability.CAN_REVIEW))]
