"""460: the generalized sync over `MODEL_PROVIDERS`; the CheaperInference path
must stay byte-for-byte what `sync_cheaperinference_catalog` produced."""

from __future__ import annotations

import dataclasses
import json
from datetime import UTC, datetime, timedelta, tzinfo
from decimal import Decimal
from pathlib import Path
from typing import Self

import httpx
import pytest
from litellm_gateway_replies import ModelRowGateway

from ge_cli_core.models.model_providers import MODEL_PROVIDERS
from ge_cli_core.models.platform_gateway_providers import PLATFORM_GATEWAY_PROVIDERS
from ge_core.adapters.cheaperinference_sync import sync_cheaperinference_catalog
from ge_core.adapters.litellm_proxy import LiteLlmProxyClient
from ge_core.adapters.provider_sync import SyncResult, sync_provider_catalog


def _cheaperinference_catalog_page() -> dict:
    return {
        "object": "list",
        "pricing_version": "sha256:catalog-v2",
        "pricing_checked_at": "2026-09-17T15:00:48.128Z",
        "data": [
            {
                "id": "gpt-4.1-nano",
                "object": "model",
                "owned_by": "OpenAI",
                "provider": "OpenAI",
                "type": "text",
                "endpoint": "/v1/chat/completions",
                "context_length": 1_047_576,
                "capabilities": {"streaming": True},
                "pricing": {
                    "currency": "USD",
                    "input_per_million": "0.085000",
                    "output_per_million": "0.340000",
                    "cache_read_input_per_million": "0.008500",
                    "cache_write_input_per_million": "0.085000",
                },
            }
        ],
    }


def _proxy_response(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/model/info":
        return httpx.Response(200, json={"data": []})
    return httpx.Response(200, json={"ok": True})


async def _run_cheaperinference_sync(entrypoint) -> tuple[object, list[httpx.Request]]:
    proxy_requests: list[httpx.Request] = []

    def proxy_response(request: httpx.Request) -> httpx.Response:
        proxy_requests.append(request)
        return _proxy_response(request)

    async with (
        httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(
                    200, json=_cheaperinference_catalog_page()
                )
            )
        ) as provider_http,
        httpx.AsyncClient(transport=httpx.MockTransport(proxy_response)) as proxy_http,
    ):
        proxy = LiteLlmProxyClient(
            base_url="https://gateway.test", master_key="sk-master", http=proxy_http
        )
        result = await entrypoint(proxy=proxy, api_key="ci-secret", http=provider_http)
    return result, proxy_requests


async def test_generalized_sync_matches_cheaperinference_byte_for_byte() -> None:
    direct_result, direct_requests = await _run_cheaperinference_sync(
        sync_cheaperinference_catalog
    )

    async def via_dispatch(**kwargs):
        return await sync_provider_catalog("cheaperinference", **kwargs)

    dispatched_result, dispatched_requests = await _run_cheaperinference_sync(
        via_dispatch
    )

    assert dataclasses.asdict(direct_result) == dataclasses.asdict(dispatched_result)
    direct_writes = [r for r in direct_requests if r.method == "POST"]
    dispatched_writes = [r for r in dispatched_requests if r.method == "POST"]
    assert [json.loads(r.read()) for r in direct_writes] == [
        json.loads(r.read()) for r in dispatched_writes
    ]


DEEPSEEK_MODELS = json.loads(
    (Path(__file__).parent / "fixtures" / "deepseek-models-2026-09-22.json").read_text()
)


async def _run_deepseek_sync(
    document: dict,
) -> tuple[SyncResult, list[httpx.Request]]:
    provider_requests: list[httpx.Request] = []
    proxy_requests: list[httpx.Request] = []

    def provider_response(request: httpx.Request) -> httpx.Response:
        provider_requests.append(request)
        return httpx.Response(200, json=document)

    def proxy_response(request: httpx.Request) -> httpx.Response:
        proxy_requests.append(request)
        return _proxy_response(request)

    async with (
        httpx.AsyncClient(
            transport=httpx.MockTransport(provider_response)
        ) as provider_http,
        httpx.AsyncClient(transport=httpx.MockTransport(proxy_response)) as proxy_http,
    ):
        proxy = LiteLlmProxyClient(
            base_url="https://gateway.test", master_key="sk-master", http=proxy_http
        )
        result = await sync_provider_catalog(
            "deepseek", proxy=proxy, api_key="deepseek-secret", http=provider_http
        )
    assert str(provider_requests[0].url) == "https://api.deepseek.com/models"
    assert provider_requests[0].headers["authorization"] == "Bearer deepseek-secret"
    return result, [r for r in proxy_requests if r.method == "POST"]


async def test_deepseek_sync_registers_the_recorded_models_at_the_rows_prices() -> None:
    result, writes = await _run_deepseek_sync(DEEPSEEK_MODELS)

    assert result.provider_models == 2
    registrations = {
        body["model_name"]: body for body in (json.loads(w.read()) for w in writes)
    }
    assert set(registrations) == {"deepseek/deepseek-flash", "deepseek/deepseek-v4-pro"}
    flash = registrations["deepseek/deepseek-flash"]
    assert flash["litellm_params"] == {
        "model": "deepseek/deepseek-flash",
        "api_base": "https://api.deepseek.com",
        "api_key": "os.environ/DEEPSEEK_API_KEY",
        "input_cost_per_token": pytest.approx(0.30e-6),
        "output_cost_per_token": pytest.approx(1.20e-6),
        "cache_read_input_token_cost": pytest.approx(0.006e-6),
    }
    assert flash["model_info"]["input_cost_per_token"] == pytest.approx(0.30e-6)
    assert flash["model_info"]["output_cost_per_token"] == pytest.approx(1.20e-6)
    assert flash["model_info"]["cache_read_input_token_cost"] == pytest.approx(0.006e-6)
    pro = registrations["deepseek/deepseek-v4-pro"]["model_info"]
    assert pro["input_cost_per_token"] == pytest.approx(1.32e-6)
    assert pro["output_cost_per_token"] == pytest.approx(3.96e-6)
    assert all("deepseek-secret" not in w.content.decode() for w in writes)


async def test_deepseek_sync_reads_a_listing_above_two_mib() -> None:
    """A listing is never refused for its size: the row registers what it prices."""
    document = json.loads(json.dumps(DEEPSEEK_MODELS))
    document["data"] += [
        {
            "id": f"deepseek-unpriced-{index}",
            "object": "model",
            "owned_by": "deepseek",
            "description": "x" * 1024,
        }
        for index in range(2100)
    ]
    assert len(json.dumps(document)) > 2 * 1024 * 1024

    result, writes = await _run_deepseek_sync(document)

    assert result.provider_models == 2
    assert len(writes) == 2


async def test_deepseek_sync_skips_a_listed_model_the_row_does_not_price() -> None:
    document = json.loads(json.dumps(DEEPSEEK_MODELS))
    document["data"].append({**document["data"][0], "id": "deepseek-v5-next"})

    result, writes = await _run_deepseek_sync(document)

    assert result.provider_models == 2
    assert "deepseek/deepseek-v5-next" not in {
        json.loads(w.read())["model_name"] for w in writes
    }


async def test_deepseek_sync_stamps_each_registration_with_its_price_verification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex, PR 476: the proxy loader reads `pricing_checked_at` and marks a
    row without one CACHE_EXPIRED; a static price carries its verified day."""
    from ge_core.adapters import provider_sync

    fixed_now = MODEL_PROVIDERS["deepseek"].static_prices[0].verified_at + timedelta(
        days=1
    )

    class FixedDateTime(datetime):
        """Hold the sync clock one day after the row's verified date."""

        @classmethod
        def now(cls, tz: tzinfo | None = None) -> Self:
            """Return the fixed instant in the row's verification window."""
            assert tz is not None
            return cls.fromtimestamp(fixed_now.timestamp(), tz)

    monkeypatch.setattr(provider_sync, "datetime", FixedDateTime)
    _result, writes = await _run_deepseek_sync(DEEPSEEK_MODELS)

    for write in writes:
        info = json.loads(write.read())["model_info"]
        # Round 5 (Codex): the proxy loader applies the 24-hour rule to this
        # stamp, so it is the bounded observation, not the verified midnight.
        checked = datetime.fromisoformat(info["pricing_checked_at"])
        assert checked == fixed_now
        # The expected stamp comes from the shipped row, so re-verifying the
        # prices moves this test's input, not its literal (Code rule 3).
        price = MODEL_PROVIDERS["deepseek"].static_prices_by_slug[info["display_name"]]
        assert info["pricing_version"] == f"static:{price.verified_on.isoformat()}"


async def test_deepseek_sync_refuses_an_empty_catalog_before_retiring_anything() -> (
    None
):
    """Codex, PR 476: a transient `{"data": []}` must not delete the retained
    deployments, as the CheaperInference sync already refuses."""
    proxy_requests: list[httpx.Request] = []

    def proxy_response(request: httpx.Request) -> httpx.Response:
        proxy_requests.append(request)
        if request.url.path == "/model/info":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "model_name": "deepseek/deepseek-flash",
                            "model_info": {
                                "id": "deepseek/deepseek-flash@old",
                                "ge_platform_provider": "deepseek",
                            },
                        }
                    ]
                },
            )
        return httpx.Response(200, json={"ok": True})

    async with (
        httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(200, json={"object": "list", "data": []})
            )
        ) as provider_http,
        httpx.AsyncClient(transport=httpx.MockTransport(proxy_response)) as proxy_http,
    ):
        proxy = LiteLlmProxyClient(
            base_url="https://gateway.test", master_key="sk-master", http=proxy_http
        )
        with pytest.raises(ValueError, match="no priced model"):
            await sync_provider_catalog(
                "deepseek", proxy=proxy, api_key="deepseek-secret", http=provider_http
            )

    assert [r.url.path for r in proxy_requests if r.method == "POST"] == []


async def test_sync_provider_catalog_dispatches_openrouter() -> None:
    """The openrouter id registers catalog rows, not the static-price path."""
    body = (
        Path(__file__).parent
        / "fixtures"
        / "openrouter-models-cache-markers-2026-11-07.json"
    ).read_bytes()
    proxy_requests: list[httpx.Request] = []

    def proxy_response(request: httpx.Request) -> httpx.Response:
        """Record gateway writes and report an empty model list."""
        proxy_requests.append(request)
        return _proxy_response(request)

    async with (
        httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(200, content=body)
            )
        ) as provider_http,
        httpx.AsyncClient(transport=httpx.MockTransport(proxy_response)) as proxy_http,
    ):
        proxy = LiteLlmProxyClient(
            base_url="https://gateway.test", master_key="sk-master", http=proxy_http
        )
        result = await sync_provider_catalog(
            "openrouter", proxy=proxy, api_key="openrouter-secret", http=provider_http
        )

    assert result.provider_models > 0
    writes = [
        json.loads(request.read())
        for request in proxy_requests
        if request.method == "POST"
    ]
    qwen = next(
        body for body in writes if body["model_name"] == "openrouter/qwen/qwen3.7-flash"
    )
    assert qwen["litellm_params"]["cache_control_injection_points"]
    assert "openrouter-secret" not in json.dumps(writes)


_OPENROUTER_MODELS = json.loads(
    (
        Path(__file__).parent
        / "fixtures"
        / "openrouter-models-cache-markers-2026-11-07.json"
    ).read_text()
)


#: From the shipped row, so re-verifying a price moves this input, not a literal.
_DEEPSEEK_RATES = (
    *(MODEL_PROVIDERS["deepseek"].price_for_model("deepseek-v4-pro") or ()),
    MODEL_PROVIDERS["deepseek"].cache_read_price_for_model("deepseek-v4-pro"),
    None,
)


@pytest.mark.parametrize(
    ("provider_id", "document", "model", "rates"),
    [
        (
            "cheaperinference",
            _cheaperinference_catalog_page(),
            "cheaperinference/gpt-4.1-nano",
            (0.000000085, 0.00000034, 0.0000000085, 0.000000085),
        ),
        (
            "deepseek",
            DEEPSEEK_MODELS,
            "deepseek/deepseek-v4-pro",
            _DEEPSEEK_RATES,
        ),
        (
            "openrouter",
            _OPENROUTER_MODELS,
            "openrouter/qwen/qwen3.7-flash",
            (0.00000003, 0.00000013, 0.000000006, 0.000000038),
        ),
    ],
)
async def test_every_sync_serves_its_catalogs_prices_and_updates_rows_in_place(
    provider_id: str,
    document: dict,
    model: str,
    rates: tuple[float | Decimal | None, ...],
) -> None:
    """STA-1500: 1.109.0 drops prices sent in model_info, so rows listed no price and
    every pass recreated them."""
    gateway = ModelRowGateway()
    stamped = {**document, "pricing_checked_at": datetime.now(UTC).isoformat()}

    async with (
        httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, json=stamped))
        ) as provider_http,
        httpx.AsyncClient(transport=httpx.MockTransport(gateway)) as proxy_http,
    ):
        proxy = LiteLlmProxyClient(
            base_url="https://gateway.test", master_key="sk-master", http=proxy_http
        )
        for _ in range(2):
            gateway.calls.clear()
            result = await sync_provider_catalog(
                provider_id, proxy=proxy, api_key="provider-secret", http=provider_http
            )
        writes = set(gateway.calls)
        listed = await proxy.platform_models(PLATFORM_GATEWAY_PROVIDERS[provider_id])

    # A static price past its verification window reads cache_expired, still priced.
    assert "invalid_response" not in {row.availability_reason for row in listed}
    price = {row.provider_model_id: row.price for row in listed}[model]
    assert price is not None
    assert [
        None if rate is None else float(rate)
        for rate in (
            price.input_usd_per_token,
            price.output_usd_per_token,
            price.input_cache_read_usd_per_token,
            price.input_cache_write_usd_per_token,
        )
    ] == [None if rate is None else float(rate) for rate in rates]
    assert writes == {"/model/info", "/model/update"}
    assert result.rotated == 0


#: Per provider: two rows as it lists them, and the fields whose loss is tried.
_TWO_ROWS = {
    "cheaperinference": (
        [
            {**_cheaperinference_catalog_page()["data"][0], "id": model_id}
            for model_id in ("good", "live")
        ],
        ("id", "type", "endpoint", "capabilities", "pricing"),
    ),
    "deepseek": (DEEPSEEK_MODELS["data"], ("id",)),
    "openrouter": (
        _OPENROUTER_MODELS["data"][:2],
        ("id", "name", "context_length", "architecture", "pricing"),
    ),
}


def _odd_rows(row: dict, fields: tuple[str, ...]) -> dict[str, object]:
    """What a provider could send in place of *row*, by name."""
    return {
        "null": None,
        "a string": "not a row",
        "a number": 7,
        "a list": [],
        "an empty object": {},
        "a null id": {**row, "id": None},
        "a blank id": {**row, "id": " "},
        **{
            f"no {field}": {name: row[name] for name in row if name != field}
            for field in fields
        },
        **{f"{field} of the wrong type": {**row, field: [7]} for field in fields},
    }


async def _sync_passes(
    provider_id: str, *lists: list[object]
) -> list[tuple[set[str], list[str]]]:
    """Sync once per list into one gateway: its rows and the paths called, each time."""
    gateway = ModelRowGateway()
    passes: list[tuple[set[str], list[str]]] = []
    envelope = {
        **_cheaperinference_catalog_page(),
        "pricing_checked_at": datetime.now(UTC).isoformat(),
    }
    for rows in lists:
        gateway.calls.clear()
        body = {**envelope, "data": rows}

        def listed(_: httpx.Request, body: dict = body) -> httpx.Response:
            """The provider's list for this pass."""
            return httpx.Response(200, json=body)

        async with (
            httpx.AsyncClient(transport=httpx.MockTransport(listed)) as provider_http,
            httpx.AsyncClient(transport=httpx.MockTransport(gateway)) as proxy_http,
        ):
            await sync_provider_catalog(
                provider_id,
                proxy=LiteLlmProxyClient(
                    base_url="https://gateway.test",
                    master_key="sk-master",
                    http=proxy_http,
                ),
                api_key="provider-secret",
                http=provider_http,
            )
        passes.append((set(gateway.rows), list(gateway.calls)))
    return passes


@pytest.mark.parametrize(
    ("provider_id", "odd"),
    [
        pytest.param(provider_id, odd, id=f"{provider_id}-{name}")
        for provider_id, ((_, live), fields) in _TWO_ROWS.items()
        for name, odd in _odd_rows(live, fields).items()
    ],
)
async def test_a_row_no_sync_can_read_removes_no_known_model(
    provider_id: str, odd: object
) -> None:
    """Whatever a listed model's row turns into, its gateway row stays and the good
    row beside it is updated."""
    good, live = _TWO_ROWS[provider_id][0]

    (known, _), (after, calls) = await _sync_passes(
        provider_id, [good, live], [good, odd]
    )

    assert len(known) == 2
    assert after == known
    assert "/model/update" in calls


@pytest.mark.parametrize("unread", [{}, {"pricing": None}], ids=["read", "unread"])
@pytest.mark.parametrize("provider_id", _TWO_ROWS)
async def test_an_id_the_gateway_cannot_name_costs_only_its_own_row(
    provider_id: str, unread: dict
) -> None:
    """The models beside it are updated, and a listed one keeps its gateway row."""
    good, live = _TWO_ROWS[provider_id][0]
    capitals = {**live, **unread, "id": "Vendor/Model-7B"}

    (known, _), (after, calls) = await _sync_passes(
        provider_id, [good, live], [good, live, capitals]
    )

    assert after == known
    assert calls.count("/model/update") == 2


async def test_a_list_of_ids_the_gateway_cannot_name_removes_nothing() -> None:
    """With no model left to register the pass fails, as for an empty list."""
    good, live = _TWO_ROWS["cheaperinference"][0]

    with pytest.raises(ValueError, match="has no usable models"):
        await _sync_passes(
            "cheaperinference", [good, live], [{**live, "id": "Vendor/Model-7B"}]
        )


@pytest.mark.parametrize("provider_id", _TWO_ROWS)
async def test_a_model_that_left_goes_once_every_row_names_one(
    provider_id: str, caplog: pytest.LogCaptureFixture
) -> None:
    """A row with no id keeps the model that left, and says so, only while listed."""
    good, live = _TWO_ROWS[provider_id][0]

    (both, _), (held, _), (left, _) = await _sync_passes(
        provider_id, [good, live], [good, {}], [good]
    )

    assert held == both
    assert left == {f"{provider_id}/{good['id']}"}
    (gone,) = both - left
    assert [record.message for record in caplog.records if gone in record.message] == [
        f"{provider_id} listed a row with no id, so these gateway rows stay: {gone}"
    ]
