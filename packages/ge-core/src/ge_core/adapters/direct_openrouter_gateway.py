"""Bounded, vault-backed OpenRouter live-catalog adapter."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import math
import socket
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from email.utils import parsedate_to_datetime
from typing import Annotated, Any, Protocol
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from ge_core.harbor.custom_agent_loader import (
    custom_agent_binding,
    load_custom_agent_class,
)
from ge_core.harbor.import_environment import local_litellm_model_cost_map
from ge_core.harbor.provider_support import (
    HARBOR_MODEL_NAME_SEPARATOR,
    OPENROUTER_API_KEY_ENV,
    harness_accepts_provider,
    harness_key_path_is_reachable,
)
from ge_core.models.credential import (
    RUNNABLE_HEALTH,
    CredentialKind,
    CredentialProvider,
)
from ge_core.models.platform_gateway_providers import PLATFORM_GATEWAY_PROVIDERS
from ge_core.ports.meter import SpendCeiling, SpendRefused
from ge_core.ports.model_gateway import (
    MODEL_LIST_REFRESH_SECONDS,
    CatalogFreshness,
    CatalogModel,
    CatalogUnavailableReason,
    FreshnessRequirement,
    GatewayKind,
    ModelCatalog,
    ModelCredentialRef,
    ModelGateway,
    ModelPrice,
    ModelRoute,
    ModelRouteTarget,
    ModelSelection,
    ObservedModelUsage,
    ProviderRuntimeRoute,
    ReconciliationResult,
    ReplayDisposition,
    UsageDisposition,
    bound_price,
)
from ge_core.ports.secrets import SecretNotFound, SecretStore

logger = logging.getLogger(__name__)

# Rows a refresh may drop before it reads as drift and keeps the last good catalog.
_DROP_FLOOR = 5
_DROP_SHARE = 10
_FRESH = timedelta(seconds=MODEL_LIST_REFRESH_SECONDS)
_STALE = timedelta(seconds=1800)
#: Above OpenRouter's real catalog size (low thousands as of 2026, ticket 169).
#: A breach fails the whole response closed rather than silently truncating.
_CATALOG_SAFETY_CEILING = 8192


@dataclass(frozen=True)
class HttpResponse:
    status_code: int
    headers: Mapping[str, str]
    body: bytes


class Resolver(Protocol):
    async def resolve(self, host: str) -> tuple[str, ...]: ...


class CatalogTransport(Protocol):
    async def get(
        self,
        url: str,
        *,
        headers: Mapping[str, str],
        resolved_ip: str,
        server_hostname: str,
        follow_redirects: bool,
        timeout: float,
    ) -> HttpResponse: ...


class SystemResolver:
    async def resolve(self, host: str) -> tuple[str, ...]:
        loop = asyncio.get_running_loop()
        records = await loop.getaddrinfo(
            host, None, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP
        )
        return tuple(dict.fromkeys(record[4][0] for record in records))


class HttpxCatalogTransport:
    """Connect to the checked IP while preserving the reviewed Host and TLS SNI."""

    async def get(
        self,
        url: str,
        *,
        headers: Mapping[str, str],
        resolved_ip: str,
        server_hostname: str,
        follow_redirects: bool,
        timeout: float,
    ) -> HttpResponse:
        parsed = urlsplit(url)
        address = f"[{resolved_ip}]" if ":" in resolved_ip else resolved_ip
        netloc = f"{address}:{parsed.port}" if parsed.port else address
        checked_url = urlunsplit((parsed.scheme, netloc, parsed.path, "", ""))
        request_headers = dict(headers) | {"Host": parsed.netloc}
        config = httpx.Timeout(timeout, connect=2.0)
        async with httpx.AsyncClient(
            follow_redirects=follow_redirects, timeout=config
        ) as client:
            request = client.build_request("GET", checked_url, headers=request_headers)
            request.extensions["sni_hostname"] = server_hostname
            response = await client.send(request, stream=True)
            try:
                # No byte cap without a measured problem (owner rule, PR 1357): this
                # reads OpenRouter's own listing, 804 KB when measured.
                body = await response.aread()
                return HttpResponse(response.status_code, dict(response.headers), body)
            finally:
                await response.aclose()


class _Failure(Exception):
    def __init__(self, reason: CatalogUnavailableReason) -> None:
        self.reason = reason
        super().__init__(reason.value)


class _Tolerant(BaseModel):
    """Strict on every field we consume; deaf to keys the provider adds later."""

    model_config = ConfigDict(extra="ignore", strict=True)


_Text = Annotated[str, Field(min_length=1, max_length=4096)]
_OptionalText = Annotated[str, Field(max_length=4096)]
_ShortText = Annotated[str, Field(min_length=1, max_length=300)]
_Items16 = Annotated[list[_Text], Field(max_length=16)]


class _Architecture(_Tolerant):
    modality: _Text
    tokenizer: _Text
    instruct_type: _Text | None
    input_modalities: _Items16
    output_modalities: _Items16


class _Pricing(_Tolerant):
    prompt: _Text
    completion: _Text
    request: _Text | None = None
    image: _Text | None = None
    web_search: _Text | None = None
    internal_reasoning: _Text | None = None
    input_cache_read: _Text | None = None
    input_cache_write: _Text | None = None
    discount: float | None = None


class _TopProvider(_Tolerant):
    context_length: int | None = None
    max_completion_tokens: int | None = None
    is_moderated: bool | None = None


class _RequestLimits(_Tolerant):
    prompt_tokens: int | None = None
    completion_tokens: int | None = None


class _Reasoning(_Tolerant):
    """The provider's advertised per-model reasoning effort choices."""

    supported_efforts: _Items16 = []
    default_effort: _Text | None = None


class _ProviderModel(_Tolerant):
    id: Annotated[str, Field(min_length=1, max_length=200)]
    canonical_slug: _OptionalText | None = None
    hugging_face_id: _OptionalText | None = None
    name: _ShortText
    description: Annotated[str, Field(max_length=16384)]
    context_length: Annotated[int, Field(ge=1, le=100_000_000)]
    architecture: _Architecture
    pricing: _Pricing
    supported_parameters: Annotated[list[_Text], Field(max_length=64)]
    created: int | None = None
    expiration_date: _OptionalText | None = None
    top_provider: _TopProvider | None = None
    per_request_limits: _RequestLimits | None = None
    default_parameters: dict[str, object] | None = None
    reasoning: _Reasoning | None = None

    @field_validator("canonical_slug", "hugging_face_id", "expiration_date")
    @classmethod
    def _blank_is_absent(cls, value: str | None) -> str | None:
        return value or None


class _ProviderResponse(_Tolerant):
    """The envelope only: each row is validated alone, so one bad row costs itself."""

    data: Annotated[list[dict[str, object]], Field(max_length=_CATALOG_SAFETY_CEILING)]


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _bounded(value: object, depth: int = 0) -> None:
    if depth > 32 or isinstance(value, str) and len(value) > 16_384:
        raise ValueError("provider JSON exceeds structural bounds")
    if isinstance(value, list):
        for item in value:
            _bounded(item, depth + 1)
    elif isinstance(value, dict):
        for key, item in value.items():
            if len(key) > 4096:
                raise ValueError("provider JSON key exceeds bound")
            _bounded(item, depth + 1)


def _rate(raw: str) -> Decimal:
    """One provider price, rounded up to the port's scale (481); an unparseable,
    non-finite or negative one (OpenRouter's `-1` router price) drops its row."""
    value = Decimal(raw)
    if not value.is_finite() or value < 0:
        raise ValueError("provider price must be finite and nonnegative")
    return bound_price(value)


def _optional_rate(values: Mapping[str, Any], key: str) -> Decimal | None:
    raw = values[key]
    return _rate(raw) if raw else None


def _price(item: _Pricing, observed_at: datetime) -> ModelPrice:
    """A row's price; raises `ValueError` or `ArithmeticError` when the port
    would refuse it, which drops that row alone."""
    values = item.model_dump()
    return ModelPrice(
        input_usd_per_token=_rate(item.prompt),
        output_usd_per_token=_rate(item.completion),
        observed_at=observed_at,
        request_usd=_optional_rate(values, "request"),
        image_usd=_optional_rate(values, "image"),
        web_search_usd=_optional_rate(values, "web_search"),
        internal_reasoning_usd=_optional_rate(values, "internal_reasoning"),
        input_cache_read_usd_per_token=_optional_rate(values, "input_cache_read"),
        input_cache_write_usd_per_token=_optional_rate(values, "input_cache_write"),
    )


def _catalog_eligible(model_id: str) -> bool:
    """Meta (`openrouter/`) and alias (`~`) ids are not stable provider models."""
    if model_id.startswith("openrouter/") or model_id.startswith("~"):
        return False
    try:
        PLATFORM_GATEWAY_PROVIDERS["openrouter"].model_name(model_id)
    except ValueError:
        return False
    return True


def _catalog_model(row: dict[str, object], observed_at: datetime) -> CatalogModel:
    """One provider row as a catalog model; raises `ValueError` or
    `ArithmeticError` when its schema or price is unusable."""
    item = _ProviderModel.model_validate(row)
    # The pinned LiteLLM maps max to xhigh, so max cannot be offered faithfully.
    efforts = (
        tuple(value for value in item.reasoning.supported_efforts if value != "max")
        if "reasoning_effort" in item.supported_parameters
        and item.reasoning is not None
        else ()
    )
    default = item.reasoning.default_effort if item.reasoning is not None else None
    return CatalogModel(
        provider_model_id=item.id,
        harbor_model_name=f"openrouter/{item.id}",
        provider="openrouter",
        display_name=item.name,
        context_length=item.context_length,
        input_modalities=tuple(item.architecture.input_modalities),
        output_modalities=tuple(item.architecture.output_modalities),
        supported_parameters=tuple(item.supported_parameters),
        efforts=efforts,
        # A run that names no effort reasons at this one; one not offered is dropped.
        default_effort=default if default in efforts else None,
        price=_price(item.pricing, observed_at),
    )


def _normalize(
    body: bytes,
    credential: ModelCredentialRef | None,
    endpoint: str,
    observed_at: datetime,
) -> tuple[ModelCatalog, tuple[str, ...]]:
    """Validate the body whole and each eligible row alone: a few bad rows are dropped
    and counted, while a bad body, a duplicate id or broad drift fails closed."""
    try:
        raw = json.loads(body, object_pairs_hook=_unique_object)
        _bounded(raw)
        response = _ProviderResponse.model_validate(raw)
    except (
        ValueError,
        UnicodeDecodeError,
        json.JSONDecodeError,
        ValidationError,
    ) as exc:
        raise _Failure(CatalogUnavailableReason.INVALID_RESPONSE) from exc
    eligible: list[str] = []
    dropped: list[str] = []
    models: list[CatalogModel] = []
    for row in response.data:
        model_id = row.get("id")
        if not isinstance(model_id, str):
            dropped.append("<no id>")
            continue
        if not _catalog_eligible(model_id):
            continue
        eligible.append(model_id)
        try:
            models.append(_catalog_model(row, observed_at))
        except (ValueError, ArithmeticError):
            dropped.append(model_id)
    drift = len(dropped) > max(_DROP_FLOOR, len(eligible) // _DROP_SHARE)
    if len(eligible) != len(set(eligible)) or drift or (dropped and not models):
        raise _Failure(CatalogUnavailableReason.INVALID_RESPONSE)
    if dropped:
        logger.warning(
            "OpenRouter catalog dropped %d of %d eligible rows it could not "
            "parse or price: %s",
            len(dropped),
            len(eligible) + dropped.count("<no id>"),
            ", ".join(sorted(dropped)[:10]),
        )
    models.sort(key=lambda model: model.provider_model_id)
    total = len(models)
    # A ceiling breach already failed closed above via `_ProviderResponse`'s
    # bound, so nothing reaches here silently partial (ticket 169).
    return ModelCatalog(
        provider=CredentialProvider.OPENROUTER,
        credential_id=credential.credential_id if credential is not None else None,
        endpoint=endpoint,
        freshness=CatalogFreshness.FRESH,
        models=tuple(models),
        observed_at=observed_at,
        fresh_until=observed_at + _FRESH,
        stale_until=observed_at + _STALE,
        provider_total=total,
        truncated=False,
    ), tuple(dropped)


def openrouter_catalog_read(
    body: bytes, *, observed_at: datetime | None = None
) -> tuple[tuple[CatalogModel, ...], tuple[str, ...]]:
    """Priced models and the ids a tolerated parse dropped."""
    when = observed_at if observed_at is not None else datetime.now(UTC)
    try:
        catalog, dropped = _normalize(
            body, None, "https://openrouter.ai/api/v1/models", when
        )
    except _Failure:
        raise ValueError("OpenRouter catalog is invalid") from None
    return catalog.models, dropped


def openrouter_catalog_models(
    body: bytes, *, observed_at: datetime | None = None
) -> tuple[CatalogModel, ...]:
    """Priced models from a public OpenRouter catalog body, with no credential."""
    return openrouter_catalog_read(body, observed_at=observed_at)[0]


def _harbor_compatible(harness: str, harbor_model_name: str) -> bool:
    """Can pinned Harbor actually run this exact OpenRouter route?

    The same predicate the roster offers by, because offering and enqueueing
    are one question asked twice.  Asked separately they went exactly
    inverted: `resolve_model_connection` alone returns False for every agent
    declaring no ``MODEL_CONNECTION`` -- which is how the workbench came to
    offer ``grok-build`` and then refuse to submit it -- and returns True for
    ``goose``, whose ``run()`` raises ``Unsupported provider: openrouter``.

    So the pinned table decides: does the agent's ``run()`` accept the
    provider, and can our credential channel deliver the key to it.  The
    declarative resolution is kept as a second, narrower check wherever a
    ``MODEL_CONNECTION`` exists; where none does, Harbor's own ``BaseAgent``
    splits the ``provider/model`` prefix and the agent configures the provider
    itself, so the prefix is the whole remaining question.
    """
    provider = CredentialProvider.OPENROUTER.value
    if not harness_accepts_provider(harness, provider):
        return False
    if not harness_key_path_is_reachable(harness):
        return False
    if not harbor_model_name.startswith(f"{provider}{HARBOR_MODEL_NAME_SEPARATOR}"):
        return False
    try:
        with local_litellm_model_cost_map():
            from harbor.agents.agent_auth_resolution import resolve_model_connection
            from harbor.agents.factory import AgentFactory

            binding = custom_agent_binding(harness)
            if binding is not None:
                agent_class = load_custom_agent_class(binding)
            else:
                agent_name = next(
                    name for name in AgentFactory._AGENT_MAP if name.value == harness
                )
                agent_class = AgentFactory.get_agent_class(agent_name)
            declaration = getattr(agent_class, "MODEL_CONNECTION", None)
            if declaration is None:
                return True

            def resolve_env(*names: str) -> tuple[str, str] | None:
                if OPENROUTER_API_KEY_ENV in names:
                    return OPENROUTER_API_KEY_ENV, "shape-only-not-a-real-secret"
                if "OPENROUTER_BASE_URL" in names:
                    return "OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1"
                return None

            resolved = resolve_model_connection(
                harbor_model_name, declaration, resolve_env
            )
    except Exception:
        # A Harbor we cannot load is a Harbor we cannot launch on.
        return False
    return resolved.provider == provider and resolved.api_key is not None


def _ceiling_float(value: Decimal) -> float:
    """Convert once at the existing meter boundary, never rounding downward."""
    result = float(value)
    if Decimal.from_float(result) < value:
        result = math.nextafter(result, math.inf)
    return result


def _credential_key(credential: ModelCredentialRef | None) -> object:
    """Cache identity: the ref too, since an edited credential keeps its id."""
    if credential is None:
        return None
    return (credential.credential_id, credential.secret_ref)


def _budget_input_rate(price: ModelPrice) -> Decimal:
    """The highest per-token rate a marked prompt can be billed at."""
    return max(
        price.input_usd_per_token,
        price.input_cache_read_usd_per_token or Decimal(0),
        price.input_cache_write_usd_per_token or Decimal(0),
    )


# Shown invalid: the quote calls this adapter attempt price so both stay one
# formula. A separate pricing module would be a second home for the same rule.
def budgeted_attempt_usd(price: ModelPrice, token_bound: int) -> Decimal:
    """One attempt at the highest input rate plus output, and one request fee."""
    return Decimal(token_bound) * (
        _budget_input_rate(price) + price.output_usd_per_token
    ) + (price.request_usd or Decimal(0))


class DirectOpenRouterGateway(ModelGateway):
    def __init__(
        self,
        *,
        secret_store: SecretStore,
        base_url: str | None,
        transport: CatalogTransport | None = None,
        resolver: Resolver | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._store = secret_store
        self._url = base_url.rstrip("/") if base_url else None
        self._transport = transport or HttpxCatalogTransport()
        self._resolver = resolver or SystemResolver()
        self._clock = clock or (lambda: datetime.now(UTC))
        self._cache: OrderedDict[tuple[str, object], tuple[ModelCatalog, int]] = (
            OrderedDict()
        )
        self._weight = 0
        self._flights: dict[
            tuple[str, object], asyncio.Task[tuple[ModelCatalog, int]]
        ] = {}
        #: Bumped by `clear_cache`; a fetch that began before it is not cached (193).
        self._generation = 0
        self._retry_at: dict[tuple[str, object], datetime] = {}
        self._lock = asyncio.Lock()
        self._slots = asyncio.Semaphore(16)

    def _endpoint(self) -> str:
        if self._url is None:
            try:
                from harbor.agents.agent_auth_resolution import PROVIDERS

                self._url = PROVIDERS["openrouter"].base_url.rstrip("/")
            except Exception as exc:
                raise _Failure(CatalogUnavailableReason.HARBOR_UNAVAILABLE) from exc
        if self._url is None:
            raise _Failure(CatalogUnavailableReason.HARBOR_UNAVAILABLE)
        return self._url

    async def list_models(
        self,
        credential: ModelCredentialRef | None,
        freshness: FreshnessRequirement,
    ) -> ModelCatalog:
        """List the models: a keyless read goes live and holds nothing, a key's read is
        cached and shared per key."""
        #: ``None`` reaches here only for a row the catalog service already
        #: proved public (193); anything else fetches by real credential.
        if credential is not None and (
            credential.provider is not CredentialProvider.OPENROUTER
            or credential.kind is not CredentialKind.API_KEY
            or credential.source.value != "byo_api_key"
            or credential.health not in RUNNABLE_HEALTH
        ):
            return self._unavailable(
                credential, CatalogUnavailableReason.CREDENTIAL_UNUSABLE
            )
        try:
            key = (self._endpoint(), _credential_key(credential))
        except _Failure as exc:
            return self._unavailable(credential, exc.reason)
        if credential is None:
            # The public list is a stored row: this live read holds nothing, so no
            # `_one_flight`, cache or 429 deadline (Review: each is process memory,
            # Code rule 13, and a cap needs an incident, Code rule 12); submit load,
            # pool use included: ticket 37-admission-stored-row.
            try:
                return (await self._refresh(key, None, self._generation))[0]
            except _Failure as exc:
                return self._unavailable(None, exc.reason)
        now = self._clock()
        # A search that pauses between keystrokes must not re-download and
        # re-validate the whole catalog every call (ticket 169, review).
        cached = self._cache.get(key)
        if (
            cached is not None
            and cached[0].fresh_until is not None
            and now < cached[0].fresh_until
        ):
            self._cache.move_to_end(key)
            return cached[0]
        if now < self._retry_at.get(key, now):
            return self._fallback(
                key,
                credential,
                freshness,
                CatalogUnavailableReason.PROVIDER_RATE_LIMITED,
            )
        try:
            catalog, generation = await self._one_flight(key, credential)
        except _Failure as exc:
            return self._fallback(key, credential, freshness, exc.reason)
        if generation == self._generation:
            self._cache_put(key, catalog)
        return catalog

    async def prepare_run(
        self,
        selection: ModelSelection,
        credential: ModelCredentialRef,
        ceiling: SpendCeiling,
        *,
        spent_usd: float = 0.0,
    ) -> ModelRoute:
        """Admit one OpenRouter route under the caller's spend ceiling.
        The estimate uses the highest of input, cache-read, and cache-write."""
        if (
            credential.provider is not CredentialProvider.OPENROUTER
            or credential.kind is not CredentialKind.API_KEY
            or credential.source.value != "byo_api_key"
            or credential.health not in RUNNABLE_HEALTH
        ):
            raise ValueError("a runnable OpenRouter API-key credential is required")
        for selected in selection.targets:
            harbor_model_name = f"openrouter/{selected.provider_model_id}"
            if not _harbor_compatible(selected.harness, harbor_model_name):
                raise ValueError(
                    "Harbor cannot route OpenRouter target "
                    f"{selected.harness}/{selected.provider_model_id}"
                )
        endpoint = self._endpoint()
        key = (endpoint, _credential_key(credential))
        cached = self._cache.get(key)
        now = self._clock()
        catalog = (
            cached[0]
            if cached is not None
            and cached[0].fresh_until is not None
            and now < cached[0].fresh_until
            else await self.list_models(
                credential, FreshnessRequirement.ADMISSION_FRESH
            )
        )
        now = self._clock()
        if (
            catalog.freshness is not CatalogFreshness.FRESH
            or catalog.observed_at is None
            or catalog.fresh_until is None
            or now >= catalog.fresh_until
        ):
            raise ValueError("a fresh OpenRouter catalog snapshot is required")
        by_id = {model.provider_model_id: model for model in catalog.models}
        route_targets: list[ModelRouteTarget] = []
        for ordinal, selected in enumerate(selection.targets):
            model = by_id.get(selected.provider_model_id)
            # A priced route is the contract here; only subscription-CLI
            # catalogs carry no price, and none of them route through this.
            if model is None or not model.available or model.price is None:
                raise ValueError(
                    f"OpenRouter model is unavailable: {selected.provider_model_id}"
                )
            route_targets.append(
                ModelRouteTarget(
                    ordinal=ordinal,
                    harness=selected.harness,
                    provider_model_id=model.provider_model_id,
                    harbor_model_name=model.harbor_model_name,
                    price=model.price,
                    efforts=model.efforts,
                )
            )
        estimate = Decimal(selection.attempts) * sum(
            (
                budgeted_attempt_usd(target.price, selection.token_bound)
                for target in route_targets
            ),
            start=Decimal(0),
        )
        if estimate >= Decimal("1000000000000"):
            raise ValueError(
                "OpenRouter matrix estimate exceeds the durable route bound"
            )
        decision = ceiling.check(
            estimated_usd=_ceiling_float(estimate), spent_usd=spent_usd
        )
        if not decision.allowed:
            raise SpendRefused(decision)
        return ModelRoute(
            route_id=uuid4(),
            gateway_kind=GatewayKind.DIRECT_OPENROUTER,
            provider=CredentialProvider.OPENROUTER,
            credential_id=credential.credential_id,
            credential_source=credential.source,
            endpoint=catalog.endpoint,
            catalog_observed_at=catalog.observed_at,
            fresh_until=catalog.fresh_until,
            targets=tuple(route_targets),
            total_estimated_usd=estimate,
            runtime=ProviderRuntimeRoute(
                api_key_env="OPENROUTER_API_KEY",
                base_url_env="OPENROUTER_BASE_URL",
                base_url=catalog.endpoint,
            ),
        )

    async def finish_run(
        self, route: ModelRoute, usage: ObservedModelUsage
    ) -> ReconciliationResult:
        if usage.route_id != route.route_id:
            raise ValueError("usage route identity does not match admitted route")
        if usage.disposition is UsageDisposition.ABANDONED_BEFORE_ENQUEUE:
            rated = Decimal(0)
        else:
            assert usage.target_ordinal is not None
            try:
                target = route.targets[usage.target_ordinal]
            except IndexError as exc:
                raise ValueError("usage target is outside admitted route") from exc
            if target.ordinal != usage.target_ordinal:
                raise ValueError("usage target ordinal is not admitted")
            price = target.price
            written = usage.n_cache_write_tokens or 0
            uncached = usage.n_input_tokens - usage.n_cache_tokens - written
            cache_rate = (
                price.input_cache_read_usd_per_token
                if price.input_cache_read_usd_per_token is not None
                else price.input_usd_per_token
            )
            write_rate = (
                price.input_cache_write_usd_per_token
                if price.input_cache_write_usd_per_token is not None
                else price.input_usd_per_token
            )
            rated = (
                Decimal(uncached) * price.input_usd_per_token
                + Decimal(usage.n_cache_tokens) * cache_rate
                + Decimal(written) * write_rate
                + Decimal(usage.n_output_tokens) * price.output_usd_per_token
                + (price.request_usd or Decimal(0))
            )
        return ReconciliationResult(
            route_id=route.route_id,
            usage_id=usage.usage_id,
            snapshot_rated_cost_usd=rated,
            harbor_reported_cost_usd=usage.harbor_reported_cost_usd,
            provider_reported_cost_usd=None,
            cleanup_complete=True,
            replay=ReplayDisposition.NEW,
        )

    async def _one_flight(
        self, key: tuple[str, object], credential: ModelCredentialRef | None
    ) -> tuple[ModelCatalog, int]:
        """The catalog and the generation the flight started in (193): a joiner
        after `clear_cache` starts a fresh flight instead of adopting a stale one."""
        async with self._lock:
            task = self._flights.get(key)
            if task is None:
                generation = self._generation
                task = asyncio.create_task(self._refresh(key, credential, generation))
                self._flights[key] = task
                task.add_done_callback(
                    lambda done: (
                        self._flights.pop(key, None)
                        if self._flights.get(key) is done
                        else None
                    )
                )
        return await asyncio.shield(task)

    async def _refresh(
        self,
        key: tuple[str, object],
        credential: ModelCredentialRef | None,
        generation: int,
    ) -> tuple[ModelCatalog, int]:
        """Fetch and normalize the provider's list, stamped when its request is sent."""
        headers: dict[str, str] = {}
        if credential is not None:
            try:
                secret = await self._store.get(credential.secret_ref)
            except SecretNotFound as exc:
                raise _Failure(CatalogUnavailableReason.CREDENTIAL_UNUSABLE) from exc
            headers["Authorization"] = f"Bearer {secret}"
        endpoint = self._endpoint()
        parsed = urlsplit(endpoint)
        if parsed.scheme != "https" or parsed.hostname is None:
            raise _Failure(CatalogUnavailableReason.PROVIDER_UNAVAILABLE)
        try:
            async with asyncio.timeout(5):
                addresses = await self._resolver.resolve(parsed.hostname)
                if not addresses or any(
                    not ipaddress.ip_address(address).is_global for address in addresses
                ):
                    raise _Failure(CatalogUnavailableReason.PROVIDER_UNAVAILABLE)
                async with self._slots:
                    # Stamp at send: the store keeps the snapshot stamped newest.
                    sent_at = self._clock()
                    response = await self._transport.get(
                        f"{endpoint}/models",
                        headers=headers,
                        resolved_ip=addresses[0],
                        server_hostname=parsed.hostname,
                        follow_redirects=False,
                        timeout=5,
                    )
        except _Failure:
            raise
        except (TimeoutError, httpx.TimeoutException) as exc:
            raise _Failure(CatalogUnavailableReason.PROVIDER_TIMEOUT) from exc
        except Exception as exc:
            raise _Failure(CatalogUnavailableReason.PROVIDER_UNAVAILABLE) from exc
        if response.status_code in {401, 403}:
            raise _Failure(CatalogUnavailableReason.CREDENTIAL_UNUSABLE)
        if response.status_code == 429:
            retry_after = response.headers.get("retry-after", "0")
            try:
                delay = float(retry_after)
            except ValueError:
                try:
                    delay = (
                        parsedate_to_datetime(retry_after) - self._clock()
                    ).total_seconds()
                except (TypeError, ValueError):
                    delay = 0
            # A cleared flight leaves no deadline, and a keyless read holds none.
            if credential is not None and generation == self._generation:
                now = self._clock()
                # Every edited key is a new cache key; drop the lapsed deadlines.
                for lapsed in [k for k, at in self._retry_at.items() if at <= now]:
                    del self._retry_at[lapsed]
                self._retry_at[key] = now + timedelta(
                    seconds=min(30.0, max(0.0, delay))
                )
            raise _Failure(CatalogUnavailableReason.PROVIDER_RATE_LIMITED)
        if response.status_code != 200:
            raise _Failure(CatalogUnavailableReason.PROVIDER_UNAVAILABLE)
        if generation == self._generation:  # a stale flight owns no deadline either
            self._retry_at.pop(key, None)
        catalog, _dropped = _normalize(response.body, credential, endpoint, sent_at)
        return catalog, generation

    def _fallback(
        self,
        key: tuple[str, object],
        credential: ModelCredentialRef | None,
        freshness: FreshnessRequirement,
        failure: CatalogUnavailableReason,
    ) -> ModelCatalog:
        cached = self._cache.get(key)
        now = self._clock()
        if cached is None:
            return self._unavailable(credential, failure)
        catalog = cached[0]
        self._cache.move_to_end(key)
        if catalog.fresh_until and now < catalog.fresh_until:
            return catalog
        if freshness is FreshnessRequirement.DISPLAY_ALLOW_STALE and (
            catalog.stale_until and now < catalog.stale_until
        ):
            return replace(
                catalog,
                freshness=CatalogFreshness.STALE,
                reason=CatalogUnavailableReason.CACHE_EXPIRED,
                models=tuple(
                    replace(
                        model,
                        availability_reason=CatalogUnavailableReason.CACHE_EXPIRED,
                    )
                    for model in catalog.models
                ),
            )
        self._cache_remove(key)
        return self._unavailable(credential, CatalogUnavailableReason.CACHE_EXPIRED)

    def _unavailable(
        self,
        credential: ModelCredentialRef | None,
        reason: CatalogUnavailableReason,
    ) -> ModelCatalog:
        return ModelCatalog(
            provider=CredentialProvider.OPENROUTER,
            credential_id=credential.credential_id if credential is not None else None,
            endpoint=self._url or "",
            freshness=CatalogFreshness.UNAVAILABLE,
            models=(),
            observed_at=None,
            fresh_until=None,
            stale_until=None,
            reason=reason,
        )

    def clear_cache(self) -> None:
        """ "Refresh now" (193): drop every cached catalog, credentialed or public."""
        self._cache.clear()
        self._weight = 0
        self._retry_at.clear()
        self._generation += 1
        self._flights.clear()  # running flights finish unjoined and uncached

    def _cache_put(self, key: tuple[str, object], catalog: ModelCatalog) -> None:
        weight = sum(
            len(model.provider_model_id) + len(model.display_name) + 256
            for model in catalog.models
        )
        self._cache_remove(key)
        self._cache[key] = catalog, weight
        self._weight += weight
        while len(self._cache) > 128 or self._weight > 64 * 1024 * 1024:
            _, (_, removed) = self._cache.popitem(last=False)
            self._weight -= removed

    def _cache_remove(self, key: tuple[str, object]) -> None:
        removed = self._cache.pop(key, None)
        if removed:
            self._weight -= removed[1]


__all__ = [
    "CatalogTransport",
    "DirectOpenRouterGateway",
    "HttpResponse",
    "HttpxCatalogTransport",
    "Resolver",
    "SystemResolver",
]
