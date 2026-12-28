"""193: the openrouter row's `catalog_public` fact lets a caller with no
credential reach the live platform catalog through the one fetch path."""

from __future__ import annotations

import asyncio
import dataclasses
import itertools
import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from ge_cli_core.models.model_providers import MODEL_PROVIDERS
from ge_core.adapters.direct_openrouter_gateway import (
    CatalogTransport,
    DirectOpenRouterGateway,
    HttpResponse,
    openrouter_catalog_models,
)
from ge_core.cli_listing import model_from_json, model_to_json
from ge_core.models.credential import (
    CredentialHealth,
    CredentialKind,
    CredentialProvider,
)
from ge_core.models.market import CredentialSource
from ge_core.ports.model_gateway import (
    CatalogFreshness,
    CatalogUnavailableReason,
    FreshnessRequirement,
    ModelCredentialRef,
)

#: Recorded, trimmed `GET https://openrouter.ai/api/v1/models` body (2026-09-08):
#: exact item shape, 10 eligible rows incl. the Ling Sante model, one meta, one alias.
_OPENROUTER_FIXTURE = (
    Path(__file__).resolve().parents[3]
    / "packages/ge-core/tests/fixtures/openrouter-v1-models-2026-09-08.json"
)
#: Recorded, trimmed `GET https://openrouter.ai/api/v1/models` body (2026-09-30):
#: whole live rows incl. the `-1`-priced routers and two `pricing.overrides` rows.
_OPENROUTER_FIXTURE_0930 = _OPENROUTER_FIXTURE.with_name(
    "openrouter-v1-models-2026-09-30.json"
)


class _SecretStore:
    def __init__(self, secret: str = "or-test-secret-never-render") -> None:
        self._secret = secret
        self.gets: list[str] = []

    async def get(self, ref: str) -> str:
        self.gets.append(ref)
        return self._secret


class _Resolver:
    async def resolve(self, host: str) -> tuple[str, ...]:
        assert host == "openrouter.example"
        return ("93.184.216.34",)


class _RecordingTransport:
    def __init__(self, body: bytes) -> None:
        self._body = body
        self.calls: list[dict[str, object]] = []

    async def get(self, url, **kwargs):
        self.calls.append({"url": url, **kwargs})
        return HttpResponse(status_code=200, headers={}, body=self._body)


def _credential() -> ModelCredentialRef:
    return ModelCredentialRef(
        credential_id=uuid4(),
        owner_id="dev-contributor",
        provider=CredentialProvider.OPENROUTER,
        kind=CredentialKind.API_KEY,
        secret_ref="vault/ref",
        health=CredentialHealth.VALID,
        source=CredentialSource.BYO_API_KEY,
    )


def _gateway(
    transport: CatalogTransport,
    *,
    secret_store: _SecretStore,
    clock: Callable[[], datetime] = lambda: datetime(2026, 9, 8, 12, tzinfo=UTC),
) -> DirectOpenRouterGateway:
    """A gateway over `transport`; `clock` defaults to one fixed instant."""
    return DirectOpenRouterGateway(
        secret_store=secret_store,
        transport=transport,
        resolver=_Resolver(),
        base_url="https://openrouter.example/api/v1",
        clock=clock,
    )


async def test_keyless_fetch_sends_no_authorization_header() -> None:
    """193: a credential-less fetch sends no `Authorization` header and still
    surfaces the model whose absence from LiteLLM's table opened the ticket."""
    body = _OPENROUTER_FIXTURE.read_bytes()
    transport = _RecordingTransport(body)
    store = _SecretStore()
    gateway = _gateway(transport, secret_store=store)

    catalog = await gateway.list_models(None, FreshnessRequirement.DISPLAY_ALLOW_STALE)

    assert catalog.freshness is CatalogFreshness.FRESH
    assert catalog.credential_id is None
    assert store.gets == []
    call = transport.calls[0]
    assert call["headers"] == {}
    assert "inclusionai/ling-3.0-flash-sante:free" in {
        model.provider_model_id for model in catalog.models
    }
    assert catalog.provider_total == len(catalog.models)


def test_missing_rates_stay_out_of_the_platform_sync() -> None:
    """Platform registration still requires rates."""
    from ge_core.adapters.direct_openrouter_gateway import openrouter_catalog_read

    raw = json.loads(_OPENROUTER_FIXTURE.read_bytes())
    unpriced = raw["data"][0]
    unpriced.pop("pricing")
    models, dropped = openrouter_catalog_read(json.dumps(raw).encode())
    assert unpriced["id"] in dropped
    assert models and all(m.price is not None for m in models)


async def test_missing_rates_leave_an_account_model_selectable() -> None:
    """Price data can be absent even on a live account listing."""
    raw = json.loads(_OPENROUTER_FIXTURE.read_bytes())
    for item in raw["data"]:
        item.pop("pricing", None)
    gateway = _gateway(
        _RecordingTransport(json.dumps(raw).encode()), secret_store=_SecretStore()
    )
    result = await gateway.list_models(
        _credential(), FreshnessRequirement.ADMISSION_FRESH
    )
    assert any(
        m.provider_model_id == "inclusionai/ling-3.0-flash-sante:free"
        and m.price is None
        and m.available
        for m in result.models
    )


async def test_catalog_omits_models_that_platform_admission_would_reject() -> None:
    raw = json.loads(_OPENROUTER_FIXTURE.read_bytes())
    rejected = dict(raw["data"][0])
    rejected["id"] = f"publisher/{'model' * 20}"
    raw["data"].append(rejected)
    transport = _RecordingTransport(json.dumps(raw).encode())
    gateway = _gateway(transport, secret_store=_SecretStore())

    catalog = await gateway.list_models(None, FreshnessRequirement.DISPLAY_ALLOW_STALE)

    assert rejected["id"] not in {model.provider_model_id for model in catalog.models}


async def test_the_live_2026_09_30_body_yields_a_fresh_catalog_without_routers() -> (
    None
):
    """R4: `typesafe/jev-router` priced `-1` costs that row, never the catalog."""
    from decimal import Decimal

    transport = _RecordingTransport(_OPENROUTER_FIXTURE_0930.read_bytes())
    gateway = _gateway(transport, secret_store=_SecretStore())

    catalog = await gateway.list_models(None, FreshnessRequirement.DISPLAY_ALLOW_STALE)

    assert catalog.freshness is CatalogFreshness.FRESH
    assert catalog.reason is None
    ids = {model.provider_model_id for model in catalog.models}
    assert ids.isdisjoint({"typesafe/jev-router", "openrouter/auto", "openrouter/free"})
    assert {"openai/gpt-6.1-sol", "tencent/hy4-preview"} <= ids
    sol = next(m for m in catalog.models if m.provider_model_id == "openai/gpt-6.1-sol")
    assert sol.price is not None
    assert sol.price.input_usd_per_token == Decimal("0.000002")
    assert sol.price.output_usd_per_token == Decimal("0.00001")
    assert catalog.provider_total == 6  # 7 eligible rows, the router dropped


async def test_a_dropped_row_is_counted_in_one_warning(caplog) -> None:
    """KTD2: one warning names how many rows were dropped and which, never a key."""
    import logging

    transport = _RecordingTransport(_OPENROUTER_FIXTURE_0930.read_bytes())
    gateway = _gateway(transport, secret_store=_SecretStore())

    with caplog.at_level(
        logging.WARNING, logger="ge_core.adapters.direct_openrouter_gateway"
    ):
        await gateway.list_models(_credential(), FreshnessRequirement.ADMISSION_FRESH)

    records = [
        record
        for record in caplog.records
        if record.name == "ge_core.adapters.direct_openrouter_gateway"
    ]
    assert len(records) == 1
    assert records[0].levelno == logging.WARNING
    message = records[0].getMessage()
    assert "dropped 1 of 7" in message
    assert "typesafe/jev-router" in message
    assert "or-test-secret-never-render" not in message
    assert "Bearer" not in message


async def test_a_credentialed_fetch_still_sends_the_bearer_header() -> None:
    """Contrast case: the credential path this gateway already served is
    unchanged -- only the `None` branch is new (193)."""
    body = _OPENROUTER_FIXTURE.read_bytes()
    transport = _RecordingTransport(body)
    store = _SecretStore("or-test-secret-never-render")
    gateway = _gateway(transport, secret_store=store)

    catalog = await gateway.list_models(
        _credential(), FreshnessRequirement.DISPLAY_ALLOW_STALE
    )

    assert catalog.freshness is CatalogFreshness.FRESH
    assert store.gets == ["vault/ref"]
    call = transport.calls[0]
    assert call["headers"] == {"Authorization": "Bearer or-test-secret-never-render"}


async def test_a_keyless_read_is_never_held_while_a_credentials_is() -> None:
    """37: the public list is a stored row, so a keyless read fetches and holds
    nothing; a credential's own list keeps its cache until ticket 38."""
    body = _OPENROUTER_FIXTURE.read_bytes()
    transport = _RecordingTransport(body)
    gateway = _gateway(transport, secret_store=_SecretStore())
    credential = _credential()

    await gateway.list_models(None, FreshnessRequirement.ADMISSION_FRESH)
    await gateway.list_models(None, FreshnessRequirement.ADMISSION_FRESH)
    await gateway.list_models(credential, FreshnessRequirement.DISPLAY_ALLOW_STALE)
    await gateway.list_models(credential, FreshnessRequirement.DISPLAY_ALLOW_STALE)

    assert len(transport.calls) == 3  # two keyless fetches, one held credentialed


async def test_a_public_read_leaves_no_entry_in_the_gateway() -> None:
    """37: after a keyless read the gateway's cache, flights and retry deadlines
    hold nothing, so no process keeps the public list in memory."""
    transport = _RecordingTransport(_OPENROUTER_FIXTURE.read_bytes())
    gateway = _gateway(transport, secret_store=_SecretStore())

    await gateway.list_models(None, FreshnessRequirement.ADMISSION_FRESH)

    assert (gateway._cache, gateway._flights, gateway._retry_at) == ({}, {}, {})


class _FailingTransport(_RecordingTransport):
    """A transport whose every read times out (no status) or answers one status."""

    def __init__(self, status: int | None, headers: dict[str, str]) -> None:
        """Keep the one failure each read answers with."""
        super().__init__(b"")
        self._status = status
        self._headers = headers

    async def get(self, url, **kwargs):
        """Record the read, then raise a timeout or answer the status."""
        self.calls.append({"url": url, **kwargs})
        if self._status is None:
            raise TimeoutError
        return HttpResponse(status_code=self._status, headers=self._headers, body=b"")


@pytest.mark.parametrize(
    ("status", "headers", "reason"),
    [
        (None, {}, CatalogUnavailableReason.PROVIDER_TIMEOUT),
        (429, {"retry-after": "30"}, CatalogUnavailableReason.PROVIDER_RATE_LIMITED),
        (503, {}, CatalogUnavailableReason.PROVIDER_UNAVAILABLE),
    ],
)
async def test_a_failed_keyless_read_is_unavailable_and_holds_no_deadline(
    status, headers, reason
) -> None:
    """A live public-list failure answers an unavailable catalog with its reason,
    and the next read fetches again since a keyless read holds no deadline."""
    transport = _FailingTransport(status, headers)
    gateway = _gateway(transport, secret_store=_SecretStore())

    first = await gateway.list_models(None, FreshnessRequirement.ADMISSION_FRESH)
    second = await gateway.list_models(None, FreshnessRequirement.ADMISSION_FRESH)

    assert (first.freshness, first.reason, first.models) == (
        CatalogFreshness.UNAVAILABLE,
        reason,
        (),
    )
    assert second.reason is reason
    assert len(transport.calls) == 2


class _SlowFirstTransport(_RecordingTransport):
    """A transport whose first read waits for `release`; later reads answer at once."""

    def __init__(self, body: bytes) -> None:
        """Keep the body and the event that frees the first read."""
        super().__init__(body)
        self.release = asyncio.Event()

    async def get(self, url, **kwargs):
        """Record the read and hold only the first one until released."""
        first = not self.calls
        response = await super().get(url, **kwargs)
        if first:
            await self.release.wait()
        return response


async def test_a_read_sent_first_is_stamped_first_though_its_reply_lands_last() -> None:
    """A read sent first and answered last must not be stamped newer, or the store
    would keep its older list over the later read's."""
    ticks = itertools.count()
    transport = _SlowFirstTransport(_OPENROUTER_FIXTURE.read_bytes())
    gateway = _gateway(
        transport,
        secret_store=_SecretStore(),
        clock=lambda: (
            datetime(2026, 9, 8, 12, tzinfo=UTC) + timedelta(seconds=next(ticks))
        ),
    )
    slow = asyncio.create_task(
        gateway.list_models(None, FreshnessRequirement.ADMISSION_FRESH)
    )
    await asyncio.sleep(0)
    fast = await gateway.list_models(None, FreshnessRequirement.ADMISSION_FRESH)
    transport.release.set()
    earlier = await slow

    assert earlier.observed_at is not None and fast.observed_at is not None
    assert earlier.observed_at < fast.observed_at


class _RaisingTransport:
    """A transport that fails the test if anything reaches OpenRouter."""

    def __init__(self) -> None:
        """Start with no request seen."""
        self.calls: list[str] = []

    async def get(self, url, **kwargs):
        """Record the request, then fail the test."""
        self.calls.append(url)
        raise AssertionError("this read must not reach OpenRouter")


class _StoredRow:
    """The stored public row, as the API's reader answers it."""

    def __init__(self, catalog) -> None:
        """Hold the catalog the row answers with."""
        self._catalog = catalog

    async def read(self):
        """Answer with the held catalog."""
        return self._catalog


async def _stored_source(transport):
    """A catalog source over *transport* whose stored row holds a real snapshot."""
    from ge_cli_core.models.model_providers import MODEL_PROVIDERS
    from ge_core.adapters.model_catalogs import GatewayCatalogSource

    snapshot = await _gateway(
        _RecordingTransport(_OPENROUTER_FIXTURE.read_bytes()),
        secret_store=_SecretStore(),
    ).list_models(None, FreshnessRequirement.ADMISSION_FRESH)
    source = GatewayCatalogSource(
        MODEL_PROVIDERS["openrouter"],
        _gateway(transport, secret_store=_SecretStore()),
        stored=_StoredRow(snapshot),
    )
    return source, snapshot


async def test_a_roster_read_answers_from_the_row_while_the_transport_raises() -> None:
    """37: a display read of the public list is the stored row, no HTTP."""
    transport = _RaisingTransport()
    source, snapshot = await _stored_source(transport)

    catalog = await source.list_models(None, FreshnessRequirement.DISPLAY_ALLOW_STALE)

    assert catalog.models == snapshot.models
    assert catalog.freshness is CatalogFreshness.FRESH
    assert transport.calls == []


async def test_admission_keeps_its_live_fetch_beside_a_stored_row() -> None:
    """`ADMISSION_FRESH` still fetches the live list beside a stored row."""
    transport = _RecordingTransport(_OPENROUTER_FIXTURE.read_bytes())
    source, _ = await _stored_source(transport)

    await source.list_models(None, FreshnessRequirement.ADMISSION_FRESH)

    assert len(transport.calls) == 1


async def test_a_missing_row_answers_unavailable_without_fetching() -> None:
    """37: before the first sync there is no row; a read says so and never fetches."""
    from ge_cli_core.models.model_providers import MODEL_PROVIDERS
    from ge_core.adapters.model_catalogs import GatewayCatalogSource

    transport = _RaisingTransport()
    source = GatewayCatalogSource(
        MODEL_PROVIDERS["openrouter"],
        _gateway(transport, secret_store=_SecretStore()),
        stored=_StoredRow(None),
    )

    catalog = await source.list_models(None, FreshnessRequirement.DISPLAY_ALLOW_STALE)

    assert catalog.freshness is CatalogFreshness.UNAVAILABLE
    assert catalog.reason is CatalogUnavailableReason.PROVIDER_UNAVAILABLE
    assert transport.calls == []


class _BlockingTransport(_RecordingTransport):
    def __init__(self, body: bytes) -> None:
        super().__init__(body)
        self.release = asyncio.Event()

    async def get(self, url, **kwargs):
        await self.release.wait()
        return await super().get(url, **kwargs)


async def test_refresh_during_an_in_flight_fetch_forces_a_refetch() -> None:
    """193 (Devin, Macroscope, Greptile): a `clear_cache` racing a fetch must not
    be undone when that fetch lands; the next read fetches again."""
    transport = _BlockingTransport(_OPENROUTER_FIXTURE.read_bytes())
    gateway = _gateway(transport, secret_store=_SecretStore())
    credential = _credential()
    first = asyncio.create_task(
        gateway.list_models(credential, FreshnessRequirement.DISPLAY_ALLOW_STALE)
    )
    await asyncio.sleep(0)
    gateway.clear_cache()
    transport.release.set()
    await first
    await gateway.list_models(credential, FreshnessRequirement.DISPLAY_ALLOW_STALE)
    assert len(transport.calls) == 2


class _RecordingGateway:
    def __init__(self) -> None:
        self.credentials: list[ModelCredentialRef | None] = []

    async def list_models(self, credential, freshness):
        self.credentials.append(credential)
        from ge_cli_core.models.model_providers import MODEL_PROVIDERS
        from ge_core.adapters.model_catalogs import unavailable_catalog
        from ge_core.ports.model_gateway import CatalogUnavailableReason

        return unavailable_catalog(
            MODEL_PROVIDERS["openrouter"],
            "openrouter",
            CatalogUnavailableReason.PROVIDER_UNAVAILABLE,
        )


async def test_public_row_is_fetched_anonymously_even_when_the_caller_holds_a_key() -> (
    None
):
    """193 (Devin, Macroscope): one shared public catalog; a caller's key is
    never sent, read from the vault, or used as a cache key."""
    from ge_cli_core.models.model_providers import MODEL_PROVIDERS
    from ge_core.adapters.model_catalogs import GatewayCatalogSource

    gateway = _RecordingGateway()
    source = GatewayCatalogSource(MODEL_PROVIDERS["openrouter"], gateway)
    await source.list_models(_credential(), FreshnessRequirement.DISPLAY_ALLOW_STALE)
    assert gateway.credentials == [None]


async def test_a_joiner_after_refresh_starts_a_fresh_flight() -> None:
    """193 (Greptile): a joiner arriving after `clear_cache` must not adopt the
    pre-refresh flight; it fetches anew and only the new result is cached."""
    transport = _BlockingTransport(_OPENROUTER_FIXTURE.read_bytes())
    gateway = _gateway(transport, secret_store=_SecretStore())
    credential = _credential()
    first = asyncio.create_task(
        gateway.list_models(credential, FreshnessRequirement.DISPLAY_ALLOW_STALE)
    )
    await asyncio.sleep(0)
    gateway.clear_cache()
    second = asyncio.create_task(
        gateway.list_models(credential, FreshnessRequirement.DISPLAY_ALLOW_STALE)
    )
    await asyncio.sleep(0)
    transport.release.set()
    await asyncio.gather(first, second)
    assert len(transport.calls) == 2
    await gateway.list_models(credential, FreshnessRequirement.DISPLAY_ALLOW_STALE)
    assert len(transport.calls) == 2  # the post-refresh result is the cached one


class _RateLimitedThenOkTransport(_BlockingTransport):
    async def get(self, url, **kwargs):
        await self.release.wait()
        self.calls.append({"url": url, **kwargs})
        if len(self.calls) == 1:
            return HttpResponse(
                status_code=429, headers={"retry-after": "30"}, body=b""
            )
        return HttpResponse(status_code=200, headers={}, body=self._body)


async def test_a_429_landing_after_refresh_leaves_no_retry_deadline() -> None:
    """193 (Macroscope): a cleared flight's 429 must not block the replacement
    fetch for the retry window; the next read fetches immediately."""
    transport = _RateLimitedThenOkTransport(_OPENROUTER_FIXTURE.read_bytes())
    gateway = _gateway(transport, secret_store=_SecretStore())
    credential = _credential()
    first = asyncio.create_task(
        gateway.list_models(credential, FreshnessRequirement.DISPLAY_ALLOW_STALE)
    )
    await asyncio.sleep(0)
    gateway.clear_cache()
    transport.release.set()
    await first
    catalog = await gateway.list_models(
        credential, FreshnessRequirement.DISPLAY_ALLOW_STALE
    )
    assert len(transport.calls) == 2
    assert catalog.freshness is CatalogFreshness.FRESH


class _SlowOkThenFast429Transport(_BlockingTransport):
    async def get(self, url, **kwargs):
        self.calls.append({"url": url, **kwargs})
        if len(self.calls) == 1:
            await self.release.wait()
            return HttpResponse(status_code=200, headers={}, body=self._body)
        return HttpResponse(status_code=429, headers={"retry-after": "30"}, body=b"")


async def test_a_stale_flight_cannot_erase_the_newer_flights_retry_deadline() -> None:
    """193 (Devin, round three): a pre-refresh fetch that succeeds late must not
    clear the rate-limit deadline the replacement fetch recorded."""
    transport = _SlowOkThenFast429Transport(_OPENROUTER_FIXTURE.read_bytes())
    gateway = _gateway(transport, secret_store=_SecretStore())
    credential = _credential()
    first = asyncio.create_task(
        gateway.list_models(credential, FreshnessRequirement.DISPLAY_ALLOW_STALE)
    )
    await asyncio.sleep(0)
    gateway.clear_cache()
    limited = await gateway.list_models(
        credential, FreshnessRequirement.DISPLAY_ALLOW_STALE
    )
    assert limited.reason is CatalogUnavailableReason.PROVIDER_RATE_LIMITED
    transport.release.set()
    await first
    held = await gateway.list_models(
        credential, FreshnessRequirement.DISPLAY_ALLOW_STALE
    )
    assert held.reason is CatalogUnavailableReason.PROVIDER_RATE_LIMITED
    assert len(transport.calls) == 2  # the deadline stood; no third fetch


def test_every_catalog_bounds_prices_with_the_one_port_quantizer() -> None:
    from decimal import Decimal

    from ge_core.adapters.cheaperinference_catalog import _per_token
    from ge_core.adapters.direct_openrouter_gateway import _rate
    from ge_core.ports.model_gateway import PRICE_FRACTIONAL_DIGITS, bound_price

    quoted = Decimal("0." + "0" * 21 + "1")  # 22 fractional digits, past the scale
    expected = Decimal(1).scaleb(-PRICE_FRACTIONAL_DIGITS)  # rounded up, never down
    assert bound_price(quoted) == expected
    assert _rate(str(quoted)) == expected
    assert _per_token(str(quoted * 1_000_000)) == expected


class _Always429Transport(_RecordingTransport):
    async def get(self, url, **kwargs):
        self.calls.append({"url": url, **kwargs})
        return HttpResponse(status_code=429, headers={"retry-after": "30"}, body=b"")


async def test_expired_retry_deadlines_do_not_pile_up_across_rotations() -> None:
    """Each edited key is a new cache key; a 429 on each must not leave a
    deadline behind forever once its window has passed."""
    now = [datetime(2026, 9, 8, 12, tzinfo=UTC)]
    gateway = DirectOpenRouterGateway(
        secret_store=_SecretStore(),
        transport=_Always429Transport(b""),
        resolver=_Resolver(),
        base_url="https://openrouter.example/api/v1",
        clock=lambda: now[0],
    )
    credential = _credential()
    for rotation in range(5):
        rotated = dataclasses.replace(
            credential, secret_ref=f"vault/rotation-{rotation}"
        )
        await gateway.list_models(rotated, FreshnessRequirement.DISPLAY_ALLOW_STALE)
        now[0] += timedelta(seconds=60)

    assert len(gateway._retry_at) == 1


async def test_a_replaced_secret_misses_the_credentials_cached_catalog() -> None:
    """Editing a credential's key keeps its id; the cache must follow the ref."""
    transport = _RecordingTransport(_OPENROUTER_FIXTURE.read_bytes())
    store = _SecretStore()
    gateway = _gateway(transport, secret_store=store)
    old = _credential()
    new = dataclasses.replace(old, secret_ref="vault/replaced")

    await gateway.list_models(old, FreshnessRequirement.DISPLAY_ALLOW_STALE)
    await gateway.list_models(new, FreshnessRequirement.DISPLAY_ALLOW_STALE)
    await gateway.list_models(new, FreshnessRequirement.DISPLAY_ALLOW_STALE)

    assert len(transport.calls) == 2
    assert store.gets == ["vault/ref", "vault/replaced"]


async def test_account_display_reads_each_key_without_using_public_or_live() -> None:
    """Two keys and the public snapshot are three distinct display lists."""

    transport = _RecordingTransport(_OPENROUTER_FIXTURE.read_bytes())
    source, public = await _stored_source(transport)
    first, second, missing = _credential(), _credential(), _credential()
    by_key = {
        first.credential_id: dataclasses.replace(
            public, credential_id=first.credential_id, models=public.models[:1]
        ),
        second.credential_id: dataclasses.replace(
            public, credential_id=second.credential_id, models=public.models[1:2]
        ),
    }

    class Accounts:
        """The separately stored account catalogs."""

        async def read(self, provider, credential):
            """Return only the selected key's own list."""
            assert provider is MODEL_PROVIDERS["openrouter"]
            return by_key.get(credential.credential_id)

    source = source.reading(Accounts())
    display = FreshnessRequirement.DISPLAY_ALLOW_STALE
    assert source.has_stored_account
    assert (
        await source.list_account_models(first, display) == by_key[first.credential_id]
    )
    assert (
        await source.list_account_models(second, display)
        == by_key[second.credential_id]
    )
    assert await source.list_models(first, display) == public
    absent = await source.list_account_models(missing, display)
    assert absent.reason is CatalogUnavailableReason.CREDENTIAL_UNUSABLE
    assert absent.credential_id == missing.credential_id
    assert transport.calls == []
    assert (
        await source.list_account_models(first, FreshnessRequirement.ADMISSION_FRESH)
    ).models == public.models
    assert len(transport.calls) == 1


def test_openrouter_parser_models_round_trip_through_stored_listing() -> None:
    """The real parser's price and capability fields survive JSON storage."""

    parsed = openrouter_catalog_models(_OPENROUTER_FIXTURE_0930.read_bytes())
    assert parsed and any(model.price for model in parsed)
    assert (
        tuple(
            model_from_json(json.loads(json.dumps(model_to_json(model))))
            for model in parsed
        )
        == parsed
    )


@pytest.mark.parametrize(
    "address",
    ("64:ff9b::10.0.0.1", "::10.0.0.1", "fec0::1", "224.0.0.1"),
)
async def test_direct_openrouter_gateway_refuses_non_public_ipv6_and_multicast(
    address: str,
) -> None:
    """NAT64, IPv4-compatible, site-local, and multicast answers are refused."""

    class _FixedResolver:
        """Resolver returning one fixed address for the SSRF boundary check."""

        async def resolve(self, host: str) -> tuple[str, ...]:
            """Return the test address without dialing DNS."""
            assert host == "openrouter.example"
            return (address,)

    transport = _RecordingTransport(_OPENROUTER_FIXTURE.read_bytes())
    gateway = DirectOpenRouterGateway(
        secret_store=_SecretStore(),
        transport=transport,
        resolver=_FixedResolver(),
        base_url="https://openrouter.example/api/v1",
    )

    catalog = await gateway.list_models(None, FreshnessRequirement.ADMISSION_FRESH)

    assert catalog.freshness is CatalogFreshness.UNAVAILABLE
    assert catalog.reason is CatalogUnavailableReason.PROVIDER_UNAVAILABLE
    assert transport.calls == []
