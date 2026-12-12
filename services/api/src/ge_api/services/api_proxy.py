"""CLI proxy discovery and credential-scoped gateway destinations."""

import json
import re
from datetime import UTC, datetime
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from pydantic import SecretStr

from ge_api.db.tables import UserCredential
from ge_api.services.tailnets import peer_socket
from ge_cli_core.models.credential import CredentialKind, CredentialProvider
from ge_cli_core.models.model_providers import (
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
    HttpxEndpointTransport,
)
from ge_core.adapters.self_hosted_probe import (
    _Failure as EndpointFailure,
)
from ge_core.models.credential import CredentialShapeRejected
from ge_core.models.self_hosted import address_is_public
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


def proxy_channel(provider: CredentialProvider) -> GatewayChannel:
    """Use the provider's wire protocol, defaulting to the proxy's OpenAI surface."""
    upstream = provider_upstream(provider)
    return gateway_protocol_definition(
        upstream.client_protocol if upstream else GatewayProtocol.OPENAI_COMPATIBLE
    )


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


def proxy_catalog(credential: UserCredential) -> ModelCatalog:
    """Rebuild the model list for this credential alone."""
    return make_catalog(
        credential.provider,
        credential.proxy_url or "",
        credential.proxy_models or [],
        credential.proxy_listed_at,
        credential,
    )


def make_catalog(
    provider: CredentialProvider,
    url: str,
    names: list[str],
    observed: datetime | None,
    credential: UserCredential | None = None,
) -> ModelCatalog:
    """Keep the selected provider's canonical identity across CLI and gateway."""
    row = MODEL_PROVIDERS[PROXY_PROVIDERS[provider][0]]
    models = tuple(
        CatalogModel(
            provider_model_id=name,
            harbor_model_name=row.harbor_model_name(name),
            display_name=name,
            provider=provider.value,
            efforts=tuple(sorted(row.efforts_for_slug(name))),
        )
        for name in names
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
    try:
        if tailnet_id is not None:
            if not auth_key:
                raise CredentialShapeRejected("The linked Tailscale key is unavailable")
            async with peer_socket(tailnet_id, auth_key, url) as socket:
                response = await HttpxEndpointTransport(uds=socket).request(
                    "GET",
                    url + "/v1/models",
                    headers=headers,
                    resolved_ip=host,
                    server_hostname=host,
                )
        else:
            response = await HttpxEndpointTransport().request(
                "GET",
                url + "/v1/models",
                headers=headers,
                resolved_ip=await public_address(url),
                server_hostname=host,
            )
        if response.status_code in (401, 403):
            raise CredentialShapeRejected("The API proxy rejected the client key")
        if response.status_code != 200:
            raise CredentialShapeRejected("The API proxy could not list models")
        data = json.loads(response.body)["data"]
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
            and isinstance(name := item.get("id"), str)
            and name.startswith(families)
            and len(f"{prefix}/{name}") <= BYOK_MODEL_NAME_LENGTH
            and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:-]*", name)
            and secret not in name
        ):
            matched.add(name)
            if len(matched) == MAX_ENDPOINT_MODELS:
                break
    names = sorted(matched)
    if not names:
        raise CredentialShapeRejected(
            "The API proxy listed no models for this provider"
        )
    return make_catalog(provider, url, names, datetime.now(UTC))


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
