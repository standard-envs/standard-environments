"""Self-hosted endpoints: register, probe, expose, revoke -- the one writer
of secret refs, relay slots, and gateway deployments (ticket 144)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import secrets as _secrets
import socket
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit
from uuid import UUID

import sqlalchemy as sa
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from ge_api.db.tables import EndpointModel, ModelEndpoint
from ge_api.services.credentials import lock_secret_registry
from ge_api.services.relay_slots import RelayExhausted, allocate_slot, release_slot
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
from ge_core.models.credential import CredentialProvider
from ge_core.models.model_shapes import is_self_hosted_alias
from ge_core.models.self_hosted import (
    EndpointAccess,
    EndpointStatus,
    PortRange,
    address_is_public,
    gateway_alias,
    validate_public_base_url,
)
from ge_core.ports.model_gateway import (
    CatalogFreshness,
    CatalogModel,
    CatalogUnavailableReason,
    ModelCatalog,
)
from ge_core.ports.secrets import SecretNotFound, SecretStore
from ge_core.relay.connector_config import ConnectorTarget, render_frpc_toml
from ge_core.scrubber import require_credential_shape

logger = logging.getLogger(__name__)

__all__ = [
    "ConnectorBundle",
    "EndpointForbidden",
    "EndpointNotFound",
    "EndpointRefused",
    "SelfHostedAliasFacts",
    "certify_endpoint_judge",
    "create_endpoint",
    "effective_status",
    "endpoint_catalog",
    "list_endpoints",
    "owned_alias_facts",
    "read_endpoint",
    "refresh_endpoint",
    "revoke_endpoint",
    "self_hosted_route_refusal",
]

#: How long a probe result is considered fresh for the run surface.
CATALOG_FRESH = timedelta(minutes=30)
CATALOG_STALE = timedelta(hours=24)
#: A relay connector heartbeats every 30s (frpc default); three misses is gone.
RELAY_LIVE = timedelta(minutes=3)
#: Live (unrevoked) endpoints one user may hold; the list route is unpaged.
MAX_LIVE_ENDPOINTS = 16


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
    if endpoint.last_probe_at is None:
        return False
    if endpoint.access is EndpointAccess.RELAY:
        return now - endpoint.last_probe_at <= CATALOG_STALE
    return now - endpoint.last_probe_at <= CATALOG_FRESH


_CERTIFY_BUDGET_USD = 0.01


class EndpointNotFound(Exception):
    pass


class EndpointForbidden(Exception):
    """Owned by somebody else; admin is not an exception (settings router rule)."""


class EndpointRefused(ValueError):
    """The request cannot be honoured as stated; the message names why."""


class ConnectorBundle:
    """What the user takes away exactly once: the rendered ``frpc.toml``."""

    def __init__(
        self, *, frpc_toml: str, relay_host: str, relay_port: int, assigned_port: int
    ) -> None:
        self.frpc_toml = frpc_toml
        self.relay_host = relay_host
        self.relay_port = relay_port
        self.assigned_port = assigned_port


def _port_range(settings: Settings) -> PortRange:
    return PortRange.parse(settings.relay.port_range)


async def create_endpoint(
    session: AsyncSession,
    store: SecretStore,
    settings: Settings,
    *,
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
    bundle: ConnectorBundle | None = None
    await session.execute(
        sa.text("SELECT pg_advisory_xact_lock(hashtext(:owner))"),
        {"owner": f"endpoints:{endpoint.user_id}"},
    )
    live = await session.scalar(
        sa.select(sa.func.count())
        .select_from(ModelEndpoint)
        .where(
            ModelEndpoint.user_id == endpoint.user_id,
            ModelEndpoint.revoked_at.is_(None),
        )
    )
    if (live or 0) >= MAX_LIVE_ENDPOINTS:
        raise EndpointRefused(
            f"at most {MAX_LIVE_ENDPOINTS} live endpoints per user; revoke one first"
        )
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
        await proxy.delete_model(row.gateway_alias)
    elif row.gateway_detached_at is None:
        raise EndpointRefused(
            "the platform gateway is not configured; its deployments cannot be "
            "removed yet"
        )
    if row.disappeared_at is None:
        row.disappeared_at = now
    row.gateway_detached_at = now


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
        _scoped(user_id).where(
            ModelEndpoint.revoked_at.is_not(None),
            sa.or_(
                ModelEndpoint.connector_secret_ref.is_not(None),
                ModelEndpoint.upstream_key_secret_ref.is_not(None),
            ),
        )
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


async def revoke_endpoint(
    session: AsyncSession,
    store: SecretStore,
    proxy: LiteLlmProxyClient | None,
    endpoint: ModelEndpoint,
) -> ModelEndpoint:
    """Release the port, destroy the material, drop the gateway deployments."""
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
        except LiteLlmProxyError as exc:
            # Detached ones are already marked (the caller commits); the port
            # stays held until a retry clears the rest.
            await session.flush()
            raise EndpointRefused(
                "the gateway kept a deployment; revocation not applied, retry"
            ) from exc
    await release_slot(session, endpoint_id=endpoint.endpoint_id)
    # Secret material is destroyed by the caller after the row commits, so a
    # failed commit never leaves a live endpoint without its connector.
    endpoint.status = EndpointStatus.REVOKED
    endpoint.revoked_at = datetime.now(UTC)
    await session.flush()
    await session.refresh(endpoint, ["slot", "models"])
    return endpoint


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
    base_url = base_url_for(endpoint, settings)
    if base_url is None:
        return CatalogUnavailableReason.PROVIDER_UNAVAILABLE
    host = urlsplit(base_url).hostname or ""
    try:
        addresses = await resolver.resolve(host)
    except OSError:
        return CatalogUnavailableReason.PROVIDER_UNAVAILABLE
    if not addresses:
        return CatalogUnavailableReason.PROVIDER_UNAVAILABLE
    if endpoint.access is EndpointAccess.PUBLIC_URL and not all(
        address_is_public(address) for address in addresses
    ):
        # A public hostname resolving to a private address is the SSRF case
        # the URL policy exists for; refuse rather than fetch (ADR-0006).
        return CatalogUnavailableReason.PROVIDER_UNAVAILABLE
    api_key: str | None = None
    if endpoint.upstream_key_secret_ref is not None:
        try:
            api_key = await store.get(endpoint.upstream_key_secret_ref)
        except SecretNotFound:
            return CatalogUnavailableReason.CREDENTIAL_UNUSABLE
    return ProbeTarget(base_url=base_url, resolved_ip=addresses[0], api_key=api_key)


async def _lock(session: AsyncSession, endpoint: ModelEndpoint) -> None:
    """Serialize gateway work per endpoint without locking the row, so relay
    heartbeats keep committing; re-read the state under the lock."""
    await session.execute(
        sa.text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
        {"key": f"endpoint:{endpoint.endpoint_id}"},
    )
    await session.refresh(
        endpoint, ["status", "revoked_at", "last_seen_at", "slot", "models"]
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
) -> tuple[ModelEndpoint, ProbeResult]:
    """Probe the server, upsert its models, and register them on the gateway."""
    await _lock(session, endpoint)
    if endpoint.revoked_at is not None:
        raise EndpointRefused("a revoked endpoint cannot be refreshed")
    now = datetime.now(UTC)
    target = await _probe_target(endpoint, store, settings, resolver or Resolver())
    if isinstance(target, CatalogUnavailableReason):
        result = ProbeResult(None, (), False, target)
    else:
        result = await probe_endpoint(target, transport)
    # `last_probe_at` dates the catalog: a failed probe observed nothing, so
    # the previous catalog leaves the run surface until a probe succeeds.
    endpoint.last_probe_at = now if result.ok else None
    # The relay plugin owns a relay endpoint's connection state; a transition
    # that committed while the probe ran is newer than the probe and wins.
    settled = False
    if endpoint.access is EndpointAccess.RELAY:
        await session.refresh(endpoint, ["status", "last_seen_at"])
        settled = endpoint.last_seen_at is not None and endpoint.last_seen_at > now
    if not result.ok:
        if not settled and (
            endpoint.access is EndpointAccess.PUBLIC_URL
            or endpoint.status is not EndpointStatus.PENDING
        ):
            endpoint.status = EndpointStatus.DISCONNECTED
        await session.flush()
        return endpoint, result

    if not settled:
        endpoint.status = EndpointStatus.CONNECTED
        endpoint.last_seen_at = now
    endpoint.server_kind = result.server_kind
    endpoint.anthropic_dialect = result.anthropic_dialect
    existing = {model.model_id: model for model in endpoint.models}
    seen: set[str] = set()
    upstream_key = target.api_key if isinstance(target, ProbeTarget) else None
    for probed in result.models:
        seen.add(probed.model_id)
        row = existing.get(probed.model_id)
        if row is None:
            row = EndpointModel(
                endpoint_id=endpoint.endpoint_id,
                model_id=probed.model_id,
                display_name=probed.display_name,
                gateway_alias=gateway_alias(endpoint.endpoint_id, probed.model_id),
                seen_at=now,
            )
            session.add(row)
            endpoint.models.append(row)
        facts = (
            probed.display_name,
            probed.supports_tools,
            probed.supports_vision,
            probed.supports_reasoning,
            probed.context_length,
        )
        served_before = (
            row.display_name,
            row.supports_tools,
            row.supports_vision,
            row.supports_reasoning,
            row.context_length,
        )
        if row.judge_certified_at is not None and (
            row.disappeared_at is not None or facts != served_before
        ):
            row.judge_certified_at = None
            row.judge_certification_reason = "the served model changed; certify again"
        row.display_name = probed.display_name
        row.supports_tools = probed.supports_tools
        row.supports_vision = probed.supports_vision
        row.supports_reasoning = probed.supports_reasoning
        row.context_length = probed.context_length
        row.loaded = probed.loaded
        row.seen_at = now
        row.disappeared_at = None
        # Without a gateway there is no deployment to detach later.
        row.gateway_detached_at = None if proxy is not None else now
        if proxy is not None and isinstance(target, ProbeTarget):
            try:
                await proxy.add_model(
                    ModelRegistration(
                        alias=row.gateway_alias,
                        upstream_model=f"openai/{probed.model_id}",
                        api_base=f"{target.base_url}/v1",
                        api_key=SecretStr(upstream_key) if upstream_key else None,
                        user_id=endpoint.user_id,
                        endpoint_id=endpoint.endpoint_id,
                    )
                )
            except LiteLlmProxyError as exc:
                # Registered deployments keep their rows (the caller commits);
                # the refused one is dropped if new, hidden if it existed.
                if probed.model_id in existing:
                    row.disappeared_at = now
                else:
                    endpoint.models.remove(row)
                await session.flush()
                raise EndpointRefused(
                    f"the gateway refused {row.gateway_alias}; refresh again"
                ) from exc
    for model_id, row in existing.items():
        if model_id in seen or row.gateway_detached_at is not None:
            continue
        if row.disappeared_at is None:
            row.disappeared_at = now
        # A failed delete leaves the row undetached; the next refresh or the
        # revoke retries it.
        with contextlib.suppress(LiteLlmProxyError, EndpointRefused):
            await _detach(proxy, row, now)
    await session.flush()
    return endpoint, result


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
    await session.flush()
    return row, result


@dataclass(frozen=True)
class SelfHostedAliasFacts:
    """What submission needs to know about one alias the caller named."""

    alias: str
    endpoint_id: UUID
    judge_certified: bool


async def owned_alias_facts(
    session: AsyncSession, *, user_id: str, aliases: Iterable[str]
) -> dict[str, SelfHostedAliasFacts]:
    """Aliases among *aliases* the caller may run right now (connected, listed)."""
    wanted = sorted(set(aliases))
    if not wanted:
        return {}
    rows = await session.execute(
        sa.select(EndpointModel, ModelEndpoint)
        .join(ModelEndpoint, ModelEndpoint.endpoint_id == EndpointModel.endpoint_id)
        .where(
            EndpointModel.gateway_alias.in_(wanted),
            EndpointModel.disappeared_at.is_(None),
            ModelEndpoint.user_id == user_id,
            ModelEndpoint.revoked_at.is_(None),
            ModelEndpoint.status == EndpointStatus.CONNECTED,
        )
    )
    now = datetime.now(UTC)
    return {
        model.gateway_alias: SelfHostedAliasFacts(
            alias=model.gateway_alias,
            endpoint_id=endpoint.endpoint_id,
            judge_certified=model.judge_certified_at is not None,
        )
        for model, endpoint in rows.all()
        if endpoint_is_live(endpoint, now)
    }


async def self_hosted_route_refusal(
    session: AsyncSession, *, user_id: str, model: str, judge_model: str | None
) -> str | None:
    """Why a frozen route's self-hosted aliases may not run now; None when they may."""
    aliases = {
        alias for alias in (model, judge_model) if alias and is_self_hosted_alias(alias)
    }
    if not aliases:
        return None
    facts = await owned_alias_facts(session, user_id=user_id, aliases=aliases)
    if is_self_hosted_alias(model) and model not in facts:
        return (
            "self-hosted model is no longer served by one of your connected endpoints"
        )
    if judge_model and is_self_hosted_alias(judge_model):
        if judge_model not in facts:
            return (
                "self-hosted judge is no longer served by one of your connected "
                "endpoints"
            )
        if not facts[judge_model].judge_certified:
            return (
                "self-hosted judge model is no longer certified; "
                "run certify-judge first"
            )
    return None


async def endpoint_catalog(
    session: AsyncSession, *, user_id: str, judge_only: bool = False
) -> ModelCatalog:
    """The user's connected self-hosted models as one provider catalog."""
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
            if judge_only and model.judge_certified_at is None:
                continue
            models.append(
                CatalogModel(
                    provider_model_id=model.gateway_alias,
                    harbor_model_name=f"openai/{model.gateway_alias}",
                    display_name=f"{model.display_name} · {endpoint.label}",
                    context_length=model.context_length,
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
            )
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
