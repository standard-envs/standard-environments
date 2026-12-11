"""OpenRouter catalog rows in LiteLLM, one exact model per catalog id."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from fnmatch import fnmatchcase
from pathlib import Path

import httpx
import pytest

from ge_cli_core.models.platform_gateway_providers import PLATFORM_GATEWAY_PROVIDERS
from ge_cli_core.models.provider_upstreams import PROVIDER_UPSTREAMS
from ge_core.adapters.direct_openrouter_gateway import openrouter_catalog_models
from ge_core.adapters.litellm_proxy import LiteLlmProxyClient
from ge_core.adapters.openrouter_sync import sync_openrouter_catalog
from ge_core.models.credential import CredentialProvider

_FIXTURES = Path(__file__).parent / "fixtures"
_CATALOG = _FIXTURES / "openrouter-models-cache-markers-2026-11-07.json"
_INVENTED = _FIXTURES / "openrouter-models-cache-markers-invented-2026-11-07.json"
_DEFAULT_POINTS = [
    {"location": "message", "role": "system"},
    {"location": "message", "index": -1},
]
_SYSTEM_ONLY = [{"location": "message", "role": "system"}]


def test_a_cache_rate_change_changes_the_pricing_version() -> None:
    """A cache read or write change moves the version when the base rates stay."""
    from decimal import Decimal

    from ge_core.adapters.openrouter_sync import _pricing_version
    from ge_core.ports.model_gateway import ModelPrice

    observed = datetime(2026, 11, 7, tzinfo=UTC)
    base = {
        "input_usd_per_token": Decimal("1"),
        "output_usd_per_token": Decimal("2"),
        "observed_at": observed,
    }
    plain = _pricing_version(ModelPrice(**base))
    read = _pricing_version(
        ModelPrice(**base, input_cache_read_usd_per_token=Decimal("0.1"))
    )
    write = _pricing_version(
        ModelPrice(**base, input_cache_write_usd_per_token=Decimal("0.2"))
    )
    fee = _pricing_version(ModelPrice(**base, request_usd=Decimal("0.01")))
    assert len({plain, read, write, fee}) == 4


def test_a_request_fee_is_registered_with_the_token_rates() -> None:
    """A catalog request fee is sent as LiteLLM's per-request rate."""
    from decimal import Decimal

    from ge_core.adapters.openrouter_sync import _registration
    from ge_core.ports.model_gateway import CatalogModel, ModelPrice

    observed = datetime(2026, 11, 7, tzinfo=UTC)
    model = CatalogModel(
        provider_model_id="openai/gpt-4.1",
        harbor_model_name="openrouter/openai/gpt-4.1",
        display_name="openai/gpt-4.1",
        price=ModelPrice(
            input_usd_per_token=Decimal("0.000002"),
            output_usd_per_token=Decimal("0.000008"),
            request_usd=Decimal("0.01"),
            observed_at=observed,
        ),
    )
    info = _registration(model)["model_info"]
    assert isinstance(info, dict)
    assert info["input_cost_per_request"] == pytest.approx(0.01)


def _stale_openrouter_row() -> dict[str, object]:
    """One retained OpenRouter row the next catalog no longer lists."""
    return {
        "model_name": "openrouter/retired/old",
        "model_info": {
            "id": "openrouter/retired/old",
            "ge_platform_provider": "openrouter",
        },
    }


async def _run(
    body: bytes,
    *,
    info: list[dict[str, object]] | None = None,
    status: int = 200,
    fail: Exception | None = None,
) -> tuple[object | None, ValueError | None, list[httpx.Request], list[httpx.Request]]:
    """Sync one catalog body; keep the error so a refusal can show no writes."""
    provider_requests: list[httpx.Request] = []
    proxy_requests: list[httpx.Request] = []

    def provider_response(request: httpx.Request) -> httpx.Response:
        """Return the recorded catalog body, or the failure this case names."""
        provider_requests.append(request)
        if fail is not None:
            raise fail
        return httpx.Response(status, content=body)

    def proxy_response(request: httpx.Request) -> httpx.Response:
        """Answer the gateway's model list, and treat a missing row as new."""
        proxy_requests.append(request)
        if request.url.path == "/model/info":
            return httpx.Response(200, json={"data": info or []})
        if request.url.path == "/model/update":
            return httpx.Response(
                404,
                json={"error": {"message": "Authentication Error, model not found"}},
            )
        return httpx.Response(200, json={"ok": True})

    result: object | None = None
    error: ValueError | None = None
    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(provider_response)) as http,
        httpx.AsyncClient(transport=httpx.MockTransport(proxy_response)) as proxy_http,
    ):
        proxy = LiteLlmProxyClient(
            base_url="https://gateway.test", master_key="sk-master", http=proxy_http
        )
        try:
            result = await sync_openrouter_catalog(proxy=proxy, http=http)
        except ValueError as exc:
            error = exc
    return result, error, provider_requests, proxy_requests


def _writes(requests: list[httpx.Request]) -> list[dict[str, object]]:
    """JSON bodies of the gateway's POST calls, in order."""
    return [
        json.loads(request.read()) for request in requests if request.method == "POST"
    ]


def _by_name(writes: list[dict[str, object]]) -> dict[str, dict[str, object]]:
    """Registrations keyed by model name; deletes have no model_name."""
    return {
        str(body["model_name"]): body
        for body in writes
        if isinstance(body.get("model_name"), str)
    }


async def test_registration_carries_injection_points_for_a_write_priced_family() -> (
    None
):
    """A write price marks the family, and Google keeps the system point only."""
    _result, error, provider_requests, proxy_requests = await _run(
        _CATALOG.read_bytes()
    )

    assert error is None
    assert str(provider_requests[0].url) == "https://openrouter.ai/api/v1/models"
    assert "authorization" not in provider_requests[0].headers
    rows = _by_name(_writes(proxy_requests))
    qwen = rows["openrouter/qwen/qwen3.7-flash"]["litellm_params"]
    gemini = rows["openrouter/google/gemini-3.7-flash"]["litellm_params"]
    claude = rows["openrouter/anthropic/claude-haiku-5.5"]["litellm_params"]
    assert (
        isinstance(qwen, dict) and isinstance(gemini, dict) and isinstance(claude, dict)
    )
    assert qwen["cache_control_injection_points"] == _DEFAULT_POINTS
    assert gemini["cache_control_injection_points"] == _SYSTEM_ONLY
    assert claude["cache_control_injection_points"] == _DEFAULT_POINTS
    for params in (qwen, gemini, claude):
        assert "order" not in params
        assert "sort" not in params
        assert "api_base" not in params


async def test_registration_has_no_injection_points_for_an_implicit_model() -> None:
    """Implicit, read-only, and unpriced rows are registered without markers."""
    _result, error, _provider, proxy_requests = await _run(_CATALOG.read_bytes())

    assert error is None
    rows = _by_name(_writes(proxy_requests))
    for model_id in (
        "deepseek/deepseek-v4-flash",
        "qwen/qwen3.6-35b-a3b",
        "moonshotai/kimi-k2-thinking",
        "google/gemma-3-27b-it",
        "tencent/hy-mt2-7b",
    ):
        params = rows[f"openrouter/{model_id}"]["litellm_params"]
        assert isinstance(params, dict)
        assert "cache_control_injection_points" not in params


async def test_registration_keeps_reasoning_effort_allowed() -> None:
    """Every exact row allows reasoning_effort, marked or not."""
    _result, error, _provider, proxy_requests = await _run(_CATALOG.read_bytes())

    assert error is None
    for body in _by_name(_writes(proxy_requests)).values():
        params = body["litellm_params"]
        assert isinstance(params, dict)
        assert params["allowed_openai_params"] == ["reasoning_effort"]
        assert params["api_key"] == "os.environ/OPENROUTER_API_KEY"
        assert params["model"] == body["model_name"]


async def test_registration_uses_catalog_prices_and_freshness_stamp() -> None:
    """Prices and cache rates come from the catalog; the stamp is this read."""
    before = datetime.now(UTC)
    _result, error, _provider, proxy_requests = await _run(_CATALOG.read_bytes())
    after = datetime.now(UTC)

    assert error is None
    parsed = {
        model.provider_model_id: model
        for model in openrouter_catalog_models(
            _CATALOG.read_bytes(), observed_at=before
        )
    }
    rows = _by_name(_writes(proxy_requests))
    for model_id, model in parsed.items():
        info = rows[f"openrouter/{model_id}"]["model_info"]
        assert isinstance(info, dict)
        price = model.price
        assert price is not None
        assert info["ge_platform_provider"] == "openrouter"
        assert info["input_cost_per_token"] == float(price.input_usd_per_token)
        assert info["output_cost_per_token"] == float(price.output_usd_per_token)
        checked = datetime.fromisoformat(str(info["pricing_checked_at"]))
        assert before <= checked <= after
        assert isinstance(info["pricing_version"], str) and info["pricing_version"]
        read = price.input_cache_read_usd_per_token
        write = price.input_cache_write_usd_per_token
        if read is None:
            assert "cache_read_input_token_cost" not in info
        else:
            assert info["cache_read_input_token_cost"] == float(read)
        if write is None:
            assert "cache_creation_input_token_cost" not in info
        else:
            assert info["cache_creation_input_token_cost"] == float(write)


async def test_a_new_family_in_the_catalog_gets_its_row_with_no_code_change() -> None:
    """An invented write-priced family is marked from the catalog, not a glob."""
    _result, error, _provider, proxy_requests = await _run(_INVENTED.read_bytes())

    assert error is None
    rows = _by_name(_writes(proxy_requests))
    assert set(rows) == {"openrouter/invented/cache-writer-1"}
    params = rows["openrouter/invented/cache-writer-1"]["litellm_params"]
    assert isinstance(params, dict)
    assert params["cache_control_injection_points"] == _DEFAULT_POINTS
    upstream = PROVIDER_UPSTREAMS[CredentialProvider.OPENROUTER]
    assert not any(
        fnmatchcase("invented/cache-writer-1", glob)
        for glob in upstream.cache_marker_models
    )


async def test_a_provider_http_failure_writes_nothing() -> None:
    """A 503 or a dropped connection retires nothing."""
    retained = [_stale_openrouter_row()]
    for kwargs in (
        {"status": 503},
        {"fail": httpx.ConnectError("dropped")},
    ):
        result, error, _provider, proxy_requests = await _run(
            b"", info=retained, **kwargs
        )
        assert result is None
        assert error is not None and "unavailable" in str(error)
        assert [
            request.url.path for request in proxy_requests if request.method == "POST"
        ] == []


async def test_parser_drift_retires_nothing() -> None:
    """A duplicate id or a drop past the floor raises and writes nothing."""
    document = json.loads(_INVENTED.read_text())
    duplicate = json.loads(json.dumps(document))
    duplicate["data"].append(json.loads(json.dumps(document["data"][0])))
    drifted = json.loads(json.dumps(document))
    for index in range(6):
        broken = json.loads(json.dumps(document["data"][0]))
        broken["id"] = f"invented/unpriceable-{index}"
        broken["canonical_slug"] = broken["id"]
        broken["pricing"]["prompt"] = "not-a-price"
        drifted["data"].append(broken)
    retained = [_stale_openrouter_row()]
    for body in (duplicate, drifted):
        result, error, _provider, proxy_requests = await _run(
            json.dumps(body).encode(), info=retained
        )
        assert result is None
        assert error is not None and "invalid" in str(error)
        assert [
            request.url.path for request in proxy_requests if request.method == "POST"
        ] == []


async def test_a_private_catalog_cli_still_requires_its_key(monkeypatch) -> None:
    """CheaperInference stays refused when its key is absent."""
    from ge_core.adapters import provider_sync_cli as cli

    key_name = PLATFORM_GATEWAY_PROVIDERS["cheaperinference"].api_key_env
    for name, value in {
        "GE_PROVIDER_SYNC_ID": "cheaperinference",
        "GE_METER__LITELLM_BASE_URL": "https://management.example",
        "GE_METER__LITELLM_MASTER_KEY": "sk-master-0123456789abcdef",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv(key_name, raising=False)

    with pytest.raises(SystemExit, match=key_name):
        await cli._main()


async def test_empty_catalog_retires_nothing() -> None:
    """An empty or invalid catalog raises and does not delete retained rows."""
    retained = [_stale_openrouter_row()]
    for body in (b'{"data":[]}', b"not-json"):
        result, error, _provider, proxy_requests = await _run(body, info=retained)
        assert result is None
        assert error is not None
        assert [
            request.url.path for request in proxy_requests if request.method == "POST"
        ] == []


async def test_the_openrouter_cli_does_not_require_the_provider_key(
    monkeypatch,
) -> None:
    """A public catalog is fetched with no key, so the CLI must not demand one."""
    from ge_core.adapters import provider_sync_cli as cli
    from ge_core.adapters.cheaperinference_sync import SyncResult

    seen: dict[str, object] = {}

    async def fake_sync(provider_id: str, **kwargs: object) -> SyncResult:
        """Record the dispatch and skip the network."""
        seen["provider_id"] = provider_id
        seen["api_key"] = kwargs["api_key"]
        return SyncResult(provider_models=1, upserted=0, retired=0)

    monkeypatch.setattr(cli, "sync_provider_catalog", fake_sync)
    for name, value in {
        "GE_PROVIDER_SYNC_ID": "openrouter",
        "GE_METER__LITELLM_BASE_URL": "https://management.example",
        "GE_METER__LITELLM_MASTER_KEY": "sk-master-0123456789abcdef",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)

    await cli._main()

    assert seen == {"provider_id": "openrouter", "api_key": ""}


async def test_a_dropped_row_is_kept_and_a_missing_row_is_retired() -> None:
    """A tolerated parse drop is not deleted; a row that left the catalog is."""
    document = json.loads(_INVENTED.read_text())
    broken = json.loads(json.dumps(document["data"][0]))
    broken["id"] = "invented/unpriceable"
    broken["canonical_slug"] = "invented/unpriceable"
    broken["pricing"]["prompt"] = "not-a-price"
    document["data"].append(broken)
    dropped_alias = "openrouter/invented/unpriceable"
    retained = [
        {
            "model_name": dropped_alias,
            "model_info": {"id": dropped_alias, "ge_platform_provider": "openrouter"},
        },
        _stale_openrouter_row(),
    ]

    result, error, _provider, proxy_requests = await _run(
        json.dumps(document).encode(), info=retained
    )

    assert error is None
    assert getattr(result, "upserted", None) == 1
    assert getattr(result, "retired", None) == 1
    deletes = [
        json.loads(request.read())
        for request in proxy_requests
        if request.method == "POST" and request.url.path == "/model/delete"
    ]
    assert deletes == [{"id": "openrouter/retired/old"}]
    names = set(_by_name(_writes(proxy_requests)))
    assert "openrouter/invented/cache-writer-1" in names
    assert dropped_alias not in names


async def test_stale_rows_are_retired() -> None:
    """Rows this provider no longer lists are deleted; other providers stay."""
    info: list[dict[str, object]] = [
        _stale_openrouter_row(),
        {
            "model_name": "cheaperinference/keep",
            "model_info": {
                "id": "cheaperinference/keep",
                "ge_platform_provider": "cheaperinference",
            },
        },
    ]
    result, error, _provider, proxy_requests = await _run(
        _CATALOG.read_bytes(), info=info
    )

    assert error is None
    assert getattr(result, "retired", None) == 1
    deletes = [
        json.loads(request.read())
        for request in proxy_requests
        if request.method == "POST" and request.url.path == "/model/delete"
    ]
    assert deletes == [{"id": "openrouter/retired/old"}]
    names = set(_by_name(_writes(proxy_requests)))
    assert "openrouter/qwen/qwen3.7-flash" in names
    assert "cheaperinference/keep" not in names
    gateway = PLATFORM_GATEWAY_PROVIDERS["openrouter"]
    assert all(name.startswith(f"{gateway.id}/") for name in names)
