"""Unsloth Studio load/unload/progress client over a fake transport (studio-load)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from ge_core.adapters.self_hosted_probe import HttpResponse, ProbeTarget
from ge_core.adapters.studio_control import (
    StudioControlError,
    StudioLoadOptions,
    load_model,
    load_progress,
    status,
    unload_model,
)

FIXTURES = Path(__file__).parent / "fixtures" / "studio_control"


def _fixture(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def _fixture_json(name: str) -> dict[str, Any]:
    return json.loads(_fixture(name))


class FakeTransport:
    def __init__(self, status_code: int, body: bytes) -> None:
        self.status_code = status_code
        self.body = body
        self.calls: list[tuple[str, str, dict[str, Any] | None]] = []

    async def request(
        self,
        method: str,
        url: str,
        *,
        headers,
        resolved_ip: str,
        server_hostname: str,
        json_body: dict[str, Any] | None = None,
    ) -> HttpResponse:
        self.calls.append((method, url, dict(json_body) if json_body else json_body))
        return HttpResponse(self.status_code, self.body)


TARGET = ProbeTarget(
    base_url="http://10.0.0.9:8888", resolved_ip="10.0.0.9", api_key="k"
)


async def test_to_request_never_sends_zero_max_seq_length_and_maps_lanes() -> None:
    options = StudioLoadOptions(context_length=65536, lanes=4)
    body = options.to_request("unsloth/Qwen3.8-Flash-Next-GGUF", "req-1")
    assert body == {
        "model_path": "unsloth/Qwen3.8-Flash-Next-GGUF",
        "max_seq_length": 65536,
        "n_parallel": 4,
        "force_cancel_active": False,
        "load_request_id": "req-1",
        # Always sent: left out, Studio keeps the previous load's arguments.
        "llama_extra_args": [],
    }
    assert body["max_seq_length"] != 0


async def test_to_request_includes_optional_fields_when_set() -> None:
    options = StudioLoadOptions(
        context_length=32768,
        lanes=2,
        gguf_variant="UD-IQ1_M",
        settings={
            "cache_type_kv": "q8_0",
            "speculative_type": "auto",
            "gpu_memory_mode": "auto",
            "llama_extra_args": ("--top-k", "20"),
        },
    )
    body = options.to_request("unsloth/Qwen3.5-4B-GGUF", "req-2")
    assert body["gguf_variant"] == "UD-IQ1_M"
    assert body["cache_type_kv"] == "q8_0"
    assert body["speculative_type"] == "auto"
    assert body["gpu_memory_mode"] == "auto"
    assert body["llama_extra_args"] == ["--top-k", "20"]


async def test_to_request_rejects_nonpositive_context_length() -> None:
    with pytest.raises(ValueError, match="context_length"):
        StudioLoadOptions(context_length=0, lanes=1).to_request("m", "r")


async def test_to_request_rejects_out_of_range_lanes() -> None:
    with pytest.raises(ValueError, match="lanes"):
        StudioLoadOptions(context_length=4096, lanes=65).to_request("m", "r")


async def test_load_model_parses_the_recorded_flashnext_response() -> None:
    transport = FakeTransport(200, _fixture("v1_load_response_flashnext_64k.json"))
    options = StudioLoadOptions(context_length=65536, lanes=4)
    result = await load_model(
        transport, TARGET, options, "unsloth/Qwen3.8-Flash-Next-GGUF", "req-1"
    )
    assert result.active_model == "unsloth/Qwen3.8-Flash-Next-GGUF"
    assert result.display_name == "Qwen3.8-Flash-Next-GGUF (UD-IQ1_M)"
    assert result.context_length == 65536
    assert result.native_context_length == 262144
    assert result.parallel_slots == 4
    method, url, body = transport.calls[0]
    assert method == "POST"
    assert url == "http://10.0.0.9:8888/v1/load"
    assert body["max_seq_length"] == 65536
    assert body["n_parallel"] == 4


async def test_load_model_parses_the_recorded_qwen4b_response() -> None:
    transport = FakeTransport(200, _fixture("v1_load_response_qwen4b_32k.json"))
    options = StudioLoadOptions(context_length=32768, lanes=4)
    result = await load_model(
        transport, TARGET, options, "unsloth/Qwen3.5-4B-GGUF", "req-2"
    )
    assert result.active_model == "unsloth/Qwen3.5-4B-GGUF"
    assert result.context_length == 32768
    assert result.native_context_length == 262144
    assert result.parallel_slots == 4


async def test_load_progress_parses_idle() -> None:
    transport = FakeTransport(200, _fixture("v1_load_progress_idle.json"))
    progress = await load_progress(transport, TARGET)
    assert progress.phase is None
    assert progress.bytes_loaded == 0
    assert progress.bytes_total == 0
    assert progress.fraction == 0.0


async def test_load_progress_parses_in_flight() -> None:
    body = json.dumps(
        {"phase": "mmap", "bytes_loaded": 512, "bytes_total": 1024, "fraction": 0.5}
    ).encode()
    transport = FakeTransport(200, body)
    progress = await load_progress(transport, TARGET)
    assert progress.phase == "mmap"
    assert progress.bytes_loaded == 512
    assert progress.bytes_total == 1024
    assert progress.fraction == 0.5


async def test_load_progress_never_returns_the_key_it_was_sent() -> None:
    """A Studio that echoes the bearer key as its phase gets the key scrubbed out."""
    key = "sk-studio-Zq81Lm40Pd7Xw2Rt"
    target = ProbeTarget(
        base_url="http://10.0.0.9:8888", resolved_ip="10.0.0.9", api_key=key
    )
    body = json.dumps(
        {"phase": f"mmap {key}", "bytes_loaded": 1, "bytes_total": 2, "fraction": 0.5}
    ).encode()
    progress = await load_progress(FakeTransport(200, body), target)
    assert progress.phase is not None
    assert key not in progress.phase
    assert progress.phase.startswith("mmap ")


async def test_unload_model_sends_model_path() -> None:
    transport = FakeTransport(
        200, json.dumps({"status": "unloaded", "model": "m"}).encode()
    )
    await unload_model(transport, TARGET, "unsloth/Qwen3.8-Flash-Next-GGUF")
    method, url, body = transport.calls[0]
    assert method == "POST"
    assert url == "http://10.0.0.9:8888/v1/unload"
    assert body == {
        "model_path": "unsloth/Qwen3.8-Flash-Next-GGUF",
        "force_cancel_active": False,
    }


async def test_unload_missing_model_path_raises_studio_control_error() -> None:
    transport = FakeTransport(400, _fixture("v1_unload_400_missing_model_path.json"))
    with pytest.raises(StudioControlError) as exc_info:
        await unload_model(transport, TARGET, "m")
    assert exc_info.value.status_code == 400
    assert "model_path" in exc_info.value.message


async def test_load_model_error_envelope_raises_studio_control_error() -> None:
    payload = {
        "error": {
            "message": "context length exceeds native window",
            "type": "invalid_request_error",
            "param": "max_seq_length",
            "code": None,
        }
    }
    transport = FakeTransport(422, json.dumps(payload).encode())
    options = StudioLoadOptions(context_length=999999, lanes=1)
    with pytest.raises(StudioControlError) as exc_info:
        await load_model(transport, TARGET, options, "m", "r")
    assert exc_info.value.status_code == 422
    assert exc_info.value.message == "context length exceeds native window"


async def test_oversize_body_is_refused() -> None:
    oversized = b'{"padding": "' + b"a" * (2 * 1024 * 1024 + 1) + b'"}'
    transport = FakeTransport(200, oversized)
    with pytest.raises(StudioControlError) as exc_info:
        await load_progress(transport, TARGET)
    assert "size limit" in exc_info.value.message


async def test_status_parses_loaded_model() -> None:
    payload = {
        "model_identifier": "unsloth/Qwen3.8-Flash-Next-GGUF",
        "context_length": 65536,
        "native_context_length": 262144,
        "parallel_slots": 4,
    }
    transport = FakeTransport(200, json.dumps(payload).encode())
    result = await status(transport, TARGET)
    assert result.active_model == "unsloth/Qwen3.8-Flash-Next-GGUF"
    assert result.context_length == 65536
    assert result.native_context_length == 262144
    assert result.parallel_slots == 4
    assert result.load_settings == {}


async def test_status_reads_a_fact_no_database_integer_holds_as_unknown() -> None:
    """Context and lanes are stored as 32-bit integers, so a larger report is
    unknown, as the catalog probe reads it; a byte count is not capped."""
    payload = {
        "model_identifier": "unsloth/Qwen3.8-Flash-Next-GGUF",
        "context_length": 2**31,
        "native_context_length": 2**40,
        "parallel_slots": 2**31,
    }
    transport = FakeTransport(200, json.dumps(payload).encode())
    result = await status(transport, TARGET)
    assert (result.context_length, result.native_context_length) == (None, None)
    assert result.parallel_slots is None
    edge = {**payload, "context_length": 2**31 - 1}
    transport = FakeTransport(200, json.dumps(edge).encode())
    assert (await status(transport, TARGET)).context_length == 2**31 - 1


async def test_status_reports_the_active_models_load_settings() -> None:
    """A live status read carries the active model's reported load settings."""
    transport = FakeTransport(200, _fixture("v1_status_loaded_extra_args.json"))
    result = await status(transport, TARGET)
    assert result.active_model == "unsloth/NVIDIA-Nemotron-3.5-Lightning-30B-A3B-GGUF"
    assert result.load_settings == {
        "speculative_type": "auto",
        "gpu_memory_mode": "auto",
        "llama_extra_args": ("--top-k", "1"),
    }


async def test_status_with_no_active_model_reports_no_load_settings() -> None:
    """With no model loaded the live status has no load settings to report."""
    transport = FakeTransport(200, _fixture("v1_status_idle.json"))
    result = await status(transport, TARGET)
    assert result.active_model is None
    assert result.load_settings is None
