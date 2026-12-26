"""Self-hosted endpoints: register, probe, expose, revoke -- the one writer
of secret refs, relay slots, and gateway deployments (ticket 144)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import secrets as _secrets
import socket
import weakref
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

import sqlalchemy as sa
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload
from sqlalchemy.orm.attributes import flag_modified
from sqlalchemy.sql.selectable import LateralFromClause

from ge_api.db.background import start_beside
from ge_api.db.base import text_array
from ge_api.db.load_setting_columns import load_settings_from
from ge_api.db.tables import (
    EndpointModel,
    JobGatewayRoute,
    JobSubmission,
    ModelEndpoint,
    PluginRunGatewayRoute,
)
from ge_api.db.tables.endpoints import gguf_format
from ge_api.services.credentials import lock_secret_registry
from ge_api.services.relay_lapses import notify_relay_lapses, reconcile_relay_lapses
from ge_api.services.relay_slots import (
    RELAY_LIVE,
    RelayExhausted,
    allocate_slot,
    release_slot,
)
from ge_cli_core.models.model_shapes import is_self_hosted_alias
from ge_cli_core.scrubber import require_credential_shape
from ge_core.adapters.litellm_proxy import (
    LiteLlmProxyClient,
    LiteLlmProxyError,
    ModelRegistration,
)
from ge_core.adapters.self_hosted_judge import (
    CertificationResult,
    JudgeTransport,
    certify_judge_model,
)
from ge_core.adapters.self_hosted_probe import (
    EndpointTransport,
    ProbeResult,
    ProbeTarget,
    probe_endpoint,
)
from ge_core.config import Settings
from ge_core.harbor.provider_support import PINNED_HARNESS_PROVIDER_SUPPORT
from ge_core.models.credential import CredentialProvider
from ge_core.models.load_settings import (
    LOAD_SETTINGS,
    MAX_COPIED_SETTINGS_BYTES,
    LoadSettingValues,
    describe_load_setting,
    over_copied_budget,
)
from ge_core.models.quantization import parse_quantization, rejection_state
from ge_core.models.sampling import (
    REASONING,
    SAMPLING_FIELDS,
    SamplingValues,
    carried_sampling,
    describe_sampling,
    effective_sampling,
    sampling_differences,
    sampling_drifted,
)
from ge_core.models.self_hosted import (
    EndpointAccess,
    EndpointStatus,
    PortRange,
    ServerKind,
    address_is_public,
    alias_fits,
    gateway_alias,
    legacy_gateway_alias,
    validate_public_base_url,
)
from ge_core.ports.gateway_route import GatewayProtocol
from ge_core.ports.model_gateway import (
    CatalogFreshness,
    CatalogModel,
    CatalogUnavailableReason,
    ModelCatalog,
)
from ge_core.ports.runner import RunStatus
from ge_core.ports.secrets import SecretNotFound, SecretStore
from ge_core.relay.connector_config import (
    CONNECTOR_CA_FILE_NAME,
    ConnectorTarget,
    render_frpc_toml,
)
from ge_core.run_plugins import SEAT_ROLE_PREFIX

logger = logging.getLogger(__name__)

__all__ = [
    "ConnectorBundle",
    "EndpointForbidden",
    "EndpointNotFound",
    "EndpointRefused",
    "SelfHostedAliasFacts",
    "certify_endpoint_judge",
    "create_endpoint",
    "detach_stale_deployments",
    "effective_status",
    "EditSuperseded",
    "edit_still_current",
    "endpoint_catalog",
    "gguf_format",
    "list_endpoints",
    "live_until",
    "owned_alias_facts",
    "read_endpoint",
    "reconcile_relay_lapses",
    "refresh_endpoint",
    "reprobe_candidate",
    "reprobe_stale_endpoints",
    "revoke_endpoint",
    "routing_snapshot",
    "self_hosted_route_refusal",
    "self_hosted_seat_refusal",
    "judge_sampling",
    "set_model_sampling",
    "sweep_pending_gateway_detaches",
    "update_endpoint",
]

#: How long a probe result is considered fresh for the run surface.
CATALOG_FRESH = timedelta(minutes=30)
CATALOG_STALE = timedelta(hours=24)
#: A re-probe claimed on its row (`probe_requested_at`) is not claimed again sooner
#: than this by any API process; one whose probe died is retried after it.
REPROBE_BACKOFF = timedelta(minutes=2)
#: Left on an endpoint whose re-probe the gateway did not confirm, so reads stop
#: probing it until its owner refreshes it.
GATEWAY_UNCONFIRMED_REASON = "the gateway did not confirm its models; refresh models"
#: Left on an endpoint whose re-probe ended in an unexpected error, for the same reason.
REPROBE_FAILED_REASON = "the background re-check failed; refresh models"


def effective_status(endpoint: ModelEndpoint, now: datetime) -> EndpointStatus:
    """What reads report and admission uses: a relay whose heartbeat is older
    than RELAY_LIVE is disconnected even when no CloseProxy ever arrived."""
    if (
        endpoint.status is EndpointStatus.CONNECTED
        and endpoint.access is EndpointAccess.RELAY
        and (endpoint.last_seen_at is None or now - endpoint.last_seen_at > RELAY_LIVE)
    ):
        return EndpointStatus.DISCONNECTED
    return endpoint.status


def endpoint_is_live(endpoint: ModelEndpoint, now: datetime) -> bool:
    """Runnable right now: relay heartbeating, or a public probe still fresh."""
    if (
        endpoint.revoked_at is not None
        or effective_status(endpoint, now) is not EndpointStatus.CONNECTED
    ):
        return False
    until = live_until(endpoint)
    return until is not None and now <= until


def live_until(endpoint: ModelEndpoint) -> datetime | None:
    """When a connected endpoint's last probe stops counting: a day for a relay,
    whose heartbeat proves it, and 30 minutes for a public server."""
    if endpoint.last_probe_at is None:
        return None
    if endpoint.access is EndpointAccess.RELAY:
        return endpoint.last_probe_at + CATALOG_STALE
    return endpoint.last_probe_at + CATALOG_FRESH


_CERTIFY_BUDGET_USD = 0.01
#: Pending cleanups retried per mutation; a backlog drains over several calls.
_SWEEP_BATCH = 20


class EndpointNotFound(Exception):
    pass


class EndpointForbidden(Exception):
    """Owned by somebody else; admin is not an exception (settings router rule)."""


class EndpointRefused(ValueError):
    """The request cannot be honoured as stated; the message names why."""


class ConnectorBundle:
    """What the user takes away exactly once: the rendered ``frpc.toml``."""

    def __init__(
        self,
        *,
        frpc_toml: str,
        relay_host: str,
        relay_port: int,
        assigned_port: int,
        ca_pem: str,
    ) -> None:
        self.frpc_toml = frpc_toml
        self.relay_host = relay_host
        self.relay_port = relay_port
        self.assigned_port = assigned_port
        self.ca_pem = ca_pem
        self.ca_file_name = CONNECTOR_CA_FILE_NAME


def _relay_ca_pem(settings: Settings) -> str:
    """The CA bundle the connector pins; relay registration needs one."""
    path = settings.relay.tls_ca_file
    if path is None:
        raise EndpointRefused(
            "the platform relay has no TLS CA configured (GE_RELAY__TLS_CA_FILE); "
            "register a public URL"
        )
    try:
        pem = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise EndpointRefused("the platform relay's TLS CA file is unreadable") from exc
    if "BEGIN CERTIFICATE" not in pem:
        raise EndpointRefused("the platform relay's TLS CA file is not a PEM bundle")
    return pem


def _port_range(settings: Settings) -> PortRange:
    return PortRange.parse(settings.relay.port_range)


async def create_endpoint(
    session: AsyncSession,
    store: SecretStore,
    settings: Settings,
    *,
    proxy: LiteLlmProxyClient | None = None,
    user_id: str,
    label: str | None,
    access: EndpointAccess,
    local_port: int | None = None,
    public_url: str | None = None,
    upstream_api_key: str | None = None,
) -> tuple[ModelEndpoint, ConnectorBundle | None]:
    """Register one endpoint. Relay mode allocates a port and mints a token."""
    # Material is written before its refs commit; the registry lock keeps the
    # orphan sweep from running in that window (same lock as credentials).
    await sweep_pending_gateway_detaches(session, proxy, user_id=user_id)
    await lock_secret_registry(session)
    await sweep_pending_secret_deletions(session, store, user_id=user_id)
    upstream_ref: str | None = None
    if upstream_api_key:
        try:
            require_credential_shape(upstream_api_key)
        except Exception as exc:
            raise EndpointRefused(str(exc)) from exc
        upstream_ref = await store.put(upstream_api_key)
    label = (label or "").strip() or (
        "Self-hosted server"
        if access is EndpointAccess.RELAY
        else "Public model server"
    )
    endpoint = ModelEndpoint(
        user_id=user_id,
        label=label,
        access=access,
        upstream_key_secret_ref=upstream_ref,
        status=EndpointStatus.PENDING,
    )
    bundle: ConnectorBundle | None = None
    try:
        # A savepoint, so a refusal after the insert leaves no orphan row.
        async with session.begin_nested():
            endpoint, bundle = await _insert_endpoint(
                session,
                store,
                settings,
                endpoint,
                access=access,
                local_port=local_port,
                public_url=public_url,
            )
    except BaseException:
        # Material must not outlive the row it was written for (vault rule).
        with contextlib.suppress(sa.exc.InvalidRequestError):
            session.expunge(endpoint)
        for ref in (endpoint.connector_secret_ref, upstream_ref):
            if ref is not None:
                await store.delete(ref)
        raise
    await session.refresh(endpoint, ["slot", "models"])
    return endpoint, bundle


async def _insert_endpoint(
    session: AsyncSession,
    store: SecretStore,
    settings: Settings,
    endpoint: ModelEndpoint,
    *,
    access: EndpointAccess,
    local_port: int | None,
    public_url: str | None,
) -> tuple[ModelEndpoint, ConnectorBundle | None]:
    # Review (PR 3354), shown invalid: a per-owner relay quota, lease or reserved
    # capacity is a cap with no recorded incident (Code rule 12). An incident of one
    # owner filling relay.port_range would date one; until then the runbook's remedy is
    # a wider GE_RELAY__PORT_RANGE.
    bundle: ConnectorBundle | None = None
    if access is EndpointAccess.PUBLIC_URL:
        if not public_url:
            raise EndpointRefused("a public endpoint needs its HTTPS URL")
        try:
            endpoint.public_url = validate_public_base_url(public_url)
        except ValueError as exc:
            raise EndpointRefused(str(exc)) from exc
        session.add(endpoint)
        await session.flush()
    else:
        if not settings.relay.enabled or settings.relay.public_host is None:
            raise EndpointRefused(
                "the platform relay is not configured; register a public URL"
            )
        if local_port is None or not 0 < local_port <= 65535:
            raise EndpointRefused("a relay endpoint needs the server's local port")
        ca_pem = _relay_ca_pem(settings)
        token = _secrets.token_urlsafe(32)
        endpoint.connector_secret_ref = await store.put(token)
        session.add(endpoint)
        await session.flush()
        try:
            port = await allocate_slot(
                session,
                endpoint_id=endpoint.endpoint_id,
                port_range=_port_range(settings),
            )
        except RelayExhausted as exc:
            raise EndpointRefused(str(exc)) from exc
        bundle = ConnectorBundle(
            frpc_toml=render_frpc_toml(
                ConnectorTarget(
                    server_addr=settings.relay.public_host,
                    server_port=settings.relay.public_port,
                    token=token,
                    user=endpoint.endpoint_id.hex[:8],
                    local_port=local_port,
                    remote_port=port,
                )
            ),
            relay_host=settings.relay.public_host,
            relay_port=settings.relay.public_port,
            assigned_port=port,
            ca_pem=ca_pem,
        )
    return endpoint, bundle


def _scoped(user_id: str) -> sa.Select[tuple[ModelEndpoint]]:
    return (
        sa.select(ModelEndpoint)
        .options(selectinload(ModelEndpoint.slot), selectinload(ModelEndpoint.models))
        .where(ModelEndpoint.user_id == user_id)
    )


async def list_endpoints(
    session: AsyncSession, *, user_id: str, include_revoked: bool = False
) -> list[ModelEndpoint]:
    statement = _scoped(user_id).order_by(ModelEndpoint.created_at)
    if not include_revoked:
        statement = statement.where(ModelEndpoint.revoked_at.is_(None))
    return list((await session.scalars(statement)).all())


async def read_endpoint(
    session: AsyncSession, *, endpoint_id: UUID, user_id: str
) -> ModelEndpoint:
    endpoint = await session.scalar(
        sa.select(ModelEndpoint)
        .options(selectinload(ModelEndpoint.slot), selectinload(ModelEndpoint.models))
        .where(ModelEndpoint.endpoint_id == endpoint_id)
    )
    if endpoint is None:
        raise EndpointNotFound(str(endpoint_id))
    if endpoint.user_id != user_id:
        raise EndpointForbidden(str(endpoint_id))
    return endpoint


async def _detach(
    proxy: LiteLlmProxyClient | None, row: EndpointModel, now: datetime
) -> None:
    """Drop the gateway deployment; raises when the gateway keeps it."""
    if proxy is not None:
        for name in _deployment_names(row):
            await proxy.delete_model(name)
    elif row.gateway_detached_at is None:
        raise EndpointRefused(
            "the platform gateway is not configured; its deployments cannot be "
            "removed yet"
        )
    if row.disappeared_at is None:
        row.disappeared_at = now
    row.gateway_detached_at = now


def _deployment_names(row: EndpointModel) -> tuple[str, ...]:
    """Every gateway name the row keeps registered: its alias, then a legacy one."""
    legacy = row.legacy_gateway_alias
    return (row.gateway_alias, legacy) if legacy else (row.gateway_alias,)


async def _aliases_taken(session: AsyncSession, endpoint_id: UUID) -> set[str]:
    """Names any row holds under this endpoint's 8-hex prefix, which can collide."""
    prefix = f"sh-{endpoint_id.hex[:8]}-"
    rows = await session.execute(
        sa.select(
            EndpointModel.gateway_alias, EndpointModel.legacy_gateway_alias
        ).where(
            sa.or_(
                EndpointModel.gateway_alias.startswith(prefix),
                EndpointModel.legacy_gateway_alias.startswith(prefix),
            )
        )
    )
    return {name for pair in rows.all() for name in pair if name}


def _job_models() -> LateralFromClause:
    """The gateway entries each `JobSubmission` of a query uses: its route's model and
    judge, and every team seat's. `seat` marks a seat's, so its lanes can be counted."""
    # LATERAL, one key lookup per table and job: joined as a plain list, Postgres read
    # both route tables whole (EXPLAIN, 2026-12-24).
    job_route = JobGatewayRoute.job_id == JobSubmission.job_id
    return sa.union_all(
        sa.select(JobGatewayRoute.entry_model.label("entry"), sa.false().label("seat"))
        .where(job_route)
        .correlate(JobSubmission),
        sa.select(JobGatewayRoute.judge_model, sa.false())
        .where(job_route, JobGatewayRoute.judge_model.is_not(None))
        .correlate(JobSubmission),
        sa.select(PluginRunGatewayRoute.deployment_alias, sa.true())
        .where(
            PluginRunGatewayRoute.run_id == JobSubmission.job_id,
            PluginRunGatewayRoute.role.startswith(SEAT_ROLE_PREFIX),
        )
        .correlate(JobSubmission),
    ).lateral("job_models")


#: Join it with `sa.true()` after `JobSubmission`; its entries name an endpoint's model
#: by its alias or by the legacy name a renamed row keeps registered.
JOB_MODELS = _job_models()
JOB_MODEL_SERVED = sa.or_(
    EndpointModel.gateway_alias == JOB_MODELS.c.entry,
    EndpointModel.legacy_gateway_alias == JOB_MODELS.c.entry,
)


async def _aliases_held(session: AsyncSession, names: set[str]) -> set[str]:
    """Names an unreleased job or team seat route still reaches; its key is scoped to
    them, and can outlive the job, so this reads routes and not `JOB_MODELS`."""
    if not names:
        return set()
    # One array parameter, not one per name: asyncpg binds at most 32,767 arguments.
    named = sa.any_(text_array(sorted(names)))
    rows = await session.execute(
        sa.select(JobGatewayRoute.entry_model, JobGatewayRoute.judge_model).where(
            JobGatewayRoute.released_at.is_(None),
            sa.or_(
                JobGatewayRoute.entry_model == named,
                JobGatewayRoute.judge_model == named,
            ),
        )
    )
    seats = await session.scalars(
        sa.select(PluginRunGatewayRoute.deployment_alias).where(
            PluginRunGatewayRoute.released_at.is_(None),
            PluginRunGatewayRoute.deployment_alias == named,
        )
    )
    held = {name for pair in rows.all() for name in pair if name in names}
    return held | set(seats)


@dataclass
class _Rename:
    row: EndpointModel
    alias: str
    legacy: str | None
    #: Names to delete once the new alias is registered.
    retire: list[str]


async def _track_kept(
    proxy: LiteLlmProxyClient, rename: _Rename, kept: list[str]
) -> None:
    """A retired name the gateway kept stays on the row so revoke deletes it; with
    no slot free the rename is undone and the next refresh repeats it."""
    row = rename.row
    if not kept:
        return
    if len(kept) == 1 and row.legacy_gateway_alias is None:
        row.legacy_gateway_alias = kept[0]
        return
    new = row.gateway_alias
    row.gateway_alias, row.legacy_gateway_alias = rename.alias, rename.legacy
    try:
        await proxy.delete_model(new)
    except (LiteLlmProxyError, TimeoutError) as exc:
        logger.warning("gateway kept %s after an undone rename: %s", new, exc)


def _realias(
    row: EndpointModel, taken: set[str], held: set[str], *, build_changed: bool
) -> _Rename | None:
    """Move a row whose name no longer fits its build; a legacy name stays
    registered for the same build, and a name a running job holds waits."""
    before = _Rename(row, row.gateway_alias, row.legacy_gateway_alias, [])
    legacy = row.legacy_gateway_alias
    if legacy and build_changed and legacy not in held:
        before.retire.append(legacy)
        row.legacy_gateway_alias = None
    quant = row.effective_quantization
    if alias_fits(row.gateway_alias, row.endpoint_id, row.model_id, quant) or (
        row.gateway_alias in held
    ):
        return before if before.retire else None
    old = row.gateway_alias
    row.gateway_alias = gateway_alias(row.endpoint_id, row.model_id, quant, taken=taken)
    taken.add(row.gateway_alias)
    if (
        not build_changed
        and row.legacy_gateway_alias is None
        and old == legacy_gateway_alias(row.endpoint_id, row.model_id)
    ):
        row.legacy_gateway_alias = old
    else:
        before.retire.append(old)
    return before


async def destroy_endpoint_secrets(store: SecretStore, endpoint: ModelEndpoint) -> None:
    """Delete both secrets and clear the refs; raises if the store refuses."""
    for attr in ("connector_secret_ref", "upstream_key_secret_ref"):
        ref = getattr(endpoint, attr)
        if ref is not None:
            await store.delete(ref)
            setattr(endpoint, attr, None)


async def sweep_pending_secret_deletions(
    session: AsyncSession, store: SecretStore, *, user_id: str
) -> int:
    """Retry cleanup for the user's revoked endpoints that still hold refs."""
    pending = await session.scalars(
        _scoped(user_id)
        .where(
            ModelEndpoint.revoked_at.is_not(None),
            sa.or_(
                ModelEndpoint.connector_secret_ref.is_not(None),
                ModelEndpoint.upstream_key_secret_ref.is_not(None),
            ),
        )
        .limit(_SWEEP_BATCH)
    )
    swept = 0
    for endpoint in pending:
        try:
            await destroy_endpoint_secrets(store, endpoint)
        except Exception:
            logger.exception(
                "secret cleanup for %s still pending", endpoint.endpoint_id
            )
            continue
        swept += 1
    await session.flush()
    return swept


async def sweep_pending_gateway_detaches(
    session: AsyncSession, proxy: LiteLlmProxyClient | None, *, user_id: str
) -> int:
    """Retry the gateway deletes a revocation, a disappearance or an edit
    could not complete: any undetached row that is revoked or hidden."""
    if proxy is None:
        return 0
    pending = await session.scalars(
        sa.select(EndpointModel)
        .join(ModelEndpoint, ModelEndpoint.endpoint_id == EndpointModel.endpoint_id)
        .options(selectinload(EndpointModel.endpoint))
        .where(
            ModelEndpoint.user_id == user_id,
            sa.or_(
                ModelEndpoint.revoked_at.is_not(None),
                EndpointModel.disappeared_at.is_not(None),
            ),
            EndpointModel.gateway_detached_at.is_(None),
        )
        .limit(_SWEEP_BATCH)
    )
    swept = 0
    for row in pending:
        # A refresh may have re-registered the alias since the select; take the
        # endpoint's lock and recheck so the sweep never deletes live routing.
        await _lock(session, row.endpoint)
        await session.refresh(row, ["disappeared_at", "gateway_detached_at"])
        if row.gateway_detached_at is not None or (
            row.endpoint.revoked_at is None and row.disappeared_at is None
        ):
            continue
        try:
            await _detach(proxy, row, datetime.now(UTC))
        except LiteLlmProxyError:
            logger.warning(
                "gateway deployment %s still pending removal", row.gateway_alias
            )
            continue
        swept += 1
    await session.flush()
    return swept


async def revoke_endpoint(
    session: AsyncSession,
    store: SecretStore,
    proxy: LiteLlmProxyClient | None,
    endpoint: ModelEndpoint,
) -> ModelEndpoint:
    """Release the port, destroy the material, drop the gateway deployments.
    A configured but unreachable gateway never blocks revocation."""
    await _lock(session, endpoint)
    if endpoint.revoked_at is not None:
        return endpoint
    for model in endpoint.models:
        if model.gateway_detached_at is not None:
            continue
        try:
            await _detach(proxy, model, datetime.now(UTC))
        except EndpointRefused:
            await session.flush()
            raise
        except LiteLlmProxyError:
            # Marked undetached; the next mutation by this user retries it.
            logger.warning(
                "gateway kept %s during revocation; removal pending",
                model.gateway_alias,
            )
    await release_slot(session, endpoint_id=endpoint.endpoint_id)
    # Secret material is destroyed by the caller after the row commits, so a
    # failed commit never leaves a live endpoint without its connector.
    endpoint.status = EndpointStatus.REVOKED
    endpoint.relay_lapsed_at = None
    # Reconcile can mark the row while the gateway detaches its models.
    flag_modified(endpoint, "relay_lapsed_at")
    endpoint.revoked_at = datetime.now(UTC)
    await session.flush()
    await session.refresh(endpoint, ["slot", "models"])
    return endpoint


async def update_endpoint(
    session: AsyncSession,
    store: SecretStore,
    settings: Settings,
    *,
    proxy: LiteLlmProxyClient | None = None,
    endpoint: ModelEndpoint,
    label: str | None = None,
    public_url: str | None = None,
    upstream_api_key: str | None = None,
    clear_upstream_api_key: bool = False,
) -> tuple[ModelEndpoint, str | None, bool]:
    """Edit label/URL/token in place; every input is validated before any row or
    secret changes. Returns the replaced secret ref and whether routing changed."""
    await _lock(session, endpoint)
    if endpoint.revoked_at is not None:
        raise EndpointRefused("endpoint is revoked")
    if public_url is not None and endpoint.access is EndpointAccess.RELAY:
        raise EndpointRefused("a relay endpoint takes no public URL")
    if label is not None:
        label = label.strip()
        if not label:
            raise EndpointRefused("label cannot be blank")
    validated_url: str | None = None
    if public_url is not None:
        try:
            validated_url = validate_public_base_url(public_url)
        except ValueError as exc:
            raise EndpointRefused(str(exc)) from exc
    if upstream_api_key is not None and not clear_upstream_api_key:
        try:
            require_credential_shape(upstream_api_key)
        except Exception as exc:
            raise EndpointRefused(str(exc)) from exc

    if label is not None:
        endpoint.label = label
    # Only a routing change (a new URL, a token stored or removed) re-dates
    # the catalog; a no-op edit must not risk a needless probe.
    reprobe = upstream_api_key is not None or (
        clear_upstream_api_key and endpoint.upstream_key_secret_ref is not None
    )
    if validated_url is not None and validated_url != endpoint.public_url:
        endpoint.public_url = validated_url
        reprobe = True
    old_ref: str | None = None
    if clear_upstream_api_key:
        old_ref = endpoint.upstream_key_secret_ref
        endpoint.upstream_key_secret_ref = None
    elif upstream_api_key is not None:
        await lock_secret_registry(session)
        old_ref = endpoint.upstream_key_secret_ref
        endpoint.upstream_key_secret_ref = await store.put(upstream_api_key)
    if reprobe:
        endpoint.last_probe_at = None
        endpoint.probe_reason = "edited; refresh models"
        # A new URL or token is a different server; a judge certified against
        # the old route must not keep grading through the new one.
        endpoint.confirmed_server_kind = None
        for model in endpoint.models:
            model.quantization_unrecognized = False
            model.rejected_quantization_digest = None
            # The next refresh cannot see a swap, so the old server's facts go now.
            model.model_format = None
            model.quantization = None
            if model.judge_certified_at is not None:
                model.judge_certified_at = None
                model.judge_certification_reason = (
                    "the endpoint route changed; certify again"
                )
        await _invalidate_studio_lane_facts(session, endpoint.endpoint_id)
    await session.flush()
    await session.refresh(endpoint, ["slot", "models"])
    return endpoint, old_ref, reprobe


class ProbeSuperseded(EndpointRefused):
    """Another refresh dated the endpoint while this one waited for the lock."""


class GatewayUnconfirmed(EndpointRefused):
    """The gateway refused, or did not answer for, some rows a probe found."""


class EditSuperseded(EndpointRefused):
    """A newer edit committed other routing; this edit's follow-up work is moot."""


def routing_snapshot(endpoint: ModelEndpoint) -> tuple[str | None, str | None]:
    """The routing fields one edit installed, to detect a newer edit later."""
    return (endpoint.public_url, endpoint.upstream_key_secret_ref)


async def edit_still_current(
    session: AsyncSession,
    endpoint: ModelEndpoint,
    snapshot: tuple[str | None, str | None],
) -> bool:
    """False once a newer edit committed other routing; its owner cleans up."""
    await session.refresh(endpoint, ["public_url", "upstream_key_secret_ref"])
    return routing_snapshot(endpoint) == snapshot


async def detach_stale_deployments(
    session: AsyncSession,
    proxy: LiteLlmProxyClient | None,
    endpoint: ModelEndpoint,
    *,
    hidden_only: bool = False,
) -> None:
    """Drop deployments an edit invalidated (all, or only hidden rows); a failed
    delete hides the row so `sweep_pending_gateway_detaches` retries it."""
    now = datetime.now(UTC)
    for model in endpoint.models:
        if model.gateway_detached_at is not None:
            continue
        if hidden_only and model.disappeared_at is None:
            continue
        try:
            await _detach(proxy, model, now)
        except (LiteLlmProxyError, EndpointRefused):
            model.disappeared_at = model.disappeared_at or now
            logger.warning(
                "gateway kept %s after an edit invalidated it; removal pending",
                model.gateway_alias,
            )
    await session.flush()


class Resolver:
    async def resolve(self, host: str) -> tuple[str, ...]:
        loop = asyncio.get_running_loop()
        records = await loop.getaddrinfo(
            host, None, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP
        )
        return tuple(dict.fromkeys(record[4][0] for record in records))


def base_url_for(endpoint: ModelEndpoint, settings: Settings) -> str | None:
    """Where the platform reaches this endpoint; None when it cannot yet."""
    if endpoint.access is EndpointAccess.PUBLIC_URL:
        return endpoint.public_url
    if endpoint.slot is None:
        return None
    return f"http://{settings.relay.internal_host}:{endpoint.slot.port}"


async def _probe_target(
    endpoint: ModelEndpoint,
    store: SecretStore,
    settings: Settings,
    resolver: Resolver,
) -> ProbeTarget | CatalogUnavailableReason:
    """Resolve the current endpoint destination and credential."""
    return await probe_target_for_url(
        base_url_for(endpoint, settings),
        endpoint.access,
        endpoint.upstream_key_secret_ref,
        store,
        resolver,
    )


async def probe_target_for_url(
    base_url: str | None,
    access: EndpointAccess,
    secret_ref: str | None,
    store: SecretStore,
    resolver: Resolver,
) -> ProbeTarget | CatalogUnavailableReason:
    """Resolve a captured endpoint destination without retaining its ORM session."""
    if base_url is None:
        return CatalogUnavailableReason.PROVIDER_UNAVAILABLE
    host = urlsplit(base_url).hostname or ""
    try:
        addresses = await resolver.resolve(host)
    except OSError:
        return CatalogUnavailableReason.PROVIDER_UNAVAILABLE
    if not addresses:
        return CatalogUnavailableReason.PROVIDER_UNAVAILABLE
    if access is EndpointAccess.PUBLIC_URL and not all(
        address_is_public(address) for address in addresses
    ):
        # A public hostname resolving to a private address is the SSRF case
        # the URL policy exists for; refuse rather than fetch (ADR-0006).
        return CatalogUnavailableReason.PROVIDER_UNAVAILABLE
    api_key: str | None = None
    if secret_ref is not None:
        try:
            api_key = await store.get(secret_ref)
        except SecretNotFound:
            return CatalogUnavailableReason.CREDENTIAL_UNUSABLE
    return ProbeTarget(base_url=base_url, resolved_ip=addresses[0], api_key=api_key)


async def _lock(
    session: AsyncSession, endpoint: ModelEndpoint, *, wait: bool = True
) -> None:
    """Serialize gateway work per endpoint without locking the row, so relay
    heartbeats keep committing; re-read the state under the lock."""
    if wait:
        await session.execute(
            sa.text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
            {"key": f"endpoint:{endpoint.endpoint_id}"},
        )
    elif not await session.scalar(
        sa.text("SELECT pg_try_advisory_xact_lock(hashtext(:key))"),
        {"key": f"endpoint:{endpoint.endpoint_id}"},
    ):
        raise ProbeSuperseded("another refresh holds the endpoint; read it later")
    await session.refresh(
        endpoint,
        [
            "status",
            "revoked_at",
            "last_seen_at",
            "slot",
            "server_kind",
            "confirmed_server_kind",
            "models",
            "label",
            "public_url",
            "upstream_key_secret_ref",
            "last_probe_at",
            "probed_at",
            "probe_reason",
        ],
    )


async def reprobe_stale_endpoints(
    session: AsyncSession,
    store: SecretStore,
    settings: Settings,
    proxy: LiteLlmProxyClient | None,
    *,
    user_id: str,
    defer: Callable[..., object],
    sessions: async_sessionmaker[AsyncSession],
    transport: EndpointTransport | None = None,
    resolver: Resolver | None = None,
) -> int:
    """Hand `defer(fn, *args)` a re-probe of each connected public endpoint older than
    CATALOG_FRESH (Dave, 2026-09-16); routes defer to after the response."""
    now = datetime.now(UTC)
    # Connected, dated and reasonless only; the rest wait for their owner's refresh
    # (Dave, 2026-11-14). Failures and edits, the only undated cases, store a reason.
    stale = (
        await session.scalars(
            sa.select(ModelEndpoint.endpoint_id)
            .where(
                ModelEndpoint.user_id == user_id,
                ModelEndpoint.access == EndpointAccess.PUBLIC_URL,
                ModelEndpoint.revoked_at.is_(None),
                ModelEndpoint.status == EndpointStatus.CONNECTED,
                ModelEndpoint.probe_reason.is_(None),
                ModelEndpoint.last_probe_at < now - CATALOG_FRESH,
                _unclaimed(now),
            )
            .order_by(ModelEndpoint.endpoint_id)
        )
    ).all()
    started = 0
    gate = _reprobe_gate()
    for endpoint_id in stale:
        start = partial(
            _reprobe,
            sessions,
            store,
            settings,
            proxy,
            endpoint_id,
            user_id=user_id,
            gate=gate,
            transport=transport,
            resolver=resolver,
        )
        # Review (PR 1906, 2354, 3354), shown invalid: the row's claim allows one probe
        # per endpoint per REPROBE_BACKOFF across processes; a task that loses it calls
        # no provider. Another bound, with or without the removed 16-endpoint cap, is a
        # cap with no recorded incident (Code rule 12).
        defer(start_beside, start, f"re-probe of {endpoint_id}")
        started += 1
    return started


#: Each event loop's one re-probe gate, shared by every read on that loop.
_reprobe_gates: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, asyncio.Semaphore
] = weakref.WeakKeyDictionary()


def _reprobe_gate() -> asyncio.Semaphore:
    """One re-probe in this process writes at a time, across reads and gateway calls
    (2026-10-05 incident); a new event loop gets a new gate."""
    loop = asyncio.get_running_loop()
    gate = _reprobe_gates.get(loop)
    if gate is None:
        gate = _reprobe_gates[loop] = asyncio.Semaphore(_GATEWAY_CONCURRENCY)
    return gate


async def _reprobe(
    sessions: async_sessionmaker[AsyncSession],
    store: SecretStore,
    settings: Settings,
    proxy: LiteLlmProxyClient | None,
    endpoint_id: UUID,
    *,
    user_id: str,
    gate: asyncio.Semaphore,
    transport: EndpointTransport | None,
    resolver: Resolver | None,
) -> None:
    """Claim, then re-probe, one endpoint with no connection held across the probe or
    the wait for `gate`; each kind of failure leaves it for its owner's refresh."""
    claimed_at: datetime | None = None
    try:
        async with sessions() as session:
            endpoint = await read_endpoint(
                session, endpoint_id=endpoint_id, user_id=user_id
            )
            await _lock(session, endpoint, wait=False)
            if not _reprobe_candidate(endpoint, CATALOG_FRESH):
                raise ProbeSuperseded("refreshed or edited by another request")
            route = (
                base_url_for(endpoint, settings),
                endpoint.access,
                endpoint.upstream_key_secret_ref,
            )
            previous_probe_at = endpoint.last_probe_at
            # Claimed here, not by the read, so the read stays a plain SELECT; the
            # UPDATE matches nothing while any process's younger claim is on the row.
            # Review (PR 2354, no concurrent test), shown invalid: dropping `_unclaimed`
            # here fails test_two_reads_reprobes_share_one_gate_through_a_plain_defer.
            now = datetime.now(UTC)
            if not await session.scalar(
                sa.update(ModelEndpoint)
                .where(ModelEndpoint.endpoint_id == endpoint_id, _unclaimed(now))
                .values(probe_requested_at=now)
                .returning(ModelEndpoint.endpoint_id)
                .execution_options(synchronize_session=False)
            ):
                return
            await session.commit()
            claimed_at = now
        # The pool is shared with every request: a slow server must not hold a
        # connection (PR 1906). The gate covers every gateway write of the merge.
        if (left := _claim_left(now)) <= 0:
            # Claiming used the probe's whole budget, so the server was never asked.
            raise ProbeSuperseded("the claim had no time left to probe")
        probed_at = datetime.now(UTC)
        try:
            # 2026-11-21, PR 1906 review (reproduced): a server dripping bytes under the
            # 10 s per-read bound held this probe past its claim, so it ends first.
            # Review (PR 2499, drop that date) shown invalid: Code rule 12 keeps a cap's
            # dated incident beside it.
            async with asyncio.timeout(left):
                found = await _probe_at(*route, store, resolver, transport)
        except TimeoutError:
            # Review (pre-push, slow server disconnected) shown invalid: one that does
            # not answer in time stays off run setup until Refresh models (the guide).
            reason = CatalogUnavailableReason.PROVIDER_TIMEOUT
            found = (reason, ProbeResult(None, (), False, reason))
        probed = (probed_at, *found)
        async with gate, sessions() as session:
            endpoint = await read_endpoint(
                session, endpoint_id=endpoint_id, user_id=user_id
            )
            try:
                _, result = await refresh_endpoint(
                    session,
                    store,
                    settings,
                    proxy,
                    endpoint,
                    wait_for_lock=False,
                    skip_if_fresh=CATALOG_FRESH,
                    reregister_unchanged=False,
                    prior_probe=probed,
                )
            except GatewayUnconfirmed as exc:
                # Rows the gateway did accept stay for revoke and the owner's refresh to
                # reconcile; the restored date keeps the catalog off the run surface.
                endpoint.last_probe_at = previous_probe_at
                endpoint.probe_reason = GATEWAY_UNCONFIRMED_REASON
                logger.warning("re-probe of %s refused: %s", endpoint_id, exc)
            else:
                if result.ok:
                    endpoint.probe_requested_at = None
            await session.commit()
    except ProbeSuperseded:
        if claimed_at is not None:
            await _release_claim(sessions, endpoint_id, claimed_at, user_id=user_id)
    except Exception:
        # `start_beside` logs the error; the reason stops later reads queuing it.
        await _leave_for_owner(sessions, endpoint_id, user_id=user_id)
        raise


def _claim_left(claimed_at: datetime) -> float:
    """Seconds a re-probe claimed at *claimed_at* may still probe: half the claim, less
    the time already spent since it was dated (its commit and scheduling)."""
    left = claimed_at + REPROBE_BACKOFF / 2 - datetime.now(UTC)
    return max(left.total_seconds(), 0.0)


# Review (ticket 39, a >2 min probe expires its claim) does not hold: `_reprobe` ends
# its probe within half of REPROBE_BACKOFF, and `result.ok` dates `last_probe_at` fresh
# (`CATALOG_FRESH`, 30 min) so reads skip the row and any second probe stands down
# under `skip_if_fresh`.
def _unclaimed(now: datetime) -> sa.ColumnElement[bool]:
    """The one backoff rule the read and the claim share: no re-probe claim on the row,
    or one at least REPROBE_BACKOFF old."""
    return sa.or_(
        ModelEndpoint.probe_requested_at.is_(None),
        ModelEndpoint.probe_requested_at <= now - REPROBE_BACKOFF,
    )


async def _release_claim(
    sessions: async_sessionmaker[AsyncSession],
    endpoint_id: UUID,
    claimed_at: datetime,
    *,
    user_id: str,
) -> None:
    """Free this re-probe's own claim so the next read may try again. A newer claim is
    left alone; while a write holds the endpoint, ours expires after REPROBE_BACKOFF."""
    async with sessions() as session:
        try:
            endpoint = await read_endpoint(
                session, endpoint_id=endpoint_id, user_id=user_id
            )
            await _lock(session, endpoint, wait=False)
        except (EndpointNotFound, ProbeSuperseded):
            return
        await session.execute(
            sa.update(ModelEndpoint)
            .where(
                ModelEndpoint.endpoint_id == endpoint_id,
                ModelEndpoint.probe_requested_at == claimed_at,
            )
            .values(probe_requested_at=None)
            .execution_options(synchronize_session=False)
        )
        await session.commit()


async def _leave_for_owner(
    sessions: async_sessionmaker[AsyncSession], endpoint_id: UUID, *, user_id: str
) -> None:
    """Store REPROBE_FAILED_REASON after an unexpected re-probe error, unless another
    write has settled the endpoint since."""
    async with sessions() as session:
        try:
            endpoint = await read_endpoint(
                session, endpoint_id=endpoint_id, user_id=user_id
            )
            await _lock(session, endpoint, wait=False)
        except (EndpointNotFound, ProbeSuperseded):
            return
        if _reprobe_candidate(endpoint, CATALOG_FRESH):
            endpoint.probe_reason = REPROBE_FAILED_REASON
            await session.commit()


def reprobe_candidate(endpoint: ModelEndpoint) -> bool:
    """A public endpoint `reprobe_stale_endpoints` would re-probe now, claims aside;
    a stored verdict asks its reader for that re-probe while the viewer holds one."""
    return endpoint.access is EndpointAccess.PUBLIC_URL and _reprobe_candidate(
        endpoint, CATALOG_FRESH
    )


def _reprobe_candidate(endpoint: ModelEndpoint, fresh: timedelta) -> bool:
    """The read's re-probe rule, checked again under the endpoint's lock: unrevoked,
    connected, no stored reason, and dated longer ago than `fresh`."""
    return (
        endpoint.revoked_at is None
        and endpoint.status is EndpointStatus.CONNECTED
        and endpoint.probe_reason is None
        and endpoint.last_probe_at is not None
        and datetime.now(UTC) - endpoint.last_probe_at > fresh
    )


async def _probe_at(
    base_url: str | None,
    access: EndpointAccess,
    secret_ref: str | None,
    store: SecretStore,
    resolver: Resolver | None,
    transport: EndpointTransport | None,
) -> tuple[ProbeTarget | CatalogUnavailableReason, ProbeResult]:
    """Resolve the destination and probe it; a timeout reads as PROVIDER_TIMEOUT."""
    try:
        target = await probe_target_for_url(
            base_url, access, secret_ref, store, resolver or Resolver()
        )
        if isinstance(target, CatalogUnavailableReason):
            return target, ProbeResult(None, (), False, target)
        return target, await probe_endpoint(target, transport)
    except TimeoutError:
        reason = CatalogUnavailableReason.PROVIDER_TIMEOUT
        return reason, ProbeResult(None, (), False, reason)


async def probe_now(
    endpoint: ModelEndpoint,
    settings: Settings,
    store: SecretStore,
    resolver: Resolver | None,
    transport: EndpointTransport | None,
) -> tuple[datetime, ProbeTarget | CatalogUnavailableReason, ProbeResult]:
    """Probe *endpoint*'s server now, as `refresh_endpoint`'s `prior_probe`, so a caller
    can bound the server's reads without cutting the gateway writes that follow."""
    probed_at = datetime.now(UTC)
    found = await _probe_at(
        base_url_for(endpoint, settings),
        endpoint.access,
        endpoint.upstream_key_secret_ref,
        store,
        resolver,
        transport,
    )
    return (probed_at, *found)


async def _invalidate_studio_lane_facts(
    session: AsyncSession, endpoint_id: UUID
) -> None:
    """Advance the fact fence without resetting the last-attempt cooldown."""
    await session.execute(
        sa.update(ModelEndpoint)
        .where(ModelEndpoint.endpoint_id == endpoint_id)
        .values(
            studio_loaded_facts_version=ModelEndpoint.studio_loaded_facts_version + 1,
        )
        .execution_options(synchronize_session=False)
    )


async def refresh_endpoint(
    session: AsyncSession,
    store: SecretStore,
    settings: Settings,
    proxy: LiteLlmProxyClient | None,
    endpoint: ModelEndpoint,
    *,
    transport: EndpointTransport | None = None,
    resolver: Resolver | None = None,
    expected_routing: tuple[str | None, str | None] | None = None,
    wait_for_lock: bool = True,
    skip_if_fresh: timedelta | None = None,
    reregister_unchanged: bool = True,
    prior_probe: tuple[datetime, ProbeTarget | CatalogUnavailableReason, ProbeResult]
    | None = None,
) -> tuple[ModelEndpoint, ProbeResult]:
    """Probe the server (unless `prior_probe` carries one made before the lock, with the
    time it began), upsert its models, and register them on the gateway."""
    await _lock(session, endpoint, wait=wait_for_lock)
    if skip_if_fresh is not None and not _reprobe_candidate(endpoint, skip_if_fresh):
        raise ProbeSuperseded("refreshed or edited by another request; read it later")
    if endpoint.revoked_at is not None:
        raise EndpointRefused("a revoked endpoint cannot be refreshed")
    # No date under the lock means the last probe or its registration never
    # completed (a route edit clears it), so every row is registered again.
    reregister_unchanged = reregister_unchanged or endpoint.last_probe_at is None
    if expected_routing is not None and routing_snapshot(endpoint) != expected_routing:
        raise EditSuperseded("a newer edit changed the routing; nothing to reprobe")
    run_before = endpoint.relay_run_id
    if prior_probe is not None:
        # The catalog is dated from what the server answered, not from the merge.
        now, target, result = prior_probe
        if endpoint.probed_at is not None and endpoint.probed_at > now:
            raise ProbeSuperseded("a newer probe committed while this one waited")
    else:
        now = datetime.now(UTC)
        target, result = await _probe_at(
            base_url_for(endpoint, settings),
            endpoint.access,
            endpoint.upstream_key_secret_ref,
            store,
            resolver,
            transport,
        )
    # The relay plugin owns a relay endpoint's connection state; a transition that
    # committed while the probe ran wins, and the row lock holds later ones to commit.
    # Review (2026-11-21), shown invalid: the lock does not hold binds through gateway
    # writes longer than before, since this refresh always rewrites `probed_at` and
    # flushes the row before `_register_models`; that UPDATE held the row to commit.
    settled = False
    if endpoint.access is EndpointAccess.RELAY:
        await session.refresh(
            endpoint,
            [
                "status",
                "server_kind",
                "confirmed_server_kind",
                "last_seen_at",
                "relay_lapsed_at",
                "relay_run_id",
                "probed_at",
            ],
            with_for_update=True,
        )
        was_connected = endpoint.status is EndpointStatus.CONNECTED
        settled = endpoint.last_seen_at is not None and endpoint.last_seen_at > now
        reconnected = endpoint.probed_at is not None and endpoint.probed_at > now
        if endpoint.relay_run_id != run_before or reconnected:
            # Another connector took over or rebound mid-probe; what we read was its
            # predecessor's catalog.
            result = ProbeResult(
                None, (), False, CatalogUnavailableReason.CONNECTOR_REPLACED
            )
    # `last_probe_at` dates the catalog: a failed probe observed nothing, so
    # the previous catalog leaves the run surface until a probe succeeds.
    endpoint.last_probe_at = now if result.ok else None
    # Never back past a reconnect that committed while this probe ran.
    if endpoint.probed_at is None or endpoint.probed_at < now:
        endpoint.probed_at = now
    endpoint.probe_reason = result.reason.value if result.reason else None
    if not result.ok:
        if not settled and (
            endpoint.access is EndpointAccess.PUBLIC_URL
            or endpoint.status is not EndpointStatus.PENDING
        ):
            endpoint.status = EndpointStatus.DISCONNECTED
            endpoint.relay_lapsed_at = None
        await session.flush()
        return endpoint, result

    if not settled:
        endpoint.status = EndpointStatus.CONNECTED
        endpoint.relay_lapsed_at = None
        endpoint.last_seen_at = now
    # A mark another server earned says nothing about this one's report; a generic read
    # is a detector's fallback, so only a positively identified kind can differ.
    identified = result.server_kind not in (None, ServerKind.OPENAI_COMPATIBLE)
    # Review (PR 2997), shown invalid: an older release's route edit between migrate and
    # deploy keeps the old build as every route edit before this column did, and no
    # stored fact tells those rows apart, so there is nothing to reconcile them by.
    kind_changed = (
        identified
        and endpoint.confirmed_server_kind is not None
        and result.server_kind != endpoint.confirmed_server_kind
    )
    if identified:
        endpoint.confirmed_server_kind = result.server_kind
    endpoint.server_kind = result.server_kind
    endpoint.anthropic_dialect = result.anthropic_dialect
    existing = {model.model_id: model for model in endpoint.models}
    seen: set[str] = set()
    # Queried before any new row is added, so autoflush never sees an unnamed row.
    taken = await _aliases_taken(session, endpoint.endpoint_id)
    held = await _aliases_held(
        session,
        {name for row in existing.values() for name in _deployment_names(row)},
    )
    renames: list[_Rename] = []
    upstream_key = target.api_key if isinstance(target, ProbeTarget) else None
    rows: list[EndpointModel] = []
    # Rows whose served facts or gateway state changed; the rest are already
    # registered and an on-read probe leaves the gateway alone (Codex, PR 419).
    changed_rows: list[EndpointModel] = []
    for probed in result.models:
        seen.add(probed.model_id)
        row = existing.get(probed.model_id)
        existed = row is not None
        if row is None:
            row = EndpointModel(
                endpoint_id=endpoint.endpoint_id,
                model_id=probed.model_id,
                display_name=probed.display_name,
                gateway_alias=gateway_alias(
                    endpoint.endpoint_id,
                    probed.model_id,
                    probed.quantization,
                    taken=taken,
                ),
                seen_at=now,
            )
            taken.add(row.gateway_alias)
            session.add(row)
            endpoint.models.append(row)
        supports_tools = (
            probed.supports_tools
            if probed.supports_tools is not None
            else row.supports_tools
        )
        supports_vision = (
            probed.supports_vision
            if probed.supports_vision is not None
            else row.supports_vision
        )
        supports_reasoning = (
            probed.supports_reasoning
            if probed.supports_reasoning is not None
            else row.supports_reasoning
        )
        context_length = (
            probed.context_length
            if probed.context_length is not None
            else row.context_length
        )
        loaded = probed.loaded if probed.loaded is not None else row.loaded
        # Studio states the style only for the loaded model: keep the last stated.
        reasoning_switch = (
            probed.reasoning_style or row.reasoning_style,
            probed.reasoning_always_on
            if probed.reasoning_always_on is not None
            else row.reasoning_always_on,
        )
        # Studio states tiers only for the loaded model: keep the last stated.
        efforts = (
            list(probed.efforts)
            if probed.efforts is not None
            else row.reasoning_efforts
        )
        default_effort = (
            probed.default_effort
            if probed.efforts is not None
            else row.default_reasoning_effort
        )
        quant_before = (row.effective_quantization, row.build_refused)
        # Another server never earned the old format or build, nor the mark.
        model_format = probed.model_format or (
            None if kind_changed else row.model_format
        )
        quantization = probed.quantization or (
            None if kind_changed else row.quantization
        )
        # A rejected build is unknown unless the owner declared over this very text;
        # a silent report leaves the mark, which another server kind never earned.
        stored = (row.quantization_unrecognized, row.rejected_quantization_digest)
        # A build only the `/props` folder names states nothing, so it clears nothing.
        folder_only = (
            probed.quantization_from_folder
            and not kind_changed
            and stored[1] is not None
        )
        if folder_only:
            quantization = row.quantization
        unrecognized, digest = rejection_state(
            None if folder_only else probed.quantization,
            probed.rejected_quantization_digest,
            stored=(False, None) if kind_changed else stored,
            declared=row.declared_quantization,
        )
        if probed.rejected_quantization_digest is not None:
            quantization = None
        if (
            existed
            and not probed.llama_cpp_enriched
            and probed.quantization is not None
            and row.quantization is not None
            and row.quantization.removeprefix("UD-") == probed.quantization
        ):
            # `/v1/models` reports the family (IQ1_M); `/props` supplies the
            # exact Unsloth dynamic build (UD-IQ1_M). Do not degrade it during
            # a transient `/props` outage, but accept a genuinely new family.
            quantization = row.quantization
        training_context_length = (
            probed.training_context_length or row.training_context_length
        )
        parameter_count = probed.parameter_count or row.parameter_count
        size_bytes = probed.size_bytes or row.size_bytes
        parallel_slots = (
            probed.parallel_slots
            if probed.parallel_slots is not None
            else row.parallel_slots
        )
        speculative_decoding = (
            probed.speculative_decoding
            if probed.speculative_decoding is not None
            else row.speculative_decoding
        )
        server_build = probed.server_build or row.server_build
        facts = (
            probed.display_name,
            supports_tools,
            supports_vision,
            supports_reasoning,
            efforts,
            default_effort,
            context_length,
            model_format,
            training_context_length,
            parameter_count,
            size_bytes,
            parallel_slots,
            speculative_decoding,
            server_build,
        )
        served_before = (
            row.display_name,
            row.supports_tools,
            row.supports_vision,
            row.supports_reasoning,
            row.reasoning_efforts,
            row.default_reasoning_effort,
            row.context_length,
            row.model_format,
            row.training_context_length,
            row.parameter_count,
            row.size_bytes,
            row.parallel_slots,
            row.speculative_decoding,
            row.server_build,
        )
        # A newly stated switch re-registers the entry with its explicit value; the
        # model serves as before, so it does not undo a judge certification.
        if (
            not existed
            or facts != served_before
            or quantization != row.quantization
            or reasoning_switch != (row.reasoning_style, row.reasoning_always_on)
            or row.disappeared_at is not None
            or row.gateway_detached_at is not None
        ):
            changed_rows.append(row)
        row.reasoning_style, row.reasoning_always_on = reasoning_switch
        row.display_name = probed.display_name
        row.supports_tools = supports_tools
        row.supports_vision = supports_vision
        row.supports_reasoning = supports_reasoning
        row.reasoning_efforts = efforts
        row.default_reasoning_effort = default_effort
        row.context_length = context_length
        row.loaded = loaded
        row.model_format = model_format
        row.quantization = quantization
        row.quantization_unrecognized = unrecognized
        row.rejected_quantization_digest = digest
        # A certificate proves this server's effective build and that it is not refused,
        # so a new identified kind or a change in either voids it; generic reads do not.
        if row.judge_certified_at is not None and (
            kind_changed
            or row.disappeared_at is not None
            or facts != served_before
            or (row.effective_quantization, row.build_refused) != quant_before
        ):
            row.judge_certified_at = None
            row.judge_certification_reason = "the served model changed; certify again"
        row.training_context_length = training_context_length
        row.parameter_count = parameter_count
        row.size_bytes = size_bytes
        row.parallel_slots = parallel_slots
        row.speculative_decoding = speculative_decoding
        row.server_build = server_build
        # Only the active model reports settings; they change speed or a run's
        # configuration, never what is served, so they sit outside `facts`.
        # Over budget, the stored settings are cleared and marked: None here also means
        # "not the active model", so it cannot say the settings grew past the budget.
        if probed.copied_over_budget:
            row.load_settings = {}
            row.copied_over_budget = True
        elif probed.load_settings is not None:
            row.load_settings = probed.load_settings
            row.copied_over_budget = False
        elif endpoint.server_kind is not ServerKind.UNSLOTH_STUDIO:
            # Only Studio reports settings, so for any other kind a probe within the
            # budget is the whole answer; an earlier kind's settings and mark clear.
            row.load_settings = {}
            row.copied_over_budget = False
        if existed:
            rename = _realias(
                row,
                taken,
                held,
                build_changed=row.effective_quantization != quant_before[0],
            )
            if rename is not None:
                renames.append(rename)
                if row not in changed_rows:
                    changed_rows.append(row)
        row.seen_at = now
        row.disappeared_at = None
        # Without a gateway there is no deployment to detach later.
        row.gateway_detached_at = None if proxy is not None else now
        rows.append(row)
    # Alias uniqueness is enforced here, before the gateway is written.
    await session.flush()
    refused: list[EndpointModel] = []
    unconfirmed: list[EndpointModel] = []
    if proxy is not None and isinstance(target, ProbeTarget):
        refused, unconfirmed = await _register_models(
            proxy,
            endpoint,
            target,
            upstream_key,
            rows if reregister_unchanged else changed_rows,
        )
        for row in unconfirmed:
            # The gateway may hold it: hidden, kept for the detach sweep and
            # revoke, and re-registered by the next probe if still advertised.
            row.disappeared_at = now
        for row in refused:
            # Registered deployments keep their rows (the caller commits);
            # a refused one is dropped if new, hidden if it existed.
            if row.model_id in existing:
                row.disappeared_at = now
            else:
                endpoint.models.remove(row)
        unregistered = {id(row) for row in refused + unconfirmed}
        for rename in renames:
            if id(rename.row) in unregistered:
                # The old names are still the registered ones; keep them.
                rename.row.gateway_alias = rename.alias
                rename.row.legacy_gateway_alias = rename.legacy
                continue
            kept = []
            for name in rename.retire:
                try:
                    await proxy.delete_model(name)
                except (LiteLlmProxyError, TimeoutError) as exc:
                    logger.warning("gateway kept renamed %s: %s", name, exc)
                    kept.append(name)
            await _track_kept(proxy, rename, kept)
    # Review (PR 1906), shown invalid: a re-probe runs this under `_reprobe_gate`,
    # taken before its session opens, so re-probes hold one connection per process.
    for model_id, row in existing.items():
        if model_id in seen:
            continue
        if kind_changed:
            # A model missing from this catalog loses its mark, build and certificate.
            row.quantization_unrecognized = False
            row.rejected_quantization_digest = None
            row.model_format = None
            row.quantization = None
            if row.judge_certified_at is not None:
                row.judge_certified_at = None
                row.judge_certification_reason = (
                    "the served model changed; certify again"
                )
        if row.disappeared_at is None:
            row.disappeared_at = now
        if row.gateway_detached_at is not None:
            continue
        # A failed delete leaves the row undetached; the next refresh or the
        # revoke retries it.
        try:
            await _detach(proxy, row, now)
        except (LiteLlmProxyError, EndpointRefused, TimeoutError) as exc:
            logger.warning(
                "gateway kept %s after it disappeared: %s", row.gateway_alias, exc
            )
    await _invalidate_studio_lane_facts(session, endpoint.endpoint_id)
    await session.flush()
    if (
        endpoint.access is EndpointAccess.RELAY
        and endpoint.revoked_at is None
        and not was_connected
        and endpoint.status is EndpointStatus.CONNECTED
    ):
        await notify_relay_lapses(session)
    if refused or unconfirmed:
        names = ", ".join(sorted(row.display_name for row in refused + unconfirmed))
        raise GatewayUnconfirmed(f"the gateway did not confirm {names}; refresh again")
    return endpoint, result


#: One gateway write at a time: each reloads the pod's whole router, and overlapping
#: reloads made LiteLLM report saved models as not live (2026-10-05).
_GATEWAY_CONCURRENCY = 1


async def _register_models(
    proxy: LiteLlmProxyClient,
    endpoint: ModelEndpoint,
    target: ProbeTarget,
    upstream_key: str | None,
    rows: list[EndpointModel],
) -> tuple[list[EndpointModel], list[EndpointModel]]:
    """Register every row, one at a time; returns the rows the gateway refused and
    the rows whose registration call timed out."""
    gate = asyncio.Semaphore(_GATEWAY_CONCURRENCY)

    async def one(row: EndpointModel) -> tuple[str, Exception] | None:
        """Register each of the row's names; the first that fails, with its error."""
        async with gate:
            for name in _deployment_names(row):
                try:
                    await proxy.add_model(
                        ModelRegistration(
                            alias=name,
                            upstream_model=f"openai/{row.model_id}",
                            api_base=f"{target.base_url}/v1",
                            api_key=SecretStr(upstream_key) if upstream_key else None,
                            user_id=endpoint.user_id,
                            endpoint_id=endpoint.endpoint_id,
                            sampling=row.run_sampling or {},
                            reasoning_style=row.reasoning_style,
                        )
                    )
                except (LiteLlmProxyError, TimeoutError) as exc:
                    return name, exc
        return None

    outcomes = await asyncio.gather(*(one(row) for row in rows), return_exceptions=True)
    refused: list[EndpointModel] = []
    unconfirmed: list[EndpointModel] = []
    for row, outcome in zip(rows, outcomes, strict=True):
        if isinstance(outcome, BaseException):
            raise outcome
        if outcome is None:
            continue
        name, error = outcome
        if isinstance(error, LiteLlmProxyError):
            reason = f": {error.detail}" if error.detail else ""
            logger.warning("gateway refused %s: %s%s", name, error, reason)
            refused.append(row)
        else:
            logger.warning("gateway did not answer for %s in time", name)
            unconfirmed.append(row)
    return refused, unconfirmed


async def certify_endpoint_judge(
    session: AsyncSession,
    proxy: LiteLlmProxyClient | None,
    endpoint: ModelEndpoint,
    *,
    gateway_alias_value: str,
    transport: JudgeTransport | None = None,
) -> tuple[EndpointModel, CertificationResult]:
    """Run the exact RewardKit-shaped call through the gateway; record it."""
    await _lock(session, endpoint)
    if endpoint.revoked_at is not None:
        raise EndpointRefused("a revoked endpoint cannot certify a judge")
    row = next(
        (
            model
            for model in endpoint.models
            if model.gateway_alias == gateway_alias_value
        ),
        None,
    )
    if row is None or row.disappeared_at is not None:
        raise EndpointNotFound(gateway_alias_value)
    if (unknown_build := model_reproducibility_refusal(row)) is not None:
        raise EndpointRefused(unknown_build)
    if proxy is None:
        raise EndpointRefused("the platform LiteLLM gateway is not configured")
    grant = await proxy.mint_scoped_key(
        alias=f"ge-certify-{row.gateway_alias}-{_secrets.token_hex(4)}",
        models=(row.gateway_alias,),
        max_budget_usd=_CERTIFY_BUDGET_USD,
        duration="10m",
        metadata={"user_id": endpoint.user_id, "purpose": "judge-certification"},
    )
    try:
        result = await certify_judge_model(
            gateway_base_url=proxy.base_url,
            gateway_key=grant.secret.get_secret_value(),
            alias=row.gateway_alias,
            transport=transport,
        )
    finally:
        with contextlib.suppress(LiteLlmProxyError):
            await proxy.revoke_virtual_key(grant.token_id)
    row.judge_certified_at = datetime.now(UTC) if result.passed else None
    row.judge_certification_reason = result.reason
    await _invalidate_studio_lane_facts(session, endpoint.endpoint_id)
    await session.flush()
    return row, result


#: Server kinds whose probe reports a lane count at all (415); every other
#: kind's `parallel_slots` is always None and never gates submission.
LANE_BEARING_SERVER_KINDS = (ServerKind.UNSLOTH_STUDIO, ServerKind.LLAMACPP)

#: A run records the settings it copies, so a model over the budget cannot launch.
OVER_COPIED_BUDGET_REFUSAL = (
    f"the model's settings pass the {MAX_COPIED_SETTINGS_BYTES:,}-byte copied budget; "
    "shorten the server's arguments, then refresh the endpoint"
)


@dataclass(frozen=True)
class SelfHostedAliasFacts:
    """What submission needs to know about one alias the caller named."""

    alias: str
    #: The model exactly as its server names it; a run's model name is built from it.
    model_id: str
    endpoint_id: UUID
    endpoint_label: str
    judge_certified: bool
    quantization: str | None
    requires_quantization: bool
    #: The endpoint's probed lane ceiling. Stale after an unload (carried
    #: forward by refresh_endpoint's merge), so callers gate on `loaded` too.
    parallel_slots: int | None
    #: Whether the probe currently reports this model resident (415): the
    #: reliable "is anything usable right now" signal, unlike parallel_slots.
    loaded: bool | None
    lane_bearing: bool
    #: 423: the worker's admission can load this alias itself, so an unloaded
    #: Studio target is queued rather than refused at submit.
    worker_loadable: bool = False
    #: The model's stated reasoning, frozen on the job route beside its quant.
    supports_reasoning: bool | None = None
    default_reasoning_effort: str | None = None
    #: What a run on the model uses (`EndpointModel.run_sampling`), frozen on the
    #: job route; an absent number is the server's default.
    sampling: SamplingValues | None = None
    #: The context window the server runs the model with, frozen on the job route.
    context_length: int | None = None
    #: What the model's last Studio load reported, frozen on the job route.
    load_settings: LoadSettingValues = field(default_factory=dict)
    #: Its copied facts passed the byte budget, so no route can record them.
    copied_over_budget: bool = False
    catalog_model: CatalogModel | None = None

    @property
    def has_lanes(self) -> bool:
        """Usable lane ceiling right now; False on a lane-bearing kind means
        the caller must load (or reload) before this alias can run."""
        return not self.lane_bearing or bool(self.loaded and self.parallel_slots)


def judge_admission_refusal(facts: SelfHostedAliasFacts) -> str | None:
    """Why a self-hosted judge may not grade, in the one order submission and route
    admission share; an unknown build first, as certifying one is refused."""
    if facts.requires_quantization:
        return (
            "self-hosted GGUF judge quantization is unknown; "
            "refresh the endpoint or declare it"
        )
    if not facts.judge_certified:
        return "self-hosted judge model is not certified; run certify-judge first"
    if facts.copied_over_budget:
        return OVER_COPIED_BUDGET_REFUSAL
    return None


def model_reproducibility_refusal(model: EndpointModel) -> str | None:
    """Require exact quantization for GGUF models before execution; a server-stated
    build the vocabulary rejected also binds a model not known to be another format."""
    fmt = gguf_format(model)
    if model.effective_quantization:
        return None
    if model.build_refused:
        return (
            "the server stated a GGUF build this platform does not recognize; "
            "declare the build it serves before running"
        )
    if fmt is True:
        return (
            "GGUF model quantization is unknown; refresh the endpoint or declare "
            "it before running"
        )
    return None


async def declare_model_quantization(
    session: AsyncSession,
    endpoint: ModelEndpoint,
    *,
    gateway_alias: str,
    value: str | None,
) -> EndpointModel:
    """Record the owner's quantization; one made after a rejected report is the
    override, and clearing it brings the mark back."""
    await _lock(session, endpoint)
    if endpoint.revoked_at is not None:
        raise EndpointRefused("endpoint is revoked")
    row = next(
        (
            model
            for model in endpoint.models
            if model.gateway_alias == gateway_alias and model.disappeared_at is None
        ),
        None,
    )
    if row is None:
        raise EndpointNotFound(gateway_alias)
    declared = None
    if value is not None:
        if gguf_format(row) is False:
            raise EndpointRefused(
                f"{row.model_id} is not a GGUF model; a GGUF quantization cannot "
                "be declared for it"
            )
        declared = parse_quantization(value)
        if declared is None:
            raise EndpointRefused(
                f"{value!r} is not a recognized GGUF quantization (for example "
                "UD-IQ1_M, Q4_K_M, BF16)"
            )
    before = row.effective_quantization
    row.declared_quantization = declared
    if declared is not None:
        # The owner's word after the server's report is a conscious override.
        row.quantization_unrecognized = False
    elif row.rejected_quantization_digest is not None:
        # Clearing the override puts the server's rejected report back in force.
        row.quantization_unrecognized = True
    if row.judge_certified_at is not None and row.effective_quantization != before:
        row.judge_certified_at = None
        row.judge_certification_reason = "the served model changed; certify again"
        await _invalidate_studio_lane_facts(session, endpoint.endpoint_id)
    await session.flush()
    return row


async def set_model_sampling(
    session: AsyncSession,
    store: SecretStore,
    settings: Settings,
    proxy: LiteLlmProxyClient | None,
    endpoint: ModelEndpoint,
    *,
    gateway_alias: str,
    sampling: SamplingValues,
    resolver: Resolver | None = None,
) -> EndpointModel:
    """Store the owner's validated sampling and register it on the deployment;
    an unconfirmed save keeps the old value and hides the model until a refresh."""
    await _lock(session, endpoint)
    await _hold_sampling(session, [endpoint.endpoint_id])
    if endpoint.revoked_at is not None:
        raise EndpointRefused("endpoint is revoked")
    row = next(
        (
            model
            for model in endpoint.models
            if model.gateway_alias == gateway_alias and model.disappeared_at is None
        ),
        None,
    )
    if row is None:
        raise EndpointNotFound(gateway_alias)
    chosen = sampling.get(REASONING)
    if chosen is not None and chosen not in row.reasoning_choices:
        raise EndpointRefused(
            f"{row.display_name} has no reasoning switch its server reports; "
            "reasoning cannot be set"
        )
    before = row.sampling
    proposed = effective_sampling(
        sampling,
        supports_reasoning=row.supports_reasoning,
        reasoning_style=row.reasoning_style,
        reasoning_always_on=row.reasoning_always_on,
    )
    if proposed == row.run_sampling:
        # Nothing a run would use changes: a repeated save never touches the gateway.
        return row
    running = await _unfinished_runs_on(session, row)
    if running:
        raise EndpointRefused(
            f"{running} unfinished run(s) on {row.display_name} froze its current "
            "sampling; wait for them to finish or cancel them first"
        )
    row.sampling = sampling or None
    if proxy is not None:
        try:
            await _register_sampling(
                proxy, store, settings, endpoint, row, resolver or Resolver()
            )
        except EndpointRefused:
            row.sampling = before
            raise
    if row.judge_certified_at is not None:
        row.judge_certified_at = None
        row.judge_certification_reason = "the served model changed; certify again"
        await _invalidate_studio_lane_facts(session, endpoint.endpoint_id)
    await session.flush()
    return row


async def _hold_sampling(
    session: AsyncSession, endpoint_ids: Iterable[UUID], *, shared: bool = False
) -> None:
    """Until this transaction ends, serialize a run's sampling snapshot with a change;
    a run takes it `shared`, so runs on two endpoints in any order cannot deadlock."""
    function = "pg_advisory_xact_lock_shared" if shared else "pg_advisory_xact_lock"
    for endpoint_id in sorted(set(endpoint_ids), key=str):
        await session.execute(
            sa.text(f"SELECT {function}(hashtext(:key))"),
            {"key": f"endpoint-sampling:{endpoint_id}"},
        )


async def _unfinished_runs_on(session: AsyncSession, row: EndpointModel) -> int:
    """How many jobs still queued or running use this model as agent, judge or team
    seat; a job using it twice is one."""
    return (
        await session.scalar(
            sa.select(sa.func.count(sa.distinct(JobSubmission.job_id)))
            .join(JOB_MODELS, sa.true())
            .where(
                JOB_MODELS.c.entry.in_(_deployment_names(row)),
                JobSubmission.status.in_((RunStatus.PENDING, RunStatus.RUNNING)),
            )
        )
        or 0
    )


async def _register_sampling(
    proxy: LiteLlmProxyClient,
    store: SecretStore,
    settings: Settings,
    endpoint: ModelEndpoint,
    row: EndpointModel,
    resolver: Resolver,
) -> None:
    """Re-register one row's deployment; when the gateway does not confirm it,
    hide the row and raise EndpointRefused."""
    target = await _probe_target(endpoint, store, settings, resolver)
    if not isinstance(target, ProbeTarget):
        raise EndpointRefused(
            f"{endpoint.label} cannot be reached to register sampling; "
            "refresh the endpoint"
        )
    refused, unconfirmed = await _register_models(
        proxy, endpoint, target, target.api_key, [row]
    )
    if refused or unconfirmed:
        # The gateway may hold the new values: hidden like an unconfirmed
        # refresh, so no run records the stored ones until a refresh re-registers.
        row.disappeared_at = datetime.now(UTC)
        raise EndpointRefused(
            f"the gateway did not confirm sampling for {row.display_name}; "
            "refresh the endpoint to restore the model"
        )


def _endpoint_model(
    alias: str, model: EndpointModel, endpoint: ModelEndpoint
) -> CatalogModel:
    """The selected deployment's listing for the picker and launch options."""
    return CatalogModel(
        provider=CredentialProvider.SELF_HOSTED.value,
        provider_model_id=alias,
        harbor_model_name=f"openai/{alias}",
        display_name=" · ".join(
            part
            for part in (
                model.display_name,
                model.effective_quantization,
                endpoint.label,
            )
            if part
        ),
        context_length=model.context_length,
        efforts=tuple(model.reasoning_efforts or ()),
        default_effort=(
            model.default_reasoning_effort
            if model.default_reasoning_effort in (model.reasoning_efforts or ())
            else None
        ),
        supported_parameters=tuple(
            name
            for name, flag in (
                ("tools", model.supports_tools),
                ("vision", model.supports_vision),
                ("reasoning", model.supports_reasoning),
            )
            if flag
        ),
    )


def _alias_facts(
    name: str, model: EndpointModel, endpoint: ModelEndpoint
) -> SelfHostedAliasFacts:
    """A route's copy of *model*. A row over the copied budget, stored before it or
    marked by a probe, copies no settings and cannot launch."""
    over = over_copied_budget(
        model.load_settings,
        model.reasoning_style,
        model.reasoning_efforts,
        model.default_reasoning_effort,
    )
    return SelfHostedAliasFacts(
        alias=name,
        model_id=model.model_id,
        endpoint_id=endpoint.endpoint_id,
        endpoint_label=endpoint.label,
        judge_certified=model.judge_certified_at is not None,
        quantization=model.effective_quantization,
        requires_quantization=model_reproducibility_refusal(model) is not None,
        supports_reasoning=model.supports_reasoning,
        default_reasoning_effort=None if over else model.default_reasoning_effort,
        sampling=model.run_sampling,
        context_length=model.context_length,
        load_settings={} if over else model.load_settings,
        copied_over_budget=over or model.copied_over_budget,
        catalog_model=None
        if over or model.copied_over_budget
        else _endpoint_model(name, model, endpoint),
        parallel_slots=model.parallel_slots,
        loaded=model.loaded,
        lane_bearing=endpoint.server_kind in LANE_BEARING_SERVER_KINDS,
        worker_loadable=endpoint.server_kind is ServerKind.UNSLOTH_STUDIO,
    )


async def owned_alias_facts(
    session: AsyncSession,
    *,
    user_id: str,
    aliases: Iterable[str],
    require_live: bool = True,
    hold_sampling: bool = False,
) -> dict[str, SelfHostedAliasFacts]:
    """Aliases among *aliases* the caller may run right now (connected, listed).
    `require_live=False` skips connection status and probe freshness for a caller
    that probes live itself; a revoked endpoint is never runnable."""
    wanted = sorted(set(aliases))
    if not wanted:
        return {}
    named = sa.or_(
        EndpointModel.gateway_alias.in_(wanted),
        EndpointModel.legacy_gateway_alias.in_(wanted),
    )
    if hold_sampling:
        # A caller about to freeze these facts on a job: no sampling change may
        # land between this read and the job's commit. Own endpoints only.
        await _hold_sampling(
            session,
            await session.scalars(
                sa.select(EndpointModel.endpoint_id)
                .join(
                    ModelEndpoint,
                    ModelEndpoint.endpoint_id == EndpointModel.endpoint_id,
                )
                .where(named, ModelEndpoint.user_id == user_id)
            ),
            shared=True,
        )
    query = (
        sa.select(EndpointModel, ModelEndpoint)
        .join(ModelEndpoint, ModelEndpoint.endpoint_id == EndpointModel.endpoint_id)
        .where(
            named,
            EndpointModel.disappeared_at.is_(None),
            ModelEndpoint.user_id == user_id,
            ModelEndpoint.revoked_at.is_(None),
        )
        # Rows this session already loaded are re-read, not served from memory.
        .execution_options(populate_existing=hold_sampling)
    )
    if require_live:
        query = query.where(ModelEndpoint.status == EndpointStatus.CONNECTED)
    rows = await session.execute(query)
    now = datetime.now(UTC)
    # Keyed by the name asked for: a frozen route may name a row's legacy alias.
    return {
        name: _alias_facts(name, model, endpoint)
        for model, endpoint in rows.all()
        if not require_live or endpoint_is_live(endpoint, now)
        for name in _deployment_names(model)
        if name in wanted
    }


#: A frozen value, as a route or a model row holds it.
type FrozenValue = float | int | str | tuple[str, ...] | None


@dataclass(frozen=True, slots=True)
class FrozenDifference:
    """One value a run froze for its model that differs from the model's value now."""

    field: str
    label: str
    frozen: FrozenValue
    current: FrozenValue
    #: False for a setting that changes speed only and splits no round.
    defines_round: bool = True


def frozen_differences(
    facts: SelfHostedAliasFacts,
    *,
    quantization: str | None,
    context_length: int | None,
    sampling: SamplingValues | None,
    load_settings: LoadSettingValues | None,
    parallel_slots: int | None,
    protocol: str,
) -> list[FrozenDifference]:
    """Every value a route froze for its model that differs from the model now, in
    reading order; a load setting the route does not hold was not set on that run."""
    build: tuple[tuple[str, str, FrozenValue, FrozenValue], ...] = (
        ("quantization", "Variant", quantization, facts.quantization),
        ("context_length", "Context length", context_length, facts.context_length),
    )
    found = [
        FrozenDifference(name, label, frozen, current)
        for name, label, frozen, current in build
        if frozen != current
    ]
    found += [
        FrozenDifference(row.name, row.label, frozen, current)
        for row, frozen, current in sampling_differences(
            sampling, carried_sampling(facts.sampling, protocol)
        )
    ]
    for setting in LOAD_SETTINGS:
        frozen = (load_settings or {}).get(setting.name)
        current = facts.load_settings.get(setting.name)
        if frozen != current:
            found.append(
                FrozenDifference(
                    setting.name, setting.label, frozen, current, setting.configuration
                )
            )
    if parallel_slots != facts.parallel_slots:
        found.append(
            FrozenDifference(
                "parallel_slots", "Lanes", parallel_slots, facts.parallel_slots, False
            )
        )
    return found


def _unchecked_endpoint_refusal(endpoint_label: str) -> str:
    """Refusal for a listed alias whose endpoint is disconnected or unchecked."""
    return (
        f"{endpoint_label} has not been checked recently or is disconnected; "
        "refresh the endpoint and try again"
    )


async def self_hosted_seat_refusal(
    session: AsyncSession,
    binding: Mapping[str, Any] | None,
    *,
    user_id: str,
    require_live: bool = True,
    hold_sampling: bool = False,
) -> str | None:
    """`self_hosted_route_refusal` for the self-hosted model a team seat's *binding*
    froze; None for any other seat."""
    frozen = (binding or {}).get("self_hosted")
    if binding is None or frozen is None:
        return None
    protocol = PINNED_HARNESS_PROVIDER_SUPPORT[binding["harness"]].gateway_protocol
    return await self_hosted_route_refusal(
        session,
        user_id=user_id,
        model=frozen["entry"],
        judge_model=None,
        model_quantization=frozen["quantization"],
        model_sampling=frozen["sampling"],
        model_context_length=frozen["context_length"],
        model_load_settings=load_settings_from(
            [frozen["load_settings"].get(setting.name) for setting in LOAD_SETTINGS]
        ),
        protocol=protocol.value,
        require_snapshot_match=True,
        require_live=require_live,
        hold_sampling=hold_sampling,
    )


async def self_hosted_route_refusal(
    session: AsyncSession,
    *,
    user_id: str,
    model: str,
    judge_model: str | None,
    model_quantization: str | None = None,
    judge_model_quantization: str | None = None,
    model_sampling: SamplingValues | None = None,
    judge_model_sampling: SamplingValues | None = None,
    model_context_length: int | None = None,
    judge_model_context_length: int | None = None,
    model_load_settings: LoadSettingValues | None = None,
    protocol: str = GatewayProtocol.OPENAI_COMPATIBLE.value,
    require_snapshot_match: bool = False,
    require_live: bool = True,
    hold_sampling: bool = False,
) -> str | None:
    """Why a frozen route's self-hosted aliases may not run now; None when they may.
    `model` is the route's gateway entry (`JobGatewayRoute.entry_model`)."""
    aliases = {
        alias for alias in (model, judge_model) if alias and is_self_hosted_alias(alias)
    }
    if not aliases:
        return None
    facts = await owned_alias_facts(
        session,
        user_id=user_id,
        aliases=aliases,
        require_live=require_live,
        hold_sampling=hold_sampling,
    )
    missing = {alias for alias in aliases if alias not in facts}
    unchecked = (
        await owned_alias_facts(
            session, user_id=user_id, aliases=missing, require_live=False
        )
        if require_live and missing
        else {}
    )
    if is_self_hosted_alias(model) and model not in facts:
        if model in unchecked:
            return _unchecked_endpoint_refusal(unchecked[model].endpoint_label)
        return (
            "self-hosted model is no longer served by one of your connected endpoints"
        )
    if is_self_hosted_alias(model) and facts[model].requires_quantization:
        return (
            "self-hosted GGUF model quantization is unknown; "
            "refresh the endpoint or declare it"
        )
    if is_self_hosted_alias(model) and facts[model].copied_over_budget:
        return OVER_COPIED_BUDGET_REFUSAL
    if (
        is_self_hosted_alias(model)
        and not facts[model].has_lanes
        and not facts[model].worker_loadable
    ):
        return f"load the model on {facts[model].endpoint_label} before launching"
    if judge_model and is_self_hosted_alias(judge_model):
        if judge_model in unchecked:
            return _unchecked_endpoint_refusal(unchecked[judge_model].endpoint_label)
        if judge_model not in facts:
            return (
                "self-hosted judge is no longer served by one of your connected "
                "endpoints"
            )
        if (refusal := judge_admission_refusal(facts[judge_model])) is not None:
            return refusal
        if not facts[judge_model].has_lanes and not facts[judge_model].worker_loadable:
            return (
                f"load the judge model on {facts[judge_model].endpoint_label} "
                "before launching"
            )
    if require_snapshot_match:
        # What the model's route froze against the model now, by field; the judge
        # alias has only a quantization and a sampling, compared below as before.
        drift = (
            {
                difference.field: difference
                for difference in frozen_differences(
                    facts[model],
                    quantization=model_quantization,
                    context_length=model_context_length,
                    sampling=model_sampling,
                    load_settings=model_load_settings,
                    parallel_slots=facts[model].parallel_slots,
                    protocol=protocol,
                )
                if difference.defines_round
            }
            if is_self_hosted_alias(model)
            else {}
        )
        judge_changed = bool(
            judge_model
            and is_self_hosted_alias(judge_model)
            and facts[judge_model].quantization != judge_model_quantization
        )
        for alias, expected, changed in (
            (model, model_quantization, "quantization" in drift),
            (judge_model, judge_model_quantization, judge_changed),
        ):
            # A snapshot frozen without a quantization has nothing to reproduce;
            # the first observed build is not drift (PR 479).
            if alias and changed and expected is not None:
                return (
                    f"self-hosted model {alias} quantization changed from "
                    f"{expected} to {facts[alias].quantization}; submit a new run"
                )
        # A context window frozen as unknown has nothing to reproduce, as with quant.
        for role, alias, expected_context in (
            ("model", model, model_context_length),
            ("judge", judge_model, judge_model_context_length),
        ):
            if (
                alias
                and is_self_hosted_alias(alias)
                and expected_context is not None
                and facts[alias].context_length != expected_context
            ):
                return (
                    f"self-hosted {role} {alias} context window changed from "
                    f"{expected_context} to {facts[alias].context_length}; "
                    "submit a new run"
                )
        # The deployment sends the model's sampling as it stands now, so a run
        # that froze other values (or none) would record what it did not use.
        if any(row.name in drift for row in SAMPLING_FIELDS):
            current = carried_sampling(facts[model].sampling, protocol)
            return (
                f"self-hosted model {model} sampling changed from "
                f"{describe_sampling(model_sampling)} to "
                f"{describe_sampling(current)}; submit a new run"
            )
        judge_now = judge_sampling(facts, judge_model)
        if (
            judge_model
            and is_self_hosted_alias(judge_model)
            and sampling_drifted(judge_model_sampling, judge_now)
        ):
            return (
                f"self-hosted judge {judge_model} sampling changed from "
                f"{describe_sampling(judge_model_sampling)} to "
                f"{describe_sampling(judge_now)}; submit a new run"
            )
        # The server holds the model's load settings as they stand now; a route that
        # recorded none ran with none, so one the model has since gained is a change.
        for setting in LOAD_SETTINGS:
            if setting.name in drift:
                ran_with = (model_load_settings or {}).get(setting.name)
                holds = facts[model].load_settings.get(setting.name)
                return (
                    f"self-hosted model {model}: {setting.label} changed from "
                    f"{describe_load_setting(ran_with)} to "
                    f"{describe_load_setting(holds)}; submit a new run"
                )
    return None


def judge_sampling(
    facts: Mapping[str, SelfHostedAliasFacts], judge_model: str | None
) -> SamplingValues | None:
    """The sampling a self-hosted judge's deployment sends on the grading calls,
    which go out on the OpenAI protocol; None for any other judge."""
    if judge_model is None or judge_model not in facts:
        return None
    return carried_sampling(
        facts[judge_model].sampling, GatewayProtocol.OPENAI_COMPATIBLE.value
    )


async def endpoint_catalog(
    session: AsyncSession,
    *,
    user_id: str,
    judge_only: bool = False,
    endpoints: Sequence[ModelEndpoint] | None = None,
) -> ModelCatalog:
    """The user's connected self-hosted models as one provider catalog, from
    *endpoints* when the caller has already listed them."""
    if endpoints is None:
        endpoints = await list_endpoints(session, user_id=user_id)
    models: list[CatalogModel] = []
    # The aggregate is only as fresh as the oldest probe that contributed.
    oldest: datetime | None = None
    now = datetime.now(UTC)
    for endpoint in endpoints:
        if not endpoint_is_live(endpoint, now):
            continue
        before = len(models)
        for model in endpoint.models:
            if model.disappeared_at is not None:
                continue
            if model_reproducibility_refusal(model) is not None:
                continue
            if judge_only and model.judge_certified_at is None:
                continue
            models.append(_endpoint_model(model.gateway_alias, model, endpoint))
        probed = endpoint.last_probe_at
        if len(models) > before and probed is not None:
            oldest = probed if oldest is None or probed < oldest else oldest
    if not models:
        return ModelCatalog(
            provider=CredentialProvider.SELF_HOSTED,
            credential_id=None,
            endpoint="self-hosted endpoints",
            freshness=CatalogFreshness.UNAVAILABLE,
            models=(),
            observed_at=None,
            fresh_until=None,
            stale_until=None,
            reason=CatalogUnavailableReason.PROVIDER_UNAVAILABLE,
        )
    observed = oldest or datetime.now(UTC)
    fresh = datetime.now(UTC) - observed <= CATALOG_FRESH
    return ModelCatalog(
        provider=CredentialProvider.SELF_HOSTED,
        credential_id=None,
        endpoint="self-hosted endpoints",
        freshness=CatalogFreshness.FRESH if fresh else CatalogFreshness.STALE,
        models=tuple(sorted(models, key=lambda model: model.provider_model_id)),
        observed_at=observed,
        fresh_until=observed + CATALOG_FRESH,
        stale_until=observed + CATALOG_STALE,
        provider_total=len(models),
    )
