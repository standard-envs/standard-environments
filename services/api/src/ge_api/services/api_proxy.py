"""Discover a CLI proxy and deliver its URL and key to the selected harness."""

import hmac
import json
import os
import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from pydantic import SecretStr

from ge_api.db.tables import JobSubmission, UserCredential
from ge_api.services import signed_tokens
from ge_api.services.tailnets import peer_socket
from ge_cli_core.models.credential import (
    PROVIDER_ENV_SURFACE,
    CredentialKind,
    CredentialProvider,
)
from ge_cli_core.models.model_providers import (
    CODEX_EFFORT_ORDER,
    MODEL_PROVIDERS,
    PROXY_PROVIDERS,
    ModelProvider,
    litellm_byok_provider,
    provider_for_harness,
)
from ge_cli_core.models.provider_upstreams import provider_upstream
from ge_core.adapters.direct_openrouter_gateway import SystemResolver
from ge_core.adapters.litellm_proxy import BYOK_MODEL_NAME_LENGTH
from ge_core.adapters.self_hosted_probe import (
    MAX_ENDPOINT_MODELS,
    HttpResponse,
    HttpxEndpointTransport,
)
from ge_core.adapters.self_hosted_probe import (
    _Failure as EndpointFailure,
)
from ge_core.cli_listing import codex_reasoning, model_from_json, model_to_json
from ge_core.harbor.provider_support import gateway_channel_for
from ge_core.harbor_checks import CHECKS_CONFIG_KEY
from ge_core.models.credential import (
    CredentialMaterial,
    CredentialRole,
    CredentialShapeRejected,
    credential_source_for,
)
from ge_core.models.self_hosted import address_is_public
from ge_core.pinned_clis import pinned_cli
from ge_core.ports.gateway_route import (
    GatewayChannel,
    GatewayProtocol,
    gateway_protocol_definition,
)
from ge_core.ports.model_gateway import CatalogFreshness, CatalogModel, ModelCatalog


def gateway_provider(credential: UserCredential) -> ModelProvider | None:
    """Only a vendor API key has a gateway upstream."""
    return (
        litellm_byok_provider(credential.provider)
        if credential.kind is CredentialKind.API_KEY
        else None
    )


def proxy_provider(credential: UserCredential) -> ModelProvider:
    """Look up the catalog family even when no vendor key is supported."""
    return MODEL_PROVIDERS[PROXY_PROVIDERS[credential.provider][0]]


def proxy_protocol(provider: CredentialProvider) -> GatewayProtocol:
    """Use the provider's wire protocol, defaulting to the proxy's OpenAI surface."""
    upstream = provider_upstream(provider)
    return upstream.client_protocol if upstream else GatewayProtocol.OPENAI_COMPATIBLE


def proxy_channel(provider: CredentialProvider) -> GatewayChannel:
    """Default client variables for a proxy family."""
    return gateway_protocol_definition(proxy_protocol(provider))


def upstream_name(row: ModelProvider, model: str) -> str:
    """Name the selected model on the upstream protocol."""
    assert row.upstream is not None
    return f"{row.upstream.litellm_provider}/{model}"


async def public_address(url: str) -> str:
    """Use only publicly routable answers for discovery."""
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
    """Only legacy ID-only snapshots can contain the entire unfiltered proxy."""
    stored = getattr(credential, "proxy_capabilities", None) or {}
    return make_catalog(
        credential.provider,
        credential.proxy_url or "",
        [
            name
            for name in credential.proxy_models or ()
            if name in stored
            or name.startswith(PROXY_PROVIDERS[credential.provider][1])
        ],
        credential.proxy_listed_at,
        credential,
        capabilities={name: model_from_json(record) for name, record in stored.items()},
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
    """Keep the selected provider’s canonical identity across CLI roles."""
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


_LIST_FAILURES = (
    httpx.HTTPError,
    httpx.InvalidURL,
    EndpointFailure,
    OSError,
    KeyError,
    TypeError,
    json.JSONDecodeError,
    UnicodeError,
)


def _proxy_models(response: HttpResponse) -> tuple[bool, list[dict[str, Any]]]:
    """Read either the versioned CLI catalog or the plain ownership listing."""
    if response.status_code in (401, 403):
        raise CredentialShapeRejected("The API proxy rejected the client key")
    if response.status_code != 200:
        raise CredentialShapeRejected("The API proxy could not list models")
    payload = json.loads(response.body)
    rich = isinstance(payload, dict) and "data" not in payload and "models" in payload
    data = payload["models" if rich else "data"]
    if not isinstance(data, list):
        raise TypeError
    return rich, [item for item in data if isinstance(item, dict)]


def _proxy_owner(item: dict[str, Any]) -> str | None:
    """Only provider identifiers in the proxy registry describe a known route."""
    owner = item.get("owned_by")
    if isinstance(owner, str) and owner.strip().lower() in PROXY_PROVIDERS:
        return owner.strip().lower()
    return None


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

    async def read(
        transport: HttpxEndpointTransport, address: str
    ) -> tuple[bool, list[dict[str, Any]]]:
        """Match visible CLI models to owners on the same checked peer."""

        async def fetch(target: str) -> HttpResponse:
            """Dial the same checked address for both listing formats."""
            return await transport.request(
                "GET",
                target,
                headers=headers,
                resolved_ip=address,
                server_hostname=host,
            )

        if not cli:
            return _proxy_models(await fetch(endpoint))
        response = await fetch(f"{endpoint}?client_version={cli.version}")
        if response.status_code in (400, 422):
            return _proxy_models(await fetch(endpoint))
        rich, rows = _proxy_models(response)
        if not rich or all(
            _proxy_owner(row) for row in rows if row.get("visibility") == "list"
        ):
            return rich, rows

        try:
            plain = await fetch(endpoint)
            if plain.status_code != 200:
                return rich, rows
            _, ids = _proxy_models(plain)
        except _LIST_FAILURES:
            return rich, rows
        owners = {
            row["id"]: owner
            for row in ids
            if isinstance(row.get("id"), str) and (owner := _proxy_owner(row))
        }
        for row in rows:
            slug = row.get("slug")
            if isinstance(slug, str) and slug in owners and not _proxy_owner(row):
                row["owned_by"] = owners[slug]
        return rich, rows

    capabilities: dict[str, CatalogModel] = {}
    try:
        if tailnet_id is not None:
            if not auth_key:
                raise CredentialShapeRejected("The linked Tailscale key is unavailable")
            async with peer_socket(tailnet_id, auth_key, url) as socket:
                rich, data = await read(HttpxEndpointTransport(uds=socket), host)
        else:
            rich, data = await read(HttpxEndpointTransport(), await public_address(url))
    except _LIST_FAILURES:
        raise CredentialShapeRejected(
            "Could not read the API proxy model list"
        ) from None
    families = PROXY_PROVIDERS[provider][1]
    cli_families = tuple(
        prefix for _, prefixes in PROXY_PROVIDERS.values() for prefix in prefixes
    )
    # 2026-12-12: 26,886 IDs fit the response budget. Reuse the endpoint
    # catalog budget for the stored credential snapshot.
    prefix = proxy_channel(provider).harbor_provider
    matched: set[str] = set()
    for item in data:
        if (
            (not rich or item.get("visibility") == "list")
            and isinstance(name := item.get("slug" if rich else "id"), str)
            and (
                owner == provider and name.startswith(cli_families)
                if (owner := _proxy_owner(item))
                else name.startswith(families)
            )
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


def offers_proxy(harness: str, provider: CredentialProvider) -> bool:
    """Pair native CLIs with their own proxies and keep generic clients available."""
    cli = provider_for_harness(harness)
    if cli is None or cli.credential_provider not in PROXY_PROVIDERS:
        return True
    if cli.credential_provider == provider:
        return True
    if proxy_protocol(cli.credential_provider) != proxy_protocol(provider):
        return False
    return not any(
        row.harness and row.credential_provider == provider
        for row in MODEL_PROVIDERS.values()
    )


def supports_proxy(harness: str) -> bool:
    """Only offer clients with verified key and URL delivery."""
    try:
        channel = gateway_channel_for(harness)
    except ValueError:
        return False
    return (
        channel.harbor_provider in {"openai", "anthropic"}
        and channel.agent_kwargs.get("llm_type") != "litellm"
    )


def proxy_address(credential: UserCredential) -> str:
    """A public CLI connects directly. Only private sockets need the API's tailnet."""
    if not credential.proxy_url:
        raise CredentialShapeRejected("Missing CLI proxy URL")
    if not credential.tailnet_id:
        return credential.proxy_url
    origin = os.environ.get("GE_WORKER_TASK_QA_API_URL") or os.environ.get(
        "GE_API_WEB_ORIGIN", ""
    )
    if not origin or not origin.startswith("https://"):
        raise CredentialShapeRejected(
            "Missing HTTPS API origin for the private CLI proxy"
        )
    return f"{origin.rstrip('/')}/api/cli-proxy/{credential.credential_id}"


@dataclass(frozen=True)
class ProxyUse:
    """The launch and model choices allowed on one private CLI connection."""

    kind: str
    subject: str
    models: tuple[str, ...]
    generation: str | None = None

    @classmethod
    def job(
        cls,
        job: JobSubmission,
        role: CredentialRole,
        judge_defaults: Mapping[str, str] | None = None,
    ) -> "ProxyUse":
        """Bind the agent and verifier to their own selections and workflow."""
        config = job.harbor_job_config
        if role is CredentialRole.JUDGE:
            names = [row.value for row in job.env if row.name == "REWARDKIT_MODEL"]
            if judge_defaults:
                names = [judge_defaults.get("REWARDKIT_MODEL", "")]
        elif checks := config.get(CHECKS_CONFIG_KEY):
            names = [checks.get("model")]
        else:
            names = [entry.get("model_name") for entry in config.get("agents", [])]
        return cls(
            "job",
            str(job.job_id),
            tuple(name for name in names if name),
            job.workflow_run_id,
        )


def proxy_signing_key(credential: UserCredential, key: str) -> str:
    """Bind private network access to this credential version."""
    context = json.dumps(
        [
            str(credential.credential_id),
            str(credential.tailnet_id),
            credential.proxy_url,
            credential.secret_ref,
        ]
    )
    return hmac.digest(key.encode(), context.encode(), "sha256").hex()


def proxy_key(credential: UserCredential, key: str, use: ProxyUse | None) -> str:
    """Use a direct public key or a launch-specific private grant."""
    if not credential.tailnet_id:
        return key
    if use is None:
        raise CredentialShapeRejected("Missing private CLI launch")
    subject = json.dumps(asdict(use), separators=(",", ":"))
    signing = proxy_signing_key(credential, key)
    if use.kind == "review":
        # Both external review workflows end after 60 minutes and have no GE run row.
        return str(signed_tokens.mint(subject, "cli-proxy", 60 * 60, signing)["token"])
    return signed_tokens.mint_without_expiry(subject, "cli-proxy", signing, {})


def proxy_material(
    credential: UserCredential,
    key: str,
    harness: str | None,
    use: ProxyUse | None = None,
) -> CredentialMaterial:
    """Use the selected CLI's own key and base URL variables in its role alone."""
    if harness is None:
        harness = next(
            (
                row.harness
                for row in MODEL_PROVIDERS.values()
                if row.harness and row.credential_provider == credential.provider
            ),
            None,
        )
    channel = (
        gateway_channel_for(harness) if harness else proxy_channel(credential.provider)
    )
    address = proxy_address(credential)
    model_keys: dict[str, str] = {}
    values: dict[str, str]
    if credential.tailnet_id and use and use.kind == "job" and len(use.models) > 1:
        for model in use.models:
            slug = model.rsplit("/", 1)[-1]
            model_keys[slug] = proxy_key(credential, key, replace(use, models=(model,)))
        values = {}
    else:
        values = channel.runtime_env(
            key=proxy_key(credential, key, use), base_url=address
        )
    return CredentialMaterial(
        env=values,
        proxy_model_keys=model_keys,
        proxy_url=address,
        proxy_key_env=channel.api_key_env,
        unset=PROVIDER_ENV_SURFACE.difference(values),
        source=credential_source_for(credential.kind),
    )


def gateway_base(credential: UserCredential) -> str:
    """Only vendor API keys have a LiteLLM upstream."""
    row = gateway_provider(credential)
    if row is None or row.upstream is None:
        raise CredentialShapeRejected("No API key upstream for this provider")
    return row.upstream.api_base
