"""The gateway callback that stamps which provider served a call."""

from __future__ import annotations

import asyncio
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
from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler
from litellm.proxy._types import UserAPIKeyAuth
from litellm.types.utils import CredentialItem

from ge_cli_core.models.provider_upstreams import PROVIDER_UPSTREAMS, ProviderUpstream
from ge_core.models.credential import CredentialProvider
from ge_core.models.saved_key_routes import (
    REVOKED_CREDENTIAL_VALUE,
    URL_REASONING_LEVELS,
    saved_key_credential_name,
    saved_key_providers,
    saved_key_route,
)
from scripts.repo_scans import scanned_files

ROOT = Path(__file__).resolve().parents[3]
#: The files this guard reads (grammar: `scripts/repo_scans.py`).
SCANS = ("infra/litellm/callbacks/*",)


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
        from litellm.proxy.proxy_server import (  # noqa: PLC0415
            general_settings,  # noqa: F401
            general_settings_view,  # noqa: F401
        )
    except ImportError:
        proxy_server = types.ModuleType("litellm.proxy.proxy_server")
        proxy_server.general_settings = {}  # type: ignore[attr-defined]
        proxy_server.general_settings_view = dict  # type: ignore[attr-defined]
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


@pytest.mark.parametrize("observed", [None, "Wafer"])
async def test_litellm_spend_row_takes_upstream_provider_from_the_reply(
    observed: str | None,
) -> None:
    """Only the upstream reply supplies the provider for the spend row."""
    reply = {
        "id": "gen-1",
        "created": 1,
        "model": "deepseek/deepseek-v4-flash",
        "object": "chat.completion",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "ok"},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 12, "completion_tokens": 3, "total_tokens": 15},
    }
    if observed is not None:
        reply["provider"] = observed
    logged = asyncio.get_running_loop().create_future()

    def respond(request: httpx.Request) -> httpx.Response:
        """Return an OpenRouter reply through the normal HTTP client."""
        assert request.url.path == "/api/v1/chat/completions"
        return httpx.Response(200, json=reply)

    async def capture(kwargs, response_obj, start_time, end_time) -> None:
        """Collect the payload sent to success callbacks by LiteLLM."""
        logged.set_result((kwargs, response_obj, start_time, end_time))

    client = AsyncHTTPHandler(transport=httpx.MockTransport(respond))
    try:
        await litellm.acompletion(
            model="openrouter/deepseek/deepseek-v4-flash",
            messages=[{"role": "user", "content": "x"}],
            api_base="https://openrouter.invalid/api/v1",
            api_key="sk-test",
            client=client,
            litellm_metadata={"upstream_provider": "Forged"},
            success_callback=[capture],
            num_retries=0,
        )
        kwargs, response_obj, start_time, end_time = await asyncio.wait_for(logged, 5)
    finally:
        await client.close()

    assert kwargs["litellm_params"]["litellm_metadata"]["upstream_provider"] == "Forged"
    row = _logging_payload()(
        kwargs=kwargs,
        response_obj=response_obj,
        start_time=start_time,
        end_time=end_time,
    )
    metadata = row["metadata"]
    if isinstance(metadata, str):
        metadata = json.loads(metadata)

    assert metadata.get("upstream_provider") == observed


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
    from ge_cli_core.models.provider_upstreams import gateway_cache_rules

    written = ROOT / "infra" / "litellm" / "callbacks" / "ge_cache_rules.json"

    assert json.loads(written.read_text(encoding="utf-8")) == gateway_cache_rules(), (
        "run: uv run python scripts/gateway_cache_rules.py"
    )
    assert gateway_cache_rules() == _callbacks().CACHE_RULES


def test_the_gateway_mounts_every_file_beside_the_hook() -> None:
    """The hook reads its rules file at import, so a file in `callbacks/` that
    Terraform does not mount would stop the gateway revision from starting."""
    terraform = (ROOT / "infra" / "litellm" / "gcp" / "main.tf").read_text()
    beside = [path.name for path in scanned_files(ROOT, SCANS, untracked=True)]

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


@pytest.mark.parametrize(
    ("path", "auth"),
    [
        ("chat/completions", {"Authorization": "Bearer test-key"}),
        ("messages", {"x-api-key": "test-key"}),
    ],
)
async def test_proxy_egress_uses_the_checked_address(monkeypatch, path, auth):
    """Pin the IP, verify the original TLS name and refuse redirects."""
    from fastapi import FastAPI
    from pydantic import SecretStr

    from ge_core.adapters.litellm_proxy import proxy_egress_base

    module = _callbacks()
    monkeypatch.setenv("GE_GATEWAY_API_TOKEN", "test-token")
    app = FastAPI()
    module.install_proxy_egress(app)
    base = proxy_egress_base(
        "https://proxy.example:8443/cli", "1.1.1.1", SecretStr("test-key"), "test-token"
    )
    sent = []

    async def upstream(request):
        """Capture the final request before it leaves the gateway."""
        sent.append(request)
        if len(sent) == 1:
            return httpx.Response(
                200, content=b"event", headers={"content-type": "text/event-stream"}
            )
        return httpx.Response(307, headers={"location": "https://elsewhere.example"})

    monkeypatch.setattr(
        module,
        "_egress_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(upstream)),
    )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as client:
        url = base + "/v1/" + path
        reply = await client.post(url, headers=auth, content=b"request")
        assert reply.content == b"event"
        assert str(sent[0].url) == f"https://1.1.1.1:8443/cli/v1/{path}"
        assert sent[0].headers["host"] == "proxy.example:8443"
        assert sent[0].extensions["sni_hostname"] == "proxy.example"
        assert sent[0].content == b"request"
        assert all(sent[0].headers[k] == v for k, v in auth.items())
        assert (await client.post(url, headers=auth)).status_code == 502
        assert (
            await client.post(url, headers={"Authorization": "Bearer other-key"})
        ).status_code == 403
        unsafe = proxy_egress_base(
            "https://proxy.example", "10.0.0.1", SecretStr("test-key"), "test-token"
        )
        assert (
            await client.post(unsafe + "/v1/" + path, headers=auth)
        ).status_code == 403
        assert len(sent) == 2


async def test_a_tailnet_proxy_uses_only_the_fixed_authenticated_relay(monkeypatch):
    """A private name never reaches the gateway's DNS or gets either key in transit."""
    from fastapi import FastAPI
    from pydantic import SecretStr

    from ge_core.adapters.litellm_proxy import proxy_egress_base

    module = _callbacks()
    monkeypatch.setenv("GE_GATEWAY_API_TOKEN", "hook")
    monkeypatch.setenv("GE_GATEWAY_API_URL", "https://ge.example/api")
    app = FastAPI()
    module.install_proxy_egress(app)
    base = proxy_egress_base(
        "https://example.tailnet.ts.net:8317",
        "tailnet:credential:network",
        SecretStr("proxy-secret"),
        "hook",
    )
    calls = []

    async def relay(request):
        """Collect the callback's destination and actual outgoing headers."""
        calls.append(request)
        return httpx.Response(200, content=b"ok")

    monkeypatch.setattr(
        module,
        "_egress_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(relay)),
    )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as client:
        result = await client.post(
            base + "/v1/responses",
            headers={
                "Authorization": "Bearer proxy-secret",
                "x-ge-credential": "forged",
            },
            content=b"stream",
        )
    assert result.content == b"ok"
    assert str(calls[0].url) == "https://ge.example/api/internal/gateway/tailnet"
    assert calls[0].headers["x-ge-credential"] == "credential"
    assert calls[0].headers["x-ge-gateway-token"] == "hook"
    assert calls[0].headers["x-ge-operation"] == "responses"
    assert "authorization" not in calls[0].headers
    assert "x-api-key" not in calls[0].headers


async def test_egress_disconnect_before_first_chunk_closes_upstream(monkeypatch):
    """Closing during response.start must release both the reply and its client."""
    from unittest.mock import AsyncMock

    from pydantic import SecretStr
    from starlette.requests import Request

    from ge_core.adapters.litellm_proxy import proxy_egress_base

    module = _callbacks()
    monkeypatch.setenv("GE_GATEWAY_API_TOKEN", "token")
    base = proxy_egress_base(
        "https://proxy.example", "1.1.1.1", SecretStr("key"), "token"
    )
    sig, target = base.split("/")[-2:]
    reply = httpx.Response(200, stream=httpx.ByteStream(b"event"))
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda req: reply))
    monkeypatch.setattr(module, "_egress_client", lambda: client)
    scope = {
        "type": "http",
        "asgi": {"spec_version": "2.4"},
        "headers": [(b"authorization", b"Bearer key")],
        "query_string": b"tag=a&tag=b",
    }
    receive = AsyncMock(return_value={"type": "http.request", "body": b"{}"})
    response = await module._proxy_egress(
        Request(scope, receive), sig, target, "responses"
    )
    with pytest.raises(RuntimeError, match="gone"):
        await response(scope, receive, AsyncMock(side_effect=RuntimeError("gone")))
    assert reply.is_closed and client.is_closed
    assert reply.request.url.params.get_list("tag") == ["a", "b"]


@pytest.mark.parametrize("isolation", ["network", "host", "ip", "key"])
async def test_relays_share_only_their_signed_pool(monkeypatch, isolation):
    """Overlapping calls share capacity, but never cookies or stream lifetimes."""
    from unittest.mock import AsyncMock

    from pydantic import SecretStr
    from starlette.requests import Request

    from ge_core.adapters.litellm_proxy import proxy_egress_base

    module = _callbacks()
    monkeypatch.setenv("GE_GATEWAY_API_TOKEN", "hook")
    monkeypatch.setenv("GE_GATEWAY_API_URL", "https://ge.example/api")
    clients = []
    requests = []

    def serve(request):
        """Keep the stream pending and check for replayed gateway cookies."""
        requests.append(request)
        return httpx.Response(
            200,
            headers={"set-cookie": "trace=private; Path=/"},
            stream=httpx.ByteStream(b"ok"),
        )

    def client():
        """Observe active connection pools without opening a socket."""
        clients.append(httpx.AsyncClient(transport=httpx.MockTransport(serve)))
        return clients[-1]

    monkeypatch.setattr(module, "_egress_client", client)
    scope = {
        "type": "http",
        "asgi": {"spec_version": "2.4"},
        "headers": [(b"authorization", b"Bearer key")],
        "query_string": b"",
    }

    async def call(credential, network):
        """Leave the response open until ASGI consumes or disconnects it."""
        other = network == "b"
        key = "new" if isolation == "key" and other else "key"
        if isolation == "network":
            url = "https://peer.example.ts.net"
            address = f"tailnet:{credential}:{network}"
        else:
            host = "other" if isolation == "host" and other else "proxy"
            url = f"https://{host}.example"
            address = "1.0.0.1" if isolation == "ip" and other else "1.1.1.1"
        scope["headers"] = [(b"authorization", f"Bearer {key}".encode())]
        base = proxy_egress_base(url, address, SecretStr(key), "hook")
        sig, target = base.split("/")[-2:]
        receive = AsyncMock(return_value={"type": "http.request", "body": b"{}"})
        return await module._proxy_egress(
            Request(scope, receive), sig, target, "responses"
        )

    first = await call("one", "a")
    second = await call("two", "a")
    other = await call("three", "b")
    assert len(clients) == 2
    assert all("cookie" not in req.headers for req in requests)
    assert all(not client.cookies for client in clients)
    with pytest.raises(RuntimeError, match="gone"):
        await first(scope, AsyncMock(), AsyncMock(side_effect=RuntimeError("gone")))
    assert not clients[0].is_closed
    await other(scope, AsyncMock(), AsyncMock())
    assert clients[1].is_closed and not clients[0].is_closed
    await second(scope, AsyncMock(), AsyncMock())
    assert clients[0].is_closed
    again = await call("one", "a")
    assert len(clients) == 3
    await again(scope, AsyncMock(), AsyncMock())
    assert clients[-1].is_closed


async def test_proxy_call_uses_only_the_named_logins_models(monkeypatch):
    """A proxy can serve several providers behind a single key."""
    name = saved_key_credential_name(OWNER, "work")
    gateway = _Gateway({name: (HELD[0], {**HELD[1], "ge_models": "claude-opus-5-5"})})
    headers = {"x-ge-saved-key": "work"}
    assert (await _hook(monkeypatch, gateway, _call(headers)))[
        "model"
    ] == "ge-sk-anthropic/claude-opus-5-5"
    with pytest.raises(HTTPException) as refused:
        await _hook(monkeypatch, gateway, _call(headers, model="gpt-6-luna"))
    assert refused.value.status_code == 403
