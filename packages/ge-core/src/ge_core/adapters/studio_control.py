"""Unsloth Studio load/unload/progress client over ``EndpointTransport``.

``POST /v1/load`` blocks server-side until the model is resident, so a caller
must run ``load_model`` in a background task and poll ``load_progress``.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from ge_cli_core.scrubber import scrub
from ge_core.adapters.self_hosted_probe import (
    _PG_INTEGER_MAX,
    EndpointTransport,
    ProbeTarget,
)
from ge_core.models.load_settings import (
    LoadSettingValues,
    load_request_fields,
    reported_load_settings,
)

__all__ = [
    "STUDIO_LOAD_TIMEOUT_SECONDS",
    "StudioControlError",
    "StudioLoadOptions",
    "StudioLoadProgress",
    "StudioLoadResult",
    "StudioStatus",
    "load_model",
    "load_progress",
    "status",
    "unload_model",
]

#: Matches the probe's bound (self_hosted_probe.py); headless review (2026-11-28): the
#: server is user-run, so an unbounded read fills the API process's memory.
_MAX_BODY = 2 * 1024 * 1024

#: A recorded 64k-context load took minutes; the probe's 10s default is for
#: cheap status calls, not a blocking load or teardown.
STUDIO_LOAD_TIMEOUT_SECONDS = 600.0


class StudioControlError(Exception):
    """A Studio route answered outside 2xx; ``message`` is user-facing."""

    def __init__(self, status_code: int, message: str) -> None:
        self.status_code = status_code
        self.message = message
        super().__init__(f"{status_code}: {message}")


@dataclass(frozen=True)
class StudioLoadOptions:
    """The ``LoadRequest`` fields the platform surfaces to callers."""

    context_length: int
    lanes: int
    gguf_variant: str | None = None
    #: The optional settings, by `LOAD_SETTINGS` name.
    settings: Mapping[str, str | tuple[str, ...]] = field(default_factory=dict)

    def to_request(self, model_id: str, load_request_id: str) -> dict[str, Any]:
        """Build the ``POST /v1/load`` body; ``max_seq_length`` is never 0."""
        if self.context_length <= 0:
            raise ValueError("context_length must be greater than zero")
        if not 1 <= self.lanes <= 64:
            raise ValueError("lanes must be between 1 and 64")
        body: dict[str, Any] = {
            "model_path": model_id,
            "max_seq_length": self.context_length,
            "n_parallel": self.lanes,
            "force_cancel_active": False,
            "load_request_id": load_request_id,
        }
        if self.gguf_variant is not None:
            body["gguf_variant"] = self.gguf_variant
        return body | load_request_fields(self.settings)


@dataclass(frozen=True)
class StudioLoadResult:
    active_model: str
    display_name: str | None
    context_length: int | None
    native_context_length: int | None
    parallel_slots: int | None
    gguf_variant: str | None


@dataclass(frozen=True)
class StudioLoadProgress:
    phase: str | None
    bytes_loaded: int
    bytes_total: int
    fraction: float


@dataclass(frozen=True)
class StudioStatus:
    active_model: str | None
    context_length: int | None
    native_context_length: int | None
    parallel_slots: int | None
    #: The active model's GGUF build as Studio sent it, unread, so a truthy non-string
    #: is a stated build the vocabulary rejects and a falsey one none, as in the probe.
    gguf_variant: object = None
    #: The active model's load settings; None with no model or an unusable report.
    load_settings: LoadSettingValues | None = None


def _parse_body(body: bytes, status_code: int) -> Any:
    if len(body) > _MAX_BODY:
        raise StudioControlError(status_code, "Studio response exceeded the size limit")
    try:
        return json.loads(body)
    except (ValueError, UnicodeDecodeError) as exc:
        raise StudioControlError(
            status_code, "Studio returned an unparseable response"
        ) from exc


def _error_message(payload: Any, status_code: int) -> str:
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, dict) and isinstance(error.get("message"), str):
            return error["message"]
    return f"Studio request failed with status {status_code}"


def _positive_int(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def _stored_int(value: object) -> int | None:
    """A reported fact the database keeps as a 32-bit integer; larger is unknown."""
    number = _positive_int(value)
    return number if number is not None and number <= _PG_INTEGER_MAX else None


def _clean_str(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _fraction(value: object) -> float:
    if isinstance(value, bool):
        return 0.0
    if isinstance(value, (int, float)):
        return max(0.0, min(1.0, float(value)))
    return 0.0


async def _call(
    transport: EndpointTransport,
    target: ProbeTarget,
    method: str,
    path: str,
    json_body: dict[str, Any] | None = None,
) -> Any:
    response = await transport.request(
        method,
        f"{target.base_url}{path}",
        headers=target.headers(),
        resolved_ip=target.resolved_ip,
        server_hostname=target.server_hostname,
        json_body=json_body,
    )
    payload = _parse_body(response.body, response.status_code)
    if response.status_code < 200 or response.status_code >= 300:
        raise StudioControlError(
            response.status_code, _error_message(payload, response.status_code)
        )
    return payload


async def load_model(
    transport: EndpointTransport,
    target: ProbeTarget,
    options: StudioLoadOptions,
    model_id: str,
    load_request_id: str,
) -> StudioLoadResult:
    """``POST /v1/load``. Blocks on the server until the model is resident."""
    payload = await _call(
        transport,
        target,
        "POST",
        "/v1/load",
        options.to_request(model_id, load_request_id),
    )
    if not isinstance(payload, dict):
        raise StudioControlError(502, "Studio load response was not an object")
    active = _clean_str(payload.get("model")) or model_id
    return StudioLoadResult(
        active_model=active,
        display_name=_clean_str(payload.get("display_name")),
        context_length=_stored_int(payload.get("context_length")),
        native_context_length=_stored_int(payload.get("native_context_length")),
        parallel_slots=_stored_int(payload.get("parallel_slots")),
        gguf_variant=_clean_str(payload.get("gguf_variant")),
    )


async def unload_model(
    transport: EndpointTransport, target: ProbeTarget, model_id: str
) -> None:
    """``POST /v1/unload``."""
    await _call(
        transport,
        target,
        "POST",
        "/v1/unload",
        {"model_path": model_id, "force_cancel_active": False},
    )


async def load_progress(
    transport: EndpointTransport, target: ProbeTarget
) -> StudioLoadProgress:
    """``GET /v1/load-progress``."""
    payload = await _call(transport, target, "GET", "/v1/load-progress")
    if not isinstance(payload, dict):
        raise StudioControlError(502, "Studio progress response was not an object")
    phase = _clean_str(payload.get("phase"))
    return StudioLoadProgress(
        # The phase is stored and shown, and the endpoint may echo the key it was sent.
        phase=scrub(phase, (target.api_key,) if target.api_key else ())
        if phase
        else phase,
        bytes_loaded=_positive_int(payload.get("bytes_loaded")) or 0,
        bytes_total=_positive_int(payload.get("bytes_total")) or 0,
        fraction=_fraction(payload.get("fraction")),
    )


async def status(transport: EndpointTransport, target: ProbeTarget) -> StudioStatus:
    """``GET /v1/status``."""
    payload = await _call(transport, target, "GET", "/v1/status")
    if not isinstance(payload, dict):
        raise StudioControlError(502, "Studio status response was not an object")
    active = _clean_str(payload.get("model_identifier")) or _clean_str(
        payload.get("active_model")
    )
    return StudioStatus(
        active_model=active,
        context_length=_stored_int(payload.get("context_length")),
        native_context_length=_stored_int(payload.get("native_context_length")),
        parallel_slots=_stored_int(payload.get("parallel_slots")),
        gguf_variant=payload.get("gguf_variant"),
        load_settings=reported_load_settings(payload) if active else None,
    )
