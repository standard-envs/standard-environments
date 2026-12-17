"""Probe a self-hosted server through an ordered kind registry, pinned to the
policy-checked IP with no redirects (ticket 144, ADR-0006)."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from typing import Any, Protocol
from urllib.parse import urlsplit, urlunsplit

import httpx

from ge_core.models.load_settings import (
    LoadSettingValues,
    over_copied_budget,
    reported_load_settings,
)
from ge_core.models.quantization import (
    joined_digest,
    parse_quantization,
    short_ascii,
    stated_quantization,
)
from ge_core.models.self_hosted import MODEL_ID_MAX_BYTES, ServerKind
from ge_core.ports.model_gateway import CatalogUnavailableReason

__all__ = [
    "KIND_PROBES",
    "PROBE_TIMEOUT_SECONDS",
    "EndpointTransport",
    "MAX_ENDPOINT_MODELS",
    "HttpResponse",
    "HttpxEndpointTransport",
    "KindProbe",
    "ProbeTarget",
    "ProbeResult",
    "ProbedModel",
    "parse_unsloth_studio_models",
    "probe_endpoint",
]

#: Headless review (2026-11-28): with no bound, a user-run server streaming forever or
#: a gzip bomb fills the API process's memory in probe_now.
_MAX_BODY = 2 * 1024 * 1024
#: Each probe read's bound, and the whole bound of a snapshot read as quick.
PROBE_TIMEOUT_SECONDS = 10.0
_TIMEOUT = PROBE_TIMEOUT_SECONDS
#: Codex security review (2026-11-28): 100,000 ids in a 1.59 MiB body each became a
#: serial gateway reload under the endpoint lock.
MAX_ENDPOINT_MODELS = 512
_PG_INTEGER_MAX = 2_147_483_647
_JSON_SAFE_INTEGER_MAX = 9_007_199_254_740_991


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

    def __init__(self, timeout: float = _TIMEOUT, *, uds: str | None = None) -> None:
        self.timeout = timeout
        self.uds = uds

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
        pinned = urlunsplit((parsed.scheme, netloc, parsed.path, parsed.query, ""))
        request_headers = dict(headers) | {"Host": parsed.netloc}
        config = httpx.Timeout(self.timeout, connect=2.0)
        if self.uds:
            transport = httpx.AsyncHTTPTransport(uds=self.uds, trust_env=False)
            session = httpx.AsyncClient(
                transport=transport, timeout=config, trust_env=False
            )
        else:
            session = httpx.AsyncClient(
                follow_redirects=False, timeout=config, trust_env=False
            )
        async with session as client:
            request = client.build_request(
                method,
                url if self.uds else pinned,
                headers=request_headers,
                json=json_body,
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
    """One model a probe found, with the facts the server stated about it."""

    model_id: str
    display_name: str
    supports_tools: bool | None = None
    supports_vision: bool | None = None
    supports_reasoning: bool | None = None
    #: How the server says its template switches reasoning, and whether it can.
    reasoning_style: str | None = None
    reasoning_always_on: bool | None = None
    #: Effort tiers the server states; None is unknown, () is none stated.
    efforts: tuple[str, ...] | None = None
    default_effort: str | None = None
    context_length: int | None = None
    loaded: bool | None = None
    model_format: str | None = None
    quantization: str | None = None
    #: Digest of a build the server stated and the vocabulary rejects; None when none.
    rejected_quantization_digest: str | None = None
    #: The build comes only from a `/props` folder name, which states nothing itself.
    quantization_from_folder: bool = False
    training_context_length: int | None = None
    parameter_count: int | None = None
    size_bytes: int | None = None
    parallel_slots: int | None = None
    speculative_decoding: bool | None = None
    #: Studio's active model only: the settings its load reported, as they stand.
    load_settings: LoadSettingValues | None = None
    server_build: str | None = None
    llama_cpp_enriched: bool = False
    #: The model's copied facts passed the byte budget and were cleared.
    copied_over_budget: bool = False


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
    return tuple(models[:MAX_ENDPOINT_MODELS])


def _within_copy_budget(model: ProbedModel) -> ProbedModel:
    """*model*, with the facts a route copies cleared when over budget (no tiers is
    `()`); `quantization`, a reviewed GGUF name, is never counted or cleared."""
    if not over_copied_budget(
        model.load_settings,
        model.reasoning_style,
        model.efforts,
        model.default_effort,
    ):
        return model
    return replace(
        model,
        load_settings=None,
        reasoning_style=None,
        efforts=(),
        default_effort=None,
        copied_over_budget=True,
    )


def _clean_id(value: object) -> str | None:
    if not isinstance(value, str) or not value or not value.isascii():
        return None
    return value if len(value) <= MODEL_ID_MAX_BYTES else None  # ASCII: bytes = chars


def _positive_int(value: object, *, maximum: int) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and 0 < value <= maximum:
        return value
    return None


def _display_name(value: object, model_id: str) -> str:
    value = short_ascii(value)
    if value is None or "/" in value or "\\" in value:
        return model_id
    if value.lower().endswith((".gguf", ".safetensors", ".bin")):
        return model_id
    return value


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
        parsed = ProbedModel(
            model_id=model_id,
            display_name=_display_name(item.get("display_name"), model_id),
            supports_tools=_flag(capabilities.get("trained_for_tool_use")),
            supports_vision=_flag(capabilities.get("vision")),
            supports_reasoning=(
                bool(reasoning.get("allowed_options"))
                if isinstance(reasoning, dict)
                else None
            ),
            context_length=_positive_int(
                item.get("max_context_length"), maximum=_PG_INTEGER_MAX
            ),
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
    """OpenAI-compatible models, including optional llama.cpp metadata."""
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
        meta = item.get("meta")
        meta = meta if isinstance(meta, dict) else {}
        details = item.get("details")
        details = details if isinstance(details, dict) else {}
        ftype = short_ascii(meta.get("ftype"))
        # Review (PR 2994 pre-push), shown invalid: llama.cpp's "Q4_K - Medium" style is
        # read as Q4_K; mapping the size suffix would re-label every stored Q4_K build
        # and alias and void their certificates, a separate change.
        quantization, rejected = stated_quantization(
            ftype.split(" - ", 1)[0] if ftype else meta.get("ftype")
        )
        if rejected is not None and ftype:
            # The whole text is what the server stated, so a changed suffix shows.
            rejected = stated_quantization(meta.get("ftype"))[1]
        if quantization is None:
            quantization, quant_rejected = stated_quantization(item.get("quant"))
            rejected = None if quantization else joined_digest(rejected, quant_rejected)
        models.append(
            ProbedModel(
                model_id=model_id,
                display_name=_display_name(
                    item.get("name") or item.get("display_name"), model_id
                ),
                context_length=_positive_int(
                    meta.get("n_ctx"), maximum=_PG_INTEGER_MAX
                ),
                loaded=_flag(item.get("loaded")),
                model_format=short_ascii(details.get("format"), lower=True),
                quantization=quantization,
                rejected_quantization_digest=rejected,
                training_context_length=_positive_int(
                    meta.get("n_ctx_train"), maximum=_PG_INTEGER_MAX
                ),
                parameter_count=_positive_int(
                    meta.get("n_params"), maximum=_JSON_SAFE_INTEGER_MAX
                ),
                size_bytes=_positive_int(
                    meta.get("size"), maximum=_JSON_SAFE_INTEGER_MAX
                ),
            )
        )
    return _model_ids_unique(models)


def _enrich_llama_cpp(
    models: tuple[ProbedModel, ...], body: bytes
) -> tuple[ProbedModel, ...]:
    """Add safe build facts from llama.cpp ``/props`` without retaining paths."""
    payload = _json(body)
    if not isinstance(payload, dict):
        return models
    alias = _clean_id(payload.get("model_alias"))
    model_path = payload.get("model_path")
    if alias is None:
        return models
    normalized = model_path.replace("\\", "/") if isinstance(model_path, str) else ""
    parts = [part for part in normalized.split("/") if part]
    filename = parts[-1] if parts else ""
    quantization = parse_quantization(parts[-2]) if len(parts) >= 2 else None
    model_format = filename.rsplit(".", 1)[-1].lower() if "." in filename else None
    model_format = short_ascii(model_format, lower=True)
    modalities = payload.get("modalities")
    modalities = modalities if isinstance(modalities, dict) else {}
    template_caps = payload.get("chat_template_caps")
    template_caps = template_caps if isinstance(template_caps, dict) else {}
    enriched: list[ProbedModel] = []
    for model in models:
        if model.model_id != alias:
            enriched.append(model)
            continue
        # The folder name is a heuristic; the server's own rejected statement wins.
        folder_build = None if model.rejected_quantization_digest else quantization
        enriched.append(
            replace(
                model,
                model_format=model.model_format or model_format,
                quantization=folder_build or model.quantization,
                quantization_from_folder=folder_build is not None
                and model.quantization is None,
                supports_vision=_flag(modalities.get("vision")),
                supports_tools=_flag(template_caps.get("supports_tools")),
                supports_reasoning=_flag(
                    template_caps.get("supports_reasoning_effort")
                ),
                loaded=True,
                parallel_slots=_positive_int(
                    payload.get("total_slots"), maximum=_PG_INTEGER_MAX
                ),
                server_build=short_ascii(payload.get("build_info")),
                llama_cpp_enriched=True,
            )
        )
    return tuple(enriched)


def _enrich_llama_slots(
    models: tuple[ProbedModel, ...], body: bytes
) -> tuple[ProbedModel, ...]:
    payload = _json(body)
    if not isinstance(payload, list) or not payload:
        return models
    flags = [item.get("speculative") for item in payload if isinstance(item, dict)]
    speculative = (
        any(flags) if flags and all(isinstance(flag, bool) for flag in flags) else None
    )
    return tuple(
        replace(model, speculative_decoding=speculative)
        if model.llama_cpp_enriched
        else model
        for model in models
    )


def _flag(value: object) -> bool | None:
    return value if isinstance(value, bool) else None


def _efforts(value: object) -> tuple[str, ...] | None:
    if not isinstance(value, list):
        return None
    levels = (short_ascii(item, lower=True) for item in value)
    return tuple(dict.fromkeys(level for level in levels if level))


def parse_unsloth_studio_models(body: bytes) -> tuple[ProbedModel, ...]:
    """Studio's ``/v1/models``: OpenAI shape plus a ``task`` on speech models."""
    payload = _json(body)
    items = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        raise _Failure(CatalogUnavailableReason.INVALID_RESPONSE)
    speech = {
        _clean_id(item.get("id"))
        for item in items
        if isinstance(item, dict)
        and isinstance(item.get("task"), str)
        and item["task"] != "text-generation"
    }
    return tuple(
        model for model in parse_openai_models(body) if model.model_id not in speech
    )


def _detect_unsloth_status(body: bytes) -> tuple[ProbedModel, ...]:
    """Unsloth Studio's ``/v1/status`` (fixture recorded 2026-09-15)."""
    payload = _json(body)
    if not isinstance(payload, dict) or "llama_cpp_installed_tag" not in payload:
        raise _Failure(CatalogUnavailableReason.INVALID_RESPONSE)
    return ()


def _enrich_unsloth_status(
    models: tuple[ProbedModel, ...], body: bytes
) -> tuple[ProbedModel, ...]:
    """Loaded-model facts from Studio's ``/v1/status``; other rows are untouched."""
    payload = _json(body)
    if not isinstance(payload, dict):
        return models
    active = _clean_id(payload.get("model_identifier")) or _clean_id(
        payload.get("active_model")
    )
    if active is None:
        return models
    build = payload.get("llama_cpp_installed_tag") if payload.get("is_gguf") else None
    variant, rejected = stated_quantization(payload.get("gguf_variant"))
    enriched: list[ProbedModel] = []
    for model in models:
        if model.model_id != active:
            enriched.append(model)
            continue
        enriched.append(
            replace(
                model,
                loaded=True,
                quantization=variant or (None if rejected else model.quantization),
                rejected_quantization_digest=rejected
                or (None if variant else model.rejected_quantization_digest),
                context_length=_positive_int(
                    payload.get("context_length"), maximum=_PG_INTEGER_MAX
                )
                or model.context_length,
                training_context_length=_positive_int(
                    payload.get("native_context_length"), maximum=_PG_INTEGER_MAX
                )
                or model.training_context_length,
                supports_tools=_flag(payload.get("supports_tools")),
                supports_reasoning=_flag(payload.get("supports_reasoning")),
                reasoning_style=short_ascii(payload.get("reasoning_style")),
                reasoning_always_on=_flag(payload.get("reasoning_always_on")),
                efforts=_efforts(payload.get("reasoning_effort_levels")),
                parallel_slots=_positive_int(
                    payload.get("parallel_slots"), maximum=_PG_INTEGER_MAX
                ),
                speculative_decoding=isinstance(payload.get("speculative_type"), str),
                load_settings=reported_load_settings(payload, within_budget=False),
                server_build=short_ascii(build),
            )
        )
    return tuple(enriched)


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
    KindProbe(
        ServerKind.UNSLOTH_STUDIO,
        "/v1/status",
        "/v1/models",
        parse_unsloth_studio_models,
    ),
    KindProbe(ServerKind.VLLM, "/version", "/v1/models", parse_openai_models),
    KindProbe(
        ServerKind.LITELLM, "/health/liveliness", "/v1/models", parse_openai_models
    ),
    KindProbe(
        ServerKind.OPENAI_COMPATIBLE, "/v1/models", "/v1/models", parse_openai_models
    ),
)

_DETECTORS: dict[str, Parser] = {
    "/v1/status": _detect_unsloth_status,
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
            kind = probe.kind
            if kind is ServerKind.UNSLOTH_STUDIO:
                models = _enrich_unsloth_status(models, detected.body)
            if (
                kind
                in {
                    ServerKind.OPENAI_COMPATIBLE,
                    ServerKind.VLLM,
                }
                and models
            ):
                try:
                    props = await call("GET", "/props")
                    if props.status_code == 200:
                        models = _enrich_llama_cpp(models, props.body)
                        if any(model.llama_cpp_enriched for model in models):
                            # ``/props`` is llama-server's own route; the
                            # generic floor was hiding the real runtime.
                            kind = ServerKind.LLAMACPP
                            slots = await call("GET", "/slots")
                            if slots.status_code == 200:
                                models = _enrich_llama_slots(models, slots.body)
                except (httpx.HTTPError, _Failure):
                    pass
            dialect = await call("POST", "/v1/messages", {})
            anthropic = dialect.status_code in (400, 422)
            return ProbeResult(
                kind, tuple(_within_copy_budget(model) for model in models), anthropic
            )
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
