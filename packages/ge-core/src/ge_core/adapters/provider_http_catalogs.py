"""Live provider-key model catalogs (191; OpenAI-compatible rows, 460).
Each lists the provider's endpoint live, platform key first, and holds nothing."""

from __future__ import annotations

import asyncio
import copy
import json
from collections.abc import Mapping, Sequence
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import MappingProxyType
from typing import TYPE_CHECKING, Any
from uuid import UUID

import httpx

from ge_cli_core.models.model_providers import (
    MODEL_PROVIDERS,
    DeliveryMode,
    ModelProvider,
    ProviderPrice,
)
from ge_core.adapters.cheaperinference_catalog import (
    PRICE_MAX_AGE,
    contains_secret,
    current_price,
    normalize_cheaperinference_catalog,
)
from ge_core.credentials.grok_session import GrokSessionInvalid, grok_access_token
from ge_core.credentials.muse_login import muse_meta_entry
from ge_core.models.credential import CredentialKind
from ge_core.ports.model_gateway import (
    MODEL_LIST_REFRESH_SECONDS,
    CatalogFreshness,
    CatalogModel,
    CatalogUnavailableReason,
    FreshnessRequirement,
    ModelCatalog,
    ModelCredentialRef,
    ModelPrice,
    bound_price,
)
from ge_core.ports.secrets import SecretNotFound, SecretStore

if TYPE_CHECKING:
    from ge_core.adapters.model_catalogs import StoredAccountCatalog, StoredCatalog

__all__ = [
    "AnthropicModelsCatalog",
    "GrokModelsCatalog",
    "CheaperInferenceModelsCatalog",
    "DEFAULT_REFRESH_SECONDS",
    "GoogleModelsCatalog",
    "HTTP_CATALOG_ADAPTERS",
    "OpenAICompatibleModelsCatalog",
    "STATIC_PRICE_MAX_AGE",
    "http_catalog_adapter",
    "OpenAIModelsCatalog",
    "openai_shaped_model_ids",
]

#: The shared model-list window; `GE_API_CATALOG_REFRESH_SECONDS` overrides it.
DEFAULT_REFRESH_SECONDS = MODEL_LIST_REFRESH_SECONDS
_TIMEOUT_SECONDS = 10.0
#: Total deadline per listing, every page included; httpx's timeout is per-chunk
#: inactivity only.
_DEADLINE_SECONDS = 30.0
#: How long a hand-verified row price (`ProviderPrice.verified_on`) is re-attested
#: at each listing: a vendor's list price is re-read monthly (the principal's knob).
STATIC_PRICE_MAX_AGE = timedelta(days=30)


def normalize_context_windows(raw: object) -> tuple[int, ...]:
    """`raw` context windows as positive ints in order, deduped: one shared shape
    for the live parser and the stored reader, so they cannot drift."""
    return tuple(
        dict.fromkeys(
            entry
            for entry in (
                raw
                if isinstance(raw, Sequence) and not isinstance(raw, str | bytes)
                else ()
            )
            if type(entry) is int and entry > 0
        )
    )


def static_price_is_expired(price: ProviderPrice, now: datetime) -> bool:
    return now >= price.verified_at + STATIC_PRICE_MAX_AGE


def static_price_observed_at(price: ProviderPrice, now: datetime) -> datetime:
    """When a row price counts as observed (460): now, bounded so no 24-hour
    grant outlives the verification window; its verified day once past it."""
    if static_price_is_expired(price, now):
        return price.verified_at
    return min(now, price.verified_at + STATIC_PRICE_MAX_AGE - PRICE_MAX_AGE)


def row_priced(
    provider: ModelProvider,
    model: CatalogModel,
    now: datetime,
    *,
    own_key: bool = False,
) -> CatalogModel:
    """A listed model with no current price takes the row's ``static_prices`` (460):
    observed now while its verified day is within `STATIC_PRICE_MAX_AGE`, else then."""
    price = provider.price_for_model(model.provider_model_id)
    if price is None or current_price(model.price) is not None:
        return model
    verified = provider.static_prices_by_slug[model.provider_model_id]
    priced = ModelPrice(
        input_usd_per_token=price[0],
        output_usd_per_token=price[1],
        input_cache_read_usd_per_token=provider.cache_read_price_for_model(
            model.provider_model_id
        ),
        observed_at=static_price_observed_at(verified, now),
        # An own key keeps the row's rate past its window, budgets too (2026-12-24).
        # Review (PR 4633, budgets need a fresh rate) does not hold: past 30 days the
        # choice was OpenRouter's rate (lower for deepseek-v4-pro, so a looser cap)
        # or none, and a price rise goes unseen inside the window as well.
        lapses=not (own_key and static_price_is_expired(verified, now)),
    )
    reason = model.availability_reason
    # A current price ends the one reason that was about an old price.
    if reason is CatalogUnavailableReason.CACHE_EXPIRED and current_price(priced):
        reason = None
    return replace(model, price=priced, availability_reason=reason)


class _Failure(Exception):
    def __init__(self, reason: CatalogUnavailableReason) -> None:
        self.reason = reason
        super().__init__(reason.value)


def _status_failure(status_code: int) -> _Failure:
    if status_code in (401, 403):
        return _Failure(CatalogUnavailableReason.CREDENTIAL_UNUSABLE)
    if status_code == 429:
        return _Failure(CatalogUnavailableReason.PROVIDER_RATE_LIMITED)
    return _Failure(CatalogUnavailableReason.PROVIDER_UNAVAILABLE)


def _parse_json(body: bytes) -> Any:
    """Parse the provider's JSON, rejecting malformed responses."""
    try:
        return json.loads(body)
    except (ValueError, UnicodeDecodeError, RecursionError) as exc:
        raise _Failure(CatalogUnavailableReason.INVALID_RESPONSE) from exc


def _parse_catalog(body: bytes, secret: str) -> Any:
    """Reject a catalog response containing the credential sent to its provider."""
    document = _parse_json(body)
    if secret and contains_secret(document, secret):
        raise _Failure(CatalogUnavailableReason.INVALID_RESPONSE)
    return document


class _HttpCatalog:
    """One provider's HTTP catalog, held nowhere: a display read takes its stored row,
    admission and a caller with no stored reader list live."""

    ENDPOINT: str
    _PREFER_SUPPLIED_CREDENTIAL = False

    def __init__(
        self,
        provider: ModelProvider,
        secret_store: SecretStore,
        *,
        refresh_seconds: int = DEFAULT_REFRESH_SECONDS,
        transport: httpx.AsyncClient | None = None,
        platform_key: str | None = None,
        stored: StoredCatalog | None = None,
    ) -> None:
        self._provider = provider
        self._store = secret_store
        self._refresh_seconds = refresh_seconds
        self._transport = transport
        self._platform_key = platform_key
        self._stored = stored
        self._stored_account: StoredAccountCatalog | None = None

    @property
    def has_platform_key(self) -> bool:
        return self._platform_key is not None

    @property
    def has_stored_list(self) -> bool:
        """Whether the platform key's list is a stored row a sync keeps."""
        return self._platform_key is not None and self._stored is not None

    @property
    def has_stored_account(self) -> bool:
        """Whether a credential's page read takes its stored group list."""
        return self._stored_account is not None

    def reading(self, stored_account: StoredAccountCatalog) -> _HttpCatalog:
        """A copy of this adapter whose page reads of a credential's list take
        *stored_account*."""
        view = copy.copy(self)
        view._stored_account = stored_account
        return view

    def reading_public(self, stored: StoredCatalog) -> _HttpCatalog:
        """A copy of this adapter whose page reads of the platform key's list take
        *stored*."""
        view = copy.copy(self)
        view._stored = stored
        return view

    async def list_with_secret(
        self, secret: str, kind: CredentialKind, *, credential_id: UUID
    ) -> ModelCatalog:
        """One sign-in's listing with its `secret`, never read from or written to
        the cache: the caller stores the result where every process reads it."""
        return await self._enumerate(secret, credential_id, kind)

    def _uses_credential(
        self, credential: ModelCredentialRef | None, *, prefer_credential: bool
    ) -> bool:
        """Whether a read lists *credential*'s own account, not the platform key's."""
        return (
            credential is not None
            and credential.kind in self._provider.catalog_credential_kinds
            and (self._platform_key is None or prefer_credential)
        )

    async def _stored_display(
        self,
        credential: ModelCredentialRef | None,
        freshness: FreshnessRequirement,
        *,
        prefer_credential: bool,
    ) -> ModelCatalog | None:
        """A page read's stored list at any age (Code rule 13), or None to list live:
        admission, no stored reader, or a list another key took."""
        if freshness is not FreshnessRequirement.DISPLAY_ALLOW_STALE:
            return None
        if self._uses_credential(credential, prefer_credential=prefer_credential):
            assert credential is not None
            if self._stored_account is None:
                return None
            return await self._stored_account.read(self._provider, credential)
        if self._stored is None or self._platform_key is None:
            return None
        # Review (a read before any sync answers `provider_unavailable`) does not hold:
        # the worker start pass and the admin Refresh fill the row, as for OpenRouter,
        # and a page read that listed live on a miss would spend quota on every view.
        return await self._stored.read() or self._unavailable(
            CatalogUnavailableReason.PROVIDER_UNAVAILABLE
        )

    async def list_models(
        self,
        credential: ModelCredentialRef | None,
        freshness: FreshnessRequirement,
    ) -> ModelCatalog:
        prefer = self._PREFER_SUPPLIED_CREDENTIAL
        stored = await self._stored_display(
            credential, freshness, prefer_credential=prefer
        )
        if stored is not None:
            return stored
        return await self._list(credential, prefer_credential=prefer)

    async def list_account_models(
        self,
        credential: ModelCredentialRef,
        freshness: FreshnessRequirement,
    ) -> ModelCatalog:
        """List the supplied account independently of the age of its model prices."""
        if credential.kind not in self._provider.catalog_credential_kinds:
            return self._unavailable(
                CatalogUnavailableReason.CREDENTIAL_UNUSABLE, credential.credential_id
            )
        stored = await self._stored_display(
            credential, freshness, prefer_credential=True
        )
        if stored is not None:
            return stored
        return await self._list(credential, prefer_credential=True)

    async def _list(
        self, credential: ModelCredentialRef | None, *, prefer_credential: bool
    ) -> ModelCatalog:
        """A live listing with the credential's key or the platform key."""
        # Review (each live listing is its own upstream request, with no coalescing
        # or limit) does not hold: admission lists live until a stored row serves it
        # (37-admission-stored-row), nothing is held (Code rule 13, no cap without an
        # incident), and a 429 reads as `provider_rate_limited`.
        # The provider row says which credential kinds may enumerate (192).
        if self._uses_credential(credential, prefer_credential=prefer_credential):
            assert credential is not None
            credential_id, kind = credential.credential_id, credential.kind
            try:
                secret = await self._store.get(credential.secret_ref)
            except SecretNotFound:
                return self._unavailable(
                    CatalogUnavailableReason.CREDENTIAL_UNUSABLE, credential_id
                )
        elif self._platform_key is not None:
            secret, credential_id, kind = (
                self._platform_key,
                None,
                CredentialKind.API_KEY,
            )
        else:
            return self._unavailable(CatalogUnavailableReason.PLATFORM_KEY_MISSING)
        return await self._enumerate(secret, credential_id, kind)

    async def _enumerate(
        self, secret: str, credential_id: UUID | None, kind: CredentialKind
    ) -> ModelCatalog:
        try:
            async with asyncio.timeout(_DEADLINE_SECONDS):
                models = await self._fetch(secret, kind)
            if secret and any(
                contains_secret(asdict(model), secret) for model in models
            ):
                raise _Failure(CatalogUnavailableReason.INVALID_RESPONSE)
        except _Failure as exc:
            reason = exc.reason
            if (
                credential_id is None
                and reason is CatalogUnavailableReason.CREDENTIAL_UNUSABLE
            ):
                reason = CatalogUnavailableReason.PLATFORM_KEY_UNUSABLE
            return self._unavailable(reason, credential_id)
        except (TimeoutError, httpx.TimeoutException):
            return self._unavailable(
                CatalogUnavailableReason.PROVIDER_TIMEOUT, credential_id
            )
        except httpx.HTTPError:
            return self._unavailable(
                CatalogUnavailableReason.PROVIDER_UNAVAILABLE, credential_id
            )
        now = datetime.now(UTC)
        # Review (a listed old price is replaced here too) does not hold: only DeepSeek
        # has row prices and its parser sets none, so a live list prices as before.
        models = tuple(row_priced(self._provider, model, now) for model in models)
        return ModelCatalog(
            provider=self._provider.credential_provider,
            credential_id=credential_id,
            endpoint=self.ENDPOINT,
            freshness=CatalogFreshness.FRESH,
            models=models,
            observed_at=now,
            fresh_until=now + timedelta(seconds=self._refresh_seconds),
            stale_until=None,
            provider_total=len(models),
        )

    async def _get(
        self,
        url: str,
        *,
        headers: Mapping[str, str],
        params: Mapping[str, str] | None = None,
    ) -> bytes:
        owns_client = self._transport is None
        client = self._transport or httpx.AsyncClient(timeout=_TIMEOUT_SECONDS)
        try:
            async with client.stream(
                "GET",
                url,
                headers=dict(headers),
                params=dict(params or {}),
                follow_redirects=False,
            ) as response:
                if response.status_code != 200:
                    raise _status_failure(response.status_code)
                # Review (PR 2388): endpoints are fixed provider registry entries;
                # Code rule 12 requires a dated incident for a cap. Redirects are off.
                return await response.aread()
        finally:
            if owns_client:
                await client.aclose()

    async def _fetch(
        self, secret: str, kind: CredentialKind
    ) -> tuple[CatalogModel, ...]:
        raise NotImplementedError

    def _model(self, model_id: str, display_name: str) -> CatalogModel | None:
        if not self._provider.admits_model(model_id):
            return None
        return CatalogModel(
            provider_model_id=model_id,
            harbor_model_name=self._provider.harbor_model_name(model_id),
            display_name=display_name or model_id,
            provider=self._provider.credential_provider,
        )

    def _unavailable(
        self, reason: CatalogUnavailableReason, credential_id: UUID | None = None
    ) -> ModelCatalog:
        # An unavailable catalog names the credential that failed (Codex, 391 r3).
        return ModelCatalog(
            provider=self._provider.credential_provider,
            credential_id=credential_id,
            endpoint=self.ENDPOINT,
            freshness=CatalogFreshness.UNAVAILABLE,
            models=(),
            observed_at=None,
            fresh_until=None,
            stale_until=None,
            reason=reason,
        )


class _UpstreamListingCatalog(_HttpCatalog):
    """An adapter whose endpoint is its provider's upstream listing, stated once in
    `PROVIDER_UPSTREAMS` (2026-10-22)."""

    @property
    def ENDPOINT(self) -> str:  # type: ignore[override]
        """The upstream's `api_base` plus its listing path."""
        upstream = self._provider.upstream
        assert upstream is not None and upstream.catalog_path is not None
        return f"{upstream.api_base}{upstream.catalog_path}"


class AnthropicModelsCatalog(_UpstreamListingCatalog):
    """`GET /v1/models` -- x-api-key or (192) an OAuth Bearer token, paginated
    by `has_more`/`after_id`."""

    _ANTHROPIC_VERSION = "2023-06-01"
    #: Matches `ge_core.credentials.live_probe.ANTHROPIC_OAUTH_BETA` -- the
    #: header the OAuth access token needs to authenticate this endpoint.
    _OAUTH_BETA = "oauth-2025-04-20"

    async def _fetch(
        self, secret: str, kind: CredentialKind
    ) -> tuple[CatalogModel, ...]:
        models: list[CatalogModel] = []
        after_id: str | None = None
        auth_headers = (
            {"Authorization": f"Bearer {secret}", "anthropic-beta": self._OAUTH_BETA}
            if kind is CredentialKind.OAUTH_SUBSCRIPTION
            else {"x-api-key": secret}
        )
        sent: set[str] = set()  # a server that repeats a cursor is looping
        while True:
            params = {"limit": "1000"} | ({"after_id": after_id} if after_id else {})
            body = await self._get(
                self.ENDPOINT,
                headers={
                    **auth_headers,
                    "anthropic-version": self._ANTHROPIC_VERSION,
                },
                params=params,
            )
            document = _parse_catalog(body, secret)
            if not isinstance(document, dict):
                raise _Failure(CatalogUnavailableReason.INVALID_RESPONSE)
            data = document.get("data")
            if not isinstance(data, list):
                raise _Failure(CatalogUnavailableReason.INVALID_RESPONSE)
            for item in data:
                if not isinstance(item, dict):
                    continue
                model_id = item.get("id")
                if not isinstance(model_id, str):
                    continue
                model = self._model(model_id, str(item.get("display_name") or model_id))
                if model is not None:
                    models.append(model)
            if not document.get("has_more"):
                return tuple(models)
            after_id = document.get("last_id")
            if not isinstance(after_id, str) or not after_id or after_id in sent:
                raise _Failure(CatalogUnavailableReason.INVALID_RESPONSE)
            sent.add(after_id)


def openai_shaped_model_ids(document: object) -> list[str]:
    """The ``id`` of every entry in an OpenAI ``/v1/models``-shaped listing,
    raising on any other shape (460: shared with OpenAI-compatible rows)."""
    if not isinstance(document, dict):
        raise _Failure(CatalogUnavailableReason.INVALID_RESPONSE)
    data = document.get("data")
    if not isinstance(data, list):
        raise _Failure(CatalogUnavailableReason.INVALID_RESPONSE)
    ids: list[str] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        model_id = item.get("id")
        if isinstance(model_id, str):
            ids.append(model_id)
    return ids


def openai_shaped_entries(document: object) -> list[dict[str, Any]]:
    """Every entry with a string ``id`` in an OpenAI-shaped listing."""
    openai_shaped_model_ids(document)
    assert isinstance(document, dict)
    return [
        item
        for item in document["data"]
        if isinstance(item, dict) and isinstance(item.get("id"), str)
    ]


class GrokModelsCatalog(_HttpCatalog):
    """The chat proxy's `GET /v1/models` with a `grok login` session's access token:
    the list `grok models` prints, with reasoning efforts and `context_windows`."""

    ENDPOINT = "https://cli-chat-proxy.grok.com/v1/models"

    async def _fetch(
        self, secret: str, kind: CredentialKind
    ) -> tuple[CatalogModel, ...]:
        """List the session's models from the chat proxy with its access token."""
        del kind  # the row lists a session only, so no API key reaches here
        try:
            bearer = grok_access_token(secret)
        except GrokSessionInvalid:
            raise _Failure(CatalogUnavailableReason.CREDENTIAL_UNUSABLE) from None
        headers = {"Authorization": f"Bearer {bearer}"}
        document = _parse_catalog(
            await self._get(self.ENDPOINT, headers=headers), bearer
        )
        data = document.get("data") if isinstance(document, dict) else None
        if not isinstance(data, list):
            raise _Failure(CatalogUnavailableReason.INVALID_RESPONSE)
        models: list[CatalogModel] = []
        for item in data:
            model_id = item.get("id") if isinstance(item, dict) else None
            if not isinstance(model_id, str):
                continue
            model = self._model(model_id, str(item.get("name") or model_id))
            if model is None:
                continue
            # Each effort is an object (`{"value": "high", ...}`), recorded 2026-10-19.
            listed = item.get("reasoning_efforts")
            efforts = tuple(
                effort["value"]
                for effort in (listed if isinstance(listed, list) else ())
                if isinstance(effort, dict)
                and isinstance(effort.get("value"), str)
                and effort["value"] in self._provider.effort_values
            )
            default = item.get("reasoning_effort")
            window = item.get("context_window")
            windows = normalize_context_windows(item.get("context_windows"))
            models.append(
                replace(
                    model,
                    efforts=efforts,
                    default_effort=default if default in efforts else None,
                    context_length=window if type(window) is int else None,
                    context_windows=windows,
                )
            )
        return tuple(models)


class MuseModelsCatalog(_HttpCatalog):
    """The list `muse` reads, `GET /muse-code/models` (2026-11-28), kept to what its
    picker shows: visible tool-calling text models, no `-contributor` twin."""

    ENDPOINT = "https://api.meta.ai/muse-code/models"
    #: The header `muse exec` sends with the request.
    _CLIENT_ID = "tbh:exec"

    async def _fetch(
        self, secret: str, kind: CredentialKind
    ) -> tuple[CatalogModel, ...]:
        """List with a Meta key as the bearer. An API key is sent as it is. A sign-in
        sends its `providers.meta.api_key`, because this endpoint answers 401 to the
        sign-in's `access_token` (2026-11-28)."""
        bearer = secret
        if kind is CredentialKind.OAUTH_SUBSCRIPTION:
            try:
                entry = muse_meta_entry(secret) or {}
            except (TypeError, ValueError, RecursionError):
                raise _Failure(CatalogUnavailableReason.CREDENTIAL_UNUSABLE) from None
            key = entry.get("api_key")
            # `muse login` mints this key and fails without one ("mint returned an
            # empty api key"). Credentials Save still accepts a file without it, and
            # that file lists no models.
            if not isinstance(key, str) or not key:
                raise _Failure(CatalogUnavailableReason.CREDENTIAL_UNUSABLE)
            bearer = key
        headers = {"Authorization": f"Bearer {bearer}", "x-client-id": self._CLIENT_ID}
        # Review finding shown invalid: no byte bound here (Code rule 12, no incident).
        # The URL is Meta's fixed endpoint, not user input, and all seven HTTP catalogs
        # read through the same unbounded `_get`.
        document = _parse_catalog(
            await self._get(self.ENDPOINT, headers=headers), bearer
        )
        data = document.get("data") if isinstance(document, dict) else None
        if not isinstance(data, list):
            raise _Failure(CatalogUnavailableReason.INVALID_RESPONSE)
        models: list[CatalogModel] = []
        for item in data:
            model_id = item.get("id") if isinstance(item, dict) else None
            if not isinstance(model_id, str) or model_id.endswith("-contributor"):
                continue
            metadata = item.get("metadata")
            meta = metadata.get("muse-code") if isinstance(metadata, dict) else None
            if not isinstance(meta, dict) or not _muse_picker_shows(meta):
                continue
            # Review finding shown invalid: the bare id is the picker's key only;
            # `configuredRunRequest` sends its `meta/` name, which admission checks.
            model = self._model(model_id, str(meta.get("name") or model_id))
            if model is None:
                continue
            variants = meta.get("variants")
            # Review finding shown invalid: `max` is dropped on purpose. The effort goes
            # to Harbor's `MuseCodeOptions.reasoning_effort`, whose Literal refuses it.
            efforts = tuple(
                effort
                for effort in (variants if isinstance(variants, dict) else ())
                if effort in self._provider.effort_values
            )
            options = meta.get("options")
            default = (
                options.get("reasoningEffort") if isinstance(options, dict) else None
            )
            limit = meta.get("limit")
            window = limit.get("context") if isinstance(limit, dict) else None
            models.append(
                replace(
                    model,
                    efforts=efforts,
                    default_effort=default if default in efforts else None,
                    context_length=window
                    if type(window) is int and window > 0
                    else None,
                )
            )
        return tuple(models)


def _muse_picker_shows(meta: Mapping[str, Any]) -> bool:
    """Whether the `muse` picker shows a model: not hidden, calls tools, writes text."""
    modalities = meta.get("modalities")
    output = modalities.get("output") if isinstance(modalities, dict) else None
    return (
        meta.get("is_hidden") is False
        and meta.get("tool_call") is True
        and isinstance(output, list)
        and "text" in output
    )


class OpenAIModelsCatalog(_UpstreamListingCatalog):
    """`GET /v1/models` carries no capability field: chat families are admitted by
    prefix, and the non-chat products that share those prefixes by marker."""

    _CHAT_PREFIXES: tuple[str, ...] = ("gpt-", "o1", "o3", "o4", "chatgpt-")
    _NON_CHAT_MARKERS = (
        "embedding",
        "whisper",
        "tts",
        "dall-e",
        "moderation",
        "davinci",
        "babbage",
        "audio",
        "image",
        "realtime",
        "transcribe",
        "search",
        "instruct",
        "sora",
        "computer-use",
    )

    async def _fetch(
        self, secret: str, kind: CredentialKind
    ) -> tuple[CatalogModel, ...]:
        del kind  # this row admits API keys only, so no OAuth reaches here
        body = await self._get(
            self.ENDPOINT, headers={"Authorization": f"Bearer {secret}"}
        )
        document = _parse_catalog(body, secret)
        models: list[CatalogModel] = []
        for model_id in openai_shaped_model_ids(document):
            if not model_id.startswith(self._CHAT_PREFIXES) or any(
                marker in model_id for marker in self._NON_CHAT_MARKERS
            ):
                continue
            model = self._model(model_id, model_id)
            if model is not None:
                models.append(model)
        return tuple(models)


def _entry_efforts(value: object) -> tuple[tuple[str, ...], str | None]:
    """An entry's ``effort`` object as (supported levels, default level)."""
    if not isinstance(value, dict):
        return (), None
    levels = value.get("supported_levels")
    if not isinstance(levels, list) or not all(isinstance(v, str) for v in levels):
        return (), None
    efforts = tuple(dict.fromkeys(levels))
    default = value.get("default_level")
    return efforts, default if isinstance(default, str) and default in efforts else None


def _entry_strings(value: object) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    return tuple(item for item in value if isinstance(item, str))


class OpenAICompatibleModelsCatalog(_UpstreamListingCatalog):
    """`GET <upstream api_base><catalog_path>` in OpenAI's list shape (460),
    reading DeepSeek's recorded extras when present; the row prices each model."""

    _PREFER_SUPPLIED_CREDENTIAL = True

    async def _fetch(
        self, secret: str, kind: CredentialKind
    ) -> tuple[CatalogModel, ...]:
        del kind  # this row admits API keys only, so no OAuth reaches here
        body = await self._get(
            self.ENDPOINT, headers={"Authorization": f"Bearer {secret}"}
        )
        document = _parse_catalog(body, secret)
        openai_shaped_model_ids(document)
        models: list[CatalogModel] = []
        for item in document["data"]:
            if not isinstance(item, dict) or not isinstance(item.get("id"), str):
                continue
            model = self._model(item["id"], str(item.get("name") or item["id"]))
            if model is None:
                continue
            efforts, default_effort = _entry_efforts(item.get("effort"))
            context = item.get("context_window")
            models.append(
                replace(
                    model,
                    context_length=(
                        context
                        if isinstance(context, int)
                        and not isinstance(context, bool)
                        and context > 0
                        else None
                    ),
                    input_modalities=_entry_strings(item.get("input_modalities")),
                    output_modalities=_entry_strings(item.get("output_modalities")),
                    efforts=efforts,
                    default_effort=default_effort,
                )
            )
        return tuple(models)


class GoogleModelsCatalog(_HttpCatalog):
    """`GET /v1beta/models` -- key in the `x-goog-api-key` header (never the URL),
    filtered to `generateContent`-capable models."""

    ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/models"

    async def _fetch(
        self, secret: str, kind: CredentialKind
    ) -> tuple[CatalogModel, ...]:
        del kind  # this row admits API keys only, so no OAuth reaches here
        models: list[CatalogModel] = []
        token: str | None = None
        sent: set[str] = set()  # a server that repeats a token is looping
        while True:
            params = {"pageSize": "1000"} | ({"pageToken": token} if token else {})
            body = await self._get(
                self.ENDPOINT, headers={"x-goog-api-key": secret}, params=params
            )
            document = _parse_catalog(body, secret)
            if not isinstance(document, dict):
                raise _Failure(CatalogUnavailableReason.INVALID_RESPONSE)
            data = document.get("models")
            if not isinstance(data, list):
                raise _Failure(CatalogUnavailableReason.INVALID_RESPONSE)
            for item in data:
                if not isinstance(item, dict):
                    continue
                name = item.get("name")
                if not isinstance(name, str):
                    continue
                methods = item.get("supportedGenerationMethods")
                if not isinstance(methods, list) or "generateContent" not in methods:
                    continue
                model_id = name.removeprefix("models/")
                model = self._model(model_id, str(item.get("displayName") or model_id))
                if model is not None:
                    models.append(model)
            token = document.get("nextPageToken")
            if not token:
                return tuple(models)
            if not isinstance(token, str) or token in sent:
                raise _Failure(CatalogUnavailableReason.INVALID_RESPONSE)
            sent.add(token)


class CheaperInferenceModelsCatalog(_UpstreamListingCatalog):
    _PREFER_SUPPLIED_CREDENTIAL = True

    async def _fetch(
        self, secret: str, kind: CredentialKind
    ) -> tuple[CatalogModel, ...]:
        del kind
        body = await self._get(
            self.ENDPOINT, headers={"Authorization": f"Bearer {secret}"}
        )
        document = _parse_json(body)
        try:
            return normalize_cheaperinference_catalog(
                document, secret=secret, allow_unpriced=True
            ).models
        except ValueError:
            raise _Failure(CatalogUnavailableReason.INVALID_RESPONSE) from None


#: Gradiated's documented model catalog, the one that carries prices; it takes no key
#: (gradiated.com/docs/models-pricing, read 2026-12-18).
GRADIATED_PRICED_CATALOG = "https://api.gradiated.com/api/v1/models"
#: A Gradiated `cost` is USD per billion tokens: DeepSeek V4.1 Flash lists 300, its
#: $0.30 per million (2026-12-18).
_GRADIATED_COST_SCALE = Decimal(1_000_000_000)


def _gradiated_costs(modalities: object) -> dict[str, Decimal]:
    """Each `pricing[].type` of a Gradiated modality list as USD per token."""
    costs: dict[str, Decimal] = {}
    if not isinstance(modalities, list) or not modalities:
        return costs
    first = modalities[0]
    pricing = first.get("pricing") if isinstance(first, dict) else None
    for entry in pricing if isinstance(pricing, list) else ():
        if not isinstance(entry, dict) or entry.get("unit") != "token":
            continue
        kind, cost = entry.get("type"), entry.get("cost")
        if not isinstance(cost, int | float) or isinstance(cost, bool):
            continue
        value = Decimal(str(cost))  # exact for any JSON number, never via float
        if isinstance(kind, str) and value.is_finite() and value >= 0:
            costs[kind] = bound_price(value / _GRADIATED_COST_SCALE)
    return costs


def _gradiated_facts(item: Mapping[str, Any]) -> dict[str, Any] | None:
    """An entry's `properties` with its top-level `status`, or None without them."""
    properties = item.get("properties")
    if not isinstance(properties, dict):
        return None
    return {**properties, "status": item.get("status")}


def _gradiated_model(
    model: CatalogModel, properties: Mapping[str, Any], now: datetime
) -> CatalogModel | None:
    """*model* with its Gradiated price, context and efforts; None if not chat."""
    uses = properties.get("supported_uses")
    # Review (STA-1082): an entry without `supported_uses` stays listed on purpose.
    # The key's own /v1/models already says it can call the id; requiring the
    # field would hide every model if Gradiated renamed it.
    if (
        properties.get("type") != "chat"
        or properties.get("status") not in (None, "available")
        or (isinstance(uses, list) and "serving" not in uses)
    ):
        return None
    inputs = properties.get("input_modalities")
    costs = _gradiated_costs(inputs) | _gradiated_costs(
        properties.get("output_modalities")
    )
    price = None
    if "prompt" in costs and "completion" in costs:
        try:
            price = ModelPrice(
                input_usd_per_token=costs["prompt"],
                output_usd_per_token=costs["completion"],
                input_cache_read_usd_per_token=costs.get("cached_prompt"),
                internal_reasoning_usd=costs.get("internal_reasoning"),
                observed_at=now,
            )
        except ValueError:  # ModelPrice owns the valid range; out of it is unpriced
            price = None
    context = None
    if isinstance(inputs, list) and inputs and isinstance(inputs[0], dict):
        supported = inputs[0].get("supported_inputs")
        limit = (
            supported.get("max_context_length") if isinstance(supported, dict) else None
        )
        value = limit.get("value") if isinstance(limit, dict) else None
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            context = value
    reasoning = properties.get("reasoning")
    reasoning = reasoning if isinstance(reasoning, dict) else {}
    efforts = _entry_strings(reasoning.get("supported_efforts"))
    default = reasoning.get("default_effort")
    return replace(
        model,
        price=price,
        context_length=context,
        efforts=efforts,
        default_effort=default if default in efforts else None,
    )


class GradiatedModelsCatalog(_UpstreamListingCatalog):
    """The models a Gradiated key can call, priced from Gradiated's public catalog;
    an id only the key lists, such as a deployed fine-tune, stays unpriced."""

    _PREFER_SUPPLIED_CREDENTIAL = True

    async def _fetch(
        self, secret: str, kind: CredentialKind
    ) -> tuple[CatalogModel, ...]:
        """List the key's models and join them to the priced catalog by id."""
        del kind  # this row admits API keys only, so no OAuth reaches here
        body = await self._get(
            self.ENDPOINT, headers={"Authorization": f"Bearer {secret}"}
        )
        document = _parse_catalog(body, secret)
        openai_shaped_model_ids(document)
        # Review (STA-1082): this shares the listing's 30 s deadline on purpose. A slow
        # page already fails at the 10 s per-request timeout and falls back below;
        # only a catalog trickling bytes for 30 s could exhaust it.
        try:
            listed = await self._priced_properties()
        # The public catalog failing, by status or transport, says nothing of the key.
        except (_Failure, httpx.HTTPError):
            listed = {}
        now = datetime.now(UTC)
        models: list[CatalogModel] = []
        for item in document["data"]:
            if not isinstance(item, dict) or not isinstance(item.get("id"), str):
                continue
            model = self._model(item["id"], str(item.get("name") or item["id"]))
            if model is None:
                continue
            properties = _gradiated_facts(item) or listed.get(item["id"])
            if properties is None:
                models.append(model)
            elif (priced := _gradiated_model(model, properties, now)) is not None:
                models.append(priced)
        return tuple(models)

    async def _priced_properties(self) -> dict[str, Mapping[str, Any]]:
        """Every priced-catalog entry's `properties` by model id, across its pages."""
        found: dict[str, Mapping[str, Any]] = {}
        cursor: str | None = None
        sent: set[str] = set()  # a server that repeats a cursor is looping
        while True:
            params = {"cursor": cursor} if cursor else None
            document = _parse_json(
                await self._get(GRADIATED_PRICED_CATALOG, headers={}, params=params)
            )
            for item in openai_shaped_entries(document):
                if (properties := _gradiated_facts(item)) is not None:
                    found[item["id"]] = properties
            cursor = document.get("next_cursor")
            if not cursor:
                return found
            if not isinstance(cursor, str) or cursor in sent:
                raise _Failure(CatalogUnavailableReason.INVALID_RESPONSE)
            sent.add(cursor)


#: Rows with their own listing adapter (191); a new direct-key provider adds one.
_OWN_ADAPTERS: Mapping[str, type[_HttpCatalog]] = MappingProxyType(
    {
        "claude-code": AnthropicModelsCatalog,
        "anthropic": AnthropicModelsCatalog,
        "grok": GrokModelsCatalog,
        "muse": MuseModelsCatalog,
        "openai": OpenAIModelsCatalog,
        "google": GoogleModelsCatalog,
        "cheaperinference": CheaperInferenceModelsCatalog,
        "gradiated": GradiatedModelsCatalog,
    }
)


def http_catalog_adapter(provider: ModelProvider) -> type[_HttpCatalog] | None:
    """A row's own adapter, else the OpenAI-compatible one for a ``LITELLM_BYOK``
    row whose upstream names a catalog path (460)."""
    own = _OWN_ADAPTERS.get(provider.id)
    if own is not None:
        return own
    upstream = provider.upstream
    if (
        provider.delivery is DeliveryMode.LITELLM_BYOK
        and upstream is not None
        and upstream.catalog_path
    ):
        return OpenAICompatibleModelsCatalog
    return None


#: Provider id -> HTTP catalog class, derived from the provider table.
HTTP_CATALOG_ADAPTERS: Mapping[str, type[_HttpCatalog]] = MappingProxyType(
    {
        provider.id: adapter
        for provider in MODEL_PROVIDERS.values()
        if (adapter := http_catalog_adapter(provider)) is not None
    }
)
