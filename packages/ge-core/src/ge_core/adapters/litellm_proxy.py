"""LiteLLM proxy control-plane adapter and harness runtime channels."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import replace
from datetime import datetime
from decimal import Decimal, InvalidOperation
from ipaddress import ip_address
from time import monotonic
from typing import Any
from urllib.parse import quote, urlsplit
from uuid import UUID

import httpx
from pydantic import BaseModel, Field, SecretStr

from ge_core.adapters.cheaperinference_catalog import (
    cheaperinference_price_is_fresh,
)
from ge_core.models.platform_gateway_providers import (
    CACHE_CONTROL_INJECTION_POINTS,
    PlatformGatewayProvider,
)
from ge_core.models.sampling import SamplingValues, gateway_defaults
from ge_core.ports.gateway_route import GatewayRuntime, GatewayUsage, ProviderUsage
from ge_core.ports.model_gateway import (
    CatalogModel,
    CatalogUnavailableReason,
    ModelPrice,
)
from ge_core.scrubber import (
    CredentialTooShort,
    is_sensitive_key,
    require_credential_shape,
)
from ge_core.scrubber import scrub as shape_scrub

logger = logging.getLogger(__name__)
# Seen on 1.97.0, still in the 1.100.4 source: delete -> "Model with id=<x> not
# found in db", update -> "Authentication Error, model not found".
#: The model_info fields a sync must land for admission to stay fresh (420).
_PRICING_INFO_KEYS = (
    "pricing_checked_at",
    "pricing_version",
    "input_cost_per_token",
    "output_cost_per_token",
    "cache_read_input_token_cost",
    "cache_creation_input_token_cost",
)


def rotated_model_id(info: Mapping[str, Any]) -> str:
    """A row id that changes with the pricing stamp, so a rotation never
    collides with the id it replaces."""
    stamp = f"{info.get('pricing_version', '')}|{info.get('pricing_checked_at', '')}"
    return f"{info['id']}@{hashlib.sha256(stamp.encode()).hexdigest()[:12]}"


_MISSING_MODEL = re.compile(r"(Model with id=\S+ not found in db|, model not found$)")
_PLATFORM_CATALOG_CACHE_SECONDS = 30.0
IdentityTokenProvider = Callable[[], Awaitable[str]]


def _with_price_freshness(models: tuple[CatalogModel, ...]) -> tuple[CatalogModel, ...]:
    """Mark held rows priced past freshness `CACHE_EXPIRED`, as a fresh load does."""
    return tuple(
        replace(model, availability_reason=CatalogUnavailableReason.CACHE_EXPIRED)
        if model.availability_reason is None
        and model.price is not None
        and not cheaperinference_price_is_fresh(model.price.observed_at)
        else model
        for model in models
    )


def _secret_values(value: Any, key: str = "") -> list[str]:
    """Every string under a credential-named key, so an echo of it is masked exactly."""
    if isinstance(value, Mapping):
        return [s for k, v in value.items() for s in _secret_values(v, str(k))]
    if isinstance(value, list | tuple):
        return [s for item in value for s in _secret_values(item, key)]
    return [value] if isinstance(value, str) and value and is_sensitive_key(key) else []


def _gateway_text(body: str, sent: list[str]) -> str:
    """The gateway's text with sent secrets masked; empty when scrub could not mask one
    (too short or uniform), so no log or error ever carries a sent value."""
    said = shape_scrub(body, sent)
    return "" if any(s in said for s in sent) else said


class LiteLlmProxyError(RuntimeError):
    """A sanitized proxy transport or HTTP failure."""

    def __init__(
        self, message: str, *, status_code: int | None = None, detail: str | None = None
    ) -> None:
        """Keep the HTTP status and the gateway's scrubbed error text for logs."""
        super().__init__(message)
        self.status_code = status_code
        #: The gateway's own error text, scrubbed and capped, for logs only.
        self.detail = detail


class LiteLlmProxyContractError(LiteLlmProxyError):
    """The proxy answered successfully with an unusable payload."""


#: How long a minted virtual key lives; the gateway refuses it afterwards.
VIRTUAL_KEY_DAYS = 16


class VirtualKeyRequest(BaseModel):
    job_id: UUID
    trial_id: UUID | None = None
    user_id: str = Field(min_length=1)
    model: str = Field(min_length=1)
    #: A key outlives one Batch phase at its ceiling, 2 days queued and 14 run
    #: (cloud.google.com/batch/quotas); the terminal sweep revokes it. Two phases at the
    #: ceiling would need 32 days, but the longest task declares 24 h (258 run-group
    #: tasks, checked 2026-10-29).
    duration: str = Field(default=f"{VIRTUAL_KEY_DAYS}d", min_length=1)
    extra_models: tuple[str, ...] = ()
    #: Requested name -> gateway entry: the key asks for the real model and the
    #: gateway serves it from the login's own entry (measured on 1.97.0).
    aliases: Mapping[str, str] = Field(default_factory=dict)


class ModelRegistration(BaseModel):
    """One self-hosted model as a LiteLLM deployment (ticket 144)."""

    alias: str = Field(min_length=1, max_length=120)
    #: LiteLLM upstream, ``openai/<model id as the server reports it>``.
    upstream_model: str = Field(min_length=1)
    api_base: str = Field(min_length=1)
    api_key: SecretStr | None = None
    user_id: str = Field(min_length=1)
    endpoint_id: UUID
    #: The model's set values; LiteLLM sends each when a request carries none.
    sampling: SamplingValues = Field(default_factory=dict)
    #: The server's reasoning style, which names the switch `sampling`'s reasoning sets.
    reasoning_style: str | None = None

    def payload(self) -> dict[str, Any]:
        key = self.api_key.get_secret_value() if self.api_key else "none"
        return {
            "model_name": self.alias,
            "litellm_params": {
                "model": self.upstream_model,
                "api_base": self.api_base,
                "api_key": key,
                # Local servers reject reasoning_effort and friends; a judge
                # is certified per model, never assumed (ticket 144 probes).
                "drop_params": True,
                "input_cost_per_token": 0.0,
                "output_cost_per_token": 0.0,
                **gateway_defaults(self.sampling, self.reasoning_style),
            },
            "model_info": {
                "id": self.alias,
                "ge_user_id": self.user_id,
                "ge_endpoint_id": str(self.endpoint_id),
                "ge_provenance": "self_hosted",
            },
        }


class ByokModelRegistration(BaseModel):
    """One own-key gateway entry and the cache points its requests send."""

    alias: str = Field(min_length=1, max_length=120)
    upstream_model: str = Field(min_length=1, max_length=500)
    api_base: str = Field(min_length=1, max_length=2048)
    api_key: SecretStr
    input_cost_per_token: float = Field(ge=0, allow_inf_nan=False)
    output_cost_per_token: float = Field(ge=0, allow_inf_nan=False)
    cache_read_input_token_cost: float | None = Field(
        default=None, ge=0, allow_inf_nan=False
    )
    cache_creation_input_token_cost: float | None = Field(
        default=None, ge=0, allow_inf_nan=False
    )
    #: LiteLLM marks the request's cache points when the client marked none.
    cache_markers: bool = False
    #: The rule's points. Absent keeps the default pair when cache_markers is set.
    cache_control_injection_points: list[dict[str, Any]] | None = None
    #: Request fields LiteLLM drops on this entry; absent drops none.
    additional_drop_params: list[str] | None = None

    def payload(self) -> dict[str, Any]:
        """The LiteLLM body. Explicit points win over the default pair."""
        params: dict[str, Any] = {
            "model": self.upstream_model,
            "api_base": self.api_base,
            "api_key": self.api_key.get_secret_value(),
            "drop_params": True,
            "input_cost_per_token": self.input_cost_per_token,
            "output_cost_per_token": self.output_cost_per_token,
        }
        if self.cache_read_input_token_cost is not None:
            params["cache_read_input_token_cost"] = self.cache_read_input_token_cost
        if self.cache_creation_input_token_cost is not None:
            params["cache_creation_input_token_cost"] = (
                self.cache_creation_input_token_cost
            )
        points = self.cache_control_injection_points
        if points is None and self.cache_markers:
            points = [dict(point) for point in CACHE_CONTROL_INJECTION_POINTS]
        if points is not None:
            params["cache_control_injection_points"] = [dict(point) for point in points]
        if self.additional_drop_params:
            params["additional_drop_params"] = list(self.additional_drop_params)
        return {
            "model_name": self.alias,
            "litellm_params": params,
            "model_info": {
                "id": self.alias,
                "ge_provenance": "byo_api_key",
            },
        }


class VirtualKeyGrant(BaseModel):
    secret: SecretStr
    token_id: str = Field(min_length=1)
    key_alias: str = Field(min_length=1)
    max_budget_usd: float | None = Field(default=None, gt=0, allow_inf_nan=False)


def validated_runtime_base_url(base_url: str) -> str:
    """The container-facing gateway address: a bare http(s) origin, no path."""
    parsed = urlsplit(base_url.strip())
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.path.strip("/")
        or parsed.query
        or parsed.fragment
    ):
        raise LiteLlmProxyContractError(
            "LiteLLM runtime base URL must be a bare http(s) origin"
        )
    return f"{parsed.scheme}://{parsed.netloc}"


def _count(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    return int(value) if value > 0 else 0


def _amount(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    return float(value) if value > 0 else 0.0


def _object(value: object) -> Mapping[str, Any]:
    """A JSON object, parsing a string; anything else is empty."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    if isinstance(value, Mapping):
        return value
    return {}


def _served_by(metadata: Mapping[str, Any]) -> str | None:
    """The stamped serving provider, or None when the row names none."""
    provider = _object(metadata.get("spend_logs_metadata")).get("served_by")
    if isinstance(provider, str) and provider:
        return provider
    return None


def _detail_token(metadata: Mapping[str, Any], key: str) -> int | None:
    """One prompt-detail count, or None when this row does not report it."""
    details = _object(
        _object(metadata.get("usage_object")).get("prompt_tokens_details")
    )
    if key not in details:
        return None
    value = details[key]
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _sum_if_complete(values: list[int | None]) -> int | None:
    """The sum when every row reported a count, otherwise None."""
    if any(value is None for value in values):
        return None
    return sum(value for value in values if value is not None)


def _provider_usage(rows: Sequence[Mapping[str, Any]]) -> tuple[ProviderUsage, ...]:
    """Group stamped rows by model and serving provider."""
    grouped: dict[tuple[str, str], list[tuple[int, int | None, int | None]]] = {}
    for row in rows:
        metadata = _object(row.get("metadata"))
        provider = _served_by(metadata)
        model = row.get("model")
        if provider is None or not isinstance(model, str) or not model:
            continue
        grouped.setdefault((model, provider), []).append(
            (
                _count(row.get("prompt_tokens")),
                _detail_token(metadata, "cached_tokens"),
                _detail_token(metadata, "cache_write_tokens"),
            )
        )
    return tuple(
        ProviderUsage(
            model=model,
            provider=provider,
            calls=len(items),
            prompt_tokens=sum(item[0] for item in items),
            cached_tokens=_sum_if_complete([item[1] for item in items]),
            cache_write_tokens=_sum_if_complete([item[2] for item in items]),
        )
        for (model, provider), items in sorted(grouped.items())
    )


class LiteLlmProxyClient:
    def __init__(
        self,
        *,
        base_url: str,
        master_key: str,
        http: httpx.AsyncClient | None = None,
        timeout_seconds: float = 10.0,
        runtime_base_url: str | None = None,
        identity_token_provider: IdentityTokenProvider | None = None,
    ) -> None:
        self._base_url = self._validated_base_url(base_url)
        self._runtime_base_url = (
            self._validated_runtime_base_url(runtime_base_url)
            if runtime_base_url
            else self._base_url
        )
        self._master_key = master_key
        self._http = http
        self._timeout = timeout_seconds
        self._identity_token_provider = identity_token_provider
        self._platform_model_cache: dict[
            str, tuple[float, tuple[CatalogModel, ...]]
        ] = {}
        self._platform_model_error_cache: dict[
            str, tuple[float, LiteLlmProxyError]
        ] = {}
        self._platform_model_locks: dict[str, asyncio.Lock] = {}
        self._platform_refreshes: dict[str, asyncio.Task[None]] = {}
        # Providers whose last change reached no page; the next refresh wakes them.
        self._platform_wakes_owed: set[str] = set()

    async def is_ready(self) -> bool:
        try:
            response = await self._request("GET", "/health/readiness")
        except LiteLlmProxyError:
            return False
        return response.status_code == 200

    async def mint_virtual_key(self, request: VirtualKeyRequest) -> VirtualKeyGrant:
        alias = f"ge-job-{request.job_id}"
        if request.trial_id is not None:
            alias += f"-trial-{request.trial_id}"
        metadata = {"job_id": str(request.job_id), "user_id": request.user_id}
        if request.trial_id is not None:
            metadata["trial_id"] = str(request.trial_id)
        return await self.mint_scoped_key(
            alias=alias,
            models=(request.model, *request.extra_models),
            max_budget_usd=None,
            duration=request.duration,
            metadata=metadata,
            aliases=request.aliases,
        )

    async def mint_scoped_key(
        self,
        *,
        alias: str,
        models: Sequence[str],
        max_budget_usd: float | None,
        duration: str | None,
        metadata: Mapping[str, str],
        aliases: Mapping[str, str] | None = None,
        key: str | None = None,
        blocked: bool = False,
    ) -> VirtualKeyGrant:
        """Create a key limited to `models`, its text `key` or else LiteLLM's choice.
        A `blocked` key refuses every call until `unblock_virtual_key`."""
        payload: dict[str, Any] = {
            "key_alias": alias,
            "models": list(dict.fromkeys(models)),
            "metadata": dict(metadata),
            "key_type": "llm_api",
        }
        if key is not None:
            payload["key"] = key
        if blocked:
            payload["blocked"] = True
        if duration is not None:
            payload["duration"] = duration
        if aliases:
            payload["aliases"] = dict(aliases)
        if max_budget_usd is not None:
            payload["max_budget"] = max_budget_usd
        response = await self._request("POST", "/key/generate", json=payload)
        data = self._json_object(response, endpoint="/key/generate")
        secret = self._nonempty_string(data.get("key")) or self._nonempty_string(
            data.get("token")
        )
        token_id = self._nonempty_string(data.get("token_id"))
        contract_error: str | None = None
        if secret is None:
            contract_error = "LiteLLM /key/generate returned no recoverable key"
        elif token_id is None:
            contract_error = "LiteLLM /key/generate returned no token identifier"
        if contract_error is not None:
            cleanup_identifier = secret or token_id
            if cleanup_identifier is not None:
                await self._best_effort_revoke(cleanup_identifier, alias=alias)
            raise LiteLlmProxyContractError(contract_error)
        assert secret is not None and token_id is not None
        try:
            require_credential_shape(secret)
        except CredentialTooShort:
            await self._best_effort_revoke(token_id, alias=alias)
            raise LiteLlmProxyContractError(
                "LiteLLM /key/generate returned an unsafe runtime key"
            ) from None
        return VirtualKeyGrant(
            secret=SecretStr(secret),
            token_id=token_id,
            key_alias=alias,
            max_budget_usd=max_budget_usd,
        )

    async def set_named_credential(
        self, name: str, values: Mapping[str, str], *, info: Mapping[str, str]
    ) -> None:
        """Create or overwrite one named credential; a create that loses a race to
        another create is a 500 here, so it is overwritten instead."""
        body = {
            "credential_name": name,
            "credential_info": dict(info),
            "credential_values": dict(values),
        }
        response = await self._request(
            "PATCH", f"/credentials/{name}", json=body, accept_missing_credential=True
        )
        if response.status_code != httpx.codes.NOT_FOUND:
            return
        try:
            await self._request("POST", "/credentials", json=body)
        except LiteLlmProxyError:
            await self._request("PATCH", f"/credentials/{name}", json=body)

    async def add_model(
        self,
        registration: ModelRegistration | ByokModelRegistration,
    ) -> None:
        """Upsert one deployment without a delete window (live 1.97.0: a second
        /model/new on one id is a 500; /model/update on a missing id says so)."""
        payload = registration.payload()
        # Only a self-hosted refresh row has a live copy to fall back on; a per-job
        # BYOK route launches right after, so its saved-not-live answer stays an error.
        refresh = isinstance(registration, ModelRegistration)
        # Review (2026-10-05): for a refresh row a "saved to the database" 500 counts
        # as registered by design; the write is durable and each pod serves it after
        # its own reload interval, so the model stays visible ("dont hide models").
        response = await self._request(
            "POST",
            "/model/update",
            json=payload,
            accept_missing_model=True,
            accept_saved_not_live=refresh,
        )
        if self._is_missing_model_response(response):
            await self._request(
                "POST", "/model/new", json=payload, accept_saved_not_live=refresh
            )

    async def delete_model(self, alias: str) -> None:
        await self._request(
            "POST", "/model/delete", json={"id": alias}, accept_missing_model=True
        )

    async def upsert_platform_model(
        self, payload: Mapping[str, Any], *, existing_ids: Sequence[str] = ()
    ) -> str:
        """Upsert an operator provider row without placing its secret in the DB;
        returns `created`, `updated` or `rotated` (420: see `_model_info_applied`)."""
        requested = dict(payload)
        info = dict(payload["model_info"])
        if not existing_ids:
            await self._request("POST", "/model/new", json=requested)
            return "created"
        target = rotated_model_id(info)
        if target in existing_ids:
            # An interrupted rotation already created the row: update it so
            # non-pricing metadata lands, then finish its cleanup (428 r2).
            await self._request(
                "POST",
                "/model/update",
                json={**payload, "model_info": {**info, "id": target}},
                accept_missing_model=True,
            )
            await self._delete_others(existing_ids, keep=target)
            return "rotated"
        # The live gateway's /model/update answers 200 and keeps the old
        # model_info (prices, pricing_checked_at): apply it under the row's id
        # and, when the answer still carries the old values, rotate the row.
        requested["model_info"] = {**info, "id": existing_ids[0]}
        response = await self._request(
            "POST", "/model/update", json=requested, accept_missing_model=True
        )
        if self._is_missing_model_response(response):
            await self._request("POST", "/model/new", json=payload)
            return "created"
        if self._model_info_applied(response, info):
            await self._delete_others(existing_ids, keep=existing_ids[0])
            return "updated"
        rotated = {**payload, "model_info": {**info, "id": target}}
        await self._request("POST", "/model/new", json=rotated)
        await self._delete_others(existing_ids, keep=target)
        return "rotated"

    async def _delete_others(self, ids: Sequence[str], *, keep: str) -> None:
        """Leave one row for the alias; a duplicate is an interrupted rotation."""
        for row_id in ids:
            if row_id != keep:
                await self.delete_model(row_id)

    @staticmethod
    def _model_info_applied(response: httpx.Response, info: Mapping[str, Any]) -> bool:
        """Whether the gateway's reply carries the pricing fields we sent."""
        try:
            payload = response.json()
        except ValueError:
            return False
        served = payload.get("model_info") if isinstance(payload, Mapping) else None
        if not isinstance(served, Mapping):
            return False
        return all(served.get(key) == info.get(key) for key in _PRICING_INFO_KEYS)

    async def platform_model_names(self, provider: PlatformGatewayProvider) -> set[str]:
        return set(await self.platform_model_ids(provider))

    async def platform_model_ids(
        self, provider: PlatformGatewayProvider
    ) -> dict[str, list[str]]:
        """Every row id per model name; a crashed rotation can leave two."""
        ids: dict[str, list[str]] = {}
        for row in await self._platform_model_rows(provider):
            name = row.get("model_name")
            row_id = row["model_info"].get("id")
            if isinstance(name, str) and isinstance(row_id, str):
                ids.setdefault(name, []).append(row_id)
        return ids

    async def platform_models(
        self,
        provider: PlatformGatewayProvider,
        *,
        on_change: Callable[[], Awaitable[None]] | None = None,
    ) -> tuple[CatalogModel, ...]:
        """One platform provider's synced gateway rows; an expired one is served while
        one background refresh runs, which awaits `on_change` when the rows changed."""
        # A failing gateway keeps the last listing served, each failed refresh logged,
        # so the roster shows the rows the gateway last confirmed.
        cached = self._platform_model_cache.get(provider.id)
        now = monotonic()
        if cached is not None:
            if now >= cached[0]:
                self._refresh_platform_models_beside(provider, now, on_change)
            return _with_price_freshness(cached[1])
        cached_error = self._platform_model_error_cache.get(provider.id)
        if cached_error is not None and now < cached_error[0]:
            raise type(cached_error[1])(
                str(cached_error[1]), status_code=cached_error[1].status_code
            )
        lock = self._platform_model_locks.setdefault(provider.id, asyncio.Lock())
        async with lock:
            cached = self._platform_model_cache.get(provider.id)
            now = monotonic()
            if cached is not None and now < cached[0]:
                return _with_price_freshness(cached[1])
            cached_error = self._platform_model_error_cache.get(provider.id)
            if cached_error is not None and now < cached_error[0]:
                raise type(cached_error[1])(
                    str(cached_error[1]), status_code=cached_error[1].status_code
                )
            try:
                # The load holds this lock for at most one client timeout, and a
                # timeout is cached for 30 s like any other failure.
                models = await self._load_platform_models(provider)
            except TimeoutError:
                error = LiteLlmProxyError("LiteLLM platform catalog timed out")
                self._platform_model_error_cache[provider.id] = (
                    monotonic() + _PLATFORM_CATALOG_CACHE_SECONDS,
                    error,
                )
                raise error from None
            except LiteLlmProxyError as error:
                self._platform_model_error_cache[provider.id] = (
                    monotonic() + _PLATFORM_CATALOG_CACHE_SECONDS,
                    error,
                )
                raise
            self._platform_model_error_cache.pop(provider.id, None)
            self._platform_model_cache[provider.id] = (
                now + _PLATFORM_CATALOG_CACHE_SECONDS,
                models,
            )
            return models

    def _refresh_platform_models_beside(
        self,
        provider: PlatformGatewayProvider,
        now: float,
        on_change: Callable[[], Awaitable[None]] | None,
    ) -> None:
        """Start one refresh of an expired listing, unless one runs or the last failed
        within the cache window."""
        lock = self._platform_model_locks.setdefault(provider.id, asyncio.Lock())
        failed = self._platform_model_error_cache.get(provider.id)
        if provider.id in self._platform_refreshes or (
            failed is not None and now < failed[0]
        ):
            return
        task = asyncio.create_task(
            self._refresh_platform_models(provider, lock, on_change)
        )
        self._platform_refreshes[provider.id] = task
        task.add_done_callback(
            lambda _: self._platform_refreshes.pop(provider.id, None)
        )

    async def _refresh_platform_models(
        self,
        provider: PlatformGatewayProvider,
        lock: asyncio.Lock,
        on_change: Callable[[], Awaitable[None]] | None,
    ) -> None:
        """Replace the listing on success; on failure keep it and note the error, so
        reads keep the last listing and the next try waits out the cache window."""
        async with lock:
            try:
                # No read waits on this load, so only the client timeout bounds it.
                models = await self._load_platform_models(provider)
            except Exception as error:  # noqa: BLE001 -- any failure waits out the window
                logger.warning(
                    "platform gateway catalog refresh failed for %s: %s",
                    provider.id,
                    error,
                )
                self._platform_model_error_cache[provider.id] = (
                    monotonic() + _PLATFORM_CATALOG_CACHE_SECONDS,
                    LiteLlmProxyError(
                        str(error) or "LiteLLM platform catalog timed out"
                    ),
                )
                return
            self._platform_model_error_cache.pop(provider.id, None)
            before = self._platform_model_cache.get(provider.id)
            self._platform_model_cache[provider.id] = (
                monotonic() + _PLATFORM_CATALOG_CACHE_SECONDS,
                models,
            )
        changed = before is None or before[1] != models
        if on_change is None or not (
            changed or provider.id in self._platform_wakes_owed
        ):
            return
        # The read that started this refresh already answered with the old rows.
        try:
            await on_change()
        except Exception as error:  # noqa: BLE001 -- the listing stands; the next refresh wakes
            self._platform_wakes_owed.add(provider.id)
            logger.warning(
                "platform catalog wake failed for %s: %s", provider.id, error
            )
        else:
            self._platform_wakes_owed.discard(provider.id)

    async def _load_platform_models(
        self, provider: PlatformGatewayProvider
    ) -> tuple[CatalogModel, ...]:
        """One provider's gateway rows as catalog models, fetched within one client
        timeout, since httpx times each read alone and a drip-fed answer never ends."""
        async with asyncio.timeout(self._timeout):
            rows = await self._platform_model_rows(provider)
        models: list[CatalogModel] = []
        for row in rows:
            alias = row.get("model_name")
            info = row.get("model_info")
            if not isinstance(alias, str) or not isinstance(info, Mapping):
                continue
            observed_at = self._datetime(info.get("pricing_checked_at"))
            price = self._model_price(info, observed_at)
            if observed_at is None or not cheaperinference_price_is_fresh(observed_at):
                availability_reason = CatalogUnavailableReason.CACHE_EXPIRED
            elif price is None:
                availability_reason = CatalogUnavailableReason.INVALID_RESPONSE
            else:
                availability_reason = None
            context = info.get("context_window")
            models.append(
                CatalogModel(
                    provider_model_id=alias,
                    harbor_model_name=f"openai/{alias}",
                    provider=provider.id,
                    display_name=str(info.get("display_name") or alias),
                    context_length=(
                        context if isinstance(context, int) and context > 0 else None
                    ),
                    price=price,
                    availability_reason=availability_reason,
                )
            )
        return tuple(sorted(models, key=lambda model: model.provider_model_id))

    async def _platform_model_rows(
        self, provider: PlatformGatewayProvider
    ) -> list[Mapping[str, Any]]:
        response = await self._request("GET", "/model/info")
        data = self._json_object(response, endpoint="/model/info").get("data")
        if not isinstance(data, list):
            raise LiteLlmProxyContractError(
                "LiteLLM /model/info returned no model list"
            )
        return [
            row
            for row in data
            if isinstance(row, Mapping)
            and isinstance(row.get("model_info"), Mapping)
            and row["model_info"].get("ge_platform_provider") == provider.id
        ]

    @staticmethod
    def _datetime(value: object) -> datetime | None:
        if not isinstance(value, str):
            return None
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo is not None else None

    @staticmethod
    def _decimal(value: object) -> Decimal | None:
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            return None
        try:
            parsed = Decimal(str(value))
        except InvalidOperation:
            return None
        return parsed if parsed.is_finite() and parsed >= 0 else None

    @classmethod
    def _model_price(
        cls, info: Mapping[str, Any], observed_at: datetime | None
    ) -> ModelPrice | None:
        input_price = cls._decimal(info.get("input_cost_per_token"))
        output_price = cls._decimal(info.get("output_cost_per_token"))
        if input_price is None or output_price is None or observed_at is None:
            return None
        try:
            return ModelPrice(
                input_usd_per_token=input_price,
                output_usd_per_token=output_price,
                input_cache_read_usd_per_token=cls._decimal(
                    info.get("cache_read_input_token_cost")
                ),
                input_cache_write_usd_per_token=cls._decimal(
                    info.get("cache_creation_input_token_cost")
                ),
                observed_at=observed_at,
            )
        except ValueError:
            return None

    async def revoke_virtual_key(self, key: str) -> None:
        await self._request(
            "POST", "/key/delete", json={"keys": [key]}, accept_missing_key=True
        )

    async def unblock_virtual_key(self, key: str) -> None:
        """Let a key minted blocked serve calls; LiteLLM hashes an `sk-` key to find
        its token, and a missing key raises."""
        await self._request("POST", "/key/unblock", json={"key": key})

    async def revoke_virtual_key_alias(self, alias: str) -> None:
        """Delete every key under `alias` when /key/list finds one. LiteLLM logs a
        delete that finds no key as two ERROR tracebacks, so none is sent then."""
        # A found key is deleted by alias, so a mint since the lookup goes too; a mint
        # after an empty lookup needs its caller to ask again, as stop_se_key does.
        if await self._alias_has_key(alias):
            await self._request(
                "POST",
                "/key/delete",
                json={"key_aliases": [alias]},
                accept_missing_key=True,
            )

    async def _alias_has_key(self, alias: str) -> bool:
        """Whether /key/list holds a key whose alias is exactly `alias`, reading
        each page of at most 100, LiteLLM's own limit, until one is found."""
        page = 1
        while True:
            query = (
                f"key_alias={quote(alias, safe='')}&size=100&page={page}"
                "&return_full_object=true&substring_matching=false"
            )
            response = await self._request("GET", f"/key/list?{query}")
            data = self._json_object(response, endpoint="/key/list")
            keys, pages = data.get("keys"), data.get("total_pages")
            # bool subclasses int; a boolean or negative page count must not end it.
            if (
                not isinstance(keys, list)
                or not isinstance(pages, int)
                or isinstance(pages, bool)
                or pages < 0
            ):
                raise LiteLlmProxyContractError(
                    "LiteLLM /key/list returned no key list"
                )
            # A row whose alias is missing cannot be confirmed, so the revoke fails.
            aliases = [
                key.get("key_alias") if isinstance(key, Mapping) else None
                for key in keys
            ]
            if not all(isinstance(found, str) for found in aliases):
                raise LiteLlmProxyContractError(
                    "LiteLLM /key/list returned no key list"
                )
            # A gateway that matched the alias loosely must not cause a delete.
            if alias in aliases:
                return True
            if page >= pages:
                return False
            page += 1

    async def _best_effort_revoke(self, identifier: str, *, alias: str) -> None:
        try:
            await self.revoke_virtual_key(identifier)
        except LiteLlmProxyError as exc:
            logger.error(
                "could not revoke malformed key response for %s: %s", alias, exc
            )

    async def key_usage(self, token_id: str) -> GatewayUsage | None:
        """Requests, tokens and spend LiteLLM logged for one virtual key; None
        when the proxy returned no log list (spend logs disabled or unknown key)."""
        endpoint = f"/spend/logs?api_key={quote(token_id, safe='')}"
        response = await self._request("GET", endpoint)
        try:
            rows = response.json()
        except ValueError:
            return None
        if isinstance(rows, Mapping):
            rows = rows.get("data")
        if not isinstance(rows, list):
            return None
        requests = prompt = completion = failed = 0
        spend = 0.0
        counted: list[Mapping[str, Any]] = []
        for row in rows:
            if not isinstance(row, Mapping):
                continue
            counted.append(row)
            requests += 1
            prompt += _count(row.get("prompt_tokens"))
            completion += _count(row.get("completion_tokens"))
            spend += _amount(row.get("spend"))
            if str(row.get("status") or "").lower() == "failure":
                failed += 1
        return GatewayUsage(
            requests=requests,
            prompt_tokens=prompt,
            completion_tokens=completion,
            spend_usd=round(spend, 8),
            failed_requests=failed,
            providers=_provider_usage(counted),
        )

    def runtime_env(self, key: str) -> dict[str, str]:
        return self.runtime(key).as_env()

    def runtime(self, key: str) -> GatewayRuntime:
        return GatewayRuntime(key=key, base_url=self._runtime_base_url)

    @staticmethod
    def _validated_runtime_base_url(base_url: str) -> str:
        return validated_runtime_base_url(base_url)

    @property
    def base_url(self) -> str:
        return self._base_url

    async def _request(
        self,
        method: str,
        endpoint: str,
        *,
        json: Mapping[str, Any] | None = None,
        accept_missing_key: bool = False,
        accept_missing_model: bool = False,
        accept_missing_credential: bool = False,
        accept_saved_not_live: bool = False,
    ) -> httpx.Response:
        """Token fetch, then request, each within the client timeout; a failure raises a
        scrubbed `LiteLlmProxyError` unless an `accept_*` flag admits that response."""
        headers = {"Authorization": f"Bearer {self._master_key}"}
        if self._identity_token_provider is not None:
            try:
                # The token fetch is one more network step, held to the client timeout.
                async with asyncio.timeout(self._timeout):
                    token = await self._identity_token_provider()
                headers["X-Serverless-Authorization"] = f"Bearer {token}"
            except Exception as exc:  # noqa: BLE001 -- scrubbed cause only; raw chain dropped (Codex P1)
                cause = shape_scrub(f"{type(exc).__name__}: {exc}")[:300]
                raise LiteLlmProxyError(
                    f"LiteLLM identity token was unavailable: {cause}"
                ) from None
        try:
            if self._http is not None:
                response = await self._http.request(
                    method,
                    f"{self._base_url}{endpoint}",
                    headers=headers,
                    json=json,
                    timeout=self._timeout,
                )
            else:
                async with httpx.AsyncClient(timeout=self._timeout) as client:
                    response = await client.request(
                        method,
                        f"{self._base_url}{endpoint}",
                        headers=headers,
                        json=json,
                    )
            missing_key = accept_missing_key and self._is_missing_key_response(response)
            missing_model = accept_missing_model and self._is_missing_model_response(
                response
            )
            missing_credential = (
                accept_missing_credential
                and response.status_code == httpx.codes.NOT_FOUND
            )
            saved = accept_saved_not_live and self._is_saved_not_live_response(response)
            if saved:
                # The write is durable; a degraded pod is still worth seeing.
                said = _gateway_text(
                    response.text, [self._master_key, *_secret_values(json)]
                )
                logger.warning(
                    "gateway saved %s but its pod lagged: %s", endpoint, said[:600]
                )
            if not (missing_key or missing_model or missing_credential or saved):
                response.raise_for_status()
        except httpx.HTTPError as exc:
            status = (
                exc.response.status_code
                if isinstance(exc, httpx.HTTPStatusError)
                else None
            )
            suffix = (
                f" returned HTTP {status}" if status is not None else " was unreachable"
            )
            body = exc.response.text if isinstance(exc, httpx.HTTPStatusError) else ""
            detail = _gateway_text(body, [self._master_key, *_secret_values(json)])
            raise LiteLlmProxyError(
                f"LiteLLM {endpoint}{suffix}",
                status_code=status,
                detail=detail[:300] or None,
            ) from None
        return response

    @staticmethod
    def _is_missing_key_response(response: httpx.Response) -> bool:
        # Pinned LiteLLM 1.100.4 contract: key_management_endpoints' "No keys found".
        if response.status_code != 404:
            return False
        try:
            error = response.json().get("error")
        except (AttributeError, ValueError):
            return False
        return (
            isinstance(error, dict)
            and error.get("code") == "404"
            and "No keys found" in str(error.get("message", ""))
        )

    @staticmethod
    def _is_saved_not_live_response(response: httpx.Response) -> bool:
        """LiteLLM's reload-degraded 500 (1.100.4 model_management_endpoints.py):
        the DB write is durable, and only the handling pod's reload lagged."""
        if response.status_code != 500:
            return False
        try:
            error = response.json().get("error")
        except (AttributeError, ValueError):
            return False
        message = error.get("message") if isinstance(error, dict) else None
        return isinstance(message, str) and bool(
            re.match(r"Model \w+ was saved to the database, but ", message)
        )

    @staticmethod
    def _is_missing_model_response(response: httpx.Response) -> bool:
        # Pinned LiteLLM 1.100.4 renders delete_model's refusal as
        # {"error": {"message": "{'error': 'Model with id=… not found in db'}"}}.
        if response.status_code not in (400, 404):
            return False
        try:
            payload = response.json()
        except ValueError:
            return False
        error = payload.get("error") if isinstance(payload, dict) else None
        message = error.get("message") if isinstance(error, dict) else None
        return isinstance(message, str) and _MISSING_MODEL.search(message) is not None

    @staticmethod
    def _json_object(response: httpx.Response, *, endpoint: str) -> dict[str, Any]:
        try:
            payload = response.json()
        except ValueError:
            raise LiteLlmProxyContractError(
                f"LiteLLM {endpoint} returned invalid JSON"
            ) from None
        if not isinstance(payload, dict):
            raise LiteLlmProxyContractError(
                f"LiteLLM {endpoint} returned a non-object payload"
            )
        return payload

    @staticmethod
    def _nonempty_string(value: object) -> str | None:
        return value if isinstance(value, str) and value else None

    @staticmethod
    def _validated_base_url(base_url: str) -> str:
        sanitized_error = "LiteLLM proxy base URL must use HTTPS outside loopback"
        endpoint_error = "LiteLLM proxy base URL must not include a query or fragment"
        try:
            parsed = httpx.URL(base_url)
        except httpx.InvalidURL:
            raise LiteLlmProxyContractError(sanitized_error) from None
        host = parsed.host
        if host is None:
            raise LiteLlmProxyContractError(sanitized_error)
        if parsed.query or parsed.fragment:
            raise LiteLlmProxyContractError(endpoint_error)
        if parsed.scheme == "https":
            return base_url.rstrip("/")
        if parsed.scheme == "http" and LiteLlmProxyClient._is_loopback_host(host):
            return base_url.rstrip("/")
        raise LiteLlmProxyContractError(sanitized_error)

    @staticmethod
    def _is_loopback_host(host: str) -> bool:
        if host.casefold() == "localhost":
            return True
        try:
            return ip_address(host).is_loopback
        except ValueError:
            return False
