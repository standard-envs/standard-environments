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


async def test_wait_wakes_pages_and_releases_after_trials_finish(monkeypatch) -> None:
    """An occupied server is held until released, waking its pages at both changes."""
    from unittest.mock import AsyncMock, MagicMock, call
    from uuid import uuid4

    from ge_api.services import studio_control as control

    factory = MagicMock()
    factory.return_value.__aenter__ = AsyncMock(return_value=object())
    factory.return_value.__aexit__ = AsyncMock(return_value=False)
    from ge_api.services.worker_wakes import LIVE_CHANNEL, WorkerWakes

    wakes = WorkerWakes()
    wakes.resync()
    monkeypatch.setattr(control, "worker_wakes", wakes)
    endpoint_id = uuid4()
    busy = AsyncMock(side_effect=[True, False])

    async def read(session, endpoint):
        """Publish the release during the first snapshot."""
        result = await busy(session, endpoint)
        if result:
            wakes.receive(None, 0, LIVE_CHANNEL, f"studio-in-use:{endpoint_id}")
        return result

    monkeypatch.setattr(control, "_endpoint_in_use", read)
    woken_after = []
    wake = AsyncMock(side_effect=lambda *_: woken_after.append(busy.await_count))
    monkeypatch.setattr(control, "_wake_endpoint_pages", wake)
    await control._wait_for_endpoint(factory, endpoint_id)
    assert busy.await_count == 2
    assert wake.await_args_list == [call(factory, endpoint_id)] * 2
    assert woken_after == [1, 2]


async def test_wait_times_out_without_loading(monkeypatch) -> None:
    """A full wait budget returns a retryable settings error."""
    from unittest.mock import AsyncMock, MagicMock
    from uuid import uuid4

    from ge_api.services import studio_control as control

    factory = MagicMock()
    factory.return_value.__aenter__ = AsyncMock(return_value=object())
    factory.return_value.__aexit__ = AsyncMock(return_value=False)
    from ge_api.services.worker_wakes import WorkerWakes

    wakes = WorkerWakes()
    wakes.resync()
    monkeypatch.setattr(control, "worker_wakes", wakes)
    monkeypatch.setattr(control, "_endpoint_in_use", AsyncMock(return_value=True))
    monkeypatch.setattr(control, "_SETTINGS_WAIT_SECONDS", 0)
    with pytest.raises(StudioControlError, match="still serving running trials"):
        await control._wait_for_endpoint(factory, uuid4())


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


@pytest.mark.parametrize(
    "field", ["gguf_variant", "cache_type_kv", "speculative_type", "gpu_memory_mode"]
)
def test_a_reported_text_setting_past_the_old_bound_loads_without_a_422(
    field: str,
) -> None:
    """No undated cap (Code rule 12): a 201-character value the server reported is
    saved and prefilled, so the load request must accept it back."""
    from ge_api.schemas import StudioLoadRequest

    request = StudioLoadRequest.model_validate(
        {"context_length": 128000, "lanes": 1, field: "v" * 201}
    )
    assert getattr(request, field) == "v" * 201
