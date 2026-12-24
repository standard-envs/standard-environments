from __future__ import annotations

import importlib
import json
import os
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4

import pytest


def _gateway_module():
    return importlib.import_module("ge_core.ports.model_gateway")


def test_s2_gateway_contract_exposes_catalog_prepare_and_finish() -> None:
    module = _gateway_module()

    assert set(module.ModelGateway.__protocol_attrs__) == {
        "list_models",
        "prepare_run",
        "finish_run",
    }


def test_model_credential_reference_repr_excludes_opaque_secret_reference() -> None:
    module = _gateway_module()
    from ge_core.models.credential import (
        CredentialHealth,
        CredentialKind,
        CredentialProvider,
    )
    from ge_core.models.market import CredentialSource

    canary = "opaque-secret-ref-canary-never-render"
    ref = module.ModelCredentialRef(
        credential_id=uuid4(),
        owner_id="contributor",
        provider=CredentialProvider("openrouter"),
        kind=CredentialKind.API_KEY,
        secret_ref=canary,
        health=CredentialHealth.UNKNOWN,
        source=CredentialSource.BYO_API_KEY,
    )

    assert canary not in repr(ref)
    assert ref.provider is not CredentialProvider.OPENAI


@pytest.mark.parametrize(
    "url",
    [
        "http://openrouter.example/api/v1",
        "https://user:pass@openrouter.example/api/v1",
        "https://openrouter.example/api/v1?target=other",
        "https://openrouter.example/api/v1/%2e%2e/other",
        "https://127.0.0.1/api/v1",
    ],
)
def test_operator_openrouter_endpoint_is_typed_and_ssrf_closed(url: str) -> None:
    from pydantic import ValidationError

    from ge_core.config import Settings

    with pytest.raises(ValidationError):
        Settings(openrouter_base_url=url)
    assert (
        Settings(
            openrouter_base_url="https://openrouter.example/api/v1/"
        ).openrouter_base_url
        == "https://openrouter.example/api/v1"
    )


def test_decimal_price_free_classification_uses_every_applicable_charge() -> None:
    module = _gateway_module()
    observed = datetime(2026, 8, 23, tzinfo=UTC)

    free = module.ModelPrice(
        input_usd_per_token=Decimal("0"),
        output_usd_per_token=Decimal("0.000000000000000000"),
        request_usd=Decimal("0"),
        observed_at=observed,
    )
    paid_request = module.ModelPrice(
        input_usd_per_token=Decimal("0"),
        output_usd_per_token=Decimal("0"),
        request_usd=Decimal("0.01"),
        observed_at=observed,
    )

    assert free.is_free is True
    assert paid_request.is_free is False
    assert isinstance(paid_request.request_usd, Decimal)
    with pytest.raises(ValueError):
        module.ModelPrice(
            input_usd_per_token=Decimal("NaN"),
            output_usd_per_token=Decimal("0"),
            observed_at=observed,
        )


class _SecretStore:
    async def get(self, ref: str) -> str:
        assert ref == "vault/ref"
        return "or-test-secret-never-render"


class _Resolver:
    async def resolve(self, host: str) -> tuple[str, ...]:
        assert host == "openrouter.example"
        return ("93.184.216.34",)


class _Transport:
    def __init__(self) -> None:
        self.calls = 0

    async def get(self, *_args, **_kwargs):
        from ge_core.adapters.direct_openrouter_gateway import HttpResponse

        self.calls += 1
        return HttpResponse(
            200,
            {},
            b"""{"data":[{"id":"openai/gpt-4.1","name":"GPT 4.1","description":"x","context_length":100000,"architecture":{"modality":"text->text","tokenizer":"x","instruct_type":null,"input_modalities":["text"],"output_modalities":["text"]},"pricing":{"prompt":"0.000001","completion":"0.000002","request":"0.01","image":null,"web_search":null,"internal_reasoning":null,"input_cache_read":"0.0000005","input_cache_write":null,"discount":null},"supported_parameters":[]}]}""",  # noqa: E501
        )


def _credential_ref():
    module = _gateway_module()
    from ge_core.models.credential import (
        CredentialHealth,
        CredentialKind,
        CredentialProvider,
    )
    from ge_core.models.market import CredentialSource

    return module.ModelCredentialRef(
        credential_id=uuid4(),
        owner_id="contributor",
        provider=CredentialProvider.OPENROUTER,
        kind=CredentialKind.API_KEY,
        secret_ref="vault/ref",
        health=CredentialHealth.VALID,
        source=CredentialSource.BYO_API_KEY,
    )


async def test_direct_openrouter_route_binds_exact_matrix_snapshot_and_runtime(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prepare an immutable route for the admitted targets and runtime."""
    module = _gateway_module()
    from ge_core.adapters import direct_openrouter_gateway
    from ge_core.adapters.direct_openrouter_gateway import DirectOpenRouterGateway
    from ge_core.models.credential import CredentialProvider
    from ge_core.models.market import CredentialSource
    from ge_core.ports.meter import SpendCeiling

    def supported(harness: str, model: str) -> bool:
        """Admit only the two known OpenRouter targets for this matrix."""
        return (
            harness in {"grok-build", "deerflow"}
            and model == "openrouter/openai/gpt-4.1"
        )

    monkeypatch.setattr(direct_openrouter_gateway, "_harbor_compatible", supported)
    transport = _Transport()
    gateway = DirectOpenRouterGateway(
        secret_store=_SecretStore(),
        base_url="https://openrouter.example/api/v1",
        transport=transport,
        resolver=_Resolver(),
        clock=lambda: datetime(2026, 8, 23, tzinfo=UTC),
    )
    credential = _credential_ref()
    selection = module.ModelSelection(
        targets=(
            module.ModelTarget("grok-build", "openai/gpt-4.1"),
            module.ModelTarget("grok-build", "openai/gpt-4.1"),
            module.ModelTarget("deerflow", "openai/gpt-4.1"),
        ),
        attempts=2,
        token_bound=100_000,
    )

    route = await gateway.prepare_run(
        selection,
        credential,
        SpendCeiling(user_id="contributor", max_job_usd=10),
    )

    assert [(target.harness, target.provider_model_id) for target in route.targets] == [
        ("grok-build", "openai/gpt-4.1"),
        ("deerflow", "openai/gpt-4.1"),
    ]
    assert route.gateway_kind is module.GatewayKind.DIRECT_OPENROUTER
    assert route.provider is CredentialProvider.OPENROUTER
    assert route.credential_source is CredentialSource.BYO_API_KEY
    assert route.endpoint == "https://openrouter.example/api/v1"
    assert route.runtime == module.ProviderRuntimeRoute(
        api_key_env="OPENROUTER_API_KEY",
        base_url_env="OPENROUTER_BASE_URL",
        base_url="https://openrouter.example/api/v1",
    )
    assert route.total_estimated_usd == Decimal("1.24")
    assert all(
        isinstance(target.price.input_usd_per_token, Decimal)
        for target in route.targets
    )
    assert "secret" not in repr(route).lower()
    assert not hasattr(route, "env")
    assert transport.calls == 1


async def test_direct_openrouter_route_checks_remaining_balance() -> None:
    module = _gateway_module()
    from ge_core.adapters.direct_openrouter_gateway import DirectOpenRouterGateway
    from ge_core.ports.meter import SpendCeiling, SpendRefused

    gateway = DirectOpenRouterGateway(
        secret_store=_SecretStore(),
        base_url="https://openrouter.example/api/v1",
        transport=_Transport(),
        resolver=_Resolver(),
        clock=lambda: datetime(2026, 8, 23, tzinfo=UTC),
    )

    with pytest.raises(SpendRefused, match=r"remaining balance of \$0.20"):
        await gateway.prepare_run(
            module.ModelSelection(
                targets=(module.ModelTarget("grok-build", "openai/gpt-4.1"),),
                attempts=1,
                token_bound=100_000,
            ),
            _credential_ref(),
            SpendCeiling(user_id="contributor", balance_usd=0.5),
            spent_usd=0.3,
        )


async def test_direct_finish_rates_snapshot_without_provider_call() -> None:
    module = _gateway_module()
    from ge_core.adapters.direct_openrouter_gateway import DirectOpenRouterGateway
    from ge_core.ports.meter import SpendCeiling

    transport = _Transport()
    gateway = DirectOpenRouterGateway(
        secret_store=_SecretStore(),
        base_url="https://openrouter.example/api/v1",
        transport=transport,
        resolver=_Resolver(),
        clock=lambda: datetime(2026, 8, 23, tzinfo=UTC),
    )
    route = await gateway.prepare_run(
        module.ModelSelection(
            targets=(module.ModelTarget("grok-build", "openai/gpt-4.1"),),
            attempts=1,
            token_bound=100_000,
        ),
        _credential_ref(),
        SpendCeiling(user_id="contributor", max_job_usd=10),
    )
    usage = module.ObservedModelUsage(
        route_id=route.route_id,
        usage_id="trial:00000000-0000-0000-0000-000000000001",
        disposition=module.UsageDisposition.COMPLETED,
        target_ordinal=0,
        trial_id=UUID("00000000-0000-0000-0000-000000000001"),
        n_input_tokens=100,
        n_cache_tokens=40,
        n_output_tokens=20,
        harbor_reported_cost_usd=Decimal("0.123"),
    )

    first = await gateway.finish_run(route, usage)
    second = await gateway.finish_run(route, usage)

    assert first == second
    assert first.snapshot_rated_cost_usd == Decimal("0.01012")
    assert first.harbor_reported_cost_usd == Decimal("0.123")
    assert first.replay is module.ReplayDisposition.NEW
    assert transport.calls == 1


@pytest.mark.parametrize(("target_count", "attempts"), [(33, 1), (32, 9)])
def test_model_selection_bounds_complete_matrix(
    target_count: int, attempts: int
) -> None:
    module = _gateway_module()
    targets = tuple(
        module.ModelTarget(f"h{i}", "openai/gpt-4.1") for i in range(target_count)
    )
    with pytest.raises(ValueError):
        module.ModelSelection(targets=targets, attempts=attempts, token_bound=100_000)


_EVOLVED_FIXTURE = Path(__file__).with_name("openrouter_catalog_evolved.json")


def _evolved_payload() -> dict:
    """Today's OpenRouter response shape, sanitized: invented ids and prices."""
    return json.loads(_EVOLVED_FIXTURE.read_text())


class _BodyTransport:
    def __init__(self, body: bytes) -> None:
        self.body = body
        self.calls = 0

    async def get(self, *_args, **_kwargs):
        from ge_core.adapters.direct_openrouter_gateway import HttpResponse

        self.calls += 1
        return HttpResponse(200, {}, self.body)


async def _list_models(body: bytes):
    module = _gateway_module()
    from ge_core.adapters.direct_openrouter_gateway import DirectOpenRouterGateway

    gateway = DirectOpenRouterGateway(
        secret_store=_SecretStore(),
        base_url="https://openrouter.example/api/v1",
        transport=_BodyTransport(body),
        resolver=_Resolver(),
        clock=lambda: datetime(2026, 8, 23, tzinfo=UTC),
    )
    return await gateway.list_models(
        _credential_ref(), module.FreshnessRequirement.DISPLAY_ALLOW_STALE
    )


async def test_evolved_provider_payload_still_yields_a_fresh_catalog() -> None:
    module = _gateway_module()

    catalog = await _list_models(json.dumps(_evolved_payload()).encode())

    assert catalog.freshness is module.CatalogFreshness.FRESH
    assert catalog.reason is None
    assert [model.provider_model_id for model in catalog.models] == [
        "example/flagship-4",
        "example/reasoner-mini",
        "example/voice-omni",
    ]
    flagship = catalog.models[0]
    assert flagship.harbor_model_name == "openrouter/example/flagship-4"
    assert flagship.provider == "openrouter"
    assert flagship.display_name == "Example Flagship 4"
    assert flagship.context_length == 1048576
    assert flagship.input_modalities == ("text", "image")
    assert flagship.price.input_usd_per_token == Decimal("0.000002")
    assert flagship.price.output_usd_per_token == Decimal("0.000008")
    assert flagship.price.input_cache_write_usd_per_token == Decimal("0.0000025")
    assert catalog.truncated is False


async def test_alias_and_meta_entries_are_excluded_from_the_catalog() -> None:
    payload = _evolved_payload()
    raw_ids = [item["id"] for item in payload["data"]]

    catalog = await _list_models(json.dumps(payload).encode())

    assert "~example/flagship-latest" in raw_ids
    assert "openrouter/auto" in raw_ids
    assert all(
        not model.provider_model_id.startswith(("~", "openrouter/"))
        for model in catalog.models
    )
    assert len(catalog.models) == len(raw_ids) - 2
    assert catalog.provider_total == 3


def _minimal_row(model_id: str) -> dict:
    return {
        "id": model_id,
        "name": "N",
        "description": "d",
        "context_length": 1,
        "architecture": {
            "modality": "t",
            "tokenizer": "t",
            "instruct_type": None,
            "input_modalities": ["a"],
            "output_modalities": ["a"],
        },
        "pricing": {"prompt": "0", "completion": "0"},
        "supported_parameters": [],
    }


async def test_a_catalog_past_the_old_512_cutoff_is_retained_and_discoverable() -> None:
    """Ticket 169: the whole eligible catalog survives, not `models[:512]`."""
    rows = [_minimal_row(f"vendor/model-{i:04d}") for i in range(600)]
    catalog = await _list_models(json.dumps({"data": rows}).encode())

    assert catalog.freshness is _gateway_module().CatalogFreshness.FRESH
    assert catalog.provider_total == 600
    assert catalog.truncated is False
    assert len(catalog.models) == 600
    # Index 512 in sorted order is exactly what the old `models[:512]` slice
    # discarded; it must now be present and exactly findable.
    assert catalog.models[512].provider_model_id == "vendor/model-0512"
    by_id = {model.provider_model_id for model in catalog.models}
    assert "vendor/model-0512" in by_id
    assert "vendor/model-0599" in by_id


async def test_a_catalog_past_the_old_8192_ceiling_lists_whole() -> None:
    """No undated cap (Code rule 12): 8,193 rows, one past the old safety ceiling,
    all list."""
    rows = [_minimal_row(f"vendor/model-{i:05d}") for i in range(8193)]
    catalog = await _list_models(json.dumps({"data": rows}).encode())

    assert catalog.freshness is _gateway_module().CatalogFreshness.FRESH
    assert catalog.provider_total == 8193
    assert len(catalog.models) == 8193


async def test_a_model_stating_seventeen_efforts_and_modalities_lists() -> None:
    """No undated cap (Code rule 12): 17 efforts and 17 output modalities, one past
    the old sixteen, still list."""
    row = _minimal_row("vendor/wide-model")
    row["architecture"]["output_modalities"] = ["text"] + [f"m{n}" for n in range(16)]
    row["supported_parameters"] = ["reasoning_effort"]
    row["reasoning"] = {"supported_efforts": [f"level-{n}" for n in range(17)]}

    catalog = await _list_models(json.dumps({"data": [row]}).encode())

    assert catalog.freshness is _gateway_module().CatalogFreshness.FRESH
    assert [model.provider_model_id for model in catalog.models] == [
        "vendor/wide-model"
    ]


async def test_a_model_stating_sixty_five_supported_parameters_lists() -> None:
    """No undated cap (Code rule 12): 65 supported parameters, one past the old 64,
    still list."""
    row = _minimal_row("vendor/many-parameters")
    row["supported_parameters"] = [f"param_{n}" for n in range(65)]

    catalog = await _list_models(json.dumps({"data": [row]}).encode())

    assert catalog.freshness is _gateway_module().CatalogFreshness.FRESH
    assert [model.provider_model_id for model in catalog.models] == [
        "vendor/many-parameters"
    ]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("hugging_face_id", ""),
        ("canonical_slug", ""),
        ("expiration_date", ""),
    ],
)
async def test_empty_provider_strings_are_accepted(field: str, value: str) -> None:
    module = _gateway_module()
    payload = _evolved_payload()
    payload["data"] = [payload["data"][0]]
    payload["data"][0][field] = value

    catalog = await _list_models(json.dumps(payload).encode())

    assert catalog.freshness is module.CatalogFreshness.FRESH
    assert [model.provider_model_id for model in catalog.models] == [
        "example/flagship-4"
    ]


def _mutate(mutate) -> bytes:
    payload = _evolved_payload()
    mutate(payload)
    return json.dumps(payload).encode()


def _drop_prompt(payload: dict) -> None:
    del payload["data"][0]["pricing"]["prompt"]


def _non_numeric_price(payload: dict) -> None:
    payload["data"][0]["pricing"]["prompt"] = "free"


def _data_not_a_list(payload: dict) -> None:
    payload["data"] = {"example/flagship-4": payload["data"][0]}


def _duplicate_ids(payload: dict) -> None:
    payload["data"] = [payload["data"][0], dict(payload["data"][0])]


def _wrong_typed_context_length(payload: dict) -> None:
    payload["data"][0]["context_length"] = "1048576"


def _null_row(payload: dict) -> None:
    """Send null where the first row stood."""
    payload["data"][0] = None


@pytest.mark.parametrize("mutate", [_data_not_a_list, _duplicate_ids])
async def test_genuinely_malformed_payloads_still_fail_closed(mutate) -> None:
    """A defect of the body itself, not of one row, still refuses the catalog."""
    module = _gateway_module()

    catalog = await _list_models(_mutate(mutate))

    assert catalog.freshness is module.CatalogFreshness.UNAVAILABLE
    assert catalog.reason is module.CatalogUnavailableReason.INVALID_RESPONSE
    assert catalog.models == ()


@pytest.mark.parametrize(
    "mutate",
    [_drop_prompt, _non_numeric_price, _wrong_typed_context_length, _null_row],
)
async def test_a_malformed_row_is_dropped_alone(mutate) -> None:
    """KTD2: a row that fails its own schema costs that row, never the catalog."""
    module = _gateway_module()

    catalog = await _list_models(_mutate(mutate))

    assert catalog.freshness is module.CatalogFreshness.FRESH
    assert catalog.reason is None
    assert [model.provider_model_id for model in catalog.models] == [
        "example/reasoner-mini",
        "example/voice-omni",
    ]


async def test_every_eligible_row_unusable_still_fails_the_catalog_closed() -> None:
    """A body whose every eligible row is unusable is a contract change, not a row."""
    module = _gateway_module()
    payload = _evolved_payload()
    for item in payload["data"]:
        item["pricing"]["prompt"] = "-1"

    catalog = await _list_models(json.dumps(payload).encode())

    assert catalog.freshness is module.CatalogFreshness.UNAVAILABLE
    assert catalog.reason is module.CatalogUnavailableReason.INVALID_RESPONSE


async def test_a_duplicate_id_behind_a_dropped_row_still_fails_closed() -> None:
    """Two entries for one id stay ambiguous even when one of them is dropped."""
    module = _gateway_module()
    payload = _evolved_payload()
    shadow = json.loads(json.dumps(payload["data"][0]))
    shadow["pricing"]["prompt"] = "-1"
    payload["data"].append(shadow)

    catalog = await _list_models(json.dumps(payload).encode())

    assert catalog.freshness is module.CatalogFreshness.UNAVAILABLE
    assert catalog.reason is module.CatalogUnavailableReason.INVALID_RESPONSE


def _drifted_rows(count: int, broken: int) -> bytes:
    """`count` eligible rows with the first `broken` priced `-1`, as schema drift."""
    rows = [_minimal_row(f"vendor/model-{i:04d}") for i in range(count)]
    for row in rows[:broken]:
        row["pricing"]["prompt"] = "-1"
    return json.dumps({"data": rows}).encode()


async def test_a_mostly_dropped_body_fails_closed_like_the_old_contract() -> None:
    """Review finding: drift that breaks most rows is a contract change, not a row."""
    module = _gateway_module()

    catalog = await _list_models(_drifted_rows(20, 19))

    assert catalog.freshness is module.CatalogFreshness.UNAVAILABLE
    assert catalog.reason is module.CatalogUnavailableReason.INVALID_RESPONSE


async def test_a_mostly_dropped_refresh_keeps_serving_the_last_good_catalog() -> None:
    """Review finding: a drifted refresh must not cache a tiny FRESH catalog
    over the good one; the stale fallback keeps every model visible."""
    module = _gateway_module()
    from datetime import timedelta

    from ge_core.adapters.direct_openrouter_gateway import DirectOpenRouterGateway

    transport = _BodyTransport(_drifted_rows(20, 0))
    now = [datetime(2026, 8, 23, tzinfo=UTC)]
    gateway = DirectOpenRouterGateway(
        secret_store=_SecretStore(),
        base_url="https://openrouter.example/api/v1",
        transport=transport,
        resolver=_Resolver(),
        clock=lambda: now[0],
    )
    ask = module.FreshnessRequirement.DISPLAY_ALLOW_STALE
    credential = _credential_ref()
    first = await gateway.list_models(credential, ask)
    transport.body = _drifted_rows(20, 19)
    now[0] += timedelta(seconds=module.MODEL_LIST_REFRESH_SECONDS + 60)

    second = await gateway.list_models(credential, ask)

    assert first.freshness is module.CatalogFreshness.FRESH
    assert transport.calls == 2
    assert second.freshness is module.CatalogFreshness.STALE
    assert len(second.models) == 20


def _nested(depth: int) -> object:
    """A catalog value nested *depth* objects deep."""
    nested: object = "leaf"
    for _ in range(depth):
        nested = {"benchmark": nested}
    return nested


def _set(row_key: str, value: object):
    """A mutation that sets the first row's *row_key* to *value*."""

    def mutate(payload: dict) -> None:
        """Set the key on the first row."""
        payload["data"][0][row_key] = value

    mutate.__name__ = f"set_{row_key}"
    return mutate


def _set_in(row_key: str, inner: str, value: object):
    """A mutation that sets *inner* inside the first row's *row_key*."""

    def mutate(payload: dict) -> None:
        """Set the inner key on the first row."""
        payload["data"][0][row_key][inner] = value

    mutate.__name__ = f"set_{row_key}_{inner}"
    return mutate


_PAST_THE_OLD_BOUND = [
    pytest.param(_set("name", "n" * 301), id="name-301"),
    pytest.param(_set("description", "d" * 16_385), id="description-16385"),
    pytest.param(_set("context_length", 100_000_001), id="context-over-100m"),
    pytest.param(_set("canonical_slug", "s" * 4097), id="canonical-slug-4097"),
    pytest.param(_set("hugging_face_id", "h" * 4097), id="hugging-face-id-4097"),
    pytest.param(_set("expiration_date", "e" * 4097), id="expiration-date-4097"),
    pytest.param(_set_in("architecture", "tokenizer", "t" * 4097), id="tokenizer-4097"),
    pytest.param(_set("supported_parameters", ["p" * 4097]), id="parameter-4097"),
    pytest.param(_set("knowledge_cutoff", "x" * 16_385), id="ignored-string-16385"),
    pytest.param(_set("benchmarks", {"k" * 4097: "v"}), id="ignored-key-4097"),
    pytest.param(_set("benchmarks", _nested(40)), id="ignored-depth-40"),
]


@pytest.mark.parametrize("mutate", _PAST_THE_OLD_BOUND)
async def test_a_value_past_each_old_length_bound_still_lists(mutate) -> None:
    """No undated cap (Code rule 12): one past each old bound, the row lists."""
    module = _gateway_module()
    payload = _evolved_payload()
    mutate(payload)
    expected = payload["data"][0]

    catalog = await _list_models(json.dumps(payload).encode())

    assert catalog.freshness is module.CatalogFreshness.FRESH
    listed = {model.provider_model_id: model for model in catalog.models}
    assert expected["id"] in listed
    assert listed[expected["id"]].display_name == expected["name"]
    assert listed[expected["id"]].context_length == expected["context_length"]


async def test_a_201_character_id_is_left_to_the_reviewed_routing_shape() -> None:
    """The envelope states no id length; the reviewed shape skips the row alone."""
    module = _gateway_module()
    payload = _evolved_payload()
    payload["data"][0]["id"] = "example/" + "i" * 193

    catalog = await _list_models(json.dumps(payload).encode())

    assert catalog.freshness is module.CatalogFreshness.FRESH
    listed = {model.provider_model_id for model in catalog.models}
    assert "example/reasoner-mini" in listed
    assert payload["data"][0]["id"] not in listed


async def test_a_body_nested_past_the_recursion_limit_fails_closed() -> None:
    """Depth is no cap, but the parser's own recursion limit is a real one: a body
    nested past it is an invalid response, not a crash."""
    module = _gateway_module()
    body = b'{"data": [], "x": ' + b"[" * 200_000 + b"]" * 200_000 + b"}"

    catalog = await _list_models(body)

    assert catalog.reason is module.CatalogUnavailableReason.INVALID_RESPONSE
    assert catalog.models == ()


def test_provider_response_states_no_item_cap() -> None:
    """The envelope schema carries no `maxItems` for the row list."""
    from ge_core.adapters.direct_openrouter_gateway import _ProviderResponse

    schema = _ProviderResponse.model_json_schema()

    assert "maxItems" not in schema["properties"]["data"]


_PRECISION_FIXTURE = Path(__file__).with_name("openrouter_catalog_precision.json")


def _precision_payload() -> dict:
    """Provider prices carrying more fractional digits than the port allows."""
    return json.loads(_PRECISION_FIXTURE.read_text())


def _fractional_digits(value: Decimal) -> int:
    return max(0, -value.as_tuple().exponent)


def _by_id(catalog) -> dict:
    return {model.provider_model_id: model for model in catalog.models}


async def test_over_precise_provider_prices_are_quantized_to_the_bound() -> None:
    module = _gateway_module()

    catalog = await _list_models(json.dumps(_precision_payload()).encode())

    assert catalog.freshness is module.CatalogFreshness.FRESH
    assert [model.provider_model_id for model in catalog.models] == [
        "example/billing-max-precision",
        "example/gemini-precision",
        "example/over-precise-prompt",
    ]
    models = _by_id(catalog)
    gemini = models["example/gemini-precision"]
    over_precise = models["example/over-precise-prompt"]
    # 0.0000000833333333333333 (22 digits) rounded up at the 18th.
    assert gemini.price.input_cache_write_usd_per_token == Decimal(
        "0.000000083333333334"
    )
    # 0.00000012345678901234 (20 digits) rounded up at the 18th.
    assert over_precise.price.input_usd_per_token == Decimal("0.000000123456789013")
    assert all(
        _fractional_digits(charge) <= 18
        for model in catalog.models
        for charge in model.price.applicable_charges
    )


async def test_quantization_rounds_up_so_estimates_never_undercount() -> None:
    payload = _precision_payload()
    raw_cache_write = Decimal(payload["data"][0]["pricing"]["input_cache_write"])
    raw_prompt = Decimal(payload["data"][1]["pricing"]["prompt"])

    catalog = await _list_models(json.dumps(payload).encode())

    models = _by_id(catalog)
    gemini = models["example/gemini-precision"]
    over_precise = models["example/over-precise-prompt"]
    stored_cache_write = gemini.price.input_cache_write_usd_per_token
    assert stored_cache_write is not None
    assert stored_cache_write > raw_cache_write
    assert stored_cache_write - raw_cache_write < Decimal("1e-18")
    assert over_precise.price.input_usd_per_token > raw_prompt
    assert over_precise.price.input_usd_per_token - raw_prompt < Decimal("1e-18")


async def test_prices_already_within_the_bound_keep_their_exact_scale() -> None:
    catalog = await _list_models(json.dumps(_precision_payload()).encode())

    gemini = _by_id(catalog)["example/gemini-precision"]
    assert gemini.price.input_usd_per_token == Decimal("0.0000003")
    assert gemini.price.output_usd_per_token == Decimal("0.0000025")
    assert _fractional_digits(gemini.price.input_usd_per_token) == 7
    assert _fractional_digits(gemini.price.output_usd_per_token) == 7
    assert gemini.price.input_cache_read_usd_per_token == Decimal("0.000000075")


async def test_in_bound_billing_prices_pass_through_byte_identical() -> None:
    """A price the port already accepts must survive quantization untouched.

    Not just numerically equal -- the same digits and the same exponent. `==`
    is blind here: an unconditionally quantized `0.000000000300` still compares
    equal while rendering as `3.00000000E-10` instead of `3.00E-10`. If a
    provider ever pushes a billing price past 18 digits, that has to land as a
    deliberate edit to this test, not as money silently rounded.

    Compared against `Decimal(raw)` rather than the JSON literal: Python renders
    a Decimal below 1e-6 in scientific notation, so `str(Decimal("0.000000000075"))`
    is `7.5E-11` -- a property of Decimal's repr, not of anything we do to it.
    """
    payload = _precision_payload()
    billing = next(
        item
        for item in payload["data"]
        if item["id"] == "example/billing-max-precision"
    )
    raw_prompt = billing["pricing"]["prompt"]
    raw_completion = billing["pricing"]["completion"]
    assert _fractional_digits(Decimal(raw_prompt)) == 12  # current live maximum
    assert _fractional_digits(Decimal(raw_completion)) == 12

    catalog = await _list_models(json.dumps(payload).encode())

    price = _by_id(catalog)["example/billing-max-precision"].price
    assert price.input_usd_per_token == Decimal(raw_prompt)
    assert price.output_usd_per_token == Decimal(raw_completion)
    assert str(price.input_usd_per_token) == str(Decimal(raw_prompt))
    assert str(price.output_usd_per_token) == str(Decimal(raw_completion))
    assert price.input_usd_per_token.as_tuple() == Decimal(raw_prompt).as_tuple()
    assert price.output_usd_per_token.as_tuple() == Decimal(raw_completion).as_tuple()
    assert _fractional_digits(price.input_usd_per_token) == 12
    assert _fractional_digits(price.output_usd_per_token) == 12


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("prompt", "abc"),
        ("prompt", "-0.000001"),
        ("prompt", "NaN"),
        ("prompt", "Infinity"),
        ("completion", ""),
        ("input_cache_write", "-0.0000000000000000001"),
        ("input_cache_write", "not-a-price"),
        ("prompt", "-1"),
        ("completion", "-1"),
        ("prompt", "1000001"),
    ],
)
async def test_a_row_with_an_unacceptable_price_is_dropped_alone(
    field: str, value: str
) -> None:
    """KTD2: a price the parser refuses (OpenRouter's `-1` too) drops only its row."""
    module = _gateway_module()
    payload = _precision_payload()
    payload["data"][0]["pricing"][field] = value
    dropped = payload["data"][0]["id"]
    kept = sorted(item["id"] for item in payload["data"][1:])

    catalog = await _list_models(json.dumps(payload).encode())

    assert catalog.freshness is module.CatalogFreshness.FRESH
    assert catalog.reason is None
    ids = [model.provider_model_id for model in catalog.models]
    assert dropped not in ids
    assert ids == kept


_LIVE_0930_FIXTURE = (
    Path(__file__).parent / "fixtures" / "openrouter-v1-models-2026-09-30.json"
)


async def test_prepare_run_refuses_a_row_the_catalog_dropped() -> None:
    """A dropped router row can never be launched: the priced-route contract holds."""
    module = _gateway_module()
    from ge_core.adapters.direct_openrouter_gateway import DirectOpenRouterGateway
    from ge_core.ports.meter import SpendCeiling

    gateway = DirectOpenRouterGateway(
        secret_store=_SecretStore(),
        base_url="https://openrouter.example/api/v1",
        transport=_BodyTransport(_LIVE_0930_FIXTURE.read_bytes()),
        resolver=_Resolver(),
        clock=lambda: datetime(2026, 9, 30, tzinfo=UTC),
    )

    with pytest.raises(
        ValueError, match="OpenRouter model is unavailable: typesafe/jev-router"
    ):
        await gateway.prepare_run(
            module.ModelSelection(
                targets=(module.ModelTarget("grok-build", "typesafe/jev-router"),),
                attempts=1,
                token_bound=100_000,
            ),
            _credential_ref(),
            SpendCeiling(user_id="contributor", max_job_usd=10),
        )


def test_port_price_invariant_is_unchanged() -> None:
    module = _gateway_module()

    with pytest.raises(ValueError, match="at most 18 fractional digits"):
        module.ModelPrice(
            input_usd_per_token=Decimal("0.0000000833333333333333"),
            output_usd_per_token=Decimal("0"),
            observed_at=datetime(2026, 8, 25, tzinfo=UTC),
        )


def test_gateway_enqueue_agrees_with_the_pinned_harness_support_table(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """What the roster offers and what the gateway enqueues must be one answer.

    They were two, and they went exactly inverted.  The roster derives from the
    pinned per-harness table (provider gate plus key-path reachability); the
    gateway kept the superseded declarative probe, which returns False for any
    agent declaring no ``MODEL_CONNECTION``.  So the workbench offered
    ``grok-build`` and ``deerflow`` and then refused to submit them, while it
    would still have enqueued ``goose``, whose ``run()`` raises
    ``Unsupported provider: openrouter``.
    """
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "false")
    from harbor.agents.factory import AgentFactory

    import ge_core.adapters.direct_openrouter_gateway as gateway_module
    from ge_core.adapters.direct_openrouter_gateway import _harbor_compatible
    from ge_core.harbor.custom_agents import CUSTOM_AGENT_BINDINGS
    from ge_core.harbor.provider_support import (
        PINNED_HARNESS_PROVIDER_SUPPORT,
        harness_accepts_provider,
        harness_key_path_is_reachable,
    )

    assert set(PINNED_HARNESS_PROVIDER_SUPPORT) == {
        name.value for name in AgentFactory._AGENT_MAP
    } | {binding.name for binding in CUSTOM_AGENT_BINDINGS}

    original_loader = gateway_module.load_custom_agent_class

    def guarded_loader(binding):
        assert os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] == "true"
        return original_loader(binding)

    monkeypatch.setattr(gateway_module, "load_custom_agent_class", guarded_loader)

    disagreements = []
    for harness in sorted(PINNED_HARNESS_PROVIDER_SUPPORT):
        offered = harness_accepts_provider(
            harness, "openrouter"
        ) and harness_key_path_is_reachable(harness)
        enqueued = _harbor_compatible(harness, "openrouter/stealth/ox-alpha")
        if offered != enqueued:
            disagreements.append(
                f"{harness}: roster offers {offered}, gateway enqueues {enqueued}"
            )
    assert not disagreements, "roster and gateway disagree:\n" + "\n".join(
        disagreements
    )

    # The four the acceptance run measured, stated positively so a future
    # regression names them rather than only reporting a count.
    for harness in ("grok-build", "deerflow", "trae-agent"):
        assert _harbor_compatible(harness, "openrouter/stealth/ox-alpha"), harness
    assert not _harbor_compatible("codex", "openrouter/stealth/ox-alpha")
    assert _harbor_compatible("kimi-cli", "openrouter/stealth/ox-alpha")
    assert not _harbor_compatible("not-a-harbor-agent", "openrouter/stealth/ox-alpha")
    assert os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] == "false"


async def test_enqueue_refuses_an_unroutable_harness_with_the_exact_message() -> None:
    """The refusal names the harness and the model, and refuses before spend.

    `codex` runs OpenAI models only (goose, the first case, took OpenRouter in
    Harbor 0.25); the table catches it before a route or catalog is fetched.
    """
    module = _gateway_module()
    from ge_core.adapters.direct_openrouter_gateway import DirectOpenRouterGateway
    from ge_core.ports.meter import SpendCeiling

    transport = _Transport()
    gateway = DirectOpenRouterGateway(
        secret_store=_SecretStore(),
        base_url="https://openrouter.example/api/v1",
        transport=transport,
        resolver=_Resolver(),
        clock=lambda: datetime(2026, 8, 23, tzinfo=UTC),
    )

    with pytest.raises(
        ValueError,
        match=r"^Harbor cannot route OpenRouter target codex/openai/gpt-4\.1$",
    ):
        await gateway.prepare_run(
            module.ModelSelection(
                targets=(module.ModelTarget("codex", "openai/gpt-4.1"),),
                attempts=1,
                token_bound=100_000,
            ),
            _credential_ref(),
            SpendCeiling(user_id="contributor", max_job_usd=10),
        )
    assert transport.calls == 0, "a refused target must not fetch the catalog"


@pytest.mark.parametrize(
    "parameters", [["reasoning_effort", "reasoning"], ["reasoning"], []]
)
def test_openrouter_efforts_require_an_advertised_effort_parameter(parameters) -> None:
    """Only advertised effort support exposes levels the gateway carries unchanged."""
    from ge_core.adapters.direct_openrouter_gateway import _catalog_model

    row = _minimal_row("anthropic/claude-haiku-5.5")
    row["supported_parameters"] = parameters
    row["reasoning"] = {"supported_efforts": ["high", "medium", "low", "max"]}
    model = _catalog_model(row, datetime.now(UTC))
    assert model.efforts == (
        ("high", "medium", "low") if "reasoning_effort" in parameters else ()
    )
    assert model.default_effort is None


async def test_a_prepared_target_carries_its_models_tiers() -> None:
    """A direct launch is checked against the levels this key's own catalog lists."""
    module = _gateway_module()
    from ge_core.adapters.direct_openrouter_gateway import DirectOpenRouterGateway
    from ge_core.ports.meter import SpendCeiling

    row = _minimal_row("openai/gpt-4.1")
    row["supported_parameters"] = ["reasoning_effort"]
    row["reasoning"] = {"supported_efforts": ["high", "low", "max"]}
    gateway = DirectOpenRouterGateway(
        secret_store=_SecretStore(),
        base_url="https://openrouter.example/api/v1",
        transport=_BodyTransport(json.dumps({"data": [row]}).encode()),
        resolver=_Resolver(),
        clock=lambda: datetime(2026, 8, 23, tzinfo=UTC),
    )

    route = await gateway.prepare_run(
        module.ModelSelection(
            targets=(module.ModelTarget("grok-build", "openai/gpt-4.1"),),
            attempts=1,
            token_bound=100_000,
        ),
        _credential_ref(),
        SpendCeiling(user_id="contributor", max_job_usd=10),
    )

    assert route.targets[0].efforts == ("high", "low")


@pytest.mark.parametrize("reasoning", [None, {}, {"supported_efforts": []}])
def test_openrouter_missing_effort_list_does_not_invent_choices(reasoning):
    """An advertised parameter alone does not prove which effort values work."""
    from ge_core.adapters.direct_openrouter_gateway import _catalog_model

    row = _minimal_row("stepfun/step-5-preview")
    row["supported_parameters"] = ["reasoning_effort"]
    row["reasoning"] = reasoning
    assert _catalog_model(row, datetime.now(UTC)).efforts == ()


async def test_direct_prepare_counts_a_cache_read_rate_above_input() -> None:
    """A read rate above input is inside the ceiling, not only the input rate."""
    module = _gateway_module()
    from ge_core.adapters.direct_openrouter_gateway import DirectOpenRouterGateway
    from ge_core.ports.meter import SpendCeiling, SpendRefused

    catalog = json.loads((await _Transport().get()).body)
    catalog["data"][0]["pricing"]["input_cache_read"] = "0.000005"
    catalog["data"][0]["pricing"]["input_cache_write"] = None
    gateway = DirectOpenRouterGateway(
        secret_store=_SecretStore(),
        base_url="https://openrouter.example/api/v1",
        transport=_BodyTransport(json.dumps(catalog).encode()),
        resolver=_Resolver(),
        clock=lambda: datetime(2026, 8, 23, tzinfo=UTC),
    )

    with pytest.raises(SpendRefused):
        await gateway.prepare_run(
            module.ModelSelection(
                targets=(module.ModelTarget("grok-build", "openai/gpt-4.1"),),
                attempts=1,
                token_bound=100_000,
            ),
            _credential_ref(),
            SpendCeiling(user_id="contributor", max_job_usd=0.40),
        )


async def test_direct_prepare_counts_a_cache_write_rate_above_input() -> None:
    """A write rate above input is inside the ceiling, not only the input rate."""
    module = _gateway_module()
    from ge_core.adapters.direct_openrouter_gateway import DirectOpenRouterGateway
    from ge_core.ports.meter import SpendCeiling, SpendRefused

    catalog = json.loads((await _Transport().get()).body)
    catalog["data"][0]["pricing"]["input_cache_write"] = "0.000005"
    gateway = DirectOpenRouterGateway(
        secret_store=_SecretStore(),
        base_url="https://openrouter.example/api/v1",
        transport=_BodyTransport(json.dumps(catalog).encode()),
        resolver=_Resolver(),
        clock=lambda: datetime(2026, 8, 23, tzinfo=UTC),
    )

    with pytest.raises(SpendRefused):
        await gateway.prepare_run(
            module.ModelSelection(
                targets=(module.ModelTarget("grok-build", "openai/gpt-4.1"),),
                attempts=1,
                token_bound=100_000,
            ),
            _credential_ref(),
            SpendCeiling(user_id="contributor", max_job_usd=0.40),
        )


@pytest.mark.parametrize(
    ("write_rate", "written", "expected"),
    [
        # 1k fresh, 10k read at 0.5x, 2k written at 1.25x, 500 out, a 0.01 request.
        ("0.00000125", 2000, Decimal("0.0195")),
        # No write rate: the written tokens are fresh input, as before.
        (None, 2000, Decimal("0.019")),
        # A write count the trajectory could not complete keeps today's price.
        ("0.00000125", None, Decimal("0.019")),
    ],
)
async def test_direct_finish_prices_cache_writes_at_the_write_rate(
    write_rate: str | None, written: int | None, expected: Decimal
) -> None:
    """Written tokens cost the catalog's write rate, or input when it has none."""
    module = _gateway_module()
    from ge_core.adapters.direct_openrouter_gateway import DirectOpenRouterGateway
    from ge_core.ports.meter import SpendCeiling

    catalog = json.loads((await _Transport().get()).body)
    catalog["data"][0]["pricing"]["input_cache_write"] = write_rate
    gateway = DirectOpenRouterGateway(
        secret_store=_SecretStore(),
        base_url="https://openrouter.example/api/v1",
        transport=_BodyTransport(json.dumps(catalog).encode()),
        resolver=_Resolver(),
        clock=lambda: datetime(2026, 8, 23, tzinfo=UTC),
    )
    route = await gateway.prepare_run(
        module.ModelSelection(
            targets=(module.ModelTarget("grok-build", "openai/gpt-4.1"),),
            attempts=1,
            token_bound=100_000,
        ),
        _credential_ref(),
        SpendCeiling(user_id="contributor", max_job_usd=10),
    )
    usage = module.ObservedModelUsage(
        route_id=route.route_id,
        usage_id="trial:00000000-0000-0000-0000-000000000001",
        disposition=module.UsageDisposition.COMPLETED,
        target_ordinal=0,
        trial_id=UUID("00000000-0000-0000-0000-000000000001"),
        n_input_tokens=13_000,
        n_cache_tokens=10_000,
        n_cache_write_tokens=written,
        n_output_tokens=500,
    )

    result = await gateway.finish_run(route, usage)

    assert result.snapshot_rated_cost_usd == expected


def test_usage_refuses_more_cached_and_written_tokens_than_its_input() -> None:
    """Cached plus written tokens can never exceed the input they are part of."""
    module = _gateway_module()

    with pytest.raises(ValueError, match="coherent"):
        module.ObservedModelUsage(
            route_id=uuid4(),
            usage_id="trial:x",
            disposition=module.UsageDisposition.COMPLETED,
            target_ordinal=0,
            trial_id=uuid4(),
            n_input_tokens=100,
            n_cache_tokens=60,
            n_cache_write_tokens=50,
            n_output_tokens=1,
        )


def test_openrouter_keeps_the_advertised_default_effort() -> None:
    """A run with no chosen effort reasons at OpenRouter's default; the row keeps it."""
    from ge_core.adapters.direct_openrouter_gateway import _catalog_model

    recorded = json.loads(
        (
            Path(__file__).parent / "fixtures" / "openrouter-v1-models-2026-09-30.json"
        ).read_text()
    )
    row = next(
        m for m in recorded["data"] if m["id"] == "~anthropic/claude-sonnet-latest"
    )
    model = _catalog_model(row, datetime.now(UTC))
    assert model.efforts == ("xhigh", "high", "medium", "low")
    assert model.default_effort == "high"


def test_openrouter_drops_a_default_effort_it_cannot_offer() -> None:
    """`max` is never offered (LiteLLM maps it to xhigh), so it is no default either."""
    from ge_core.adapters.direct_openrouter_gateway import _catalog_model

    row = _minimal_row("deepseek/deepseek-v4.1-flash")
    row["supported_parameters"] = ["reasoning_effort", "reasoning"]
    row["reasoning"] = {
        "supported_efforts": ["max", "high", "low"],
        "default_effort": "max",
    }
    model = _catalog_model(row, datetime.now(UTC))
    assert model.efforts == ("high", "low")
    assert model.default_effort is None


def test_a_target_named_by_its_harbor_name_keeps_openrouters_bare_selection_id() -> (
    None
):
    """The launcher sends an own-key OpenRouter pick by its Harbor name; a target
    holds the bare selection id, and other providers' ids stay qualified."""
    module = _gateway_module()

    picked = module.ModelTarget(
        "claude-code", "openrouter/deepseek/deepseek-v4.1-flash-1017"
    )

    assert picked == module.ModelTarget(
        "claude-code", "deepseek/deepseek-v4.1-flash-1017"
    )
    assert module.ModelTarget("goose", "deepseek/deepseek-flash").provider_model_id == (
        "deepseek/deepseek-flash"
    )
    with pytest.raises(ValueError, match="unprefixed"):
        module.ModelTarget("goose", "openrouter/openrouter/deepseek/x")
