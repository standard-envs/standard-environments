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
    TEAM_CLI_CAPABILITIES,
    ModelProvider,
    ModelSurface,
    litellm_byok_provider,
    provider_for_harness,
)
from ge_cli_core.models.provider_upstreams import provider_upstream
from ge_cli_core.team import TEAM_HARNESS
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
from ge_core.models.self_hosted import address_is_public, validate_public_base_url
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


PROXY_MODEL_SLUG_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._:-]*$")
GEMINI_MODEL_SLUG_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]*$")
GEMINI_NATIVE_CHANNEL_NAME = "gemini-native"
TEAM_PROXY_PROTOCOLS: frozenset[str] = frozenset(
    {"messages", "responses", "chat_completions", "openai", "gemini"}
)
GEMINI_NATIVE_HARNESS_PROVIDERS: Mapping[str, CredentialProvider] = {
    "antigravity-cli": CredentialProvider.ANTIGRAVITY,
    "gemini-cli": CredentialProvider.GOOGLE,
}
GEMINI_NATIVE_PROXY_CHANNEL = GatewayChannel(
    harbor_provider="google",
    harbor_model_prefix=None,
    reported_model_prefix=None,
    api_key_env="GEMINI_API_KEY",
    base_url_env="GOOGLE_GEMINI_BASE_URL",
    base_url_suffix="",
)


def _require_nonempty_str(value: object, message: str) -> str:
    """Require a trimmed non-empty string with no surrounding whitespace."""
    if not isinstance(value, str) or not value or value != value.strip():
        raise CredentialShapeRejected(message)
    return value


def _valid_proxy_model(model: object, *, protocol: str) -> str:
    """Validate one exact proxy model slug without path separators or traversal."""
    slug = _require_nonempty_str(model, "Missing exact proxy model")
    pattern = GEMINI_MODEL_SLUG_RE if protocol == "gemini" else PROXY_MODEL_SLUG_RE
    if ".." in slug or not pattern.fullmatch(slug):
        raise CredentialShapeRejected("Invalid proxy model identifier")
    return slug


def _team_proxy_route_exists(
    harness: str, protocol: str, provider: CredentialProvider | None = None
) -> bool:
    """Check TEAM_CLI_CAPABILITIES for one reviewed proxy route."""
    for capability in TEAM_CLI_CAPABILITIES:
        if capability.harness != harness:
            continue
        for route in capability.routes:
            if route.mode != "proxy" or route.protocol != protocol:
                continue
            if (
                provider is not None
                and MODEL_PROVIDERS[route.provider_id].credential_provider
                is not provider
            ):
                continue
            return True
    return False


def team_proxy_channel_for(
    harness: str, protocol: str, *, provider: CredentialProvider | None = None
) -> tuple[str, GatewayChannel]:
    """Resolve the explicit channel name and delivery settings for one team proxy."""
    if protocol not in TEAM_PROXY_PROTOCOLS:
        raise CredentialShapeRejected("Unsupported team proxy protocol")
    if protocol == "gemini":
        # Review finding (PR 4377) shown invalid: Slice 10 builds explicit native
        # Gemini signing/relay fail-closed without inferring wire support from a
        # catalog or adding a DB migration; admission stays closed until wired.
        expected = GEMINI_NATIVE_HARNESS_PROVIDERS.get(harness)
        if expected is None:
            raise CredentialShapeRejected("Unsupported native Gemini proxy harness")
        if provider is not None and provider is not expected:
            raise CredentialShapeRejected(
                "Native Gemini provider does not match harness"
            )
        return GEMINI_NATIVE_CHANNEL_NAME, GEMINI_NATIVE_PROXY_CHANNEL
    if not _team_proxy_route_exists(harness, protocol, provider):
        raise CredentialShapeRejected("Unsupported team proxy harness or protocol")
    try:
        channel = gateway_channel_for(harness)
    except ValueError as exc:
        raise CredentialShapeRejected(str(exc)) from None
    expected_provider = "anthropic" if protocol == "messages" else "openai"
    if (
        channel.harbor_provider != expected_provider
        or channel.agent_kwargs.get("llm_type") == "litellm"
    ):
        raise CredentialShapeRejected("Incompatible team proxy delivery channel")
    return harness, channel


def validate_team_proxy_binding(
    binding: Mapping[str, Any], *, provider: CredentialProvider | None = None
) -> tuple[CredentialProvider, str, str, str]:
    """Validate one frozen team proxy binding without inferring wire support."""
    if not isinstance(binding, Mapping):
        raise CredentialShapeRejected("Missing frozen team proxy binding")
    if (
        binding.get("kind") != CredentialKind.API_PROXY.value
        or binding.get("route") != "proxy"
    ):
        raise CredentialShapeRejected("Team proxy grant requires a proxy binding")
    raw_provider = binding.get("provider")
    if not isinstance(raw_provider, str):
        raise CredentialShapeRejected("Unsupported team proxy provider")
    try:
        bound_provider = CredentialProvider(raw_provider)
    except ValueError:
        raise CredentialShapeRejected("Unsupported team proxy provider") from None
    if provider is not None and bound_provider is not provider:
        raise CredentialShapeRejected("Team proxy provider mismatch")
    protocol = _require_nonempty_str(
        binding.get("protocol"), "Missing explicit team proxy protocol"
    )
    if protocol not in TEAM_PROXY_PROTOCOLS:
        raise CredentialShapeRejected("Unsupported team proxy protocol")
    if protocol != "gemini" and bound_provider not in PROXY_PROVIDERS:
        raise CredentialShapeRejected("Unsupported team proxy provider")
    harness = _require_nonempty_str(
        binding.get("harness"), "Missing team proxy harness"
    )
    team_proxy_channel_for(harness, protocol, provider=bound_provider)
    model = _valid_proxy_model(binding.get("model"), protocol=protocol)
    return bound_provider, harness, model, protocol


def _judge_harness_supported(harness: str, protocol: str) -> bool:
    """Confirm the harness can serve a team judge on this proxy protocol."""
    if protocol == "gemini":
        return harness in GEMINI_NATIVE_HARNESS_PROVIDERS
    return any(
        row.harness == harness and row.serves(ModelSurface.JUDGE)
        for row in MODEL_PROVIDERS.values()
    )


def proxy_address(credential: UserCredential, *, mediated: bool = False) -> str:
    """Public ordinary calls go direct; private and mediated team calls use the API."""
    if not credential.proxy_url:
        raise CredentialShapeRejected("Missing CLI proxy URL")
    if not credential.tailnet_id and not mediated:
        return credential.proxy_url
    origin = os.environ.get("GE_WORKER_TASK_QA_API_URL") or os.environ.get(
        "GE_API_WEB_ORIGIN", ""
    )
    if not origin or not origin.startswith("https://"):
        raise CredentialShapeRejected(
            "Missing HTTPS API origin for the private CLI proxy"
        )
    return f"{origin.rstrip('/')}/api/cli-proxy/{credential.credential_id}"


def _is_team_harness_job(config: Mapping[str, Any]) -> bool:
    """Return True when the job config launches only the hosted team harness."""
    agents = config.get("agents")
    return (
        isinstance(agents, list)
        and bool(agents)
        and all(
            isinstance(entry, Mapping) and entry.get("name") == TEAM_HARNESS
            for entry in agents
        )
    )


@dataclass(frozen=True)
class ProxyUse:
    """The launch and model choices allowed on one private CLI connection."""

    kind: str
    subject: str
    models: tuple[str, ...]
    generation: str | None = None
    role: str | None = None
    seat: str | None = None
    channel: str | None = None
    protocol: str | None = None

    @classmethod
    def job(
        cls,
        job: JobSubmission,
        role: CredentialRole,
        judge_defaults: Mapping[str, str] | None = None,
    ) -> "ProxyUse":
        """Bind the agent and verifier to their own selections and workflow."""
        config = job.harbor_job_config
        if _is_team_harness_job(config):
            raise CredentialShapeRejected(
                "Team jobs require a seat or judge team proxy grant"
            )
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

    @classmethod
    def team_seat(
        cls,
        job: JobSubmission,
        seat_name: str,
        binding: Mapping[str, Any],
    ) -> "ProxyUse":
        """Bind one team seat grant to its frozen model, channel and protocol."""
        generation = _require_nonempty_str(
            job.workflow_run_id, "Team proxy grant requires an active workflow run"
        )
        seat = _require_nonempty_str(seat_name, "Team proxy grant requires a seat name")
        bound_provider, harness, model, protocol = validate_team_proxy_binding(binding)
        channel, _ = team_proxy_channel_for(harness, protocol, provider=bound_provider)
        return cls(
            kind="team",
            subject=str(job.job_id),
            models=(model,),
            generation=generation,
            role=CredentialRole.AGENT.value,
            seat=seat,
            channel=channel,
            protocol=protocol,
        )

    @classmethod
    def team_judge(
        cls,
        job: JobSubmission,
        binding: Mapping[str, Any],
    ) -> "ProxyUse":
        """Bind an independent team verifier grant to its frozen binding."""
        generation = _require_nonempty_str(
            job.workflow_run_id, "Team proxy grant requires an active workflow run"
        )
        bound_provider, harness, model, protocol = validate_team_proxy_binding(binding)
        if not _judge_harness_supported(harness, protocol):
            raise CredentialShapeRejected("Unsupported team judge proxy harness")
        channel, _ = team_proxy_channel_for(harness, protocol, provider=bound_provider)
        return cls(
            kind="team",
            subject=str(job.job_id),
            models=(model,),
            generation=generation,
            role=CredentialRole.JUDGE.value,
            seat=None,
            channel=channel,
            protocol=protocol,
        )


def validate_team_proxy_use(
    use: ProxyUse, *, provider: CredentialProvider | None = None
) -> tuple[UUID, str, str, str, str | None, str, str]:
    """Validate every field of a team ProxyUse fail closed."""
    if use.kind != "team":
        raise CredentialShapeRejected("Expected a team proxy grant")
    try:
        job_id = UUID(use.subject)
    except (TypeError, ValueError):
        raise CredentialShapeRejected("Invalid team proxy job subject") from None
    generation = _require_nonempty_str(
        use.generation, "Missing team proxy workflow generation"
    )
    protocol = _require_nonempty_str(use.protocol, "Missing team proxy protocol")
    if protocol not in TEAM_PROXY_PROTOCOLS:
        raise CredentialShapeRejected("Unsupported team proxy protocol")
    if not isinstance(use.models, (tuple, list)) or len(use.models) != 1:
        raise CredentialShapeRejected("Team proxy grant requires one exact model")
    model = _valid_proxy_model(use.models[0], protocol=protocol)
    role = _require_nonempty_str(use.role, "Missing team proxy role")
    if role == CredentialRole.AGENT.value:
        seat: str | None = _require_nonempty_str(use.seat, "Missing team proxy seat")
    elif role == CredentialRole.JUDGE.value:
        if use.seat is not None:
            raise CredentialShapeRejected("Judge team proxy grant cannot name a seat")
        seat = None
    else:
        raise CredentialShapeRejected("Unsupported team proxy role")
    channel = _require_nonempty_str(use.channel, "Missing team proxy channel")
    if protocol == "gemini":
        if channel != GEMINI_NATIVE_CHANNEL_NAME:
            raise CredentialShapeRejected("Invalid native Gemini proxy channel")
        if (
            provider is not None
            and provider not in GEMINI_NATIVE_HARNESS_PROVIDERS.values()
        ):
            raise CredentialShapeRejected("Unsupported native Gemini proxy provider")
    else:
        team_proxy_channel_for(channel, protocol, provider=provider)
        if role == CredentialRole.JUDGE.value and not _judge_harness_supported(
            channel, protocol
        ):
            raise CredentialShapeRejected("Unsupported team judge proxy harness")
    return job_id, generation, model, role, seat, channel, protocol


def _serialize_proxy_use(use: ProxyUse) -> str:
    """Keep ordinary grant payloads compact while serializing all team fields."""
    raw = asdict(use)
    if use.kind != "team":
        raw = {
            k: v
            for k, v in raw.items()
            if k in {"kind", "subject", "models", "generation"} or v is not None
        }
    return json.dumps(raw, separators=(",", ":"))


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
    """Sign team and private grants; keep public ordinary proxies direct."""
    if use is not None and use.kind == "team":
        if credential.kind is not CredentialKind.API_PROXY or not credential.proxy_url:
            raise CredentialShapeRejected("Missing API proxy credential")
        if not credential.tailnet_id:
            try:
                validate_public_base_url(credential.proxy_url)
            except ValueError as exc:
                raise CredentialShapeRejected(str(exc)) from None
        validate_team_proxy_use(use, provider=credential.provider)
        subject = _serialize_proxy_use(use)
        signing = proxy_signing_key(credential, key)
        return signed_tokens.mint_without_expiry(subject, "cli-proxy", signing, {})
    if not credential.tailnet_id:
        return key
    if use is None:
        raise CredentialShapeRejected("Missing private CLI launch")
    subject = _serialize_proxy_use(use)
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
    if use is not None and use.kind == "team":
        _, _, _, _, _, channel_name, protocol = validate_team_proxy_use(
            use, provider=credential.provider
        )
        if protocol == "gemini":
            if harness is not None:
                team_proxy_channel_for(harness, protocol, provider=credential.provider)
            channel = GEMINI_NATIVE_PROXY_CHANNEL
        else:
            if harness is not None and harness != channel_name:
                raise CredentialShapeRejected("Harness disagrees with team channel")
            _, channel = team_proxy_channel_for(
                channel_name, protocol, provider=credential.provider
            )
        address = proxy_address(credential, mediated=True)
        values = channel.runtime_env(
            key=proxy_key(credential, key, use), base_url=address
        )
        return CredentialMaterial(
            env=values,
            proxy_model_keys={},
            proxy_url=address,
            proxy_key_env=channel.api_key_env,
            unset=PROVIDER_ENV_SURFACE.difference(values),
            source=credential_source_for(credential.kind),
        )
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
    values = {}
    if credential.tailnet_id and use and use.kind == "job" and len(use.models) > 1:
        for model in use.models:
            slug = model.rsplit("/", 1)[-1]
            model_keys[slug] = proxy_key(credential, key, replace(use, models=(model,)))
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
