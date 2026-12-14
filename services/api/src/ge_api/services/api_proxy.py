"""CLI proxy discovery and credential-scoped gateway destinations."""

import json
import re
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from pydantic import SecretStr

from ge_api.db.tables import UserCredential
from ge_api.services.tailnets import peer_socket
from ge_cli_core.models.credential import CredentialKind, CredentialProvider
from ge_cli_core.models.model_providers import (
    CODEX_EFFORT_ORDER,
    MODEL_PROVIDERS,
    PROXY_PROVIDERS,
    ModelProvider,
    litellm_byok_provider,
)
from ge_cli_core.models.provider_upstreams import provider_upstream
from ge_core import config
from ge_core.adapters.direct_openrouter_gateway import SystemResolver
from ge_core.adapters.litellm_proxy import BYOK_MODEL_NAME_LENGTH, proxy_egress_base
from ge_core.adapters.self_hosted_probe import (
    MAX_ENDPOINT_MODELS,
    HttpResponse,
    HttpxEndpointTransport,
)
from ge_core.adapters.self_hosted_probe import (
    _Failure as EndpointFailure,
)
from ge_core.cli_listing import codex_reasoning, model_from_json, model_to_json
from ge_core.models.credential import CredentialShapeRejected
from ge_core.models.self_hosted import address_is_public
from ge_core.pinned_clis import pinned_cli
from ge_core.ports.gateway_route import (
    GatewayChannel,
    GatewayProtocol,
    gateway_protocol_definition,
)
from ge_core.ports.model_gateway import CatalogFreshness, CatalogModel, ModelCatalog


def gateway_provider(credential: UserCredential) -> ModelProvider | None:
    """Resolve a proxy independently of direct vendor key support."""
    if credential.kind is CredentialKind.API_PROXY:
        return MODEL_PROVIDERS[PROXY_PROVIDERS[credential.provider][0]]
    return litellm_byok_provider(credential.provider)


def proxy_protocol(provider: CredentialProvider) -> GatewayProtocol:
    """Use the provider's wire protocol, defaulting to the proxy's OpenAI surface."""
    upstream = provider_upstream(provider)
    return upstream.client_protocol if upstream else GatewayProtocol.OPENAI_COMPATIBLE


def proxy_channel(provider: CredentialProvider) -> GatewayChannel:
    """Use the same protocol for a named SE key and a scoped run key."""
    return gateway_protocol_definition(proxy_protocol(provider))


def upstream_name(row: ModelProvider, credential: UserCredential, model: str) -> str:
    """Name the selected model on the upstream protocol."""
    if credential.kind is CredentialKind.API_PROXY:
        return f"{proxy_channel(credential.provider).harbor_provider}/{model}"
    assert row.upstream is not None
    return f"{row.upstream.litellm_provider}/{model}"


async def public_address(url: str) -> str:
    """Use only publicly routable answers, including on worker activation."""
    try:
        addresses = await SystemResolver().resolve(urlsplit(url).hostname or "")
    except (OSError, UnicodeError):
        addresses = ()
    if not addresses or not all(address_is_public(ip) for ip in addresses):
        raise CredentialShapeRejected("The API proxy must resolve to a public address")
    return addresses[0]


def store_proxy_catalog(credential: UserCredential, listing: ModelCatalog) -> None:
    """Save only the public fields used by the picker and admission."""
    credential.proxy_models = [model.provider_model_id for model in listing.models]
    credential.proxy_capabilities = {
        model.provider_model_id: model_to_json(model) for model in listing.models
    }
    credential.proxy_listed_at = listing.observed_at


def proxy_catalog(credential: UserCredential) -> ModelCatalog:
    """Rebuild the model list for this credential alone."""
    return make_catalog(
        credential.provider,
        credential.proxy_url or "",
        credential.proxy_models or [],
        credential.proxy_listed_at,
        credential,
        capabilities={
            name: model_from_json(record)
            for name, record in (
                getattr(credential, "proxy_capabilities", None) or {}
            ).items()
        },
    )


def _proxy_efforts(row: ModelProvider, name: str) -> tuple[str, ...]:
    """Use the matching CLI tiers for ID-only listings."""
    levels = row.efforts_for_slug(name)
    if not levels and row.effort_for_slug is None:
        levels = next(
            (
                cli.effort_values
                for cli in MODEL_PROVIDERS.values()
                if cli.harness
                and cli.credential_provider is row.credential_provider
                and cli.effort_values
            ),
            frozenset(),
        )
    ordered = ("none", "minimal", *CODEX_EFFORT_ORDER)
    return tuple(level for level in ordered if level in levels) + tuple(
        sorted(levels.difference(ordered))
    )


def _cli_model(name: str) -> bool:
    """Shared proxy lists also contain media generation endpoints."""
    return not name.startswith(
        ("gpt-image-", "gpt-audio", "gpt-realtime", "grok-imagine-")
    )


def make_catalog(
    provider: CredentialProvider,
    url: str,
    names: list[str],
    observed: datetime | None,
    credential: UserCredential | None = None,
    *,
    capabilities: dict[str, CatalogModel] | None = None,
) -> ModelCatalog:
    """Keep the selected provider's canonical identity across CLI and gateway."""
    row = MODEL_PROVIDERS[PROXY_PROVIDERS[provider][0]]
    models = tuple(
        (capabilities or {}).get(name)
        or CatalogModel(
            provider_model_id=name,
            harbor_model_name=row.harbor_model_name(name),
            display_name=name,
            provider=provider.value,
            efforts=efforts,
            supported_parameters=("reasoning_effort",) if efforts else (),
        )
        for name in names
        if _cli_model(name)
        for efforts in (_proxy_efforts(row, name),)
    )
    return ModelCatalog(
        provider=provider,
        credential_id=credential.credential_id if credential else None,
        endpoint=url + "/v1/models",
        freshness=CatalogFreshness.FRESH,
        models=models,
        observed_at=observed,
        fresh_until=None,
        stale_until=None,
        provider_total=len(models),
    )


def _listed_model(
    provider: CredentialProvider, name: str, item: dict[str, Any]
) -> CatalogModel:
    """Use the proxy's visible tiers without storing upstream prompts or labels."""
    row = MODEL_PROVIDERS[PROXY_PROVIDERS[provider][0]]
    context = item.get("context_window")
    inputs = item.get("input_modalities")
    levels = frozenset(
        level for cli in MODEL_PROVIDERS.values() for level in cli.effort_values
    )
    efforts, default = codex_reasoning(item, levels)
    return CatalogModel(
        provider_model_id=name,
        harbor_model_name=row.harbor_model_name(name),
        display_name=name,
        provider=provider.value,
        efforts=efforts,
        default_effort=default,
        context_length=context if type(context) is int and context > 0 else None,
        input_modalities=tuple(
            m for m in ("text", "image") if isinstance(inputs, list) and m in inputs
        ),
        output_modalities=("text",),
        supported_parameters=("reasoning_effort",) if efforts else (),
    )


async def discover_proxy(
    provider: CredentialProvider,
    url: str,
    secret: str,
    *,
    tailnet_id: UUID | None = None,
    auth_key: SecretStr | None = None,
) -> ModelCatalog:
    """Read only the model list, without redirects or upstream error text."""
    if not secret.isascii() or any(
        ch.isspace() or not ch.isprintable() for ch in secret
    ):
        raise CredentialShapeRejected("Enter the proxy client key without whitespace")
    if secret in url:
        raise CredentialShapeRejected("Keep the proxy client key out of its public URL")
    host = urlsplit(url).hostname or ""
    headers = {"Authorization": f"Bearer {secret}", "Accept": "application/json"}
    if provider is CredentialProvider.ANTHROPIC:
        headers.update({"x-api-key": secret, "anthropic-version": "2023-06-01"})
    endpoint = url + "/v1/models"
    cli = pinned_cli("codex")

    async def read(transport: HttpxEndpointTransport, address: str) -> HttpResponse:
        """Retry plain discovery only for unsupported queries."""

        async def fetch(target: str) -> HttpResponse:
            """Dial the same checked address for both listing formats."""
            return await transport.request(
                "GET",
                target,
                headers=headers,
                resolved_ip=address,
                server_hostname=host,
            )

        if cli:
            response = await fetch(f"{endpoint}?client_version={cli.version}")
            if response.status_code not in (400, 422):
                return response
        return await fetch(endpoint)

    capabilities: dict[str, CatalogModel] = {}
    try:
        if tailnet_id is not None:
            if not auth_key:
                raise CredentialShapeRejected("The linked Tailscale key is unavailable")
            async with peer_socket(tailnet_id, auth_key, url) as socket:
                response = await read(HttpxEndpointTransport(uds=socket), host)
        else:
            response = await read(HttpxEndpointTransport(), await public_address(url))
        if response.status_code in (401, 403):
            raise CredentialShapeRejected("The API proxy rejected the client key")
        if response.status_code != 200:
            raise CredentialShapeRejected("The API proxy could not list models")
        payload = json.loads(response.body)
        rich = (
            isinstance(payload, dict) and "data" not in payload and "models" in payload
        )
        data = payload["models" if rich else "data"]
        if not isinstance(data, list):
            raise TypeError
    except (
        httpx.HTTPError,
        httpx.InvalidURL,
        EndpointFailure,
        OSError,
        KeyError,
        TypeError,
        json.JSONDecodeError,
        UnicodeError,
    ):
        raise CredentialShapeRejected(
            "Could not read the API proxy model list"
        ) from None
    families = PROXY_PROVIDERS[provider][1]
    # 2026-12-12: 26,886 IDs fit the response budget. Reuse the endpoint
    # catalog budget and only keep names the gateway can register.
    prefix = proxy_channel(provider).harbor_provider
    matched: set[str] = set()
    for item in data:
        if (
            isinstance(item, dict)
            and (not rich or item.get("visibility") == "list")
            and isinstance(name := item.get("slug" if rich else "id"), str)
            and name.startswith(families)
            and _cli_model(name)
            and len(f"{prefix}/{name}") <= BYOK_MODEL_NAME_LENGTH
            and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:-]*", name)
            and secret not in name
        ):
            matched.add(name)
            if rich:
                capabilities[name] = _listed_model(provider, name, item)
            if len(matched) == MAX_ENDPOINT_MODELS:
                break
    names = sorted(matched)
    if not names:
        raise CredentialShapeRejected(
            "The API proxy listed no models for this provider"
        )
    return make_catalog(
        provider, url, names, datetime.now(UTC), capabilities=capabilities
    )


async def gateway_base(
    credential: UserCredential, endpoint: str | None, key: SecretStr
) -> str:
    """Use the admitted destination only while it matches the vault row."""
    if credential.kind is CredentialKind.API_PROXY:
        if not credential.proxy_url or endpoint != credential.proxy_url + "/v1/models":
            raise CredentialShapeRejected("The API proxy destination changed")
        token = config.get_settings().meter.gateway_hook_token
        if not token:
            raise CredentialShapeRejected(
                "The gateway proxy signing token is unavailable"
            )
        address = (
            f"tailnet:{credential.credential_id}:{credential.tailnet_id}"
            if credential.tailnet_id
            else await public_address(credential.proxy_url)
        )
        base = proxy_egress_base(credential.proxy_url, address, key, token)
        return proxy_channel(credential.provider).endpoint(base)
    row = litellm_byok_provider(credential.provider)
    if row is None or row.upstream is None:
        raise CredentialShapeRejected("No API key upstream for this provider")
    return row.upstream.api_base
