"""The gateway callback that stamps which provider served a call."""

from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import logging
import sys
import types
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import httpx
import litellm
import pytest
from fastapi import HTTPException
from litellm.exceptions import AuthenticationError
from litellm.integrations.anthropic_cache_control_hook import (
    CACHE_BREAKPOINT_KEYS,
    AnthropicCacheControlHook,
)
from litellm.llms.anthropic.chat.transformation import AnthropicConfig
from litellm.llms.bedrock.chat.converse_transformation import AmazonConverseConfig
from litellm.llms.openrouter.chat.transformation import OpenrouterConfig
from litellm.llms.vertex_ai.vertex_ai_partner_models.anthropic.transformation import (
    VertexAIAnthropicConfig,
)
from litellm.proxy._types import UserAPIKeyAuth
from litellm.types.utils import CallTypes, CredentialItem

from ge_core.models.credential import CredentialProvider
from ge_core.models.provider_upstreams import PROVIDER_UPSTREAMS, ProviderUpstream
from ge_core.models.saved_key_routes import (
    REVOKED_CREDENTIAL_VALUE,
    URL_REASONING_LEVELS,
    saved_key_credential_name,
    saved_key_providers,
    saved_key_route,
)

ROOT = Path(__file__).resolve().parents[3]


def _callbacks():
    """Load the gateway callback by path; it is not an installed package."""
    path = ROOT / "infra" / "litellm" / "callbacks" / "ge_callbacks.py"
    spec = importlib.util.spec_from_file_location("ge_callbacks", path)
    if spec is None or spec.loader is None:
        raise AssertionError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Result:
    """A completion result carrying the upstream provider name."""

    def __init__(self, provider: object) -> None:
        """Keep the provider the callback reads off the result."""
        self.provider = provider


def _params(**containers: dict) -> dict:
    """The litellm_params shape the logging hook edits."""
    return {"litellm_params": containers}


async def test_hook_stamps_provider_into_metadata_and_litellm_metadata() -> None:
    """Both metadata containers receive served_by; Anthropic reads the second."""
    module = _callbacks()
    metadata: dict = {}
    litellm_metadata: dict = {}
    kwargs = _params(metadata=metadata, litellm_metadata=litellm_metadata)

    returned = await module.proxy_handler_instance.async_logging_hook(
        kwargs, _Result("Wafer"), "acompletion"
    )

    assert returned[0] is kwargs
    assert metadata["spend_logs_metadata"] == {"served_by": "Wafer"}
    assert litellm_metadata["spend_logs_metadata"] == {"served_by": "Wafer"}


async def test_hook_keeps_existing_spend_logs_metadata_keys() -> None:
    """A stamp adds served_by and leaves keys already on the spend metadata."""
    module = _callbacks()
    metadata = {"spend_logs_metadata": {"trace": "kept"}}
    litellm_metadata = {"spend_logs_metadata": {"route": "anthropic"}}
    kwargs = _params(metadata=metadata, litellm_metadata=litellm_metadata)

    await module.proxy_handler_instance.async_logging_hook(
        kwargs, _Result("Wafer"), "anthropic_messages"
    )

    assert metadata["spend_logs_metadata"] == {"trace": "kept", "served_by": "Wafer"}
    assert litellm_metadata["spend_logs_metadata"] == {
        "route": "anthropic",
        "served_by": "Wafer",
    }


async def test_hook_drops_a_caller_served_by_when_no_provider_is_observed() -> None:
    """A forged served_by is removed, and an observed provider replaces it."""
    module = _callbacks()
    forged = {"spend_logs_metadata": {"trace": "kept", "served_by": "Forged"}}
    kwargs = _params(metadata=forged, litellm_metadata={})

    await module.proxy_handler_instance.async_logging_hook(
        kwargs, object(), "acompletion"
    )

    assert forged["spend_logs_metadata"] == {"trace": "kept"}

    observed = {"spend_logs_metadata": {"served_by": "Forged"}}
    kwargs = _params(metadata=observed, litellm_metadata={})
    await module.proxy_handler_instance.async_logging_hook(
        kwargs, _Result("Wafer"), "acompletion"
    )

    assert observed["spend_logs_metadata"] == {"served_by": "Wafer"}


async def test_hook_does_nothing_without_a_provider() -> None:
    """A result that names no provider leaves both containers untouched."""
    module = _callbacks()
    metadata = {"spend_logs_metadata": {"trace": "kept"}}
    litellm_metadata: dict = {}
    kwargs = _params(metadata=metadata, litellm_metadata=litellm_metadata)

    await module.proxy_handler_instance.async_logging_hook(
        kwargs, object(), "acompletion"
    )

    assert metadata == {"spend_logs_metadata": {"trace": "kept"}}
    assert litellm_metadata == {}


@pytest.mark.parametrize("provider", [101 * "n", 12, {"name": "Wafer"}])
async def test_hook_ignores_a_non_string_or_oversized_provider(
    provider: object,
) -> None:
    """A provider that is not a short string is not written into the spend row."""
    module = _callbacks()
    metadata = {"spend_logs_metadata": {"trace": "kept"}}
    kwargs = _params(metadata=metadata, litellm_metadata={})

    await module.proxy_handler_instance.async_logging_hook(
        kwargs, _Result(provider), "acompletion"
    )

    assert metadata == {"spend_logs_metadata": {"trace": "kept"}}
    assert kwargs["litellm_params"]["litellm_metadata"] == {}


def _logging_payload():
    """LiteLLM's spend-row builder; stub the proxy extra only when it is missing."""
    try:
        from litellm.proxy.spend_tracking.spend_tracking_utils import (  # noqa: PLC0415
            get_logging_payload,
        )
    except ImportError:
        backoff = types.ModuleType("backoff")
        backoff.on_exception = lambda *_args, **_kwargs: lambda fn: fn  # type: ignore[attr-defined]
        backoff.expo = lambda *_args, **_kwargs: None  # type: ignore[attr-defined]
        sys.modules.setdefault("backoff", backoff)
        utils = types.ModuleType("litellm.proxy.utils")
        utils.hash_token = lambda token: hashlib.sha256(token.encode()).hexdigest()  # type: ignore[attr-defined]
        utils.PrismaClient = object  # type: ignore[attr-defined]
        sys.modules.setdefault("litellm.proxy.utils", utils)
        from litellm.proxy.spend_tracking.spend_tracking_utils import (  # noqa: PLC0415
            get_logging_payload,
        )
    try:
        from litellm.proxy.proxy_server import general_settings  # noqa: F401, PLC0415
    except ImportError:
        proxy_server = types.ModuleType("litellm.proxy.proxy_server")
        proxy_server.general_settings = {}  # type: ignore[attr-defined]
        sys.modules["litellm.proxy.proxy_server"] = proxy_server
    return get_logging_payload


def _logging_kwargs(call_type: str) -> dict:
    """Kwargs shaped so a non-empty litellm_metadata is what the spend row reads."""
    return {
        "call_type": call_type,
        "model": "openrouter/deepseek/deepseek-v4-flash",
        "litellm_params": {
            "metadata": {"spend_logs_metadata": {"trace": "kept"}},
            "litellm_metadata": {
                "user_api_key_user_id": "default_user_id",
                "spend_logs_metadata": {"route": call_type},
            },
        },
        "standard_logging_object": {
            "prompt_tokens": 5000,
            "completion_tokens": 1,
            "total_tokens": 5001,
            "model": "openrouter/deepseek/deepseek-v4-flash",
            "model_id": "m",
            "model_group": "g",
            "api_base": "http://127.0.0.1:9",
            "custom_llm_provider": "openrouter",
            "metadata": {"usage_object": {"prompt_tokens": 5000}},
            "hidden_params": {},
            "request_tags": [],
            "model_map_information": None,
            "status": "success",
            "response_cost": 0.0,
        },
    }


@pytest.mark.parametrize("call_type", ["acompletion", "anthropic_messages"])
async def test_stamped_row_built_by_get_logging_payload_carries_served_by_on_both_call_types(  # noqa: E501
    call_type: str,
) -> None:
    """The hook plus LiteLLM's spend-row builder keeps served_by on both routes."""
    module = _callbacks()
    kwargs = _logging_kwargs(call_type)
    await module.proxy_handler_instance.async_logging_hook(
        kwargs, _Result("Wafer"), call_type
    )
    now = datetime.now(UTC)
    row = _logging_payload()(
        kwargs=kwargs,
        response_obj=_Result("Wafer"),
        start_time=now,
        end_time=now,
    )
    metadata = row.get("metadata")
    if isinstance(metadata, str):
        metadata = json.loads(metadata)

    assert row.get("call_type") == call_type
    assert row.get("model") == "openrouter/deepseek/deepseek-v4-flash"
    assert row.get("prompt_tokens") == 5000
    assert metadata["spend_logs_metadata"]["served_by"] == "Wafer"
    assert metadata["spend_logs_metadata"]["route"] == call_type


async def test_guard_refuses_a_named_credential_holding_no_key(monkeypatch) -> None:
    """A missing credential must never fall back to the gateway's own provider key."""
    monkeypatch.setattr(litellm, "credential_list", [])

    with pytest.raises(AuthenticationError):
        await _callbacks().proxy_handler_instance.async_pre_call_deployment_hook(
            {"litellm_credential_name": "ge-gw-cred-x", "model": "openrouter/*"},
            "acompletion",
        )


async def test_guard_passes_a_named_credential_holding_a_key(monkeypatch) -> None:
    """A saved key, or a retired one's dead value, goes on to the provider."""
    item = CredentialItem(
        credential_name="ge-gw-cred-x",
        credential_info={},
        credential_values={"api_key": "ge-revoked"},
    )
    monkeypatch.setattr(litellm, "credential_list", [item])
    kwargs = {"litellm_credential_name": "ge-gw-cred-x", "model": "anthropic/*"}

    returned = await _callbacks().proxy_handler_instance.async_pre_call_deployment_hook(
        kwargs, "acompletion"
    )

    assert returned is kwargs


async def test_guard_ignores_a_call_naming_no_credential(monkeypatch) -> None:
    """Job and platform entries carry their own key and are not this guard's concern."""
    monkeypatch.setattr(litellm, "credential_list", [])
    kwargs = {"api_key": "sk-entry", "model": "openrouter/deepseek/deepseek-v4-flash"}

    returned = await _callbacks().proxy_handler_instance.async_pre_call_deployment_hook(
        kwargs, "acompletion"
    )

    assert returned is kwargs


async def test_a_caller_cannot_name_a_credential_in_its_request() -> None:
    """The name picks whose key pays, so only an entry's own settings may hold it."""
    data = {"model": "ge-se-a/mine/x", "litellm_credential_name": "ge-gw-cred-other"}

    returned = await _callbacks().proxy_handler_instance.async_pre_call_hook(
        {}, None, data, "acompletion"
    )

    assert returned == {"model": "ge-se-a/mine/x"}


OWNER = "user_01JSAVEDKEYOWNER"
SE_KEY_AUTH = UserAPIKeyAuth(
    metadata={"ge_user_id": OWNER, "ge_se_key": "ge-sk-0123456789ab"}
)
HELD = (
    {"api_key": "sk-ant-saved-0001", "api_base": "https://api.anthropic.com"},
    {"ge_entry": "ge-sk-anthropic"},
)


def _call(headers: dict[str, str], **body) -> dict:
    """The request data LiteLLM's proxy hands the hook, headers as the facade sent."""
    return {
        "model": "claude-opus-5-5",
        **body,
        "proxy_server_request": {"headers": headers},
    }


class _Gateway:
    """LiteLLM's credentials table and the API's first-use route, in memory."""

    def __init__(self, rows: dict[str, tuple[dict, dict]], *, api: int = 204) -> None:
        """Start with *rows*; the API answers *api* and holds HELD when it says 204."""
        self.rows = dict(rows)
        self.api = api
        self.asked: list[tuple[str, str]] = []

    async def read(self, name: str):
        """One row by credential name, as the hook reads it on every call."""
        return self.rows.get(name)

    async def ask(self, user_id: str, name: str) -> int:
        """The API copies the key from the vault into LiteLLM, as tasks do."""
        self.asked.append((user_id, name))
        if self.api == 204:
            self.rows[saved_key_credential_name(user_id, name)] = HELD
        return self.api


def _resolver(monkeypatch, gateway: _Gateway):
    """The callback with its database read and API call pointed at *gateway*."""
    module = _callbacks()
    monkeypatch.setattr(module, "read_saved_key", gateway.read)
    monkeypatch.setattr(module, "ask_api_to_hold", gateway.ask)
    return module.proxy_handler_instance


async def _hook(
    monkeypatch,
    gateway: _Gateway,
    data: dict,
    auth=SE_KEY_AUTH,
    call_type: str = "acompletion",
) -> dict:
    """Run the pre-call hook once."""
    return await _resolver(monkeypatch, gateway).async_pre_call_hook(
        auth, None, data, call_type
    )


def test_the_hook_names_credentials_and_levels_as_ge_core_does() -> None:
    """The hook has no ge-core, so its copies are pinned here."""
    module = _callbacks()
    assert module.saved_key_credential_name(OWNER, "anthro_4") == (
        saved_key_credential_name(OWNER, "anthro_4")
    )
    assert module.REVOKED_CREDENTIAL_VALUE == REVOKED_CREDENTIAL_VALUE
    assert frozenset(URL_REASONING_LEVELS) == module.URL_REASONING_LEVELS


async def test_a_job_or_platform_call_is_left_alone(monkeypatch) -> None:
    """Only a key minted for an SE key carries the mark; nothing is read for others."""
    gateway = _Gateway({})
    data = _call({"x-ge-saved-key": "anthro_4"})

    returned = await _hook(
        monkeypatch, gateway, dict(data), auth=UserAPIKeyAuth(metadata={"job_id": "j"})
    )

    assert returned["model"] == "claude-opus-5-5"
    assert "api_key" not in returned
    assert gateway.asked == []


async def test_a_held_key_serves_the_call_on_its_providers_entry(monkeypatch) -> None:
    """The body's own model rides the catch-all, with the saved key and its base URL."""
    name = saved_key_credential_name(OWNER, "anthro_4")
    gateway = _Gateway({name: HELD})

    data = await _hook(monkeypatch, gateway, _call({"x-ge-saved-key": "anthro_4"}))

    assert data["model"] == "ge-sk-anthropic/claude-opus-5-5"
    assert data["api_key"] == "sk-ant-saved-0001"
    assert data["api_base"] == "https://api.anthropic.com"
    assert gateway.asked == []


async def test_a_first_call_asks_the_api_once_then_uses_the_key(monkeypatch) -> None:
    """Settings to vault to LiteLLM, as a task's key arrives, never ahead of use."""
    gateway = _Gateway({})

    data = await _hook(monkeypatch, gateway, _call({"x-ge-saved-key": "anthro_4"}))

    assert gateway.asked == [(OWNER, "anthro_4")]
    assert data["api_key"] == "sk-ant-saved-0001"


async def test_an_api_refusal_of_a_first_use_is_logged_with_its_status(
    monkeypatch, caplog
) -> None:
    """A wrong hook token reads as 'try again' to callers, so the log names the 401."""
    module = _callbacks()
    monkeypatch.setenv("GE_GATEWAY_API_URL", "https://api.example.test")
    monkeypatch.setenv("GE_GATEWAY_API_TOKEN", "a-token-the-api-does-not-hold")
    transport = httpx.MockTransport(lambda request: httpx.Response(401))
    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        module.httpx,
        "AsyncClient",
        lambda **options: real_client(transport=transport, **options),
    )

    with caplog.at_level(logging.WARNING):
        status = await module.ask_api_to_hold(OWNER, "anthro_4")

    assert status == 401
    assert "anthro_4" in caplog.text and "401" in caplog.text
    assert "a-token-the-api-does-not-hold" not in caplog.text


@pytest.mark.parametrize(
    ("headers", "api", "status"),
    [
        ({}, 204, 403),
        ({"x-ge-saved-key": "Bad-Name"}, 204, 403),
        ({"x-ge-saved-key": "nobody_has_this"}, 404, 403),
        ({"x-ge-saved-key": "anthro_4"}, 503, 503),
        ({"x-ge-saved-key": "anthro_4"}, 500, 503),
    ],
)
async def test_an_se_key_call_without_a_usable_saved_key_is_refused(
    monkeypatch, headers: dict[str, str], api: int, status: int
) -> None:
    """Refused before LiteLLM picks a deployment, so no platform key is ever spent."""
    with pytest.raises(HTTPException) as refused:
        await _hook(monkeypatch, _Gateway({}, api=api), _call(headers))

    assert refused.value.status_code == status


async def test_a_name_only_reaches_its_owners_key(monkeypatch) -> None:
    """Another person's key of the same name sits under another credential name."""
    other = saved_key_credential_name("user_someone_else", "anthro_4")
    gateway = _Gateway({other: HELD}, api=404)

    with pytest.raises(HTTPException) as refused:
        await _hook(monkeypatch, gateway, _call({"x-ge-saved-key": "anthro_4"}))

    assert refused.value.status_code == 403
    assert gateway.asked == [(OWNER, "anthro_4")]


async def test_a_revoked_key_asks_again_and_is_refused(monkeypatch) -> None:
    """A blanked row may mean a key saved since under the name; the API decides."""
    name = saved_key_credential_name(OWNER, "anthro_4")
    blank = ({"api_key": REVOKED_CREDENTIAL_VALUE}, {})
    gateway = _Gateway({name: blank}, api=404)

    with pytest.raises(HTTPException) as refused:
        await _hook(monkeypatch, gateway, _call({"x-ge-saved-key": "anthro_4"}))

    assert refused.value.status_code == 403
    assert gateway.asked == [(OWNER, "anthro_4")]


async def test_a_key_saved_again_under_a_revoked_name_is_served(monkeypatch) -> None:
    """The API holds the new key over the blank row, and the call goes through."""
    name = saved_key_credential_name(OWNER, "anthro_4")
    gateway = _Gateway({name: ({"api_key": REVOKED_CREDENTIAL_VALUE}, {})})

    data = await _hook(monkeypatch, gateway, _call({"x-ge-saved-key": "anthro_4"}))

    assert data["api_key"] == "sk-ant-saved-0001"


async def test_the_address_model_and_level_replace_the_bodys(monkeypatch) -> None:
    """Q6: one `reasoning_effort` field; the body's own thinking and effort give way."""
    name = saved_key_credential_name(OWNER, "anthro_4")
    data = _call(
        {
            "x-ge-saved-key": "anthro_4",
            "x-ge-model": "claude-sonnet-5-5",
            "x-ge-reasoning": "xhigh",
        },
        thinking={"type": "enabled", "budget_tokens": 1024},
        output_config={"effort": "low", "format": {"type": "json_schema"}},
        reasoning={"effort": "low"},
    )

    served = await _hook(monkeypatch, _Gateway({name: HELD}), data)

    assert served["model"] == "ge-sk-anthropic/claude-sonnet-5-5"
    assert served["reasoning_effort"] == "xhigh"
    assert "thinking" not in served and "reasoning" not in served
    assert served["output_config"] == {"format": {"type": "json_schema"}}


async def test_the_hook_keeps_the_clients_own_fields_for_the_call_record(
    monkeypatch,
) -> None:
    """LiteLLM logs the body as this hook leaves it, so the client's own values of what
    it rewrites go beside the request, which no provider is sent."""
    name = saved_key_credential_name(OWNER, "anthro_4")
    data = _call(
        {
            "x-ge-saved-key": "anthro_4",
            "x-ge-model": "claude-sonnet-5-5",
            "x-ge-reasoning": "xhigh",
        },
        thinking={"type": "enabled", "budget_tokens": 1024},
        output_config={"effort": "low", "format": {"type": "json_schema"}},
    )

    served = await _hook(monkeypatch, _Gateway({name: HELD}), data)

    kept = served["proxy_server_request"][_callbacks().CLIENT_FIELDS]
    assert kept == {
        "model": "claude-opus-5-5",
        "thinking": {"type": "enabled", "budget_tokens": 1024},
        "output_config": {"effort": "low", "format": {"type": "json_schema"}},
    }


def _rule_models(upstream: ProviderUpstream) -> list[str]:
    """One model id for every glob the row's rule names, and one it names nowhere."""
    globs = [
        *upstream.cache_marker_models,
        *(glob for glob, _ in upstream.cache_marker_points),
    ]
    return [glob.replace("*", "model-x") for glob in globs] + ["vendor-y/unlisted-z"]


@pytest.mark.parametrize("write_price", [None, 3.75e-07])
@pytest.mark.parametrize("provider", sorted(PROVIDER_UPSTREAMS, key=str))
def test_the_hook_marks_every_upstream_as_the_one_cache_rule_does(
    monkeypatch, provider: CredentialProvider, write_price: float | None
) -> None:
    """The hook has no ge-core, so its table is pinned to `cache_control_points` for
    every upstream row, every glob the row names, and both price states."""
    upstream = PROVIDER_UPSTREAMS[provider]
    module = _callbacks()
    rule = module.CACHE_RULES.get(upstream.api_base)
    price = None if write_price is None else Decimal(str(write_price))

    for model in _rule_models(upstream):
        row = f"{upstream.litellm_provider}/{model}"
        monkeypatch.delitem(litellm.model_cost, row, raising=False)
        if write_price is not None:
            monkeypatch.setitem(
                litellm.model_cost,
                row,
                {"cache_creation_input_token_cost": write_price},
            )
        assert module.cache_points(rule, model) == upstream.cache_control_points(
            model, cache_write_price=price
        ), (provider, model)


def test_the_hooks_rules_file_is_generated_from_the_registry() -> None:
    """The file beside the hook states nothing itself: it is what
    `scripts/gateway_cache_rules.py` writes from the upstream registry."""
    from ge_core.models.provider_upstreams import gateway_cache_rules

    written = ROOT / "infra" / "litellm" / "callbacks" / "ge_cache_rules.json"

    assert json.loads(written.read_text(encoding="utf-8")) == gateway_cache_rules(), (
        "run: uv run python scripts/gateway_cache_rules.py"
    )
    assert gateway_cache_rules() == _callbacks().CACHE_RULES


def test_the_gateway_mounts_every_file_beside_the_hook() -> None:
    """The hook reads its rules file at import, so a file in `callbacks/` that
    Terraform does not mount would stop the gateway revision from starting."""
    terraform = (ROOT / "infra" / "litellm" / "gcp" / "main.tf").read_text()
    beside = sorted(
        path.name
        for path in (ROOT / "infra" / "litellm" / "callbacks").iterdir()
        if path.is_file()
    )

    assert beside
    for name in beside:
        assert f'../callbacks/{name}")' in terraform, name
        assert f'path    = "{name}"' in terraform, name


def test_the_hooks_table_is_keyed_by_what_a_held_key_carries() -> None:
    """A saved key's credential holds its upstream's `api_base`, which no two upstream
    rows share, and the table has no row for an origin that is not an upstream's."""
    origins = [upstream.api_base for upstream in PROVIDER_UPSTREAMS.values()]

    assert len(set(origins)) == len(origins)
    assert set(_callbacks().CACHE_RULES) <= set(origins)
    for provider in saved_key_providers():
        route = saved_key_route(uuid4(), provider)
        assert route is not None
        assert route.api_base == PROVIDER_UPSTREAMS[provider].api_base


async def test_an_unmarked_call_gets_the_rules_markers(monkeypatch) -> None:
    """A client that marks nothing is marked as a task on the same model is; LiteLLM
    stands these points down when the request carries any marker of its own."""
    name = saved_key_credential_name(OWNER, "anthro_4")

    data = await _hook(
        monkeypatch, _Gateway({name: HELD}), _call({"x-ge-saved-key": "anthro_4"})
    )

    assert data["cache_control_injection_points"] == [
        {"location": "message", "role": "system"},
        {"location": "message", "index": -1},
    ]


@pytest.mark.parametrize(
    "call_type", ["acompletion", "anthropic_messages", "aresponses"]
)
async def test_every_prompt_route_gets_the_rules_markers(
    monkeypatch, call_type: str
) -> None:
    """Chat, messages and responses calls are the ones LiteLLM marks from the points."""
    name = saved_key_credential_name(OWNER, "anthro_4")
    data = _call({"x-ge-saved-key": "anthro_4"})

    served = await _hook(monkeypatch, _Gateway({name: HELD}), data, call_type=call_type)

    assert served["cache_control_injection_points"]


@pytest.mark.parametrize("call_type", ["aembedding", "atext_completion", "aimage_edit"])
async def test_a_route_litellm_does_not_mark_is_sent_no_points(
    monkeypatch, call_type: str
) -> None:
    """On an embeddings call the field reached the provider as an unknown request
    field (wire check 2026-11-11), so only the routes LiteLLM marks carry it."""
    name = saved_key_credential_name(OWNER, "anthro_4")
    data = _call({"x-ge-saved-key": "anthro_4"})

    served = await _hook(monkeypatch, _Gateway({name: HELD}), data, call_type=call_type)

    assert served["model"] == "ge-sk-anthropic/claude-opus-5-5"
    assert "cache_control_injection_points" not in served


async def test_a_model_the_rule_leaves_alone_gets_no_markers(monkeypatch) -> None:
    """The rule marks by model, so an id it does not name goes as the client sent it."""
    name = saved_key_credential_name(OWNER, "anthro_4")
    data = _call({"x-ge-saved-key": "anthro_4", "x-ge-model": "not-a-claude"})

    served = await _hook(monkeypatch, _Gateway({name: HELD}), data)

    assert "cache_control_injection_points" not in served


async def test_a_clients_own_injection_points_stand(monkeypatch) -> None:
    """A caller that names its own points keeps them, and the call record keeps them
    as the client's while it drops the ones the hook adds."""
    name = saved_key_credential_name(OWNER, "anthro_4")
    own = [{"location": "message", "role": "system"}]
    module = _callbacks()

    sent = await _hook(
        monkeypatch,
        _Gateway({name: HELD}),
        _call({"x-ge-saved-key": "anthro_4"}, cache_control_injection_points=own),
    )
    added = await _hook(
        monkeypatch, _Gateway({name: HELD}), _call({"x-ge-saved-key": "anthro_4"})
    )

    assert sent["cache_control_injection_points"] == own
    assert (
        sent["proxy_server_request"][module.CLIENT_FIELDS][
            "cache_control_injection_points"
        ]
        == own
    )
    assert "cache_control_injection_points" in module.REWRITTEN_FIELDS
    assert (
        "cache_control_injection_points"
        not in (added["proxy_server_request"][module.CLIENT_FIELDS])
    )


async def test_marking_a_held_key_never_asks_the_api(monkeypatch) -> None:
    """The rule is the hook's own, so a key held before this change is marked on its
    next call with no API round trip, and an API that is down changes nothing."""
    name = saved_key_credential_name(OWNER, "anthro_4")
    gateway = _Gateway({name: HELD}, api=503)

    data = await _hook(monkeypatch, gateway, _call({"x-ge-saved-key": "anthro_4"}))

    assert gateway.asked == []
    assert data["cache_control_injection_points"]


async def test_a_body_with_no_model_needs_one_in_the_address(monkeypatch) -> None:
    """The catch-all serves `<entry>/<model>`, so a call with neither is refused."""
    name = saved_key_credential_name(OWNER, "anthro_4")
    data = _call({"x-ge-saved-key": "anthro_4"})
    data.pop("model")

    with pytest.raises(HTTPException) as refused:
        await _hook(monkeypatch, _Gateway({name: HELD}), data)

    assert refused.value.status_code == 400


async def test_the_entry_comes_from_the_providers_row() -> None:
    """What `hold_saved_key` writes is what the hook reads; config.yaml serves it."""
    route = saved_key_route(uuid4(), CredentialProvider.ANTHROPIC)

    assert route is not None
    assert route.entry == HELD[1]["ge_entry"]


def test_the_gateway_serves_one_keyless_catch_all_per_saved_key_provider() -> None:
    """A provider added to the registry fails here until config.yaml serves its entry,
    and no catch-all may carry a real key, the platform's included."""
    import yaml

    from ge_core.models.saved_key_routes import saved_key_providers

    config = yaml.safe_load((ROOT / "infra" / "litellm" / "config.yaml").read_text())
    catch_alls = {
        item["model_name"]: item["litellm_params"]
        for item in config["model_list"]
        if item["model_name"].startswith("ge-sk-")
    }
    routes = [saved_key_route(uuid4(), p) for p in saved_key_providers()]
    wanted = {f"{r.entry}/*": f"{r.litellm_provider}/*" for r in routes if r}

    assert {name: params["model"] for name, params in catch_alls.items()} == wanted
    assert {params["api_key"] for params in catch_alls.values()} == {"ge-no-key"}


MARK = {"type": "ephemeral"}
HOUR = {"type": "ephemeral", "ttl": "1h"}
OPENAI_BASE = "https://api.openai.com/v1"
ANTHROPIC_BASE = "https://api.anthropic.com"
OPENROUTER_BASE = "https://openrouter.ai/api/v1"
CHEAPER_BASE = "https://api.cheaperinference.com/v1"
SYSTEM_AND_END: list[dict] = [
    {"location": "message", "role": "system"},
    {"location": "message", "index": -1},
]


def _text(text: str, *, marked: bool = False) -> dict:
    """One text block, carrying the cache marker when *marked*."""
    return {"type": "text", "text": text, **({"cache_control": MARK} if marked else {})}


def _msg(role: str, *, marked: bool = False) -> dict:
    """One chat message holding a single text block."""
    return {"role": role, "content": [_text("x", marked=marked)]}


def _chat(*messages: dict, points: list[dict] = SYSTEM_AND_END, **fields) -> dict:
    """The kwargs the router hands the deployment hook for a chat call it marks."""
    return {
        "model": "claude-haiku-5-5",
        "messages": list(messages),
        "cache_control_injection_points": copy.deepcopy(points),
        **fields,
    }


def _short_of_its_end() -> dict:
    """A conversation whose client marked only its system prompt."""
    return _chat(
        _msg("system", marked=True), _msg("user"), _msg("assistant"), _msg("user")
    )


async def _filled(kwargs: dict, call_type: object = "acompletion") -> dict:
    """What the router's deployment hook returns for *kwargs*."""
    hook = _callbacks().proxy_handler_instance
    return await hook.async_pre_call_deployment_hook(kwargs, call_type)


def _markers_in(node: object) -> int:
    """Cache markers anywhere inside *node*, blocks nested in a tool result included."""
    if isinstance(node, dict):
        own = node.get("cache_control") is not None
        return own + sum(_markers_in(value) for value in node.values())
    if isinstance(node, list):
        return sum(_markers_in(value) for value in node)
    return 0


def _sent_markers(kwargs: dict) -> int:
    """Markers in the Anthropic request LiteLLM's own chat pass and transform build
    from a copy of *kwargs* (the transform edits the list it is given), no network."""
    model, messages = kwargs["model"], copy.deepcopy(kwargs["messages"])
    params = {
        "cache_control_injection_points": copy.deepcopy(
            kwargs["cache_control_injection_points"]
        )
    }
    AnthropicCacheControlHook.maybe_seed_default_injection_points(
        params, messages, model, "anthropic", kwargs.get("tools")
    )
    _, messages, _ = AnthropicCacheControlHook().get_chat_completion_prompt(
        model, messages, params, None, None, {}
    )
    body = AnthropicConfig().transform_request(
        model, messages, {"max_tokens": 16}, {}, {}
    )
    return _markers_in([body.get("system"), body["messages"]])


def _marker_paths(node: object, path: str = "") -> list[str]:
    """Where a marker (`cache_control`, `prompt_cache_breakpoint` or Bedrock's
    `cachePoint`) sits in *node*."""
    found: list[str] = []
    if isinstance(node, dict):
        for key, value in node.items():
            if key in (*CACHE_BREAKPOINT_KEYS, "cachePoint") and value is not None:
                found.append(path)
            else:
                found += _marker_paths(value, f"{path}.{key}")
    elif isinstance(node, list):
        for index, value in enumerate(node):
            found += _marker_paths(value, f"{path}[{index}]")
    return found


def _convo(*, system_marked: bool, string_end: bool) -> list[dict]:
    """Four turns whose last holds a string or a block list."""
    end = {"role": "user", "content": "last" if string_end else [_text("last")]}
    return [_msg("system", marked=system_marked), _msg("user"), _msg("assistant"), end]


def _on_the_wire(config, route: dict, messages: list) -> list[str]:
    """Marker paths in the body LiteLLM's chat pass and *config*'s transform build from
    a copy of *messages* on *route* (model and host), no network."""
    model = route["model"]
    params = {
        **{key: value for key, value in route.items() if key != "model"},
        "cache_control_injection_points": copy.deepcopy(SYSTEM_AND_END),
    }
    messages = copy.deepcopy(messages)
    AnthropicCacheControlHook.maybe_seed_default_injection_points(
        params, messages, model, None, None, None, route.get("api_base")
    )
    _, messages, _ = AnthropicCacheControlHook().get_chat_completion_prompt(
        model, messages, params, None, None, {}
    )
    body = config().transform_request(model, messages, {"max_tokens": 16}, {}, {})
    return _marker_paths(body)


@pytest.mark.parametrize("string_end", [False, True], ids=["block end", "string end"])
@pytest.mark.parametrize(
    ("route", "config", "keeps"),
    [
        pytest.param(
            {"model": "claude-haiku-5-5", "api_base": ANTHROPIC_BASE},
            AnthropicConfig,
            True,
            id="Anthropic",
        ),
        pytest.param(
            {"model": "claude-haiku-5-5"},
            VertexAIAnthropicConfig,
            True,
            id="Vertex AI",
        ),
        pytest.param(
            {"model": "anthropic.claude-haiku-5-5-v1:0"},
            AmazonConverseConfig,
            True,
            id="Bedrock Converse",
        ),
        pytest.param(
            {"model": "anthropic/claude-haiku-5-5", "api_base": OPENROUTER_BASE},
            OpenrouterConfig,
            True,
            id="OpenRouter Claude",
        ),
        pytest.param(
            {"model": "openai/gpt-6.2-sol", "api_base": OPENROUTER_BASE},
            OpenrouterConfig,
            False,
            id="OpenRouter OpenAI model with a write price",
        ),
        pytest.param(
            {"model": "deepseek/deepseek-chat", "api_base": OPENROUTER_BASE},
            OpenrouterConfig,
            False,
            id="OpenRouter DeepSeek",
        ),
    ],
)
async def test_the_fill_puts_what_litellm_itself_puts_on_each_providers_wire(
    route: dict, config, keeps: bool, string_end: bool
) -> None:
    """A filled call goes out as the same conversation unmarked does, on each pinned
    transform; OpenRouter drops an OpenAI model's markers, so both are empty there."""
    kwargs = _chat(*_convo(system_marked=True, string_end=string_end), **route)
    wanted = _on_the_wire(
        config, route, _convo(system_marked=False, string_end=string_end)
    )

    sent = await _filled(kwargs)

    assert bool(wanted) is keeps
    assert (_on_the_wire(config, route, kwargs["messages"]) != wanted) is keeps
    assert _on_the_wire(config, route, sent["messages"]) == wanted


async def test_a_call_marked_short_of_its_end_gets_the_end_marker() -> None:
    """LiteLLM stands its end marker down for a client-marked system prompt, so the hook
    adds it: Anthropic then gets the system marker and the end marker."""
    kwargs = _short_of_its_end()
    assert _sent_markers(kwargs) == 1

    sent = await _filled(kwargs)

    assert sent["messages"][-1]["content"][-1]["cache_control"] == MARK
    assert _sent_markers(sent) == 2


async def test_a_deeply_nested_tool_schema_still_gets_the_end_marker() -> None:
    """The marker count walks the request without recursion, so a client schema nested
    past Python's recursion limit does not turn the fill into a 500."""
    schema: dict = {"type": "string"}
    for _ in range(5000):
        schema = {"type": "object", "properties": {"k": schema}}
    tool = {"type": "function", "function": {"name": "f", "parameters": schema}}

    sent = await _filled(_short_of_its_end() | {"tools": [tool]})

    assert sent["messages"][-1]["content"][-1]["cache_control"] == MARK


@pytest.mark.parametrize("call_type", ["acompletion", CallTypes.acompletion])
async def test_the_call_type_may_be_a_string_or_litellms_enum(call_type) -> None:
    """LiteLLM's wrapper hands the hook a `CallTypes` member, which is a `str` Enum."""
    sent = await _filled(_short_of_its_end(), call_type)

    assert sent["messages"][-1]["content"][-1]["cache_control"] == MARK


async def test_the_end_marker_goes_on_a_messages_calls_last_tool_result() -> None:
    """On /v1/messages the system prompt is a top level field, and LiteLLM's own pass
    stands down once the end carries a marker."""
    result = {"type": "tool_result", "tool_use_id": "t1", "content": "done"}
    kwargs = {
        "model": "claude-haiku-5-5",
        "system": [_text("rules", marked=True)],
        "messages": [
            {"role": "user", "content": [_text("go")]},
            {"role": "assistant", "content": [{"type": "tool_use", "id": "t1"}]},
            {"role": "user", "content": [result]},
        ],
        "cache_control_injection_points": copy.deepcopy(SYSTEM_AND_END),
    }

    sent = await _filled(kwargs, "anthropic_messages")

    assert sent["messages"][-1]["content"][-1] == {**result, "cache_control": MARK}
    options = dict(sent)
    messages, system = AnthropicCacheControlHook.maybe_inject_cache_control(
        sent["messages"], sent["system"], options, "claude-haiku-5-5", "anthropic"
    )
    assert (
        AnthropicCacheControlHook.count_request_cache_breakpoints(messages, system) == 2
    )
    assert "cache_control_injection_points" not in options


@pytest.mark.parametrize(
    "kwargs",
    [
        pytest.param(
            _chat(
                _msg("system", marked=True),
                _msg("user"),
                _msg("assistant"),
                {"role": "user", "content": [{**_text("x"), "cache_control": HOUR}]},
            ),
            id="the end block is already marked, as the client chose",
        ),
        pytest.param(
            _chat(
                _msg("system", marked=True),
                _msg("user"),
                _msg("assistant"),
                {"role": "user", "content": "x", "cache_control": HOUR},
            ),
            id="the end message is marked itself",
        ),
        pytest.param(
            _chat(
                _msg("system", marked=True),
                _msg("user", marked=True),
                _msg("assistant", marked=True),
                _msg("user"),
                tools=[{"name": "f", "cache_control": MARK}],
            ),
            id="four markers, a tool among them",
        ),
        pytest.param(
            _chat(
                _msg("system", marked=True),
                _msg("user", marked=True),
                _msg("assistant", marked=True),
                _msg("user"),
                tools=[{"type": "function", "function": {"cache_control": MARK}}],
            ),
            id="four markers, a tool marked under function",
        ),
        pytest.param(
            _chat(
                _msg("system", marked=True),
                _msg("user", marked=True),
                _msg("assistant", marked=True),
                _msg("user"),
                tools=[{"name": "f", "prompt_cache_breakpoint": {"mode": "explicit"}}],
            ),
            id="four markers, a tool holding a prompt_cache_breakpoint",
        ),
        pytest.param(
            _chat(
                _msg("system", marked=True),
                _msg("user"),
                _msg("assistant"),
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "t1",
                            "content": [{**_text("o"), "cache_control": HOUR}],
                        }
                    ],
                },
            ),
            id="the end block holds a marker nested in its own content",
        ),
        pytest.param(
            _chat(
                _msg("system", marked=True),
                _msg("user"),
                _msg("assistant"),
                {
                    "role": "user",
                    "content": [{**_text("a"), "cache_control": HOUR}, _text("b")],
                },
            ),
            id="the end message's first block holds a 1h marker, its last none",
        ),
        pytest.param(
            _chat(_msg("system"), _msg("user"), _msg("assistant"), _msg("user")),
            id="the client marked nothing",
        ),
        pytest.param(
            _chat(
                _msg("system", marked=True),
                _msg("user"),
                _msg("assistant"),
                _msg("user"),
                points=[{"location": "message", "role": "system"}],
            ),
            id="the deployment marks the system prompt only",
        ),
        pytest.param(
            _chat(
                _msg("system", marked=True),
                _msg("user"),
                _msg("assistant"),
                _msg("user"),
                points=[],
            ),
            id="the deployment names no points",
        ),
        pytest.param(
            _chat(_msg("system", marked=True), _msg("user")),
            id="a one-shot request holds no assistant turn",
        ),
        pytest.param(
            _chat(_msg("system", marked=True), _msg("user"), _msg("assistant")),
            id="the only assistant turn is the end, a prefill",
        ),
        pytest.param(
            _short_of_its_end() | {"model": "openai/gpt-6", "api_base": OPENAI_BASE},
            id="OpenAI's own API with a model that takes its breakpoint",
        ),
        pytest.param(
            _short_of_its_end()
            | {
                "model": "openai/gpt-6",
                "api_base": CHEAPER_BASE,
                "prompt_cache_options": {"mode": "explicit"},
            },
            id="the call opts in to OpenAI's explicit prompt cache on another host",
        ),
    ],
)
async def test_a_call_the_rule_does_not_reach_goes_as_the_client_sent_it(
    kwargs: dict,
) -> None:
    """The fill needs one to three client markers, an unmarked end, an assistant turn,
    the deployment's own last-message point and a `cache_control` provider."""
    before = copy.deepcopy(kwargs)

    sent = await _filled(kwargs)

    assert sent == before


@pytest.mark.parametrize(
    "fields",
    [
        {"model": "openai/gpt-6", "api_base": CHEAPER_BASE},
        {"model": "openai/claude-haiku-5-5", "api_base": CHEAPER_BASE},
        {"model": "openai/qwen3.5-flash", "api_base": CHEAPER_BASE},
        {
            "model": "openai/gpt-6",
            "api_base": OPENAI_BASE,
            "custom_llm_provider": "azure",
        },
    ],
    ids=["gpt-6 elsewhere", "a Claude model", "a Qwen model", "another provider"],
)
async def test_a_call_in_the_cache_control_dialect_still_gets_the_end_marker(
    fields: dict,
) -> None:
    """LiteLLM writes `prompt_cache_breakpoint` only for OpenAI's own API, so the host
    and the provider decide as well as the model."""
    kwargs = _short_of_its_end() | fields

    sent = await _filled(kwargs)

    assert sent["messages"][-1]["content"][-1]["cache_control"] == MARK


async def test_a_marker_inside_a_tool_result_counts_toward_the_four() -> None:
    """Anthropic counts a marker nested in a tool result's content; so does the fill."""
    nested = {
        "type": "tool_result",
        "tool_use_id": "t1",
        "content": [_text("o", marked=True)],
    }
    kwargs = _chat(
        _msg("user", marked=True),
        _msg("assistant", marked=True),
        {"role": "user", "content": [nested]},
        _msg("assistant"),
        _msg("user"),
        system=[_text("rules", marked=True)],
    )
    before = copy.deepcopy(kwargs)

    sent = await _filled(kwargs, "anthropic_messages")

    assert sent == before


async def test_a_call_with_no_client_marker_is_left_to_litellms_own_markers() -> None:
    """LiteLLM adds its system and end markers itself when the client sent none."""
    kwargs = _chat(_msg("system"), _msg("user"), _msg("assistant"), _msg("user"))

    sent = await _filled(kwargs)

    assert _sent_markers(sent) == 2


@pytest.mark.parametrize("call_type", ["aresponses", "aembedding"])
async def test_a_call_type_the_fill_does_not_cover_is_left_alone(call_type) -> None:
    """LiteLLM 1.100.4 marks the last Responses item whatever the client marked (probe
    2026-11-20), so the fill adds nothing there."""
    kwargs = _short_of_its_end()
    before = copy.deepcopy(kwargs)

    assert await _filled(kwargs, call_type) == before


async def test_a_responses_input_is_left_as_the_client_sent_it() -> None:
    """A Responses call carries `input`, and nothing in it is marked by the hook."""
    item = {"type": "message", "role": "user", "content": [_text("b")]}
    kwargs = {
        "model": "claude-haiku-5-5",
        "input": [{**item, "content": [_text("a", marked=True)]}, item],
        "cache_control_injection_points": copy.deepcopy(SYSTEM_AND_END),
    }
    before = copy.deepcopy(kwargs)

    assert await _filled(kwargs, "aresponses") == before


@pytest.mark.parametrize(
    "tool",
    [
        {"name": "f", "cache_control": MARK},
        {"type": "function", "function": {"name": "f", "cache_control": MARK}},
    ],
)
async def test_a_marked_tool_is_the_clients_only_marker(tool: dict) -> None:
    """LiteLLM stands down for a marked tool, so a request marking only a tool gets
    the end marker too."""
    kwargs = _chat(
        _msg("system"), _msg("user"), _msg("assistant"), _msg("user"), tools=[tool]
    )

    sent = await _filled(kwargs)

    assert sent["messages"][-1]["content"][-1]["cache_control"] == MARK


@pytest.mark.parametrize(
    "last",
    [
        {"role": "user", "content": "second"},
        {"role": "tool", "tool_call_id": "c1", "content": "second"},
    ],
    ids=["user", "tool"],
)
async def test_an_end_holding_a_string_becomes_one_marked_text_part(last: dict) -> None:
    """A string has nowhere to carry the marker, so it becomes one text block that does,
    and Anthropic receives it."""
    call = {
        "id": "c1",
        "type": "function",
        "function": {"name": "f", "arguments": "{}"},
    }
    kwargs = _chat(
        _msg("system", marked=True),
        _msg("user"),
        {"role": "assistant", "content": None, "tool_calls": [call]},
        last,
    )

    sent = await _filled(kwargs)

    assert sent["messages"][-1]["content"] == [_text("second", marked=True)]
    assert _sent_markers(sent) == 2


async def test_the_clients_request_is_not_edited_in_place() -> None:
    """The call record reads the client's body, so the hook builds new messages."""
    kwargs = _short_of_its_end()
    before = copy.deepcopy(kwargs)
    messages = kwargs["messages"]

    sent = await _filled(kwargs)

    assert sent["messages"] is not messages
    assert kwargs == before
    assert messages == before["messages"]
