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
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Annotated, Final, cast
from uuid import UUID

import httpx
from fastapi import BackgroundTasks, Depends, HTTPException, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.session import get_sessionmaker
from ge_api.db.tables import BlogReviewer
from ge_api.performance import measure_stage, record_user
from ge_api.services import blog_reviews, signed_tokens
from ge_api.services.blog_drafts import DRAFT_ROLES
from ge_api.services.cli_evidence_storage import build_private_evidence_storage
from ge_api.services.endpoints import reprobe_stale_endpoints
from ge_api.services.harness_registry_rows import (
    PostgresRegistrySnapshots,
    admitted_registry,
)
from ge_api.services.job_logs import (
    lane_output_storage_for,
    live_relay_store_for,
)
from ge_api.services.platform_catalogs import stored_platform_catalogs
from ge_api.services.refinement_service import RefinementService
from ge_api.services.run_outputs import LaneOutputStorage, LiveRelayStore
from ge_api.services.sandbox import ImageLiveness, ImagePublishStarter
from ge_api.services.workos_invitations import WorkOSInvitations
from ge_api.services.workos_users import WorkOSUsers
from ge_api.settings import ApiSettings, get_api_settings, resolved_catalog_keys
from ge_core.adapters.factory import Services, build_object_storage, build_services
from ge_core.adapters.model_catalogs import (
    ModelCatalogService,
    build_model_catalog_service,
)
from ge_core.config import IdentityBackend, Settings, StorageBackend, get_settings
from ge_core.gcp_batch.objects import (
    CreateOnlyObjectStore,
    GcsNamedObjectStore,
    LocalNamedObjectStore,
)
from ge_core.github_app import GithubApp
from ge_core.harbor.harness_registry import HarnessRegistryView
from ge_core.ports.identity import (
    Capability,
    Principal,
    Role,
    people_owner,
    principal_has_any_role,
)
from ge_core.ports.storage import ObjectStorage

logger = logging.getLogger(__name__)


def _utcnow() -> datetime:
    """The wall clock `require_fresh_auth` measures a sign-in's age on."""
    return datetime.now(UTC)


async def get_session(request: Request) -> AsyncIterator[AsyncSession]:
    """Commit centrally before responses so handlers cannot forget; roll back failures.
    Handlers needing a savepoint open one explicitly."""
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
    lane_output_storage = lane_output_storage_for(services.settings, services.storage)
    request.app.state.lane_output_storage = lane_output_storage
    return lane_output_storage


def get_live_relay_store(request: Request) -> LiveRelayStore:
    """445: the bucket a batch phase's VM pushes its live stream to."""
    cached = getattr(request.app.state, "live_relay_store", None)
    if cached is not None:
        return cast(LiveRelayStore, cached)
    services = get_services(request)
    live_relay_store = live_relay_store_for(services.settings)
    request.app.state.live_relay_store = live_relay_store
    return live_relay_store


def build_workflow_trace_store(settings: Settings) -> CreateOnlyObjectStore:
    """The store of live workflow batches: their own private bucket, or a data folder
    where the app keeps its files locally."""
    storage = settings.storage
    match storage.backend:
        case StorageBackend.LOCAL:
            return LocalNamedObjectStore(settings.data_dir / "workflow-traces")
        case StorageBackend.GCS:
            assert storage.workflow_traces_bucket is not None
            assert storage.project is not None
            return GcsNamedObjectStore(
                storage.workflow_traces_bucket,
                project=storage.project,
                http_pool_size=storage.http_pool_size,
            )


def get_workflow_trace_store(request: Request) -> CreateOnlyObjectStore:
    """The one store of live workflow batches, which the lifespan builds."""
    store = getattr(request.app.state, "workflow_trace_store", None)
    if store is None:
        store = build_workflow_trace_store(get_services(request).settings)
        request.app.state.workflow_trace_store = store
    return cast(CreateOnlyObjectStore, store)


WorkflowTraceStore = Annotated[CreateOnlyObjectStore, Depends(get_workflow_trace_store)]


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
        factory = getattr(request.app.state, "sessionmaker", None) or get_sessionmaker()
        service = build_model_catalog_service(
            services.model_gateway,
            secret_store=services.secrets,
            catalog_refresh_seconds=api.catalog_refresh_seconds,
            catalog_keys=resolved_catalog_keys(api),
            stored=stored_platform_catalogs(factory),
        )
        request.app.state.model_catalogs = service
    return service


def _harness_registry_snapshots(request: Request) -> PostgresRegistrySnapshots:
    """The app's registry rows, over its own sessionmaker."""
    store = getattr(request.app.state, "harness_registry_snapshots", None)
    if store is None:
        factory = getattr(request.app.state, "sessionmaker", None) or get_sessionmaker()
        store = PostgresRegistrySnapshots(factory)
        request.app.state.harness_registry_snapshots = store
    return cast(PostgresRegistrySnapshots, store)


def _harness_registry_refresh_lock(request: Request) -> asyncio.Lock:
    """One registry rebuild per process at a time; the row is the shared state."""
    lock = getattr(request.app.state, "harness_registry_refresh_lock", None)
    if lock is None:
        lock = asyncio.Lock()
        request.app.state.harness_registry_refresh_lock = lock
    return cast(asyncio.Lock, lock)


async def get_harness_registry(request: Request) -> HarnessRegistryView:
    """This image's registry row as `admitted_registry` answers, over the app's
    store and its one-rebuild-at-a-time lock."""
    return await admitted_registry(
        _harness_registry_snapshots(request),
        _harness_registry_refresh_lock(request),
        get_settings().registry.smoke_proof_seed,
    )


async def get_current_user(request: Request) -> Principal:
    """The authenticated caller, or 401; None from the provider means unauthenticated.

    The dev header is read off `request.headers` (403), so it never reaches OpenAPI."""
    services = get_services(request)
    with measure_stage("auth_ms"):
        principal = await services.identity.authenticate(dict(request.headers))
    if principal is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="no valid identity on request",
            headers={"WWW-Authenticate": "Bearer"},
        )
    record_user(principal.user_id)
    require_complete_profile(request, principal)
    return principal


#: Methods that only read; an account with no name may still view.
_READS = frozenset({"GET", "HEAD", "OPTIONS"})
#: POSTs that create nothing: id-list lookups and the stored roster's re-probe.
_READ_POSTS = frozenset(
    {
        "/runs/by-tasks",
        "/custom-benchmarks/match",
        "/sync/token",
        "/blog/draft-access",
        "/agents/reprobe",
    }
)


def require_complete_profile(request: Request, principal: Principal) -> None:
    """Refuse writes from an OIDC account with no first and last name; reads pass."""
    if (
        get_services(request).settings.identity.backend == "oidc"
        and not principal.profile_complete
        and request.method not in _READS
        and request.url.path not in _READ_POSTS
        and request.url.path not in {"/identity/current", "/settings/profile"}
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "Add your first and last name in Settings → Profile to contribute."
            ),
        )


async def get_optional_user(request: Request) -> Principal | None:
    """The caller, or None for a visitor with no credential; a bad credential is 401."""
    services = get_services(request)
    with measure_stage("auth_ms"):
        principal = await services.identity.authenticate(dict(request.headers))
    presented = ("authorization", services.settings.identity.dev_header.lower())
    if principal is None and any(name.lower() in presented for name in request.headers):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="no valid identity on request",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if principal is not None:
        record_user(principal.user_id)
        require_complete_profile(request, principal)
    return principal


CurrentUser = Annotated[Principal, Depends(get_current_user)]


def presented_api_key(request: Request) -> str | None:
    """The API key the request signed in with, or None for any other identity."""
    bearer = request.headers.get("authorization", "")
    token = (
        bearer[len("bearer ") :].strip() if bearer.lower().startswith("bearer ") else ""
    )
    prefix = get_services(request).settings.identity.api_key_prefix
    return token if prefix and token.startswith(prefix) else None


def require_session(request: Request, principal: CurrentUser) -> Principal:
    """The caller, refused with 403 when it signed in with an API key (TM-01).

    Key management takes a browser session only, so a leaked key cannot mint more."""
    if presented_api_key(request) is not None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="this change takes a signed-in browser session, not an API key",
        )
    return principal


SessionUser = Annotated[Principal, Depends(require_session)]
#: Only the benchmark reads a visitor may make take this; every other route is 401.
OptionalUser = Annotated[Principal | None, Depends(get_optional_user)]
DbSession = Annotated[AsyncSession, Depends(get_session, scope="function")]
Storage = Annotated[ObjectStorage, Depends(get_object_storage)]
CoreServices = Annotated[Services, Depends(get_services)]


async def reprobe_after_response(
    principal: Principal,
    session: AsyncSession,
    services: Services,
    request: Request,
    background: BackgroundTasks,
) -> None:
    """Queue a re-probe of each of the caller's stale public endpoints to start after
    the response, so the request never waits on a server; every route shares it."""
    await reprobe_stale_endpoints(
        session,
        services.secrets,
        services.settings,
        services.litellm_proxy,
        user_id=principal.user_id,
        defer=background.add_task,
        sessions=getattr(request.app.state, "sessionmaker", None) or get_sessionmaker(),
        transport=getattr(request.app.state, "endpoint_transport", None),
        resolver=getattr(request.app.state, "endpoint_resolver", None),
    )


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


def require_refinement(config: ApiConfig) -> None:
    """Answer as an unknown route where the refinement service is not set up."""
    if not config.refinement_service_url:
        raise HTTPException(status.HTTP_404_NOT_FOUND)


def get_refinement_service(request: Request) -> RefinementService:
    """The one client of the refinement service, which holds Google's token."""
    return request.app.state.refinement_service


Refinement = Annotated[RefinementService, Depends(get_refinement_service)]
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
        if principal_has_any_role(principal, allowed):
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


def durable_keys_accepted(services: CoreServices) -> bool:
    """True on OIDC, the one sign-in backend that reads stored API keys (SPEC 402)."""
    return services.settings.identity.backend is IdentityBackend.OIDC


DurableKeys = Annotated[bool, Depends(durable_keys_accepted)]


#: Uploads one user may stream at once, whatever key or session they use.
MAX_UPLOADS_PER_USER: Final = 2
# Review note: per process by design (ADR-0013). The API runs one uvicorn process
# (infra/main-vm/compose.yaml); more processes would need this moved to shared state.
_uploads_in_flight: dict[str, int] = {}


@asynccontextmanager
async def _hold_slot(
    held_by: dict[str, int], user_id: str, limit: int, detail: str
) -> AsyncIterator[None]:
    """Hold one of *user_id*'s slots counted in *held_by*; 429 with *detail* past
    *limit*."""
    held = held_by.get(user_id, 0)
    if held >= limit:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=detail,
            headers={"Retry-After": "30"},
        )
    held_by[user_id] = held + 1
    try:
        yield
    finally:
        left = held_by.get(user_id, 1) - 1
        if left > 0:
            held_by[user_id] = left
        else:
            held_by.pop(user_id, None)


async def analysis_delete_slot(
    request: Request, config: ApiConfig
) -> AsyncIterator[None]:
    """Admit confirmation before auth/DB, reserving pool capacity for other requests."""
    capacity = config.database_pool_size + config.database_max_overflow
    unlimited = config.database_pool_size == 0 or config.database_max_overflow == -1
    limit = 2 if unlimited else min(2, capacity - 1)
    if limit < 1:
        raise HTTPException(
            503, "analysis deletion is unavailable; contact an administrator"
        )
    held = getattr(request.app.state, "analysis_deletions_in_flight", 0)
    if held >= limit:
        raise HTTPException(
            429,
            "analysis deletion is busy; retry shortly",
            headers={"Retry-After": "30"},
        )
    request.app.state.analysis_deletions_in_flight = held + 1
    try:
        yield
    finally:
        request.app.state.analysis_deletions_in_flight -= 1


async def upload_slot(principal: CurrentUser) -> AsyncIterator[None]:
    """Hold one of the caller's upload slots for the request; 429 past the cap."""
    detail = f"at most {MAX_UPLOADS_PER_USER} uploads at once; retry shortly"
    async with _hold_slot(
        _uploads_in_flight, principal.user_id, MAX_UPLOADS_PER_USER, detail
    ):
        yield


#: Target reads one user may have in flight: each signs up to a page of URLs through
#: IAM, so a few concurrent ones are plenty for a client that reads a page at a time.
MAX_TARGET_READS_PER_USER: Final = 2
_target_reads_in_flight: dict[str, int] = {}


async def target_slot(principal: CurrentUser) -> AsyncIterator[None]:
    """Hold one of the caller's target-read slots for the request; 429 past the cap."""
    detail = f"at most {MAX_TARGET_READS_PER_USER} target reads at once; retry shortly"
    async with _hold_slot(
        _target_reads_in_flight, principal.user_id, MAX_TARGET_READS_PER_USER, detail
    ):
        yield


UploadSlot = Annotated[None, Depends(upload_slot)]
TargetSlot = Annotated[None, Depends(target_slot)]


def require_owner(principal: CurrentUser) -> Principal:
    """The owner alone; a dev's admin reach stops here."""
    if people_owner(principal):
        return principal
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="only the owner may access this resource",
    )


Owner = Annotated[Principal, Depends(require_owner)]


def require_fresh_auth(request: Request, principal: Principal) -> Principal:
    """Refuse OIDC destructive admin actions when `auth_time` is absent or stale."""
    identity = get_services(request).settings.identity
    if identity.backend is not IdentityBackend.OIDC:
        return principal
    window = identity.admin_fresh_auth_seconds
    age = (
        None
        if principal.authenticated_at is None
        else _utcnow() - principal.authenticated_at
    )
    if age is None or age < timedelta(0) or age > timedelta(seconds=window):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "reauthentication_required",
                "message": "Sign in again to complete this admin action.",
                "max_age_seconds": window,
            },
        )
    return principal


def require_fresh_admin(request: Request, principal: Admin) -> Principal:
    """An admin whose interactive sign-in is within the configured freshness window."""
    return require_fresh_auth(request, principal)


def require_fresh_owner(request: Request, principal: Owner) -> Principal:
    """The owner whose interactive sign-in is within the configured freshness window."""
    return require_fresh_auth(request, principal)


FreshAdmin = Annotated[Principal, Depends(require_fresh_admin)]
FreshOwner = Annotated[Principal, Depends(require_fresh_owner)]


async def get_draft_author(request: Request) -> Principal:
    """An admin or dev, by session, API key, or the draft token the public site holds.

    A draft token is re-resolved to its user, so the role checked is today's."""
    # Review finding: the ge_drafts token is accepted by design. The Worker forwards the
    # author's cookie, the sub is re-resolved and the role checked on every call, and
    # the audience keeps link tokens out
    # (test_a_link_shaped_token_never_passes_as_a_draft_token).
    token = signed_tokens.bearer(request.headers.get("authorization", ""))
    if blog_reviews.presents_draft_token(token):
        subject = blog_reviews.draft_subject(token, get_api_config(request))
        found = await get_services(request).identity.principal_for(subject)
        if found is None:
            raise HTTPException(401, "this account is no longer active")
        record_user(found.user_id)
        require_complete_profile(request, found)
        principal = found
    else:
        principal = await get_current_user(request)
    if principal.role not in DRAFT_ROLES:
        raise HTTPException(403, "blog reviews are open to admins and devs only")
    return principal


DraftAuthor = Annotated[Principal, Depends(get_draft_author)]


async def get_blog_reviewer(request: Request, session: DbSession) -> BlogReviewer:
    """The active reviewer a review link token names, or 401."""
    token = signed_tokens.bearer(request.headers.get("authorization", ""))
    if not token:
        raise HTTPException(401, "a review link is required")
    return await blog_reviews.reviewer_for(session, token, get_api_config(request))


BlogReviewerToken = Annotated[BlogReviewer, Depends(get_blog_reviewer)]


def _workos_api_key(request: Request) -> str | None:
    """`WORKOS_API_KEY` as configured, or None when it is unset or empty."""
    key = get_api_config(request).workos_api_key
    return (key.get_secret_value() or None) if key is not None else None


def get_workos_invitations(request: Request) -> WorkOSInvitations:
    """People's WorkOS client, built from `WORKOS_API_KEY`; 503 when it is unset."""
    injected = getattr(request.app.state, "workos_invitations", None)
    if injected is not None:
        return cast(WorkOSInvitations, injected)
    key = _workos_api_key(request)
    if key is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="WorkOS invitations are not configured on this deployment",
        )
    return WorkOSInvitations(key)


Invitations = Annotated[WorkOSInvitations, Depends(get_workos_invitations)]


def get_workos_users(request: Request) -> WorkOSUsers:
    """The client that reads WorkOS profiles; 503 where sign-in is not WorkOS."""
    users = getattr(request.app.state, "workos_users", None)
    if users is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="WorkOS sign-in is not configured on this deployment",
        )
    return cast(WorkOSUsers, users)


WorkOSProfiles = Annotated[WorkOSUsers, Depends(get_workos_users)]


#: Starts `RepoImportWorkflow` for one import (stage 3 of repository task sources).
RepoImportStarter = Callable[[UUID], Awaitable[None]]


def get_repo_import_starter(request: Request) -> RepoImportStarter:
    """The import starter on this app; tests put a fake on `app.state` first."""
    configured = getattr(request.app.state, "repo_import_starter", None)
    if configured is not None:
        return cast(RepoImportStarter, configured)
    from ge_api.services.temporal_control import dataset_workflow_client

    start = dataset_workflow_client(get_settings().job_temporal).start_repo_import
    request.app.state.repo_import_starter = start
    return start


ImportStarter = Annotated[RepoImportStarter, Depends(get_repo_import_starter)]

#: Starts `RepoSnapshotWorkflow` for one source (a webhook refresh).
RepoSnapshotStarter = Callable[[UUID], Awaitable[None]]


def get_repo_snapshot_starter(request: Request) -> RepoSnapshotStarter:
    """The snapshot starter on this app; tests put a fake on `app.state` first."""
    configured = getattr(request.app.state, "repo_snapshot_starter", None)
    if configured is not None:
        return cast(RepoSnapshotStarter, configured)
    from ge_api.services.temporal_control import dataset_workflow_client

    start = dataset_workflow_client(get_settings().job_temporal).start_repo_snapshot
    request.app.state.repo_snapshot_starter = start
    return start


SnapshotStarter = Annotated[RepoSnapshotStarter, Depends(get_repo_snapshot_starter)]


#: Cancels one Temporal workflow by id.
WorkflowCanceller = Callable[..., Awaitable[None]]


def get_workflow_canceller(request: Request) -> WorkflowCanceller:
    """The workflow canceller on this app; tests put a fake on `app.state` first."""
    configured = getattr(request.app.state, "workflow_canceller", None)
    if configured is not None:
        return cast(WorkflowCanceller, configured)
    from ge_api.services.temporal_control import dataset_workflow_client

    cancel = dataset_workflow_client(get_settings().job_temporal).cancel
    request.app.state.workflow_canceller = cancel
    return cancel


WorkflowCancellerDep = Annotated[WorkflowCanceller, Depends(get_workflow_canceller)]


#: Signals one workflow to reread its stored row after a committed change.
WorkflowWaker = Callable[..., Awaitable[None]]


def get_workflow_waker(request: Request) -> WorkflowWaker:
    """The workflow waker on this app; tests put a fake on `app.state` first."""
    configured = getattr(request.app.state, "workflow_waker", None)
    if configured is not None:
        return cast(WorkflowWaker, configured)
    from ge_api.services.temporal_control import dataset_workflow_client

    wake = dataset_workflow_client(get_settings().job_temporal).wake_workflow
    request.app.state.workflow_waker = wake
    return wake


WorkflowWakerDep = Annotated[WorkflowWaker, Depends(get_workflow_waker)]


async def get_optional_github_app(request: Request) -> AsyncIterator[GithubApp | None]:
    """Create a GitHub client only when configured, for mixed-source workspaces."""
    injected = getattr(request.app.state, "github_app", None)
    if injected is not None:
        yield cast(GithubApp, injected)
        return
    from ge_api.services.repo_sources import github_app_config

    config = github_app_config(get_api_config(request))
    if config is None:
        yield None
        return
    async with httpx.AsyncClient(timeout=30) as client:
        yield GithubApp(config, client)


OptionalGithub = Annotated[GithubApp | None, Depends(get_optional_github_app)]


async def get_github_app(github: OptionalGithub) -> GithubApp:
    """Require GitHub only for routes that operate on a connected repository."""
    if github is None:
        raise HTTPException(
            503, "GitHub repositories are not configured on this deployment"
        )
    return github


Github = Annotated[GithubApp, Depends(get_github_app)]
#: The page's own `<origin>/github/callback`, so each deployment's sign-in returns to
#: it; GitHub itself refuses one the App has not registered.
GithubCallback = Annotated[
    str | None,
    Query(pattern=r"^https?://[^/?#\s]+/github/callback$", max_length=512),
]


Reviewer = Annotated[Principal, Depends(require_capability(Capability.CAN_REVIEW))]
