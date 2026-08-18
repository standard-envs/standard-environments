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

from collections.abc import AsyncIterator, Callable
from typing import Annotated

from fastapi import Depends, Header, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.session import get_sessionmaker
from ge_api.settings import ApiSettings, get_api_settings
from ge_api.storage import S3ObjectStorage
from ge_core.adapters.factory import Services, build_services
from ge_core.config import Settings, get_settings
from ge_core.ports.identity import Capability, Principal, Role
from ge_core.ports.storage import ObjectStorage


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


def get_services(request: Request) -> Services:
    """Every `ge_core` port, built once at startup.

    Read off app state rather than rebuilt per request: `build_services` opens
    a storage root and reads configuration, and doing that on every request
    would be both slow and a second place backends get chosen.
    """
    services = getattr(request.app.state, "services", None)
    return services or build_services()


def get_object_storage(request: Request) -> ObjectStorage:
    """Bundle storage: MinIO/GCS when configured, `ge_core`'s local store
    otherwise.

    The switch is one level up from `GE_STORAGE__BACKEND` because `ge_core`
    ships no S3 adapter to select. When one lands, this collapses into
    `get_services().storage` and the setting moves back down where it belongs.
    """
    storage = getattr(request.app.state, "bundle_storage", None)
    if storage is not None:
        return storage
    return get_services(request).storage


def build_bundle_storage(
    api_settings: ApiSettings, services: Services
) -> ObjectStorage:
    """Choose the bundle store at startup. Called once, from the lifespan."""
    if not api_settings.s3_endpoint_url:
        return services.storage
    storage = S3ObjectStorage(
        api_settings.bundle_bucket,
        endpoint_url=api_settings.s3_endpoint_url,
        access_key=api_settings.s3_access_key,
        secret_key=api_settings.s3_secret_key,
        region=api_settings.s3_region,
    )
    storage.ensure_bucket()
    # The legacy S3 adapter predates layered bundle storage and therefore does
    # not yet implement the two layer-only methods on ObjectStorage. Its
    # configured call sites still use tar archives; P4 owns closing that cloud
    # adapter gap before S3 can become the default bundle backend.
    return storage  # type: ignore[return-value]


async def get_current_user(
    request: Request,
    #: Declared so it appears in the OpenAPI document and the generated client
    #: knows the header exists. The value is never read here -- resolution is
    #: the provider's job, and reading it would put the header name in route
    #: code, which is the thing this seam exists to prevent (D2).
    x_dev_user: Annotated[str | None, Header()] = None,
) -> Principal:
    """The authenticated caller, or 401.

    Returning None from the provider means *unauthenticated*, not forbidden --
    authorization is decided by the dependencies below, against a principal
    that already exists.
    """
    del x_dev_user
    services = get_services(request)
    principal = await services.identity.authenticate(dict(request.headers))
    if principal is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="no valid identity on request",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return principal


CurrentUser = Annotated[Principal, Depends(get_current_user)]
DbSession = Annotated[AsyncSession, Depends(get_session)]
Storage = Annotated[ObjectStorage, Depends(get_object_storage)]
CoreServices = Annotated[Services, Depends(get_services)]
ApiConfig = Annotated[ApiSettings, Depends(get_api_settings)]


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
Reviewer = Annotated[Principal, Depends(require_capability(Capability.CAN_REVIEW))]
