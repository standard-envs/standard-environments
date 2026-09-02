"""Probe a self-hosted server: what it is, what it serves, which dialects.

One ordered registry of server kinds (LM Studio, Ollama, vLLM, LiteLLM, then
the generic OpenAI-compatible floor); the first that answers wins. Every
request pins the IP that policy already checked and never follows redirects,
so a hostname cannot re-resolve into a private address between check and use.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import urlsplit, urlunsplit

import httpx

from ge_core.models.self_hosted import ServerKind
from ge_core.ports.model_gateway import CatalogUnavailableReason

__all__ = [
    "KIND_PROBES",
    "EndpointTransport",
    "HttpResponse",
    "HttpxEndpointTransport",
    "KindProbe",
    "ProbeTarget",
    "ProbeResult",
    "ProbedModel",
    "probe_endpoint",
]

_MAX_BODY = 2 * 1024 * 1024
_TIMEOUT = 10.0
_MAX_MODELS = 512


@dataclass(frozen=True)
class HttpResponse:
    status_code: int
    body: bytes


class EndpointTransport(Protocol):
    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        resolved_ip: str,
        server_hostname: str,
        json_body: Mapping[str, Any] | None = None,
    ) -> HttpResponse: ...


class HttpxEndpointTransport:
    """Connect to the checked IP while keeping the reviewed Host and SNI."""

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
        parsed = urlsplit(url)
        address = f"[{resolved_ip}]" if ":" in resolved_ip else resolved_ip
        netloc = f"{address}:{parsed.port}" if parsed.port else address
        pinned = urlunsplit((parsed.scheme, netloc, parsed.path, "", ""))
        request_headers = dict(headers) | {"Host": parsed.netloc}
        config = httpx.Timeout(_TIMEOUT, connect=2.0)
        async with httpx.AsyncClient(follow_redirects=False, timeout=config) as client:
            request = client.build_request(
                method, pinned, headers=request_headers, json=json_body
            )
            request.extensions["sni_hostname"] = server_hostname
            response = await client.send(request, stream=True)
            try:
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > _MAX_BODY:
                        raise _Failure(CatalogUnavailableReason.RESPONSE_TOO_LARGE)
                return HttpResponse(response.status_code, bytes(body))
            finally:
                await response.aclose()


class _Failure(Exception):
    def __init__(self, reason: CatalogUnavailableReason) -> None:
        self.reason = reason
        super().__init__(reason.value)


@dataclass(frozen=True, repr=False)
class ProbeTarget:
    #: Origin plus optional path prefix, no trailing slash.
    base_url: str
    resolved_ip: str
    api_key: str | None = None

    @property
    def server_hostname(self) -> str:
        return urlsplit(self.base_url).hostname or ""

    def headers(self) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def __repr__(self) -> str:
        return f"ProbeTarget(base_url={self.base_url!r}, api_key=set)"


@dataclass(frozen=True)
class ProbedModel:
    model_id: str
    display_name: str
    supports_tools: bool | None = None
    supports_vision: bool | None = None
    supports_reasoning: bool | None = None
    context_length: int | None = None
    loaded: bool | None = None


@dataclass(frozen=True)
class ProbeResult:
    server_kind: ServerKind | None
    models: tuple[ProbedModel, ...]
    anthropic_dialect: bool
    reason: CatalogUnavailableReason | None = None

    @property
    def ok(self) -> bool:
        return self.reason is None and self.server_kind is not None


Parser = Callable[[bytes], tuple[ProbedModel, ...]]


@dataclass(frozen=True)
class KindProbe:
    kind: ServerKind
    #: Answers 200 with a parseable body only for this kind.
    detect_path: str
    #: Where the model list comes from; may equal ``detect_path``.
    list_path: str
    parse: Parser


def _json(body: bytes) -> Any:
    try:
        return json.loads(body)
    except (ValueError, UnicodeDecodeError) as exc:
        raise _Failure(CatalogUnavailableReason.INVALID_RESPONSE) from exc


def _model_ids_unique(models: list[ProbedModel]) -> tuple[ProbedModel, ...]:
    ids = [model.model_id for model in models]
    if len(ids) != len(set(ids)):
        raise _Failure(CatalogUnavailableReason.INVALID_RESPONSE)
    models.sort(key=lambda model: model.model_id)
    return tuple(models[:_MAX_MODELS])


def _clean_id(value: object) -> str | None:
    if not isinstance(value, str) or not value or not value.isascii():
        return None
    return value if len(value) <= 500 else None


def parse_lmstudio(body: bytes) -> tuple[ProbedModel, ...]:
    """LM Studio REST v1 ``GET /api/v1/models`` (docs: 1_developer/2_rest/list)."""
    payload = _json(body)
    items = payload.get("models") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        raise _Failure(CatalogUnavailableReason.INVALID_RESPONSE)
    models: dict[str, ProbedModel] = {}
    for item in items:
        if not isinstance(item, dict) or item.get("type") != "llm":
            continue
        model_id = _clean_id(item.get("key"))
        if model_id is None:
            continue
        capabilities = item.get("capabilities")
        capabilities = capabilities if isinstance(capabilities, dict) else {}
        reasoning = capabilities.get("reasoning")
        loaded = item.get("loaded_instances")
        context = item.get("max_context_length")
        parsed = ProbedModel(
            model_id=model_id,
            display_name=str(item.get("display_name") or model_id),
            supports_tools=_flag(capabilities.get("trained_for_tool_use")),
            supports_vision=_flag(capabilities.get("vision")),
            supports_reasoning=(
                bool(reasoning.get("allowed_options"))
                if isinstance(reasoning, dict)
                else None
            ),
            context_length=context
            if isinstance(context, int) and context > 0
            else None,
            loaded=bool(loaded) if isinstance(loaded, list) else None,
        )
        # One key per downloaded build (GGUF and MLX share it, observed
        # live 2026-09-02): keep the loaded build, else the first.
        current = models.get(model_id)
        if current is None or (parsed.loaded and not current.loaded):
            models[model_id] = parsed
    return _model_ids_unique(list(models.values()))


def parse_ollama(body: bytes) -> tuple[ProbedModel, ...]:
    """Ollama native ``GET /api/tags``; ids keep their ``:tag``."""
    payload = _json(body)
    items = payload.get("models") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        raise _Failure(CatalogUnavailableReason.INVALID_RESPONSE)
    models: list[ProbedModel] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        model_id = _clean_id(item.get("model") or item.get("name"))
        if model_id is None:
            continue
        models.append(ProbedModel(model_id=model_id, display_name=model_id))
    return _model_ids_unique(models)


def parse_openai_models(body: bytes) -> tuple[ProbedModel, ...]:
    """The OpenAI-compatible ``GET /v1/models`` floor: ids only."""
    payload = _json(body)
    items = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        raise _Failure(CatalogUnavailableReason.INVALID_RESPONSE)
    models: list[ProbedModel] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        model_id = _clean_id(item.get("id"))
        if model_id is None:
            continue
        models.append(ProbedModel(model_id=model_id, display_name=model_id))
    return _model_ids_unique(models)


def _flag(value: object) -> bool | None:
    return value if isinstance(value, bool) else None


def _detect_version(body: bytes) -> tuple[ProbedModel, ...]:
    payload = _json(body)
    if not isinstance(payload, dict) or "version" not in payload:
        raise _Failure(CatalogUnavailableReason.INVALID_RESPONSE)
    return ()


def _detect_liveliness(body: bytes) -> tuple[ProbedModel, ...]:
    if b"alive" not in body.lower():
        raise _Failure(CatalogUnavailableReason.INVALID_RESPONSE)
    return ()


#: Detection order. Specific kinds first; the generic floor last.
KIND_PROBES: tuple[KindProbe, ...] = (
    KindProbe(ServerKind.LMSTUDIO, "/api/v1/models", "/api/v1/models", parse_lmstudio),
    KindProbe(ServerKind.OLLAMA, "/api/tags", "/api/tags", parse_ollama),
    KindProbe(ServerKind.VLLM, "/version", "/v1/models", parse_openai_models),
    KindProbe(
        ServerKind.LITELLM, "/health/liveliness", "/v1/models", parse_openai_models
    ),
    KindProbe(
        ServerKind.OPENAI_COMPATIBLE, "/v1/models", "/v1/models", parse_openai_models
    ),
)

_DETECTORS: dict[str, Parser] = {
    "/version": _detect_version,
    "/health/liveliness": _detect_liveliness,
}


async def probe_endpoint(
    target: ProbeTarget, transport: EndpointTransport | None = None
) -> ProbeResult:
    """Detect the server kind, list its models, and test the Anthropic dialect."""
    transport = transport or HttpxEndpointTransport()

    async def call(
        method: str, path: str, json_body: Mapping[str, Any] | None = None
    ) -> HttpResponse:
        return await transport.request(
            method,
            f"{target.base_url}{path}",
            headers=target.headers(),
            resolved_ip=target.resolved_ip,
            server_hostname=target.server_hostname,
            json_body=json_body,
        )

    last_failure: CatalogUnavailableReason | None = None
    try:
        for probe in KIND_PROBES:
            try:
                detected = await call("GET", probe.detect_path)
            except _Failure:
                raise
            except httpx.TimeoutException:
                return ProbeResult(
                    None, (), False, CatalogUnavailableReason.PROVIDER_TIMEOUT
                )
            except httpx.HTTPError:
                return ProbeResult(
                    None, (), False, CatalogUnavailableReason.PROVIDER_UNAVAILABLE
                )
            if detected.status_code in (401, 403):
                return ProbeResult(
                    None, (), False, CatalogUnavailableReason.CREDENTIAL_UNUSABLE
                )
            if detected.status_code != 200:
                continue
            detector = _DETECTORS.get(probe.detect_path, probe.parse)
            try:
                models = detector(detected.body)
            except _Failure as failure:
                # A 200 that does not parse is a real answer; remember why.
                last_failure = failure.reason
                continue
            if probe.list_path != probe.detect_path:
                listed = await call("GET", probe.list_path)
                if listed.status_code != 200:
                    return ProbeResult(
                        probe.kind, (), False, CatalogUnavailableReason.INVALID_RESPONSE
                    )
                models = probe.parse(listed.body)
            dialect = await call("POST", "/v1/messages", {})
            anthropic = dialect.status_code in (400, 422)
            return ProbeResult(probe.kind, models, anthropic)
    except _Failure as failure:
        return ProbeResult(None, (), False, failure.reason)
    except httpx.TimeoutException:
        return ProbeResult(None, (), False, CatalogUnavailableReason.PROVIDER_TIMEOUT)
    except httpx.HTTPError:
        return ProbeResult(
            None, (), False, CatalogUnavailableReason.PROVIDER_UNAVAILABLE
        )
    return ProbeResult(
        None, (), False, last_failure or CatalogUnavailableReason.PROVIDER_UNAVAILABLE
    )
