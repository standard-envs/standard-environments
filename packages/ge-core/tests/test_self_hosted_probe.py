"""Probing a self-hosted server: kind detection, listing, dialects (ticket 144)."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import pytest
from pydantic import SecretStr

from ge_core.adapters import self_hosted_probe
from ge_core.adapters.litellm_proxy import (
    LiteLlmProxyClient,
    LiteLlmProxyError,
    ModelRegistration,
)
from ge_core.adapters.self_hosted_judge import (
    certify_judge_model,
    rewardkit_shaped_request,
)
from ge_core.adapters.self_hosted_probe import (
    HttpResponse,
    HttpxEndpointTransport,
    ProbeTarget,
    parse_ollama,
    parse_openai_models,
    probe_endpoint,
)
from ge_core.models.load_settings import (
    MAX_COPIED_SETTINGS_BYTES,
    copied_settings_bytes,
)
from ge_core.models.quantization import parse_quantization, stated_quantization
from ge_core.models.self_hosted import (
    MODEL_ID_MAX_BYTES,
    ServerKind,
    address_is_public,
    validate_public_base_url,
)
from ge_core.ports.model_gateway import CatalogUnavailableReason

LMSTUDIO_V1 = {
    "models": [
        {
            "type": "llm",
            "publisher": "qwen",
            "key": "qwen/qwen3.8-27b",
            "display_name": "Qwen 3.8 27B",
            "max_context_length": 40553,
            "loaded_instances": [{"id": "x", "config": {"context_length": 40553}}],
            "capabilities": {
                "vision": True,
                "trained_for_tool_use": True,
                "reasoning": {"allowed_options": ["off", "on"], "default": "on"},
            },
        },
        {
            "type": "llm",
            "key": "deepseek-r1",
            "display_name": "DeepSeek R1",
            "max_context_length": 8192,
            "loaded_instances": [],
            "capabilities": {"vision": False, "trained_for_tool_use": False},
        },
        {"type": "embedding", "key": "nomic-embed", "display_name": "Nomic"},
    ]
}
OLLAMA_TAGS = {"models": [{"name": "gpt-oss:20b", "model": "gpt-oss:20b"}]}
OPENAI_MODELS = {"data": [{"id": "served-model", "object": "model"}]}
LLAMA_CPP_MODELS = {
    "data": [
        {
            "id": "unsloth/Qwen3.8-Flash-Next-GGUF",
            "object": "model",
            "meta": {
                "n_ctx": 128512,
                "n_ctx_train": 262144,
                "n_params": 176943899520,
                "size": 74527731200,
                "ftype": "IQ1_M - 1.75 bpw",
            },
        }
    ]
}
LLAMA_CPP_PROPS = {
    "model_path": "/home/example/models/UD-IQ1_M/Qwen3.8-Flash-Next-UD-IQ1_M.gguf",
    "model_alias": "unsloth/Qwen3.8-Flash-Next-GGUF",
    "modalities": {"vision": True, "video": True, "audio": False},
    "total_slots": 4,
    "build_info": "b10840-58670d128",
    "chat_template_caps": {
        "supports_tools": True,
        "supports_reasoning_effort": True,
    },
}
LLAMA_CPP_SLOTS = [
    {"id": slot, "n_ctx": 128512, "speculative": True, "is_processing": False}
    for slot in range(4)
]


class FakeServer:
    """Routes by path; records every call. Anything unlisted answers 404."""

    def __init__(self, routes: Mapping[tuple[str, str], tuple[int, Any]]) -> None:
        self.routes = dict(routes)
        self.calls: list[tuple[str, str, dict[str, str]]] = []

    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        resolved_ip: str,
        server_hostname: str,
        json_body: Mapping[str, Any] | None = None,
    ) -> HttpResponse:
        path = url.split("://", 1)[1].split("/", 1)[1]
        self.calls.append((method, f"/{path}", dict(headers)))
        status, body = self.routes.get((method, f"/{path}"), (404, {}))
        payload = body if isinstance(body, bytes) else json.dumps(body).encode()
        return HttpResponse(status, payload)


TARGET = ProbeTarget(base_url="http://127.0.0.1:20001", resolved_ip="127.0.0.1")


async def test_lm_studio_is_detected_with_capabilities_and_loaded_state() -> None:
    server = FakeServer(
        {
            ("GET", "/api/v1/models"): (200, LMSTUDIO_V1),
            ("POST", "/v1/messages"): (400, {}),
        }
    )
    result = await probe_endpoint(TARGET, server)
    assert result.ok and result.server_kind is ServerKind.LMSTUDIO
    assert result.anthropic_dialect is True
    ids = [model.model_id for model in result.models]
    assert ids == ["deepseek-r1", "qwen/qwen3.8-27b"]
    qwen = result.models[1]
    assert qwen.supports_tools and qwen.supports_vision and qwen.supports_reasoning
    assert qwen.context_length == 40553 and qwen.loaded is True
    assert (
        result.models[0].loaded is False and result.models[0].supports_reasoning is None
    )


async def test_ollama_is_detected_and_keeps_tags() -> None:
    server = FakeServer({("GET", "/api/tags"): (200, OLLAMA_TAGS)})
    result = await probe_endpoint(TARGET, server)
    assert result.server_kind is ServerKind.OLLAMA
    assert [m.model_id for m in result.models] == ["gpt-oss:20b"]
    assert result.anthropic_dialect is False


async def test_vllm_and_litellm_are_detected_by_their_own_routes() -> None:
    vllm = FakeServer(
        {
            ("GET", "/version"): (200, {"version": "0.9"}),
            ("GET", "/v1/models"): (200, OPENAI_MODELS),
        }
    )
    assert (await probe_endpoint(TARGET, vllm)).server_kind is ServerKind.VLLM
    litellm = FakeServer(
        {
            ("GET", "/health/liveliness"): (200, b'"I\'m alive!"'),
            ("GET", "/v1/models"): (200, OPENAI_MODELS),
            ("POST", "/v1/messages"): (422, {}),
        }
    )
    result = await probe_endpoint(TARGET, litellm)
    assert result.server_kind is ServerKind.LITELLM and result.anthropic_dialect


async def test_generic_openai_floor_and_bearer_header() -> None:
    server = FakeServer({("GET", "/v1/models"): (200, OPENAI_MODELS)})
    keyed = ProbeTarget(
        base_url=TARGET.base_url, resolved_ip="127.0.0.1", api_key="tok"
    )
    result = await probe_endpoint(keyed, server)
    assert result.server_kind is ServerKind.OPENAI_COMPATIBLE
    assert all(call[2]["Authorization"] == "Bearer tok" for call in server.calls)
    assert "tok" not in repr(keyed)


async def test_llama_cpp_records_loaded_gguf_build_metadata() -> None:
    server = FakeServer(
        {
            ("GET", "/v1/models"): (200, LLAMA_CPP_MODELS),
            ("GET", "/props"): (200, LLAMA_CPP_PROPS),
            ("GET", "/slots"): (200, LLAMA_CPP_SLOTS),
        }
    )
    result = await probe_endpoint(TARGET, server)
    # A generic floor that answers /props is llama-server (principal, 2026-09-15).
    assert result.server_kind is ServerKind.LLAMACPP
    (model,) = result.models
    assert model.model_format == "gguf"
    assert model.quantization == "UD-IQ1_M"
    assert model.context_length == 128512
    assert model.training_context_length == 262144
    assert model.parameter_count == 176943899520
    assert model.size_bytes == 74527731200
    assert model.supports_vision is True
    assert model.supports_tools is True
    assert model.supports_reasoning is True
    assert model.loaded is True
    assert model.parallel_slots == 4
    assert model.speculative_decoding is True
    assert model.server_build == "b10840-58670d128"
    assert all("home/example" not in repr(value) for value in model.__dict__.values())


async def test_unsloth_vllm_enriches_loaded_model_in_cached_catalog() -> None:
    catalog = json.loads(json.dumps(LLAMA_CPP_MODELS))
    catalog["data"].append(
        {
            "id": "unsloth/Other-Cached-GGUF",
            "object": "model",
            "meta": {"ftype": "Q4_K_M - 4.8 bpw"},
        }
    )
    server = FakeServer(
        {
            ("GET", "/version"): (200, {"version": "0.9"}),
            ("GET", "/v1/models"): (200, catalog),
            ("GET", "/props"): (200, LLAMA_CPP_PROPS),
            ("GET", "/slots"): (200, LLAMA_CPP_SLOTS),
        }
    )

    result = await probe_endpoint(TARGET, server)

    assert result.server_kind is ServerKind.LLAMACPP
    by_id = {model.model_id: model for model in result.models}
    loaded = by_id["unsloth/Qwen3.8-Flash-Next-GGUF"]
    cached = by_id["unsloth/Other-Cached-GGUF"]
    assert loaded.quantization == "UD-IQ1_M"
    assert loaded.loaded is True
    assert loaded.parallel_slots == 4
    assert cached.quantization == "Q4_K_M"
    assert cached.loaded is None
    assert cached.parallel_slots is None


async def test_llama_cpp_rejects_path_names_and_values_that_cannot_be_stored() -> None:
    models = json.loads(json.dumps(LLAMA_CPP_MODELS))
    models["data"][0]["name"] = "/home/example/secret/model.gguf"
    models["data"][0]["details"] = {"format": "gguf\u0000secret"}
    models["data"][0]["meta"].update(
        {
            "n_ctx": 2_147_483_648,
            "n_ctx_train": 2_147_483_648,
            "n_params": 9_007_199_254_740_992,
            "size": 9_007_199_254_740_992,
        }
    )
    props = dict(LLAMA_CPP_PROPS)
    props["model_path"] = "/home/example/customer_secret_1/model.gguf"
    props["build_info"] = "build\u0000secret"
    server = FakeServer(
        {
            ("GET", "/v1/models"): (200, models),
            ("GET", "/props"): (200, props),
            ("GET", "/slots"): (200, LLAMA_CPP_SLOTS),
        }
    )

    (model,) = (await probe_endpoint(TARGET, server)).models

    assert model.display_name == model.model_id
    assert model.quantization == "IQ1_M"
    assert model.context_length is None
    assert model.training_context_length is None
    assert model.parameter_count is None
    assert model.size_bytes is None
    assert model.server_build is None
    assert "customer_secret" not in repr(model)


def test_openai_catalog_accepts_unsloth_xl_quantization() -> None:
    payload = json.loads(json.dumps(LLAMA_CPP_MODELS))
    payload["data"][0]["meta"]["ftype"] = "UD-Q4_K_XL - 4.5 bpw"

    (model,) = parse_openai_models(json.dumps(payload).encode())

    assert model.quantization == "UD-Q4_K_XL"


async def test_auth_refusal_and_unreachable_are_named() -> None:
    denied = FakeServer({("GET", "/api/v1/models"): (401, {})})
    assert (await probe_endpoint(TARGET, denied)).reason is (
        CatalogUnavailableReason.CREDENTIAL_UNUSABLE
    )
    assert "Authorization" not in denied.calls[0][2]
    nothing = FakeServer({})
    assert (await probe_endpoint(TARGET, nothing)).reason is (
        CatalogUnavailableReason.PROVIDER_UNAVAILABLE
    )

    class Down:
        async def request(self, *args: Any, **kwargs: Any) -> HttpResponse:
            raise httpx.ConnectError("refused")

    assert (await probe_endpoint(TARGET, Down())).reason is (
        CatalogUnavailableReason.PROVIDER_UNAVAILABLE
    )


async def test_malformed_lists_fall_through_to_an_honest_reason() -> None:
    server = FakeServer(
        {
            ("GET", "/api/v1/models"): (200, b"not json"),
            ("GET", "/v1/models"): (200, {"data": "x"}),
        }
    )
    result = await probe_endpoint(TARGET, server)
    assert not result.ok and result.reason is CatalogUnavailableReason.INVALID_RESPONSE


# -- the real transport: the SSRF and DoS controls ------------------------------

PINNED = ProbeTarget(
    base_url="https://models.example.com/v1", resolved_ip="93.184.216.34"
)
#: Captured before any patch, so a second patch in one test still nests.
_REAL_ASYNC_CLIENT = httpx.AsyncClient


def _mock_httpx(
    monkeypatch: pytest.MonkeyPatch,
    handler: Any,
    seen: list[httpx.Request],
) -> None:
    """Give the transport's own `AsyncClient` a MockTransport, keeping the
    `follow_redirects` and timeout arguments the adapter passes."""

    def recording(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    def factory(**kwargs: Any) -> httpx.AsyncClient:
        return _REAL_ASYNC_CLIENT(transport=httpx.MockTransport(recording), **kwargs)

    monkeypatch.setattr(self_hosted_probe.httpx, "AsyncClient", factory)


async def test_transport_returns_a_redirect_instead_of_following_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # follow_redirects=False is the control stopping a 302 to 169.254.169.254.
    seen: list[httpx.Request] = []
    _mock_httpx(
        monkeypatch,
        lambda request: httpx.Response(
            302, headers={"Location": "http://169.254.169.254/latest/meta-data/"}
        ),
        seen,
    )
    response = await HttpxEndpointTransport().request(
        "GET",
        f"{PINNED.base_url}/models",
        headers=PINNED.headers(),
        resolved_ip=PINNED.resolved_ip,
        server_hostname=PINNED.server_hostname,
    )
    assert response.status_code == 302
    assert [str(request.url) for request in seen] == ["https://93.184.216.34/v1/models"]


async def test_transport_dials_the_checked_ip_and_keeps_host_and_sni(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[httpx.Request] = []
    _mock_httpx(
        monkeypatch, lambda request: httpx.Response(200, json={"data": []}), seen
    )
    keyed = ProbeTarget(
        base_url=PINNED.base_url, resolved_ip=PINNED.resolved_ip, api_key="tok"
    )
    response = await HttpxEndpointTransport().request(
        "GET",
        f"{keyed.base_url}/models",
        headers=keyed.headers(),
        resolved_ip=keyed.resolved_ip,
        server_hostname=keyed.server_hostname,
    )
    assert response.status_code == 200
    (request,) = seen
    assert request.url.host == "93.184.216.34"
    assert request.headers["Host"] == "models.example.com"
    assert request.extensions["sni_hostname"] == "models.example.com"
    assert request.headers["Authorization"] == "Bearer tok"


async def test_transport_refuses_a_body_over_the_two_megabyte_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[httpx.Request] = []
    oversized = b"x" * (2 * 1024 * 1024 + 1)
    _mock_httpx(
        monkeypatch, lambda request: httpx.Response(200, content=oversized), seen
    )
    with pytest.raises(Exception) as refused:
        await HttpxEndpointTransport().request(
            "GET",
            f"{PINNED.base_url}/models",
            headers=PINNED.headers(),
            resolved_ip=PINNED.resolved_ip,
            server_hostname=PINNED.server_hostname,
        )
    assert refused.value.reason is CatalogUnavailableReason.RESPONSE_TOO_LARGE
    at_cap = b"y" * (2 * 1024 * 1024)
    _mock_httpx(monkeypatch, lambda request: httpx.Response(200, content=at_cap), seen)
    allowed = await HttpxEndpointTransport().request(
        "GET",
        f"{PINNED.base_url}/models",
        headers=PINNED.headers(),
        resolved_ip=PINNED.resolved_ip,
        server_hostname=PINNED.server_hostname,
    )
    assert len(allowed.body) == 2 * 1024 * 1024


async def test_transport_brackets_an_ipv6_literal_and_keeps_the_port(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[httpx.Request] = []
    _mock_httpx(monkeypatch, lambda request: httpx.Response(200, json={}), seen)
    await HttpxEndpointTransport().request(
        "GET",
        "https://models.example.com:8443/v1/models",
        headers={"Accept": "application/json"},
        resolved_ip="2606:4700::1111",
        server_hostname="models.example.com",
    )
    (request,) = seen
    assert str(request.url) == "https://[2606:4700::1111]:8443/v1/models"
    assert request.headers["Host"] == "models.example.com:8443"


# -- parser boundaries: duplicates and the model cap ----------------------------


@pytest.mark.parametrize(
    ("parse", "payload"),
    (
        (parse_ollama, {"models": [{"model": "a"}, {"model": "a"}]}),
        (parse_openai_models, {"data": [{"id": "a"}, {"id": "a"}]}),
    ),
)
def test_duplicate_model_ids_are_an_invalid_response(parse: Any, payload: Any) -> None:
    # Neither parser dedupes; a duplicate would hit the alias UNIQUE as a 500.
    with pytest.raises(Exception) as refused:
        parse(json.dumps(payload).encode())
    assert refused.value.reason is CatalogUnavailableReason.INVALID_RESPONSE


@pytest.mark.parametrize("count", (511, 512, 513, 5000))
def test_model_lists_are_truncated_at_five_hundred_and_twelve(count: int) -> None:
    """A server listing more than 512 models keeps the first 512 by id."""
    ids = [f"m{index:04d}" for index in range(count)]
    ollama = parse_ollama(
        json.dumps({"models": [{"model": value} for value in ids]}).encode()
    )
    openai = parse_openai_models(
        json.dumps({"data": [{"id": value} for value in ids]}).encode()
    )
    assert len(ollama) == len(openai) == min(count, 512)
    assert [model.model_id for model in ollama] == sorted(ids)[: min(count, 512)]


def test_a_model_id_is_kept_up_to_its_key_size_and_a_longer_one_is_skipped() -> None:
    """Past the old 500 an id lists; one byte past the key bound skips its row."""
    kept = "k" * MODEL_ID_MAX_BYTES
    body = json.dumps(
        {"data": [{"id": kept}, {"id": "k" * (MODEL_ID_MAX_BYTES + 1)}, {"id": "ok"}]}
    ).encode()

    assert [model.model_id for model in parse_openai_models(body)] == [kept, "ok"]


def test_text_a_server_reports_is_kept_to_a_hundred_ascii_characters() -> None:
    """Codex security review (2026-11-28): a name, build, style or effort label of 100
    characters is kept; one of 101 is ignored, and a name falls back to the id."""
    kept, over = "t" * 100, "t" * 101
    lmstudio = {
        "models": [
            {"type": "llm", "key": "a", "display_name": kept, "loaded_instances": []},
            {"type": "llm", "key": "b", "display_name": over, "loaded_instances": []},
        ]
    }
    status = {
        "llama_cpp_installed_tag": over,
        "is_gguf": True,
        "model_identifier": "m",
        "reasoning_style": over,
        "reasoning_effort_levels": [over, kept],
    }

    shown = self_hosted_probe.parse_lmstudio(json.dumps(lmstudio).encode())
    enriched = self_hosted_probe._enrich_unsloth_status(
        parse_openai_models(json.dumps({"data": [{"id": "m"}]}).encode()),
        json.dumps(status).encode(),
    )

    assert [model.display_name for model in shown] == [kept, "b"]
    assert enriched[0].reasoning_style is None
    assert enriched[0].efforts == (kept,)
    assert enriched[0].server_build is None


# -- URL policy ----------------------------------------------------------------


def test_lmstudio_merges_one_key_per_downloaded_build() -> None:
    from ge_core.adapters.self_hosted_probe import parse_lmstudio

    payload = {
        "models": [
            {
                "type": "llm",
                "key": "qwen/qwen3.8-27b",
                "display_name": "Qwen",
                "loaded_instances": [],
                "max_context_length": 262144,
                "capabilities": {"trained_for_tool_use": True},
            },
            {"type": "embedding", "key": "nomic-embed", "loaded_instances": []},
            {
                "type": "llm",
                "key": "qwen/qwen3.8-27b",
                "display_name": "Qwen",
                "loaded_instances": [{"id": "x"}],
                "max_context_length": 262144,
                "capabilities": {"trained_for_tool_use": True},
            },
        ]
    }
    (model,) = parse_lmstudio(json.dumps(payload).encode())
    assert model.model_id == "qwen/qwen3.8-27b"
    assert model.loaded is True
    assert model.supports_tools is True


async def test_certification_reason_carries_the_upstream_message() -> None:
    class Gateway:
        async def post(self, url, *, headers, json_body):
            body = {
                "error": {
                    "message": (
                        'Failed to load model "meta/muse-glimmer". '
                        "Error: Failed to load model."
                    ),
                    "type": "invalid_request_error",
                }
            }
            return 400, json.dumps(body).encode()

    result = await certify_judge_model(
        gateway_base_url="http://gateway",
        gateway_key="k",
        alias="sh-x-y",
        transport=Gateway(),
    )
    assert result.passed is False
    assert result.reason == (
        'the gateway answered HTTP 400: Failed to load model "meta/muse-glimmer". '
        "Error: Failed to load model."
    )


@pytest.mark.parametrize(
    "url",
    (
        "http://models.example.com",
        "https://user:pw@models.example.com",
        "https://models.example.com/?x=1",
        "https://models.example.com/a/../b",
        "https://localhost:1234",
        "https://lmstudio.local",
        "https://192.168.1.10:1234",
        "https://[::1]",
        "https://169.254.169.254",
    ),
)
def test_public_url_policy_refuses_unsafe_shapes(url: str) -> None:
    with pytest.raises(ValueError):
        validate_public_base_url(url)


def test_public_url_policy_accepts_an_https_origin_with_a_path() -> None:
    assert validate_public_base_url(" https://models.example.com/v1/ ") == (
        "https://models.example.com/v1"
    )
    assert address_is_public("8.8.8.8") and not address_is_public("10.0.0.1")
    assert not address_is_public("not-an-ip")


# -- judge certification --------------------------------------------------------


class FakeGateway:
    def __init__(self, status: int, payload: Any) -> None:
        self.status, self.payload = status, payload
        self.requests: list[dict[str, Any]] = []

    async def post(self, url: str, *, headers, json_body) -> tuple[int, bytes]:
        self.requests.append(dict(json_body))
        return self.status, json.dumps(self.payload).encode()


def _completion(content: Any) -> dict[str, Any]:
    return {"choices": [{"message": {"role": "assistant", "content": content}}]}


async def test_certification_requires_exact_schema_output() -> None:
    passing = FakeGateway(200, _completion('{"verdict": "pass", "reason": "READY"}'))
    result = await certify_judge_model(
        gateway_base_url="http://localhost:4000",
        gateway_key="k",
        alias="sh-x",
        transport=passing,
    )
    assert result.passed
    sent = passing.requests[0]
    assert sent["reasoning_effort"] == "medium"
    assert "max_tokens" not in sent
    assert sent["response_format"]["json_schema"]["strict"] is True
    assert sent == rewardkit_shaped_request("sh-x")

    for payload, fragment in (
        (_completion(""), "empty"),
        (_completion("not json"), "not JSON"),
        (_completion('{"verdict": "maybe", "reason": "x"}'), "schema"),
        (_completion('{"verdict": "fail", "reason": "x"}'), "failed"),
        ({"choices": []}, "no message"),
    ):
        outcome = await certify_judge_model(
            gateway_base_url="http://localhost:4000",
            gateway_key="k",
            alias="sh-x",
            transport=FakeGateway(200, payload),
        )
        assert not outcome.passed and fragment in outcome.reason
    http_error = await certify_judge_model(
        gateway_base_url="http://localhost:4000",
        gateway_key="k",
        alias="sh-x",
        transport=FakeGateway(400, {}),
    )
    assert "HTTP 400" in http_error.reason


# -- LiteLLM deployment registration -----------------------------------------------


def _registration() -> ModelRegistration:
    return ModelRegistration(
        alias="sh-1a2b3c4d-qwen",
        upstream_model="openai/qwen/qwen3.8-27b",
        api_base="http://127.0.0.1:20001/v1",
        api_key=SecretStr("lm-token"),
        user_id="dev-contributor",
        endpoint_id=UUID("1a2b3c4d-1111-2222-3333-444444444444"),
    )


_UPDATE_MISSING = {
    "error": {
        "message": "Authentication Error, model not found",
        "type": "auth_error",
        "param": "None",
        "code": "400",
    }
}


async def test_add_model_updates_in_place_when_the_deployment_exists() -> None:
    seen: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        return httpx.Response(200, json={"model_id": "sh-1a2b3c4d-qwen"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = LiteLlmProxyClient(
            base_url="http://localhost:4000", master_key="sk-master", http=http
        )
        await client.add_model(_registration())
    # No delete, no create: the runnable deployment never disappears.
    assert seen == ["/model/update"]


async def test_add_model_failure_leaves_the_existing_deployment_alone() -> None:
    seen: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if request.url.path == "/model/update":
            return httpx.Response(400, json=_UPDATE_MISSING)
        return httpx.Response(500, json={"error": "db"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = LiteLlmProxyClient(
            base_url="http://localhost:4000", master_key="sk-master", http=http
        )
        with pytest.raises(LiteLlmProxyError):
            await client.add_model(_registration())
    assert "/model/delete" not in seen


async def test_add_model_replaces_then_registers_a_zero_cost_deployment() -> None:
    seen: list[tuple[str, dict[str, Any]]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append((request.url.path, body))
        if request.url.path == "/model/update":
            return httpx.Response(400, json=_UPDATE_MISSING)
        return httpx.Response(200, json={"model_id": body["model_info"]["id"]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = LiteLlmProxyClient(
            base_url="http://localhost:4000", master_key="sk-master", http=http
        )
        await client.add_model(
            ModelRegistration(
                alias="sh-1a2b3c4d-qwen",
                upstream_model="openai/qwen/qwen3.8-27b",
                api_base="http://127.0.0.1:20001/v1",
                api_key=SecretStr("lm-token"),
                user_id="dev-contributor",
                endpoint_id=UUID("1a2b3c4d-1111-2222-3333-444444444444"),
            )
        )
    assert [path for path, _ in seen] == ["/model/update", "/model/new"]
    payload = seen[1][1]
    params = payload["litellm_params"]
    assert payload["model_name"] == "sh-1a2b3c4d-qwen"
    assert params["model"] == "openai/qwen/qwen3.8-27b"
    assert params["api_base"] == "http://127.0.0.1:20001/v1"
    assert params["api_key"] == "lm-token"
    assert params["drop_params"] is True
    assert (
        params["input_cost_per_token"] == 0.0 and params["output_cost_per_token"] == 0.0
    )
    assert payload["model_info"]["id"] == "sh-1a2b3c4d-qwen"
    assert payload["model_info"]["ge_provenance"] == "self_hosted"


def test_missing_model_matching_follows_the_two_observed_refusals() -> None:
    check = LiteLlmProxyClient._is_missing_model_response
    delete = httpx.Response(
        400,
        json={"error": {"message": "{'error': 'Model with id=sh-x not found in db'}"}},
    )
    update = httpx.Response(
        400, json={"error": {"message": "Authentication Error, model not found"}}
    )
    other = httpx.Response(400, json={"error": {"message": "route not found for key"}})
    assert check(delete) and check(update)
    assert not check(other)
    assert not check(
        httpx.Response(500, json={"error": {"message": "model not found"}})
    )


# Recorded from a live Unsloth Studio 2026.9.4 tunnel on 2026-09-15 (nothing
# loaded); the bearer token is the only thing removed.
UNSLOTH_STUDIO_MODELS = {
    "data": [
        {
            "id": "unsloth/Qwen3.8-Flash-Next-GGUF",
            "object": "model",
            "created": 1789496797,
            "owned_by": "unsloth-studio",
            "loaded": False,
            "quant": "UD-IQ1_M",
            "display_name": "Qwen3.8-Flash-Next-GGUF",
        },
        {
            "id": "lmstudio-community/Qwen3.8-27B-MLX-4bit",
            "object": "model",
            "created": 1789496797,
            "owned_by": "unsloth-studio",
            "loaded": False,
            "display_name": "Qwen3.8-27B-MLX-4bit",
        },
        {
            "id": "openai/whisper-base",
            "object": "model",
            "created": 1789496797,
            "owned_by": "unsloth-studio",
            "task": "automatic-speech-recognition",
            "loaded": False,
        },
    ]
}
UNSLOTH_STUDIO_STATUS_IDLE = {
    "active_model": None,
    "model_identifier": None,
    "loaded": [],
    "loading": [],
    "is_gguf": False,
    "gguf_variant": None,
    "parallel_slots": None,
    "context_length": None,
    "native_context_length": None,
    "supports_tools": False,
    "supports_reasoning": False,
    "speculative_type": None,
    "llama_cpp_installed_tag": "b10909",
}
# Recorded with the Qwen UD-IQ1_M build loaded (#410, 2026-09-16).
UNSLOTH_STUDIO_STATUS_LOADED = json.loads(
    (
        Path(__file__).parent / "fixtures" / "studio_control" / "v1_status_loaded.json"
    ).read_text()
)


async def test_unsloth_studio_is_detected_and_reads_quant_and_loaded_per_model() -> (
    None
):
    server = FakeServer(
        {
            ("GET", "/v1/status"): (200, UNSLOTH_STUDIO_STATUS_IDLE),
            ("GET", "/version"): (200, {"version": "0.1"}),
            ("GET", "/v1/models"): (200, UNSLOTH_STUDIO_MODELS),
            ("POST", "/v1/messages"): (400, {}),
        }
    )
    result = await probe_endpoint(TARGET, server)
    assert result.ok and result.server_kind is ServerKind.UNSLOTH_STUDIO
    by_id = {model.model_id: model for model in result.models}
    # Speech models cannot chat and are not listed.
    assert set(by_id) == {
        "unsloth/Qwen3.8-Flash-Next-GGUF",
        "lmstudio-community/Qwen3.8-27B-MLX-4bit",
    }
    gguf = by_id["unsloth/Qwen3.8-Flash-Next-GGUF"]
    assert gguf.quantization == "UD-IQ1_M"
    assert gguf.loaded is False
    assert gguf.display_name == "Qwen3.8-Flash-Next-GGUF"
    assert by_id["lmstudio-community/Qwen3.8-27B-MLX-4bit"].quantization is None
    # Studio answers /version like vLLM; the status route must win.
    assert ("GET", "/version", {}) not in [(m, p, {}) for m, p, _ in server.calls]


async def test_unsloth_studio_status_enriches_only_the_loaded_model() -> None:
    server = FakeServer(
        {
            ("GET", "/v1/status"): (200, UNSLOTH_STUDIO_STATUS_LOADED),
            ("GET", "/v1/models"): (200, UNSLOTH_STUDIO_MODELS),
            ("POST", "/v1/messages"): (400, {}),
        }
    )
    result = await probe_endpoint(TARGET, server)
    by_id = {model.model_id: model for model in result.models}
    gguf = by_id["unsloth/Qwen3.8-Flash-Next-GGUF"]
    assert gguf.loaded is True
    assert gguf.parallel_slots == 4
    assert gguf.context_length == 8192
    assert gguf.training_context_length == 262144
    assert gguf.supports_tools is True and gguf.supports_reasoning is True
    # The recorded Qwen build states a style with effort levels and a switch.
    assert gguf.reasoning_style == "enable_thinking_effort"
    assert gguf.reasoning_always_on is False
    assert gguf.speculative_decoding is True
    assert gguf.server_build == "b10909"
    # The load set nothing: Studio still names the two modes it resolved.
    assert gguf.load_settings == {"speculative_type": "auto", "gpu_memory_mode": "auto"}
    other = by_id["lmstudio-community/Qwen3.8-27B-MLX-4bit"]
    assert other.loaded is False and other.parallel_slots is None
    assert other.load_settings is None
    assert other.reasoning_style is None and other.reasoning_always_on is None


async def test_a_model_past_the_copied_budget_keeps_its_listing() -> None:
    """What a job route copies of a model stays within 32,768 UTF-8 bytes; a model over
    it is still listed with its build, states no effort tiers, and the others are
    untouched."""
    studio_status = json.loads(json.dumps(UNSLOTH_STUDIO_STATUS_LOADED))

    async def listed(pad: str) -> dict[str, Any]:
        studio_status["requested_llama_extra_args"] = ["--x", pad]
        server = FakeServer(
            {
                ("GET", "/v1/status"): (200, studio_status),
                ("GET", "/v1/models"): (200, UNSLOTH_STUDIO_MODELS),
                ("POST", "/v1/messages"): (400, {}),
            }
        )
        result = await probe_endpoint(TARGET, server)
        assert result.ok
        return {model.model_id: model for model in result.models}

    active = "unsloth/Qwen3.8-Flash-Next-GGUF"
    empty = (await listed(""))[active]
    size = copied_settings_bytes(
        empty.load_settings,
        empty.reasoning_style,
        empty.efforts,
        empty.default_effort,
    )
    room = MAX_COPIED_SETTINGS_BYTES - size

    kept = await listed("a" * room)
    assert kept[active].load_settings["llama_extra_args"] == ("--x", "a" * room)
    assert kept[active].copied_over_budget is False

    over = await listed("a" * (room + 1))
    assert set(over) == set(kept)
    assert over[active].loaded is True
    assert over[active].load_settings is None
    assert over[active].copied_over_budget is True
    assert empty.quantization is not None
    assert over[active].quantization == empty.quantization
    assert empty.server_build is not None
    assert over[active].server_build == empty.server_build
    assert over[active].reasoning_style is None and over[active].efforts == ()
    assert (
        over["lmstudio-community/Qwen3.8-27B-MLX-4bit"]
        == kept["lmstudio-community/Qwen3.8-27B-MLX-4bit"]
    )


async def test_unsloth_studio_status_reports_the_active_models_load_settings() -> None:
    """The probe gives the active model its reported settings and other models none."""
    # Recorded 2026-10-04 from a load that sent llama_extra_args ["--top-k", "1"].
    status = json.loads(
        (
            Path(__file__).parent
            / "fixtures"
            / "studio_control"
            / "v1_status_loaded_extra_args.json"
        ).read_text()
    )
    active = "unsloth/NVIDIA-Nemotron-3.5-Lightning-30B-A3B-GGUF"
    models = {
        "data": [
            {"id": active, "owned_by": "unsloth-studio", "quant": "UD-Q4_K_XL"},
            *UNSLOTH_STUDIO_MODELS["data"],
        ]
    }
    server = FakeServer(
        {
            ("GET", "/v1/status"): (200, status),
            ("GET", "/v1/models"): (200, models),
            ("POST", "/v1/messages"): (400, {}),
        }
    )
    result = await probe_endpoint(TARGET, server)
    by_id = {model.model_id: model for model in result.models}
    assert by_id[active].load_settings == {
        "speculative_type": "auto",
        "gpu_memory_mode": "auto",
        "llama_extra_args": ("--top-k", "1"),
    }
    assert by_id["unsloth/Qwen3.8-Flash-Next-GGUF"].load_settings is None


async def test_unsloth_studio_loaded_status_states_its_effort_levels() -> None:
    server = FakeServer(
        {
            ("GET", "/v1/status"): (200, UNSLOTH_STUDIO_STATUS_LOADED),
            ("GET", "/v1/models"): (200, UNSLOTH_STUDIO_MODELS),
            ("POST", "/v1/messages"): (400, {}),
        }
    )
    result = await probe_endpoint(TARGET, server)
    by_id = {model.model_id: model for model in result.models}
    gguf = by_id["unsloth/Qwen3.8-Flash-Next-GGUF"]
    assert gguf.efforts == ("low", "medium", "high", "xhigh")
    # Studio states the tiers but no default; none is invented.
    assert gguf.default_effort is None
    assert by_id["lmstudio-community/Qwen3.8-27B-MLX-4bit"].efforts is None


async def test_unsloth_studio_states_more_effort_levels_than_the_old_sixteen() -> None:
    """No undated cap (Code rule 12): 17 stated effort levels all list."""
    levels = [f"level-{index}" for index in range(17)]
    status = {**UNSLOTH_STUDIO_STATUS_LOADED, "reasoning_effort_levels": levels}
    server = FakeServer(
        {
            ("GET", "/v1/status"): (200, status),
            ("GET", "/v1/models"): (200, UNSLOTH_STUDIO_MODELS),
            ("POST", "/v1/messages"): (400, {}),
        }
    )
    result = await probe_endpoint(TARGET, server)
    by_id = {model.model_id: model for model in result.models}

    assert by_id["unsloth/Qwen3.8-Flash-Next-GGUF"].efforts == tuple(levels)


async def test_a_bare_llama_server_is_named_llamacpp_once_props_answers() -> None:
    server = FakeServer(
        {
            ("GET", "/v1/models"): (200, LLAMA_CPP_MODELS),
            ("GET", "/props"): (200, LLAMA_CPP_PROPS),
            ("GET", "/slots"): (200, LLAMA_CPP_SLOTS),
            ("POST", "/v1/messages"): (400, {}),
        }
    )
    result = await probe_endpoint(TARGET, server)
    assert result.ok and result.server_kind is ServerKind.LLAMACPP
    assert result.models[0].quantization == "UD-IQ1_M"


def test_declared_quantization_follows_the_probe_vocabulary() -> None:
    assert parse_quantization("ud-iq1_m") == "UD-IQ1_M"
    assert parse_quantization("Q4_K_M") == "Q4_K_M"
    assert parse_quantization("4bit") is None
    assert parse_quantization("") is None


async def test_a_generic_server_keeps_models_that_carry_a_vendor_task_value() -> None:
    """PR 400 review: only Studio's speech rows are dropped, never a vendor task."""
    catalog = {
        "data": [
            {"id": "served-chat", "object": "model", "task": "chat-completion"},
            {"id": "served-conv", "object": "model", "task": "conversational"},
        ]
    }
    server = FakeServer(
        {
            ("GET", "/v1/models"): (200, catalog),
            ("POST", "/v1/messages"): (404, {}),
        }
    )
    result = await probe_endpoint(TARGET, server)
    assert result.ok and result.server_kind is ServerKind.OPENAI_COMPATIBLE
    assert {model.model_id for model in result.models} == {"served-chat", "served-conv"}


def test_a_null_name_falls_back_to_display_name() -> None:
    """PR 400 r3: `name: null` beside a display_name must not show the id."""
    payload = {
        "data": [
            {
                "id": "unsloth/Qwen3.5-4B-GGUF",
                "object": "model",
                "name": None,
                "display_name": "Qwen3.5-4B-GGUF",
                "quant": "UD-Q4_K_XL",
            }
        ]
    }
    (model,) = parse_openai_models(json.dumps(payload).encode())
    assert model.display_name == "Qwen3.5-4B-GGUF"


def _openai_row(**fields: Any) -> bytes:
    """An OpenAI-shaped catalog of one model carrying the given `meta` and `quant`."""
    meta = {"ftype": fields["ftype"]} if "ftype" in fields else {}
    row: dict[str, Any] = {"id": "m", "meta": meta}
    if "quant" in fields:
        row["quant"] = fields["quant"]
    return json.dumps({"data": [row]}).encode()


@pytest.mark.parametrize(
    ("fields", "build", "unrecognized"),
    [
        ({"ftype": "Q9_K_M - 9 bpw"}, None, True),
        ({"quant": "Q9_K_M"}, None, True),
        ({"ftype": "Q9_K_M - 9 bpw", "quant": "q4_k_m"}, "Q4_K_M", False),
        ({"ftype": "Q4_K_M - 4.8 bpw"}, "Q4_K_M", False),
        ({"ftype": "all F32"}, "F32", False),
        ({"ftype": "IQ3_S mix - 3.66 bpw"}, "IQ3_M", False),
        ({"ftype": "MXFP4 MoE"}, "MXFP4_MOE", False),
        ({"ftype": "unknown, may not work"}, None, True),
        ({"ftype": "  ", "quant": "  "}, None, False),
        ({"ftype": "", "quant": None}, None, False),
        ({}, None, False),
    ],
)
def test_a_stated_build_the_vocabulary_rejects_is_marked_apart_from_none_stated(
    fields: dict[str, Any], build: str | None, unrecognized: bool
) -> None:
    """A build stated and rejected is told apart from no build stated."""
    (model,) = self_hosted_probe.parse_openai_models(_openai_row(**fields))

    assert model.quantization == build
    assert (model.rejected_quantization_digest is not None) is unrecognized


@pytest.mark.parametrize(
    ("variant", "build", "unrecognized"),
    [("Q9_K_M", None, True), ("ud-iq1_m", "UD-IQ1_M", False), (None, "Q4_K_M", False)],
)
def test_studio_status_states_the_active_build_over_the_catalog(
    variant: str | None, build: str | None, unrecognized: bool
) -> None:
    """The status's build replaces the catalog's; one it does not state leaves it."""
    (listed,) = self_hosted_probe.parse_openai_models(_openai_row(quant="Q4_K_M"))
    status = {"model_identifier": "m", "gguf_variant": variant, "is_gguf": True}

    (model,) = self_hosted_probe._enrich_unsloth_status(
        (listed,), json.dumps(status).encode()
    )

    assert model.quantization == build
    assert (model.rejected_quantization_digest is not None) is unrecognized


def test_a_recognized_active_build_clears_a_rejected_catalog_quant() -> None:
    """The status names the build actually loaded, so a catalog `quant` it replaces
    leaves the model unmarked with no digest."""
    (listed,) = self_hosted_probe.parse_openai_models(_openai_row(quant="Q9_K_M"))
    assert listed.rejected_quantization_digest is not None
    status = {"model_identifier": "m", "gguf_variant": "Q4_K_M", "is_gguf": True}

    (model,) = self_hosted_probe._enrich_unsloth_status(
        (listed,), json.dumps(status).encode()
    )

    assert model.quantization == "Q4_K_M"
    assert model.rejected_quantization_digest is None


@pytest.mark.parametrize(
    ("stated", "build"),
    [("all F32", "F32"), ("(guessed) all F32", "F32"), ("Q4_K_M", "Q4_K_M")],
)
def test_the_spellings_llama_cpp_prints_for_a_build_parse_to_it(
    stated: str, build: str
) -> None:
    """`llama_ftype_name` prints `all F32` for F32 and prefixes `(guessed) ` when the
    type was inferred from the tensors, so the vocabulary reads both as the build."""
    assert parse_quantization(stated) == build


def test_a_rejected_report_is_kept_as_a_fixed_size_digest_of_its_text() -> None:
    """The digest tells a repeated report from a changed one, and stays 64 characters
    whatever size of text the server sends."""
    _, first = stated_quantization(" Q9_K_M ")
    _, same = stated_quantization("Q9_K_M")
    _, other = stated_quantization("Q9_K_L")
    _, huge = stated_quantization("x" * 2_000_000)

    assert first == same != other
    assert len(first) == len(other) == len(huge) == 64


@pytest.mark.parametrize("stated", [None, "", "  ", "Q4_K_M"])
def test_a_report_that_is_blank_or_recognized_has_no_rejected_digest(stated) -> None:
    """Only a stated build the vocabulary rejects has a digest."""
    assert stated_quantization(stated)[1] is None


def test_a_props_folder_build_does_not_clear_a_rejected_catalog_build() -> None:
    """An explicit rejected `ftype` wins over the `/props` folder name, which is only a
    heuristic, so the model stays marked and keeps its digest."""
    (listed,) = self_hosted_probe.parse_openai_models(_openai_row(ftype="Q9_K_M"))
    props = {**LLAMA_CPP_PROPS, "model_alias": "m"}

    (model,) = self_hosted_probe._enrich_llama_cpp(
        (listed,), json.dumps(props).encode()
    )

    assert model.quantization is None
    assert model.rejected_quantization_digest == listed.rejected_quantization_digest
    assert model.rejected_quantization_digest is not None


def test_a_changed_second_rejected_field_changes_the_digest() -> None:
    """With `ftype` and `quant` both rejected the digest covers both, so a changed
    `quant` is a changed report."""
    first = _openai_row(ftype="Q9_K_M", quant="x-one")
    second = _openai_row(ftype="Q9_K_M", quant="x-two")
    (a,) = self_hosted_probe.parse_openai_models(first)
    (b,) = self_hosted_probe.parse_openai_models(second)
    (only,) = self_hosted_probe.parse_openai_models(_openai_row(ftype="Q9_K_M"))

    assert a.rejected_quantization_digest != b.rejected_quantization_digest
    assert a.rejected_quantization_digest != only.rejected_quantization_digest
