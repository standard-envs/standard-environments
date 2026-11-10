"""The gateway callback that stamps which provider served a call."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
import types
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import litellm
import pytest
from litellm.exceptions import AuthenticationError, BadRequestError
from litellm.types.utils import CredentialItem

from ge_core.models.credential import CredentialProvider
from ge_core.models.saved_key_routes import SE_KEY_NAMESPACE, saved_key_route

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


def _saved_key_router() -> litellm.Router:
    """A real router holding an old and a new saved key under one name, old deleted."""
    router = litellm.Router(
        model_list=[
            {
                "model_name": f"ge-se-scope/foo/{suffix}",
                "litellm_params": {"model": f"{provider}/*", "api_key": "x"},
                "model_info": {"id": entry_id},
            }
            for suffix, provider, entry_id in (
                ("*", "anthropic", "ge-se-old-bare"),
                ("*", "openai", "ge-se-new-bare"),
            )
        ]
        + [
            {
                "model_name": "platform/*",
                "litellm_params": {"model": "openrouter/*", "api_key": "x"},
                "model_info": {"id": "platform-entry"},
            }
        ]
    )
    router.delete_deployment("ge-se-old-bare")
    return router


async def test_filter_drops_a_saved_key_entry_already_deleted(monkeypatch) -> None:
    """LiteLLM keeps a deleted wildcard, so a reused name would split calls with it."""
    router = _saved_key_router()
    monkeypatch.setitem(
        sys.modules,
        "litellm.proxy.proxy_server",
        types.SimpleNamespace(llm_router=router),
    )
    served = router.pattern_router.get_deployments_by_pattern("ge-se-scope/foo/m")
    assert {row["model_info"]["id"] for row in served} == {
        "ge-se-old-bare",
        "ge-se-new-bare",
    }

    kept = await _callbacks().proxy_handler_instance.async_filter_deployments(
        model="ge-se-scope/foo/m", healthy_deployments=served, messages=None
    )

    assert [row["model_info"]["id"] for row in kept] == ["ge-se-new-bare"]


async def test_filter_refuses_a_name_with_no_entry_left(monkeypatch) -> None:
    """All gone would be LiteLLM's retryable 429; a tool should stop, so it is a 400."""
    router = _saved_key_router()
    monkeypatch.setitem(
        sys.modules,
        "litellm.proxy.proxy_server",
        types.SimpleNamespace(llm_router=router),
    )
    rows = [{"model_info": {"id": "ge-se-old-bare"}}]

    with pytest.raises(BadRequestError) as refused:
        await _callbacks().proxy_handler_instance.async_filter_deployments(
            model="ge-se-scope/foo/m", healthy_deployments=rows, messages=None
        )

    assert refused.value.status_code == 400


async def test_filter_leaves_every_other_entry_alone(monkeypatch) -> None:
    """Only saved-key entries are filtered; a job or platform entry always passes."""
    router = _saved_key_router()
    monkeypatch.setitem(
        sys.modules,
        "litellm.proxy.proxy_server",
        types.SimpleNamespace(llm_router=router),
    )
    rows = [{"model_info": {"id": "not-on-this-router"}}, {"model_info": {}}, {}]

    kept = await _callbacks().proxy_handler_instance.async_filter_deployments(
        model="platform/m", healthy_deployments=rows, messages=None
    )

    assert kept == rows


async def test_filter_passes_everything_before_the_proxy_has_a_router(
    monkeypatch,
) -> None:
    """With no router yet there is nothing to compare against, so nothing is dropped."""
    monkeypatch.setitem(
        sys.modules,
        "litellm.proxy.proxy_server",
        types.SimpleNamespace(llm_router=None),
    )
    rows = [{"model_info": {"id": "ge-se-any-bare"}}]

    kept = await _callbacks().proxy_handler_instance.async_filter_deployments(
        model="m", healthy_deployments=rows, messages=None
    )

    assert kept == rows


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


def test_the_filter_knows_the_entries_the_routes_write() -> None:
    """The filter only sees ids under this prefix, so it must be the routes' own."""
    prefix = _callbacks().SAVED_KEY_ENTRY_PREFIX
    route = saved_key_route(uuid4(), CredentialProvider.ANTHROPIC)

    assert route is not None
    assert prefix == SE_KEY_NAMESPACE
    assert all(entry_id.startswith(prefix) for _, entry_id in route.entries("a", "n"))
