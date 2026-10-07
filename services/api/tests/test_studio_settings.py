"""Requested Studio settings must match the server before they are applied."""

import pytest

from ge_api.services.studio_control import verify_loaded_settings
from ge_core.adapters.studio_control import (
    StudioControlError,
    StudioLoadOptions,
    StudioStatus,
)


@pytest.mark.parametrize("context", [4096, None])
def test_requested_context_cannot_be_silently_replaced(context: int | None) -> None:
    """A missing or smaller observed window refuses the load."""
    with pytest.raises(StudioControlError, match="128000"):
        verify_loaded_settings(
            "muse",
            StudioLoadOptions(128000, 1, "Q4_K_M"),
            StudioStatus("muse", context, 131072, 1, "Q4_K_M"),
        )


@pytest.mark.parametrize(
    "model,variant,lanes",
    [("other", "Q4_K_M", 1), ("muse", "Q8_0", 1), ("muse", "Q4_K_M", 2)],
)
def test_verification_covers_model_build_and_lanes(
    model: str, variant: str, lanes: int
) -> None:
    """An unrelated successful load cannot satisfy the requested configuration."""
    with pytest.raises(StudioControlError):
        verify_loaded_settings(
            "muse",
            StudioLoadOptions(128000, 1, "Q4_K_M"),
            StudioStatus(model, 128000, 131072, lanes, variant),
        )


def test_matching_settings_are_verified() -> None:
    """The actual 128k MUSE configuration can proceed."""
    verify_loaded_settings(
        "muse",
        StudioLoadOptions(128000, 1, "Q4_K_M"),
        StudioStatus("muse", 128000, 131072, 1, "Q4_K_M"),
    )


async def test_wait_reports_phase_and_releases_after_trials_finish(monkeypatch) -> None:
    """An occupied server is held until running trials release it."""
    from datetime import UTC, datetime
    from unittest.mock import AsyncMock, MagicMock
    from uuid import uuid4

    from ge_api.services import studio_control as control

    factory = MagicMock()
    factory.return_value.__aenter__ = AsyncMock(return_value=object())
    factory.return_value.__aexit__ = AsyncMock(return_value=False)
    busy = AsyncMock(side_effect=[True, False])
    monkeypatch.setattr(control, "_endpoint_in_use", busy)
    monkeypatch.setattr(control, "_SETTINGS_POLL_SECONDS", 0)
    job = control.StudioLoadJob("req", "alias", datetime.now(UTC))
    await control._wait_for_endpoint(factory, uuid4(), job)
    assert busy.await_count == 2
    assert job.phase is None


async def test_wait_times_out_without_loading(monkeypatch) -> None:
    """A full wait budget returns a retryable settings error."""
    from datetime import UTC, datetime
    from unittest.mock import AsyncMock, MagicMock
    from uuid import uuid4

    from ge_api.services import studio_control as control

    factory = MagicMock()
    factory.return_value.__aenter__ = AsyncMock(return_value=object())
    factory.return_value.__aexit__ = AsyncMock(return_value=False)
    monkeypatch.setattr(control, "_endpoint_in_use", AsyncMock(return_value=True))
    monkeypatch.setattr(control, "_SETTINGS_WAIT_SECONDS", 0)
    job = control.StudioLoadJob("req", "alias", datetime.now(UTC))
    with pytest.raises(StudioControlError, match="still serving running trials"):
        await control._wait_for_endpoint(factory, uuid4(), job)


@pytest.mark.parametrize(
    "field", ["gguf_variant", "cache_type_kv", "speculative_type", "gpu_memory_mode"]
)
def test_load_setting_strings_are_bounded(field: str) -> None:
    """Every persisted freeform setting rejects oversized input."""
    from pydantic import ValidationError

    from ge_api.schemas import StudioLoadRequest

    with pytest.raises(ValidationError, match="200"):
        StudioLoadRequest.model_validate(
            {"context_length": 128000, "lanes": 1, field: "x" * 201}
        )


def test_total_persisted_load_settings_are_bounded() -> None:
    """Bound serialized JSON even when each Unicode argument fits its field cap."""
    from pydantic import ValidationError

    from ge_api.schemas import StudioLoadRequest

    with pytest.raises(ValidationError, match="32768"):
        StudioLoadRequest(
            context_length=128000, lanes=1, llama_extra_args=["😀" * 200] * 32
        )


def test_full_ascii_load_settings_remain_supported() -> None:
    """All supported argument slots can still contain ordinary 200-character flags."""
    from ge_api.schemas import StudioLoadRequest

    request = StudioLoadRequest(
        context_length=128000,
        lanes=1,
        gguf_variant="Q4_K_M",
        cache_type_kv="q8_0",
        llama_extra_args=["x" * 200] * 32,
    )
    assert len(request.llama_extra_args) == 32


@pytest.mark.parametrize("reported", [{"cache_type_kv": "f16"}, {}])
def test_a_requested_optional_setting_studio_did_not_apply_refuses(
    reported: dict,
) -> None:
    """A KV cache type Studio changed or ignored is not the configuration saved."""
    with pytest.raises(StudioControlError, match="KV cache type: requested q8_0"):
        verify_loaded_settings(
            "muse",
            StudioLoadOptions(128000, 1, "Q4_K_M", {"cache_type_kv": "q8_0"}),
            StudioStatus("muse", 128000, 131072, 1, "Q4_K_M", reported),
        )


def test_differing_extra_arguments_refuse_without_echoing_them() -> None:
    """Argument lists are compared whole, and their text never enters the error."""
    with pytest.raises(StudioControlError, match="Extra arguments") as caught:
        verify_loaded_settings(
            "muse",
            StudioLoadOptions(
                128000, 1, None, {"llama_extra_args": ("--api-key", "k1")}
            ),
            StudioStatus(
                "muse",
                128000,
                131072,
                1,
                None,
                {"llama_extra_args": ("--api-key", "k2")},
            ),
        )
    assert "k1" not in caught.value.message and "k2" not in caught.value.message


def test_applied_optional_settings_and_unusable_reports_verify() -> None:
    """Matching settings pass, and so does a status with no usable settings report."""
    options = StudioLoadOptions(
        128000, 1, None, {"cache_type_kv": "q8_0", "llama_extra_args": ("--mlock",)}
    )
    for reported in ({"cache_type_kv": "q8_0", "llama_extra_args": ("--mlock",)}, None):
        verify_loaded_settings(
            "muse", options, StudioStatus("muse", 128000, 131072, 1, None, reported)
        )


@pytest.mark.parametrize(
    "field,value",
    [
        ("gguf_variant", "Q4\x00"),
        ("cache_type_kv", "\x00"),
        ("speculative_type", "a\x00b"),
        ("gpu_memory_mode", "\x00"),
        ("llama_extra_args", ["--mlock", "--x\x00"]),
    ],
)
def test_load_settings_reject_nul_before_they_are_stored(field: str, value) -> None:
    """Postgres cannot store NUL, so the request refuses it as a validation error."""
    from pydantic import ValidationError

    from ge_api.schemas import StudioLoadRequest

    with pytest.raises(ValidationError, match="NUL"):
        StudioLoadRequest.model_validate(
            {"context_length": 128000, "lanes": 1, field: value}
        )
