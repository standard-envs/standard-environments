"""One gateway entry per login and model: registered on first use, rewritten only
when its key or price changed, removed once its login is revoked or its key replaced."""

from __future__ import annotations

import logging
from datetime import UTC, datetime

import sqlalchemy as sa
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import GatewayLoginModel, JobGatewayRoute, UserCredential
from ge_core.models.model_shapes import job_deployment_alias
from ge_core.ports.gateway_route import GatewayRouteLifecycle, LoginModelRegistration
from ge_core.scrubber import scrub as shape_scrub

__all__ = ["ensure_login_model", "entry_is_the_jobs_own", "sweep_stale_login_models"]

logger = logging.getLogger(__name__)

#: Entries one sweep removes; the rest wait for the next pass.
_SWEEP_BATCH = 50


def entry_is_the_jobs_own(route: JobGatewayRoute) -> bool:
    """Whether the route was admitted before entries were per login: its entry is
    named for its one job, is written without a row, and leaves when the job ends."""
    return route.deployment_alias == job_deployment_alias(route.job_id)


def _wanted(route: JobGatewayRoute, *, api_base: str, secret_ref: str) -> dict:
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
    }


async def ensure_login_model(
    session: AsyncSession,
    lifecycle: GatewayRouteLifecycle,
    *,
    route: JobGatewayRoute,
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
    registration = LoginModelRegistration(
        alias=alias,
        upstream_model=route.upstream_model,
        api_base=api_base,
        api_key=api_key,
        input_cost_per_token=route.input_cost_per_token,
        output_cost_per_token=route.output_cost_per_token,
        cache_read_input_token_cost=route.cache_read_input_token_cost,
        cache_creation_input_token_cost=route.cache_creation_input_token_cost,
    )
    if entry_is_the_jobs_own(route):
        await lifecycle.register_login_model(registration)
        return True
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
    row = await session.get(GatewayLoginModel, alias, populate_existing=True)
    if (
        row is not None
        and row.removed_at is None
        and all(getattr(row, name) == value for name, value in wanted.items())
    ):
        return False
    await lifecycle.register_login_model(registration)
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
    session: AsyncSession, lifecycle: GatewayRouteLifecycle
) -> int:
    """Delete the gateway entries of revoked logins and of replaced keys no run
    still uses; a failed delete stays pending for the next pass."""
    in_use = (
        sa.select(JobGatewayRoute.job_id)
        .where(
            JobGatewayRoute.deployment_alias == GatewayLoginModel.deployment_alias,
            JobGatewayRoute.released_at.is_(None),
        )
        .exists()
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
                # An activated run keeps the key it registered until it ends.
                sa.and_(
                    UserCredential.secret_ref
                    != GatewayLoginModel.credential_secret_ref,
                    ~in_use,
                ),
            ),
            GatewayLoginModel.removed_at.is_(None),
            GatewayLoginModel.gateway_id == lifecycle.gateway_id,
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
