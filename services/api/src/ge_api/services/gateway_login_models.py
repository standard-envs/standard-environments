"""One gateway entry per login and model: registered on first use, rewritten only
when its key or price changed, removed once its login is revoked or its key replaced."""

from __future__ import annotations

import logging
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import sqlalchemy as sa
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    GatewayLoginModel,
    JobGatewayRoute,
    PluginRunGatewayRoute,
    UserCredential,
)
from ge_core.adapters.litellm_proxy import VIRTUAL_KEY_DAYS
from ge_core.models.provider_upstreams import provider_upstream
from ge_core.ports.gateway_route import GatewayRouteLifecycle, LoginModelRegistration
from ge_core.scrubber import scrub as shape_scrub

__all__ = [
    "ensure_login_model",
    "forget_released_login_models",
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
        input_cost_per_token=route.input_cost_per_token or 0,
        output_cost_per_token=route.output_cost_per_token or 0,
        cache_read_input_token_cost=route.cache_read_input_token_cost,
        cache_creation_input_token_cost=route.cache_creation_input_token_cost,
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
        or route.input_cost_per_token is None
        or route.output_cost_per_token is None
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
    # Locked, so a sweep deleting this entry finishes before it is written again.
    row = await session.get(
        GatewayLoginModel, alias, populate_existing=True, with_for_update=True
    )
    if (
        row is not None
        and row.removed_at is None
        and all(getattr(row, name) == value for name, value in wanted.items())
    ):
        return False
    if (
        row is not None
        and row.removed_at is None
        and (
            any(
                getattr(row, name) is not None and wanted[name] is None
                for name in (
                    "cache_read_input_token_cost",
                    "cache_creation_input_token_cost",
                    "drop_params",
                )
            )
            or (row.cache_markers and not wanted["cache_markers"])
        )
    ):
        # A gateway update keeps a price the new registration omits; start clean.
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


async def sweep_stale_login_models(
    session: AsyncSession,
    lifecycle: GatewayRouteLifecycle,
    *,
    alias: str | None = None,
) -> int:
    """Delete the gateway entries of revoked logins and replaced keys that no run on
    their gateway still uses (only *alias*'s when given); a failed delete retries."""
    in_use = sa.or_(
        sa.select(JobGatewayRoute.secret_ref)
        .where(
            JobGatewayRoute.deployment_alias == GatewayLoginModel.deployment_alias,
            JobGatewayRoute.gateway_id == GatewayLoginModel.gateway_id,
            JobGatewayRoute.released_at.is_(None),
        )
        .exists(),
        # A plugin route holds the entry while its current key lives: a revoke that
        # failed stops counting once that key lapses, and an unminted route holds none.
        sa.select(PluginRunGatewayRoute.secret_ref)
        .where(
            PluginRunGatewayRoute.deployment_alias
            == GatewayLoginModel.deployment_alias,
            PluginRunGatewayRoute.gateway_id == GatewayLoginModel.gateway_id,
            PluginRunGatewayRoute.released_at.is_(None),
            PluginRunGatewayRoute.minted_at
            > sa.func.now() - timedelta(days=VIRTUAL_KEY_DAYS),
        )
        .exists(),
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
            # Review: a revoked login's entry deleted under a run sends it to the
            # operator's key or fails it, and the revoke already asks each run to
            # cancel. A job route holds with no lapse bound, as its key lives until
            # released; it carries no minted-at column to bound it by.
            ~in_use,
            GatewayLoginModel.removed_at.is_(None),
            # Review (PR 737): entries on a retired gateway are not swept; a cutover
            # removes `ge-own-*` entries there by hand (platform-gateway-cloud-run.md).
            GatewayLoginModel.gateway_id == lifecycle.gateway_id,
            GatewayLoginModel.deployment_alias == alias
            if alias is not None
            else sa.true(),
        )
        .order_by(GatewayLoginModel.deployment_alias)
        .limit(_SWEEP_BATCH)
        .with_for_update(of=GatewayLoginModel, skip_locked=True)
    )
    removed = 0
    for row in pending:
        try:
            await lifecycle.forget_login_model(row.deployment_alias)
        except Exception as exc:  # noqa: BLE001 -- retried next pass; never blocks the loop
            # Review: a refused entry delete warns and waits for the next pass, as it
            # always did. The ERROR for a key the gateway keeps refusing comes from that
            # key's release step (the job route's counter or `escalate_stuck_release`).
            logger.warning(
                "gateway entry %s still pending removal: %s",
                row.deployment_alias,
                shape_scrub(f"{type(exc).__name__}: {exc}")[:300],
            )
            continue
        row.removed_at = datetime.now(UTC)
        removed += 1
    await session.flush()
    return removed


async def forget_released_login_models(
    session: AsyncSession,
    lifecycle: GatewayRouteLifecycle,
    routes: Iterable[OwnKeyRoute],
) -> int:
    """Once *routes* have released their keys, delete each login entry they held that
    its login's revoke or key change made stale."""
    # Review: a run still holding a revoked login's entry keeps it (ticket
    # `q-key-fallthrough`). Two releases that commit together may each count the other
    # as in use; the entry then waits for the next sweep pass.
    aliases = {
        route.deployment_alias
        for route in routes
        if route.released_at is not None and route.deployment_alias
    }
    # The session does not autoflush, so the sweep's in-use check needs the releases.
    # Review: one sweep per alias, not one query for all; a release holds a few keys,
    # and each entry found costs one gateway delete either way.
    await session.flush()
    # Review: a refused delete is not retried here; the entry waits for the next
    # `sweep_stale_login_models` pass, which `sweep_gateway_routes` runs every tick.
    return sum(
        [
            await sweep_stale_login_models(session, lifecycle, alias=alias)
            for alias in sorted(aliases)
        ]
    )
