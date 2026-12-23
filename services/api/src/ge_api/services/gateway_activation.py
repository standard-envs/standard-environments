"""Minting a key on a frozen own-key gateway route, for every caller that holds one: a
plugin run, a chat, a refinement job's role, and a job's judge or team seat."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Protocol
from uuid import UUID

import sqlalchemy as sa
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import JobSeatCredential, PluginRunGatewayRoute, UserCredential
from ge_api.services.api_proxy import gateway_base, gateway_provider, upstream_name
from ge_api.services.credentials import resolve_gateway_api_key
from ge_api.services.gateway_cleanup import discard_secret, request_gateway_cleanup
from ge_api.services.gateway_login_models import ensure_login_model
from ge_api.services.jobs import JobSubmissionRefused, admit_own_key_price
from ge_api.services.plugin_runs import (
    owner_seat_route,
    route_price,
    seat_gateway_model,
)
from ge_cli_core.models.model_shapes import login_deployment_alias
from ge_core.adapters.litellm_proxy import VIRTUAL_KEY_DAYS
from ge_core.adapters.model_catalogs import ModelCatalogService
from ge_core.ports.gateway_route import (
    GatewayRoute,
    GatewayRouteLifecycle,
    GatewayRouteRequest,
    GatewayRuntime,
)
from ge_core.ports.secrets import SecretStore
from ge_core.run_plugins import role_route_id, seat_model_alias, seat_role


class PluginRunUnavailable(RuntimeError):
    """A run cannot start here; the workflow files it failed with this reason."""


class ActivationDeps(Protocol):
    """What minting reads from its caller's own bundle of services."""

    @property
    def gateway(self) -> GatewayRouteLifecycle | None:
        """Mints and revokes keys; None where no gateway is set up."""

    @property
    def byok_enabled(self) -> bool:
        """The operator's switch for user-funded gateway routing."""

    @property
    def store(self) -> SecretStore:
        """Where the saved provider keys are."""

    @property
    def catalogs(self) -> ModelCatalogService | None:
        """Prices a replaced credential's model again."""


@dataclass(frozen=True)
class GatewayActivation:
    """What minting a key on a frozen route needs, for a caller that is not a plugin
    run: a job's grader on a saved API key, or a refinement job's role."""

    gateway: GatewayRouteLifecycle | None
    byok_enabled: bool
    store: SecretStore
    catalogs: ModelCatalogService | None


def _check_seat_route(
    lifecycle: GatewayRouteLifecycle,
    seat: JobSeatCredential,
    route: PluginRunGatewayRoute,
    credential: UserCredential | None,
) -> None:
    """Check the immutable seat, model, payer and gateway before touching a key."""
    role = seat_role(seat.seat_name)
    route_id = role_route_id(seat.job_id, role)
    binding = seat.binding
    assert binding is not None
    try:
        if credential is None:
            frozen = owner_seat_route(binding)
        else:
            row, model_id, protocol = seat_gateway_model(binding, credential)
            upstream = upstream_name(row, model_id)
            frozen = {
                "credential_id": credential.credential_id,
                "provider": credential.provider,
                "model": binding["model"],
                "protocol": protocol.value,
                "upstream_model": upstream,
                "deployment_alias": login_deployment_alias(
                    credential.credential_id, upstream
                ),
            }
    except ValueError as exc:
        raise PluginRunUnavailable(str(exc)) from exc
    if (
        route.run_id != seat.job_id
        or route.role != role
        or route.route_id != route_id
        or route.key_alias != f"ge-job-{route_id}"
        or route.secret_ref != lifecycle.secret_ref(route_id)
        or route.credential_id != seat.credential_id
        or route.cli_model not in (binding["model"], seat_model_alias(route_id))
        or any(getattr(route, name) != value for name, value in frozen.items())
        or route.ended_at is not None
        or route.released_at is not None
    ):
        raise PluginRunUnavailable(
            "the seat's gateway route no longer matches its binding"
        )
    if (route.token_id is not None or route.minted_at is not None) and (
        route.token_id is None or not key_is_live(route)
    ):
        raise PluginRunUnavailable("the seat's recorded gateway key is not live")


@dataclass
class SeatActivation:
    """Keep a seat's new key across ORM rollback, separate from adopted keys."""

    grant: JobSeatCredential
    minted: GatewayRoute | None = None


async def undo_seat_activation(
    session: AsyncSession,
    lifecycle: GatewayRouteLifecycle,
    job_id: UUID,
    seats: dict[str, SeatActivation],
) -> None:
    """Revoke new keys and hand failed revokes to the existing ended-route sweep."""
    refused = {}
    for role, seat in seats.items():
        if seat.minted is None:
            continue
        try:
            await lifecycle.release(seat.minted)
        except Exception:  # noqa: BLE001 -- attempt every remaining revoke
            refused[role] = seat.minted
    if not refused:
        return
    # Discard the failed activation before saving the cleanup request. A retry
    # may mint a different token between rollback and reacquiring these locks.
    await session.rollback()
    routes = await session.scalars(
        sa.select(PluginRunGatewayRoute)
        .where(
            PluginRunGatewayRoute.run_id == job_id,
            PluginRunGatewayRoute.role.in_(tuple(refused)),
        )
        .order_by(PluginRunGatewayRoute.role)
        .with_for_update()
    )
    for route in routes:
        key = refused[route.role]
        if (
            route.route_id == key.job_id
            and route.gateway_id == key.gateway_id
            and route.key_alias == key.key_alias
            and route.secret_ref == key.secret_ref
            and route.token_id in (None, key.token_id)
            and route.released_at is None
            and route.ended_at is None
        ):
            # With no committed token the lifecycle revokes by the frozen alias.
            route.ended_at = datetime.now(UTC)
            request_gateway_cleanup(session)
    await session.commit()


async def _saved_key(
    deps: ActivationDeps,
    lifecycle: GatewayRouteLifecycle,
    session: AsyncSession,
    route: PluginRunGatewayRoute,
    *,
    payer: str,
    seat: SeatActivation | None,
) -> tuple[UserCredential, SecretStr]:
    """The credential and key *route* spends, repriced when the key was replaced."""
    if not deps.byok_enabled:
        raise PluginRunUnavailable("user-funded gateway routing is not enabled")
    credential_id = route.credential_id
    if credential_id is None:
        raise PluginRunUnavailable("the run's route names no saved credential")
    credential = await session.get(UserCredential, credential_id)
    if credential is None:
        raise PluginRunUnavailable("The saved credential is unavailable")
    if seat is not None:
        _check_seat_route(lifecycle, seat.grant, route, credential)
    elif credential.secret_ref != route.credential_secret_ref:
        await _reprice(deps, session, route)
    # Review (PR 1614), edge case: this locks the credential after the run's row, the
    # order jobs' `_gateway_runtime` uses; a revoke racing it is one deadlock Postgres
    # aborts cleanly, failing that launch or that revoke for a retry.
    return credential, await resolve_gateway_api_key(
        session,
        deps.store,
        credential_id=credential_id,
        user_id=payer,
        admitted_secret_ref=route.credential_secret_ref,
    )


async def activate_gateway(
    deps: ActivationDeps,
    session: AsyncSession,
    route: PluginRunGatewayRoute,
    *,
    payer: str,
    seat: SeatActivation | None = None,
    lifetime: timedelta | None = None,
) -> GatewayRuntime:
    """Adopt a live seat key or mint a model-scoped key, for *lifetime* when it must end
    sooner than any other. A plugin, chat or judge activation replaces its last key."""
    lifecycle = deps.gateway
    if lifecycle is None:
        raise PluginRunUnavailable("the run's gateway is not reachable from here")
    if route.gateway_id != lifecycle.gateway_id:
        if seat is not None:
            raise PluginRunUnavailable("the seat was frozen on another gateway")
        if key_is_live(route):
            raise PluginRunUnavailable("the run's key is still live on another gateway")
        # No live key holds the route to its old gateway (a cutover since it was
        # frozen, or its last key lapsed), so its next key is minted on this one.
        discard_secret(session, route.secret_ref)
        route.gateway_id = lifecycle.gateway_id
        route.secret_ref = lifecycle.secret_ref(route.route_id)
    saved = None
    if seat is not None and seat.grant.credential_id is None:
        # The platform's key: no saved key to load, and its entry already exists.
        _check_seat_route(lifecycle, seat.grant, route, None)
    else:
        saved = await _saved_key(
            deps, lifecycle, session, route, payer=payer, seat=seat
        )
    if seat is not None and route.token_id is not None:
        return await lifecycle.runtime(plugin_gateway_route(route))
    if saved is not None:
        credential, api_key = saved
        await ensure_login_model(
            session,
            lifecycle,
            route=route,
            api_base=gateway_base(credential),
            api_key=api_key,
        )
    activated = await lifecycle.prepare(
        GatewayRouteRequest(
            job_id=route.route_id,
            user_id=payer,
            model=route.cli_model,
            # The platform's entry has the model's own name, so it needs no other.
            deployment_alias=route.deployment_alias
            if route.deployment_alias != route.cli_model
            else None,
            lifetime=lifetime,
        )
    )
    if seat is not None:
        seat.minted = activated
    try:
        if (activated.key_alias, activated.secret_ref) != (
            route.key_alias,
            route.secret_ref,
        ):
            raise RuntimeError("gateway activation disagreed with the run's route")
        runtime = await lifecycle.runtime(activated)
    except BaseException:
        # The team caller revokes its new keys together, including this one.
        if seat is None:
            await lifecycle.release(activated)
        raise
    # Review (PR 1614), shown not to occur: `credentials migrate-store` runs with the
    # API and worker stopped (main-vm.md cutover steps 2-3), so no activation can
    # overlap it; a key written during one would be replaced at the next mint.
    route.token_id, route.released_at, route.ended_at = activated.token_id, None, None
    route.minted_at = datetime.now(UTC)
    return runtime


async def _reprice(
    deps: ActivationDeps,
    session: AsyncSession,
    route: PluginRunGatewayRoute,
) -> None:
    """Check a replaced credential against its current model list."""
    credential = await session.get(UserCredential, route.credential_id)
    row = gateway_provider(credential) if credential else None
    if deps.catalogs is None or row is None or credential is None:
        raise PluginRunUnavailable("the run's replacement credential is unavailable")
    try:
        price = await admit_own_key_price(
            session,
            deps.catalogs,
            row,
            credential,
            # `model` is `<harbor prefix>/<provider id>`; `cli_model` is what's served.
            model_id=route.model.partition("/")[2],
        )
    except JobSubmissionRefused as exc:
        raise PluginRunUnavailable(str(exc)) from exc
    for name, value in route_price(price).items():
        setattr(route, name, value)
    route.request_cost_known = True


def plugin_gateway_route(route: PluginRunGatewayRoute) -> GatewayRoute:
    """The gateway's view of a plugin run's or conversation's key."""
    return GatewayRoute(
        job_id=route.route_id,
        gateway_id=route.gateway_id,
        key_alias=route.key_alias,
        secret_ref=route.secret_ref,
        token_id=route.token_id,
    )


def key_is_live(route: PluginRunGatewayRoute) -> bool:
    """Whether the route's last minted key is unreleased and inside its lifetime."""
    return (
        route.minted_at is not None
        and route.released_at is None
        and route.minted_at > datetime.now(UTC) - timedelta(days=VIRTUAL_KEY_DAYS)
    )
