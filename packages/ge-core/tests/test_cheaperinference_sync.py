from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from fnmatch import fnmatchcase
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from litellm_gateway_replies import ModelRowGateway

from ge_core.adapters.cheaperinference_catalog import (
    CheaperInferenceCatalog,
    cheaperinference_price_is_fresh,
    normalize_cheaperinference_catalog,
)
from ge_core.adapters.cheaperinference_sync import (
    _registration,
    sync_cheaperinference_catalog,
)
from ge_core.adapters.litellm_proxy import LiteLlmProxyClient
from ge_core.ports.model_gateway import CatalogModel, ModelPrice


def test_a_priced_request_fee_is_registered() -> None:
    """A catalog price's request fee is sent as LiteLLM's per-request rate."""
    observed = datetime(2026, 9, 10, 21, 1, 9, tzinfo=UTC)
    model = CatalogModel(
        provider_model_id="gpt-4.1-nano",
        harbor_model_name="cheaperinference/gpt-4.1-nano",
        display_name="gpt-4.1-nano",
        price=ModelPrice(
            input_usd_per_token=Decimal("0.000000085"),
            output_usd_per_token=Decimal("0.00000034"),
            request_usd=Decimal("0.01"),
            observed_at=observed,
        ),
    )
    catalog = CheaperInferenceCatalog(
        pricing_version="v",
        pricing_checked_at="2026-09-10T21:01:09Z",
        models=(model,),
    )
    info = _registration(model, catalog)["model_info"]
    assert isinstance(info, dict)
    assert info["input_cost_per_request"] == pytest.approx(0.01)


def test_cheaperinference_price_freshness_bounds() -> None:
    now = datetime(2026, 9, 11, 18, tzinfo=UTC)

    assert cheaperinference_price_is_fresh(now - timedelta(hours=23), now=now)
    assert cheaperinference_price_is_fresh(now + timedelta(minutes=5), now=now)
    assert not cheaperinference_price_is_fresh(now - timedelta(hours=24), now=now)
    assert not cheaperinference_price_is_fresh(
        now + timedelta(minutes=5, seconds=1), now=now
    )
    assert not cheaperinference_price_is_fresh(now.replace(tzinfo=None), now=now)


async def test_sync_rejects_a_timezone_less_pricing_timestamp() -> None:
    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "pricing_version": "v1",
                "pricing_checked_at": "2026-09-11T18:00:00",
                "data": [],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        proxy = LiteLlmProxyClient(
            base_url="https://gateway.test", master_key="sk-master", http=http
        )
        with pytest.raises(ValueError, match="catalog is invalid"):
            await sync_cheaperinference_catalog(
                proxy=proxy,
                api_key="ci-secret",
                http=http,
            )


async def test_sync_upserts_live_models_and_retires_stale_db_rows() -> None:
    provider_requests: list[httpx.Request] = []
    proxy_requests: list[httpx.Request] = []

    def provider_response(request: httpx.Request) -> httpx.Response:
        provider_requests.append(request)
        return httpx.Response(
            200,
            json={
                "object": "list",
                "pricing_version": "sha256:catalog-v1",
                "pricing_checked_at": "2026-09-10T21:01:09Z",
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
            },
        )

    def proxy_response(request: httpx.Request) -> httpx.Response:
        proxy_requests.append(request)
        if request.url.path == "/model/info":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "model_name": "cheaperinference/retired-model",
                            "model_info": {
                                "id": "cheaperinference/retired-model",
                                "ge_platform_provider": "cheaperinference",
                            },
                        }
                    ]
                },
            )
        if request.url.path == "/model/update":
            return httpx.Response(
                404,
                json={"error": {"message": ("Authentication Error, model not found")}},
            )
        return httpx.Response(200, json={"ok": True})

    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(provider_response)) as provider,
        httpx.AsyncClient(transport=httpx.MockTransport(proxy_response)) as proxy_http,
    ):
        proxy = LiteLlmProxyClient(
            base_url="https://gateway.test",
            master_key="sk-master",
            http=proxy_http,
        )
        result = await sync_cheaperinference_catalog(
            proxy=proxy,
            api_key="ci-secret",
            http=provider,
        )

    assert result.provider_models == 1
    assert result.upserted == 1
    assert result.retired == 1
    assert provider_requests[0].url == ("https://api.cheaperinference.com/v1/models")
    assert provider_requests[0].headers["authorization"] == "Bearer ci-secret"
    writes = [request for request in proxy_requests if request.method == "POST"]
    # A model with no row is created outright (420: no /model/update round trip).
    assert [request.url.path for request in writes] == ["/model/new", "/model/delete"]
    registration = json.loads(writes[0].read())
    assert registration["model_name"] == "cheaperinference/gpt-4.1-nano"
    assert registration["litellm_params"] == {
        "model": "openai/gpt-4.1-nano",
        "api_base": "https://api.cheaperinference.com/v1",
        "api_key": "os.environ/CI_API_KEY",
        "input_cost_per_token": 0.000000085,
        "output_cost_per_token": 0.00000034,
        "cache_read_input_token_cost": 0.0000000085,
        "cache_creation_input_token_cost": 0.000000085,
    }
    assert registration["model_info"]["input_cost_per_token"] == 0.000000085
    assert registration["model_info"]["output_cost_per_token"] == 0.00000034
    assert registration["model_info"]["display_name"] == "gpt-4.1-nano"
    assert "ci-secret" not in json.dumps(registration)


def _catalog_page(ids: list[str]) -> dict:
    """A CheaperInference `/v1/models` page shaped like the recorded one above,
    with the provider's current pricing stamp."""
    return {
        "object": "list",
        "pricing_version": "sha256:catalog-v2",
        "pricing_checked_at": "2026-09-17T15:00:48.128Z",
        "data": [
            {
                "id": model_id,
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
            for model_id in ids
        ],
    }


async def test_sync_rotates_a_row_whose_update_kept_the_old_prices() -> None:
    """420 root cause, recorded on the dev gateway 2026-09-17: /model/update
    answers 200 with the previous model_info, so pricing_checked_at never
    moved after 2026-09-10. Red before: the sync trusted the 200 and stopped."""
    provider_requests: list[httpx.Request] = []
    proxy_requests: list[httpx.Request] = []
    old_info = {
        "id": "cheaperinference/gpt-4.1-nano",
        "ge_platform_provider": "cheaperinference",
        "pricing_version": "sha256:old",
        "pricing_checked_at": "2026-09-10T22:00:48.400Z",
        "input_cost_per_token": 0.000000085,
        "output_cost_per_token": 0.00000034,
    }

    def provider_response(request: httpx.Request) -> httpx.Response:
        provider_requests.append(request)
        return httpx.Response(200, json=_catalog_page(["gpt-4.1-nano"]))

    def proxy_response(request: httpx.Request) -> httpx.Response:
        proxy_requests.append(request)
        if request.url.path == "/model/info":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "model_name": "cheaperinference/gpt-4.1-nano",
                            "litellm_params": {"model": "openai/gpt-4.1-nano"},
                            "model_info": old_info,
                        }
                    ]
                },
            )
        if request.url.path == "/model/update":
            # The live gateway: 200, and the model_info it already had.
            return httpx.Response(
                200,
                json={
                    "model_name": "cheaperinference/gpt-4.1-nano",
                    "model_info": old_info,
                },
            )
        return httpx.Response(200, json={"ok": True})

    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(provider_response)) as provider,
        httpx.AsyncClient(transport=httpx.MockTransport(proxy_response)) as proxy_http,
    ):
        proxy = LiteLlmProxyClient(
            base_url="https://gateway.test", master_key="sk-master", http=proxy_http
        )
        result = await sync_cheaperinference_catalog(
            proxy=proxy, api_key="ci-secret", http=provider
        )

    paths = [request.url.path for request in proxy_requests]
    assert paths == ["/model/info", "/model/update", "/model/new", "/model/delete"]
    created = json.loads(proxy_requests[2].content)
    assert created["model_name"] == "cheaperinference/gpt-4.1-nano"
    assert created["model_info"]["id"].startswith("cheaperinference/gpt-4.1-nano@")
    assert created["model_info"]["id"] != old_info["id"]
    assert created["model_info"]["pricing_checked_at"] != old_info["pricing_checked_at"]
    deleted = json.loads(proxy_requests[3].content)
    assert deleted == {"id": "cheaperinference/gpt-4.1-nano"}
    assert result.rotated == 1 and result.upserted == 1 and result.retired == 0


async def test_sync_leaves_a_row_alone_when_the_update_landed() -> None:
    """The gateway that applies the prices gets no rotation: one update, no
    /model/new, no delete."""
    row_id = "cheaperinference/gpt-4.1-nano"
    gateway = ModelRowGateway()
    gateway.rows[row_id] = {
        "model_name": row_id,
        "litellm_params": {"model": "openai/gpt-4.1-nano"},
        "model_info": {"id": row_id, "ge_platform_provider": "cheaperinference"},
    }

    def provider_response(request: httpx.Request) -> httpx.Response:
        """The provider's catalog, listing the one model the gateway holds."""
        return httpx.Response(200, json=_catalog_page(["gpt-4.1-nano"]))

    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(provider_response)) as provider,
        httpx.AsyncClient(transport=httpx.MockTransport(gateway)) as proxy_http,
    ):
        proxy = LiteLlmProxyClient(
            base_url="https://gateway.test", master_key="sk-master", http=proxy_http
        )
        result = await sync_cheaperinference_catalog(
            proxy=proxy, api_key="ci-secret", http=provider
        )

    assert gateway.calls == ["/model/info", "/model/update"]
    assert result.rotated == 0


async def test_sync_rejects_an_unusable_provider_catalog() -> None:
    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"object": "list", "data": "not-a-list"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        proxy = LiteLlmProxyClient(
            base_url="https://gateway.test", master_key="sk-master", http=http
        )
        try:
            await sync_cheaperinference_catalog(
                proxy=proxy,
                api_key="ci-secret",
                http=http,
            )
        except ValueError as exc:
            assert str(exc) == "CheaperInference catalog is invalid"
        else:
            raise AssertionError("invalid catalog was accepted")


def _live_sized_page() -> dict:
    """The `/v1/models` read on 2026-10-31: 640 rows, 332 usable, 2.7 MiB, most of it
    per-row price detail the parser ignores."""
    page = _catalog_page([f"model-{index}" for index in range(332)])
    for row in page["data"]:
        row["pricing"]["reference_resolution_prices"] = {"1024x1024": "0.04" * 1100}
    image = {**page["data"][0], "type": "image", "endpoint": "/v1/images/generations"}
    page["data"] += [{**image, "id": f"image-{index}"} for index in range(308)]
    return page


async def test_sync_registers_every_usable_model_of_a_live_sized_catalog() -> None:
    """The catalog outgrew 2 MiB and 200 usable models, and every run after failed."""
    page = _live_sized_page()
    assert len(json.dumps(page)) > 2 * 1024 * 1024
    writes: list[httpx.Request] = []

    def proxy_response(request: httpx.Request) -> httpx.Response:
        """Report no registered models and record every write."""
        if request.url.path == "/model/info":
            return httpx.Response(200, json={"data": []})
        writes.append(request)
        return httpx.Response(200, json={"ok": True})

    async with (
        httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, json=page))
        ) as provider,
        httpx.AsyncClient(transport=httpx.MockTransport(proxy_response)) as proxy_http,
    ):
        proxy = LiteLlmProxyClient(
            base_url="https://gateway.test", master_key="sk-master", http=proxy_http
        )
        result = await sync_cheaperinference_catalog(
            proxy=proxy, api_key="ci-secret", http=provider
        )

    assert result.provider_models == result.upserted == 332
    assert [request.url.path for request in writes] == ["/model/new"] * 332


def _bad_row(*without: str, **fields: object) -> dict:
    """The page's row `bad`, less some fields and with these in place of the good."""
    row = {**_catalog_page(["bad"])["data"][0], **fields}
    return {name: value for name, value in row.items() if name not in without}


@pytest.mark.parametrize(
    "bad",
    [
        _bad_row(context_length=200_000.0),
        _bad_row(capabilities=None),
        _bad_row(pricing=None),
        _bad_row(pricing={"currency": "USD", "input_per_million": "0.1"}),
        _bad_row(
            pricing={
                "currency": "USD",
                "input_per_million": 0.1,
                "output_per_million": "0.4",
            }
        ),
        _bad_row(
            pricing={
                "currency": "USD",
                "input_per_million": "0.1",
                "output_per_million": "-1",
            }
        ),
        _bad_row(
            pricing={
                "currency": "EUR",
                "input_per_million": "0.1",
                "output_per_million": "0.4",
            }
        ),
        _bad_row("type"),
        _bad_row(type=None),
        _bad_row(type=7),
        _bad_row(type=" "),
        _bad_row(type="Text"),
        _bad_row("endpoint"),
        _bad_row(endpoint=None),
        _bad_row(endpoint=""),
        _bad_row(capabilities={}),
        _bad_row(capabilities={"streaming": None}),
    ],
    ids=[
        "context",
        "capabilities",
        "unpriced",
        "half a price",
        "number",
        "negative",
        "currency",
        "no type",
        "null type",
        "number type",
        "blank type",
        "type in capitals",
        "no endpoint",
        "null endpoint",
        "blank endpoint",
        "no streaming",
        "null streaming",
    ],
)
def test_a_row_the_reader_refuses_costs_only_itself(
    bad: dict, caplog: pytest.LogCaptureFixture
) -> None:
    """Its neighbours are listed, and one warning names it."""
    page = _catalog_page(["first", "last"])
    page["data"].insert(1, bad)

    catalog = normalize_cheaperinference_catalog(page, secret="ci-secret")

    assert [model.provider_model_id for model in catalog.models] == ["first", "last"]
    assert catalog.dropped == ("bad",)
    assert [record.message for record in caplog.records] == [
        "CheaperInference catalog dropped 1 of 3 rows it could not read or price: bad"
    ]


@pytest.mark.parametrize("bad", [None, "not a row", 7, [], {}, _bad_row(id=" ")])
def test_a_row_that_names_no_model_is_left_out_of_the_list(bad: object) -> None:
    """The rest is listed, for a saved key's page too, and the row is counted."""
    page = _catalog_page(["first", "last"])
    page["data"].insert(1, bad)

    catalog = normalize_cheaperinference_catalog(
        page, secret="ci-secret", allow_unpriced=True
    )

    assert [model.provider_model_id for model in catalog.models] == ["first", "last"]
    assert catalog.dropped == ("<no id>",)


def test_another_kind_of_row_is_never_read() -> None:
    """A row that names another type or endpoint, or no streaming, costs nothing,
    with a text model's id too."""
    page = _catalog_page(["shared"])
    page["data"] += [
        {"id": "picture", "type": "image"},
        {"id": "shared", "type": "image"},
        _bad_row(id="shared", endpoint="/v1/responses"),
        _bad_row(capabilities={"streaming": False}),
    ]

    catalog = normalize_cheaperinference_catalog(page, secret="ci-secret")

    assert [model.provider_model_id for model in catalog.models] == ["shared"]
    assert catalog.dropped == ()


def test_an_unreadable_row_that_repeats_an_id_costs_only_itself() -> None:
    """The readable row of that id is listed; only two readable ones refuse the list."""
    page = _catalog_page(["shared", "other"])
    page["data"].append(_bad_row(id="shared", type=None))

    catalog = normalize_cheaperinference_catalog(page, secret="ci-secret")

    assert [model.provider_model_id for model in catalog.models] == ["shared", "other"]
    assert catalog.dropped == ("shared",)


@pytest.mark.parametrize(
    "rows, message",
    [
        (
            [*_catalog_page(["twice", "other"])["data"], _bad_row(id="twice")],
            "contains duplicate models",
        ),
        ([_bad_row(pricing=None)], "has no usable models"),
        (["not a row"], "has no usable models"),
        ({"a": "row"}, "catalog is invalid"),
    ],
    ids=["duplicate", "nothing left", "no object", "not a list"],
)
def test_a_body_that_cannot_be_trusted_is_still_refused(
    rows: object, message: str
) -> None:
    """Dropping rows does not soften what refuses the whole list."""
    page = {**_catalog_page([]), "data": rows}
    with pytest.raises(ValueError, match=message):
        normalize_cheaperinference_catalog(page, secret="ci-secret")


async def test_the_sync_keeps_the_row_of_a_model_it_could_not_read() -> None:
    """A model still in the list is not deleted for one bad row; one that left, or
    whose row now says it is another kind, is."""
    page = _catalog_page(["good"])
    page["data"] += [
        _bad_row(pricing=None),
        _bad_row(id="untyped", type=None),
        _bad_row(id="picture", type="image"),
    ]
    writes: list[tuple[str, str]] = []

    def proxy_response(request: httpx.Request) -> httpx.Response:
        """Hold a row for each unreadable model and two to delete; note each write."""
        if request.url.path == "/model/info":
            names = [
                f"cheaperinference/{model_id}"
                for model_id in ("bad", "untyped", "picture", "left")
            ]
            rows = [
                {
                    "model_name": name,
                    "model_info": {
                        "id": name,
                        "ge_platform_provider": "cheaperinference",
                    },
                }
                for name in names
            ]
            return httpx.Response(200, json={"data": rows})
        body = json.loads(request.read())
        writes.append((request.url.path, body.get("model_name") or body.get("id")))
        return httpx.Response(200, json={"ok": True})

    async with (
        httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, json=page))
        ) as provider,
        httpx.AsyncClient(transport=httpx.MockTransport(proxy_response)) as proxy_http,
    ):
        proxy = LiteLlmProxyClient(
            base_url="https://gateway.test", master_key="sk-master", http=proxy_http
        )
        result = await sync_cheaperinference_catalog(
            proxy=proxy, api_key="ci-secret", http=provider
        )

    assert writes == [
        ("/model/new", "cheaperinference/good"),
        ("/model/delete", "cheaperinference/left"),
        ("/model/delete", "cheaperinference/picture"),
    ]
    assert (result.upserted, result.retired) == (1, 2)


async def test_sync_rejects_an_empty_usable_catalog_before_gateway_writes() -> None:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "pricing_version": "v1",
                "pricing_checked_at": "2026-09-10T21:01:09Z",
                "data": [],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        proxy = LiteLlmProxyClient(
            base_url="https://gateway.test", master_key="sk-master", http=http
        )
        with pytest.raises(ValueError, match="has no usable models"):
            await sync_cheaperinference_catalog(
                proxy=proxy,
                api_key="ci-secret",
                http=http,
            )

    assert [request.url.host for request in requests] == ["api.cheaperinference.com"]


async def test_sync_rejects_a_json_escaped_reflection_of_the_api_key() -> None:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            content=(
                b'{"pricing_version":"v1","pricing_checked_at":"2026-09-10T21:01:09Z",'
                b'"data":[{"id":"safe-model","owned_by":"\\u0063i-secret",'
                b'"type":"text","endpoint":"/v1/chat/completions",'
                b'"capabilities":{"streaming":true},"pricing":{"currency":"USD",'
                b'"input_per_million":"0.1","output_per_million":"0.2"}}]}'
            ),
            headers={"content-type": "application/json"},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        proxy = LiteLlmProxyClient(
            base_url="https://gateway.test", master_key="sk-master", http=http
        )
        with pytest.raises(ValueError, match="reflected a credential"):
            await sync_cheaperinference_catalog(
                proxy=proxy,
                api_key="ci-secret",
                http=http,
            )

    assert [request.url.host for request in requests] == ["api.cheaperinference.com"]


async def test_sync_treats_deeply_nested_json_as_an_invalid_catalog() -> None:
    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"[" * 5000 + b"0" + b"]" * 5000)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        proxy = LiteLlmProxyClient(
            base_url="https://gateway.test", master_key="sk-master", http=http
        )
        with pytest.raises(ValueError, match="catalog is invalid"):
            await sync_cheaperinference_catalog(
                proxy=proxy,
                api_key="ci-secret",
                http=http,
            )


@pytest.mark.asyncio
async def test_the_sync_cli_mints_its_identity_token_from_the_credentials_file(
    monkeypatch,
) -> None:
    """PR 398 review: the documented catalog-sync CLI must honour the same file
    setting as the API, worker and smoke CLI, not fall back to ambient ADC."""
    from ge_core.adapters import cheaperinference_sync_cli as cli

    built: list[tuple[tuple, dict]] = []

    class Provider:
        def __init__(self, *args, **kwargs):
            built.append((args, kwargs))

    async def fake_sync(**kwargs):
        return SimpleNamespace()

    monkeypatch.setattr(cli, "CloudRunIdentityTokenProvider", Provider)
    monkeypatch.setattr(cli, "sync_cheaperinference_catalog", fake_sync)
    monkeypatch.setattr(cli, "asdict", lambda _result: {})
    for name, value in {
        "GE_METER__LITELLM_BASE_URL": "https://management.example",
        "GE_METER__LITELLM_MASTER_KEY": "sk-master-0123456789abcdef",
        "GE_METER__LITELLM_IDENTITY_TOKEN_AUDIENCE": "https://management.example",
        "GE_METER__LITELLM_IDENTITY_CREDENTIALS_FILE": "/adc/impersonated.json",
        "CI_API_KEY": "ci-key-0123456789",
    }.items():
        monkeypatch.setenv(name, value)

    await cli._main()  # noqa: SLF001

    assert built == [
        (
            ("https://management.example",),
            {"credentials_file": "/adc/impersonated.json"},
        )
    ]


@pytest.mark.parametrize(
    ("module", "sync_name", "env"),
    [
        (
            "cheaperinference_sync_cli",
            "sync_cheaperinference_catalog",
            {"CI_API_KEY": "[redacted:keyed]"},
        ),
        (
            "provider_sync_cli",
            "sync_provider_catalog",
            {"GE_PROVIDER_SYNC_ID": "openrouter"},
        ),
    ],
)
async def test_the_sync_clis_wait_out_a_starting_gateway_instance(
    monkeypatch, module: str, sync_name: str, env: dict[str, str]
) -> None:
    """The job's first call can reach a cold gateway instance, so both sync CLIs give
    the gateway a call timeout that covers its start (2026-11-23 failed pass)."""
    from importlib import import_module

    from ge_core.adapters.cheaperinference_sync import SYNC_GATEWAY_TIMEOUT_SECONDS

    cli = import_module(f"ge_core.adapters.{module}")
    seen: list[float] = []

    class Proxy:
        """Record the timeout passed by the CLI."""

        def __init__(self, **kwargs):
            """Capture the requested gateway timeout."""
            seen.append(kwargs["timeout_seconds"])

    async def fake_sync(*args, **kwargs):
        """Skip catalog writes while checking CLI setup."""
        return SimpleNamespace()

    monkeypatch.setattr(cli, "LiteLlmProxyClient", Proxy)
    monkeypatch.setattr(cli, sync_name, fake_sync)
    monkeypatch.setattr(cli, "asdict", lambda _result: {})
    for name, value in {
        "GE_METER__LITELLM_BASE_URL": "https://management.example",
        "GE_METER__LITELLM_MASTER_KEY": "[redacted:openai-api-key]",
        **env,
    }.items():
        monkeypatch.setenv(name, value)

    await cli._main()  # noqa: SLF001

    assert seen == [SYNC_GATEWAY_TIMEOUT_SECONDS]
    assert SYNC_GATEWAY_TIMEOUT_SECONDS >= 90.0


async def test_a_proxy_request_carries_the_client_timeout_on_a_shared_http_client() -> (
    None
):
    """A shared client's own default is overridden per request by the proxy timeout."""
    seen: list[float | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Record the read timeout the request carries."""
        seen.append(request.extensions["timeout"]["read"])
        return httpx.Response(200, json={})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), timeout=30.0
    ) as http:
        proxy = LiteLlmProxyClient(
            base_url="https://management.example",
            master_key="[redacted:openai-api-key]",
            http=http,
            timeout_seconds=120.0,
        )
        await proxy._request("GET", "/health/readiness")  # noqa: SLF001

    assert seen == [120.0]


async def test_a_claude_model_registers_with_cache_markers() -> None:
    """U1 probe 2026-10-18: CheaperInference Claude wrote the cache on every call
    and read it only when the request carried markers."""
    document = {
        "object": "list",
        "pricing_version": "sha256:catalog-v1",
        "pricing_checked_at": "2026-10-18T19:00:00Z",
        "data": [
            {
                "id": "claude-haiku-5.5",
                "object": "model",
                "owned_by": "Anthropic",
                "provider": "Anthropic",
                "type": "text",
                "endpoint": "/v1/chat/completions",
                "context_length": 200_000,
                "capabilities": {"streaming": True},
                "pricing": {
                    "currency": "USD",
                    "input_per_million": "0.065000",
                    "output_per_million": "0.325000",
                    "cache_read_input_per_million": "0.006501747600",
                    "cache_write_input_per_million": "0.081271845000",
                },
            }
        ],
    }
    registrations = await _synced_registrations(document)
    assert _injection_points(registrations["claude-haiku-5.5"]) == _BOTH_POINTS


_CI_CATALOG = (
    Path(__file__).parent
    / "fixtures/cheaperinference-models-cache-markers-2026-11-07.json"
)
_BOTH_POINTS = [
    {"location": "message", "role": "system"},
    {"location": "message", "index": -1},
]


def _ci_document() -> dict[str, object]:
    """The trimmed CheaperInference catalog used by the marker-rule tests."""
    document = json.loads(_CI_CATALOG.read_text())
    assert isinstance(document, dict)
    return document


async def _synced_registrations(
    document: dict[str, object] | None = None,
) -> dict[str, dict[str, object]]:
    """Registrations the sync writes for the trimmed catalog, keyed by model id."""
    catalog = _ci_document() if document is None else document
    writes: list[httpx.Request] = []

    def provider_response(_request: httpx.Request) -> httpx.Response:
        """Answer with the trimmed catalog."""
        return httpx.Response(200, json=catalog)

    def proxy_response(request: httpx.Request) -> httpx.Response:
        """Record gateway writes and answer as a gateway with no rows."""
        if request.method == "POST":
            writes.append(request)
        if request.url.path == "/model/info":
            return httpx.Response(200, json={"data": []})
        return httpx.Response(200, json={"ok": True})

    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(provider_response)) as provider,
        httpx.AsyncClient(transport=httpx.MockTransport(proxy_response)) as proxy_http,
    ):
        proxy = LiteLlmProxyClient(
            base_url="https://gateway.test", master_key="sk-master", http=proxy_http
        )
        await sync_cheaperinference_catalog(
            proxy=proxy, api_key="ci-secret", http=provider
        )
    registrations: dict[str, dict[str, object]] = {}
    for request in writes:
        if request.url.path != "/model/new":
            continue
        item = json.loads(request.read())
        model_id = str(item["model_name"]).removeprefix("cheaperinference/")
        registrations[model_id] = item
    return registrations


def _injection_points(registration: dict[str, object]) -> object:
    """The registration's injection points, or None when it carries none."""
    params = registration["litellm_params"]
    assert isinstance(params, dict)
    return params.get("cache_control_injection_points")


async def test_registration_marks_by_vendor() -> None:
    """Anthropic and anthropic both get points, and the platform id stays put."""
    catalog = normalize_cheaperinference_catalog(_ci_document(), secret="ci-secret")
    by_vendor = {model.provider_model_id: model.vendor for model in catalog.models}
    assert by_vendor["claude-haiku-5.5"] == "Anthropic"
    assert by_vendor["claude-haiku-4.5"] == "anthropic"
    assert all(model.provider == "cheaperinference" for model in catalog.models)
    registrations = await _synced_registrations()
    for model_id, vendor in by_vendor.items():
        if (vendor or "").lower() == "anthropic":
            assert _injection_points(registrations[model_id]) == _BOTH_POINTS


async def test_registration_marks_an_anthropic_id_outside_the_claude_glob() -> None:
    """Vendor forwarding marks an Anthropic id that claude-* does not match."""
    document = _ci_document()
    data = document["data"]
    assert isinstance(data, list)
    source = next(
        row
        for row in data
        if isinstance(row, dict) and row.get("id") == "claude-haiku-5.5"
    )
    row = dict(source)
    row["id"] = "vendor-only-anthropic"
    data.append(row)
    registrations = await _synced_registrations(document)

    assert _injection_points(registrations["vendor-only-anthropic"]) == _BOTH_POINTS


async def test_registration_keeps_marking_every_claude_model_the_glob_marked() -> None:
    """Every claude-* id in the fixture still gets points."""
    document = _ci_document()
    data = document["data"]
    assert isinstance(data, list)
    claude_ids = [
        str(row["id"])
        for row in data
        if isinstance(row, dict) and fnmatchcase(str(row["id"]), "claude-*")
    ]
    assert claude_ids
    registrations = await _synced_registrations()
    for model_id in claude_ids:
        assert _injection_points(registrations[model_id]) == _BOTH_POINTS


async def test_registration_marks_only_the_measured_alibaba_ids() -> None:
    """qwen3.5-flash and qwen3.7-flash are marked; other Alibaba ids are not."""
    registrations = await _synced_registrations()
    assert _injection_points(registrations["qwen3.5-flash"]) == _BOTH_POINTS
    assert _injection_points(registrations["qwen3.7-flash"]) == _BOTH_POINTS
    assert _injection_points(registrations["qwen3-coder-30b-a3b"]) is None
    assert _injection_points(registrations["gpt-4.1-nano"]) is None
