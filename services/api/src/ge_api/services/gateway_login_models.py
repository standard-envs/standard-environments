"""One gateway entry per login and model: registered on first use, rewritten only
when its key or price changed, removed once its login is revoked or its key replaced."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import sqlalchemy as sa
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from ge_api.db.base import text_array
from ge_api.db.tables import (
    GatewayLoginModel,
    JobGatewayRoute,
    PluginRunGatewayRoute,
    UserCredential,
)
from ge_api.services.gateway_cleanup_selection import (
    cleanup_matches,
    cleanup_selected,
    cleanup_version,
)
from ge_cli_core.models.provider_upstreams import provider_upstream
from ge_cli_core.scrubber import scrub as shape_scrub
from ge_core.adapters.litellm_proxy import VIRTUAL_KEY_DAYS
from ge_core.ports.gateway_cleanup import CleanupRequest, CleanupVersion
from ge_core.ports.gateway_route import GatewayRouteLifecycle, LoginModelRegistration

__all__ = [
    "ensure_login_model",
    "sweep_stale_login_models",
]

logger = logging.getLogger(__name__)

#: Entries one sweep removes; the rest wait for the next pass.
_SWEEP_BATCH = 50

#: A job's or a plugin run's own-key route: both name a login's entry the same way.
OwnKeyRoute = JobGatewayRoute | PluginRunGatewayRoute


def _wanted(route: OwnKeyRoute, *, api_base: str, secret_ref: str) -> dict:
    """The registration facts a route needs its login's entry to hold."""
    return {
        "gateway_id": route.gateway_id,
        "credential_id": route.credential_id,
        "upstream_model": route.upstream_model,
        "api_base": api_base,
        "credential_secret_ref": secret_ref,
        "input_cost_per_token": route.input_cost_per_token,
        "output_cost_per_token": route.output_cost_per_token,
        "cache_read_input_token_cost": route.cache_read_input_token_cost,
        "cache_creation_input_token_cost": route.cache_creation_input_token_cost,
        "request_cost": route.request_cost,
        "cache_markers": _cache_markers(route),
        "drop_params": _drop_params(route),
    }


def _drop_params(route: OwnKeyRoute) -> list[str] | None:
    """The request fields this route's provider refuses; None when it refuses none."""
    upstream = provider_upstream(route.provider) if route.provider else None
    if upstream is None or not upstream.gateway_drop_params:
        return None
    return list(upstream.gateway_drop_params)


def _cache_points(route: OwnKeyRoute) -> list[dict[str, object]] | None:
    """The route's injection points, or None when it needs no markers."""
    upstream = provider_upstream(route.provider) if route.provider else None
    if upstream is None:
        return None
    raw = route.cache_creation_input_token_cost
    write = None if raw is None else Decimal(str(raw))
    return upstream.cache_control_points(
        route.model.partition("/")[2], cache_write_price=write
    )


def _cache_markers(route: OwnKeyRoute) -> bool:
    """Whether this route's model id or its stored write price needs markers."""
    return _cache_points(route) is not None


def _login_registration(
    route: OwnKeyRoute, *, api_base: str, api_key: SecretStr
) -> LoginModelRegistration:
    """The login entry for this route, with the rule's points when it has any."""
    points = _cache_points(route)
    return LoginModelRegistration(
        alias=route.deployment_alias or "",
        upstream_model=route.upstream_model or "",
        api_base=api_base,
        api_key=api_key,
        input_cost_per_token=route.input_cost_per_token,
        output_cost_per_token=route.output_cost_per_token,
        cache_read_input_token_cost=route.cache_read_input_token_cost,
        cache_creation_input_token_cost=route.cache_creation_input_token_cost,
        input_cost_per_request=route.request_cost,
        cache_markers=points is not None,
        cache_control_injection_points=None if points is None else tuple(points),
        drop_params=tuple(_drop_params(route) or ()),
    )


async def ensure_login_model(
    session: AsyncSession,
    lifecycle: GatewayRouteLifecycle,
    *,
    route: OwnKeyRoute,
    api_base: str,
    api_key: SecretStr,
) -> bool:
    """Make the gateway hold this route's login entry with its admitted key and
    price; returns whether the gateway was written."""
    alias = route.deployment_alias
    if (
        alias is None
        or route.credential_id is None
        or route.upstream_model is None
        or (route.input_cost_per_token is None) != (route.output_cost_per_token is None)
    ):
        raise ValueError("own-key gateway route is incomplete")
    registration = _login_registration(route, api_base=api_base, api_key=api_key)
    # Two runs of one login starting together must not both create the entry.
    await session.execute(
        sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"),
        {"scope": f"gateway-login-model:{alias}"},
    )
    secret_ref = route.credential_secret_ref or await session.scalar(
        sa.select(UserCredential.secret_ref).where(
            UserCredential.credential_id == route.credential_id
        )
    )
    if not secret_ref:
        raise ValueError("own-key gateway route names no stored key")
    wanted = _wanted(route, api_base=api_base, secret_ref=secret_ref)
    # The alias lock serializes writers. Invalidate before a destructive rewrite
    # in a separate transaction so a failed activation cannot roll the marker back.
    row = await session.get(GatewayLoginModel, alias, populate_existing=True)
    reset = row is not None and (
        any(
            getattr(row, name) is not None and wanted[name] is None
            for name in (
                "input_cost_per_token",
                "output_cost_per_token",
                "cache_read_input_token_cost",
                "cache_creation_input_token_cost",
                "request_cost",
                "drop_params",
            )
        )
        or (row.cache_markers and not wanted["cache_markers"])
    )
    if reset and row is not None and row.removed_at is None:
        bind = session.bind
        assert bind is not None
        engine = bind.engine if isinstance(bind, AsyncConnection) else bind
        async with engine.begin() as connection:
            await connection.execute(
                sa.update(GatewayLoginModel)
                .where(GatewayLoginModel.deployment_alias == alias)
                .values(removed_at=sa.func.now())
            )
    if row is not None:
        await session.refresh(row, with_for_update=True)
        if (
            not reset
            and row.removed_at is None
            and all(getattr(row, name) == value for name, value in wanted.items())
        ):
            return False
    if reset:
        await lifecycle.forget_login_model(alias)
    # Review (PR 737): this rewrites the entry under the login's runs still in flight,
    # so they finish on the new key and price. Intended: the same login replaced its
    # key, and a run pinned to the replaced key would fail if that key is dead.
    await lifecycle.register_login_model(registration)
    # Review (PR 737): a worker killed between that call and the commit leaves an
    # entry with no row. The alias is fixed per login and model, so the login's next
    # run writes the row; a gateway failure in `prepare` keeps this session's row.
    now = datetime.now(UTC)
    if row is None:
        session.add(
            GatewayLoginModel(deployment_alias=alias, registered_at=now, **wanted)
        )
    else:
        for name, value in wanted.items():
            setattr(row, name, value)
        row.registered_at = now
        row.removed_at = None
    await session.flush()
    return True


def login_entry_in_use(
    minted_after: sa.ColumnElement[datetime],
) -> sa.ColumnElement[bool]:
    """A live key still names this entry: an unreleased job route, or a plugin
    route minted after *minted_after*."""
    return sa.or_(
        _entry_routes(JobGatewayRoute)
        .where(JobGatewayRoute.released_at.is_(None))
        .exists(),
        _entry_routes(PluginRunGatewayRoute)
        .where(
            PluginRunGatewayRoute.released_at.is_(None),
            PluginRunGatewayRoute.minted_at > minted_after,
        )
        .exists(),
    )


def _entry_routes(
    model: type[JobGatewayRoute] | type[PluginRunGatewayRoute],
) -> sa.Select[tuple[int]]:
    """Find keys that name this entry on its own gateway."""
    return (
        sa.select(sa.literal(1))
        .select_from(model)
        .where(
            model.deployment_alias == GatewayLoginModel.deployment_alias,
            model.gateway_id == GatewayLoginModel.gateway_id,
        )
        .correlate(GatewayLoginModel)
    )


async def sweep_stale_login_models(
    session: AsyncSession,
    lifecycle: GatewayRouteLifecycle,
    *,
    refused: list[str] | None = None,
    request: CleanupRequest | None = None,
    attempted: set[CleanupVersion] | None = None,
    refused_versions: list[CleanupVersion] | None = None,
    successful_versions: set[CleanupVersion] | None = None,
) -> int:
    """Delete the entries of revoked logins and of replaced keys no run on their gateway
    still uses; a refused delete joins *refused*, which a paging caller passes back."""
    # A plugin route holds the entry while its current key lives: a revoke that
    # failed stops counting once that key lapses, and an unminted route holds none.
    in_use = login_entry_in_use(sa.func.now() - timedelta(days=VIRTUAL_KEY_DAYS))
    unblocked = None
    if request is not None and not request.include_new:
        # An activity retry also sees releases committed by an earlier attempt.
        unblocked = sa.or_(
            *(
                _entry_routes(model)
                .where(
                    model.released_at.is_not(None), cleanup_matches(model, request.due)
                )
                .exists()
                for model in (JobGatewayRoute, PluginRunGatewayRoute)
            )
        )
    pending = await session.scalars(
        sa.select(GatewayLoginModel)
        .join(
            UserCredential,
            UserCredential.credential_id == GatewayLoginModel.credential_id,
        )
        .where(
            sa.or_(
                UserCredential.revoked_at.is_not(None),
                UserCredential.secret_ref != GatewayLoginModel.credential_secret_ref,
            ),
            # Review: a run using a revoked login's entry keeps it; a job route holds
            # until released, as it has no minted-at column to bound it. The revoke
            # cancels a launched plugin run too, and the worker's next look stops it
            # (`test_revoking_the_credential_stops_a_run_already_executing`).
            ~in_use,
            GatewayLoginModel.removed_at.is_(None),
            # Review (PR 737): entries on a retired gateway are not swept; a cutover
            # removes `ge-own-*` entries there by hand (platform-gateway-cloud-run.md).
            GatewayLoginModel.gateway_id == lifecycle.gateway_id,
            (
                cleanup_selected(
                    GatewayLoginModel, request, attempted or (), unblocked=unblocked
                )
                if request is not None
                else sa.not_(
                    GatewayLoginModel.deployment_alias
                    == sa.any_(text_array(refused or []))
                )
            ),
        )
        .order_by(GatewayLoginModel.deployment_alias)
        .limit(_SWEEP_BATCH)
        .with_for_update(of=GatewayLoginModel, skip_locked=True)
    )
    removed = 0
    for row in pending:
        version = cleanup_version(row)
        if attempted is not None:
            attempted.add(version)
        try:
            await lifecycle.forget_login_model(row.deployment_alias)
        except Exception as exc:  # noqa: BLE001 -- retried next pass; never blocks the loop
            # Review: a refused delete is logged and joins *refused*; the workflow
            # reruns the pass after a wait; no run holds a key here, so no ERROR fires.
            logger.warning(
                "gateway entry %s still pending removal: %s",
                row.deployment_alias,
                shape_scrub(f"{type(exc).__name__}: {exc}")[:300],
            )
            if refused is not None:
                refused.append(row.deployment_alias)
            if refused_versions is not None:
                refused_versions.append(version)
            continue
        row.removed_at = datetime.now(UTC)
        if successful_versions is not None:
            successful_versions.add(version)
        removed += 1
    await session.flush()
    return removed
