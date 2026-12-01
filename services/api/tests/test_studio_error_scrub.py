"""STA-85: a Studio error that repeats what a request sent is scrubbed on every route,
as `begin_load` already does. Mocked, no database."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from ge_api.services import studio_control as control
from ge_core.adapters.studio_control import StudioControlError, StudioLoadOptions

_KEY = "sk-studio-scrub-" + "aB2cD3eF4" * 4
_TOKEN = "hf_" + "Qw7Er8Ty9Ui0Op1As2Df3Gh4Jk"
_MODEL = "test/scrub-model"
#: A model's saved load request, as `StudioLoadRequest.model_dump` stores it.
_SAVED = {
    "context_length": 8192,
    "lanes": 1,
    "gguf_variant": None,
    "cache_type_kv": None,
    "speculative_type": None,
    "gpu_memory_mode": None,
    "llama_extra_args": ["--hf-token", _TOKEN],
}


@pytest.fixture
def studio(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """A Studio endpoint whose key is `_KEY`, with no load in flight."""
    model = SimpleNamespace(model_id=_MODEL, requested_load_options=None)
    monkeypatch.setattr(control, "_guard_studio", lambda endpoint: None)
    monkeypatch.setattr(control, "_lock", AsyncMock())
    monkeypatch.setattr(control, "_model_row", lambda endpoint, alias: model)
    monkeypatch.setattr(control, "read_load_job", AsyncMock(return_value=None))
    monkeypatch.setattr(
        control, "_target", AsyncMock(return_value=SimpleNamespace(api_key=_KEY))
    )
    monkeypatch.setattr(
        control,
        "fetch_load_progress",
        AsyncMock(return_value=SimpleNamespace(phase=None)),
    )
    return model


async def _progress() -> control.StudioProgressView:
    """Read progress for the fixture's endpoint."""
    endpoint = SimpleNamespace(models=[], endpoint_id=uuid4())
    return await control.progress(
        None,  # type: ignore[arg-type]
        None,  # type: ignore[arg-type]
        None,  # type: ignore[arg-type]
        None,
        object(),  # type: ignore[arg-type]
        endpoint,  # type: ignore[arg-type]
        "alias",
    )


@pytest.mark.parametrize(
    "failure",
    [
        StudioControlError(500, f"Studio refused key {_KEY}"),
        OSError(f"connection reset after sending {_KEY}"),
    ],
)
async def test_a_failed_progress_read_never_shows_the_key(
    studio: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    """The route shows Studio's own error text, so the key it repeats is masked
    there, whether Studio answered or the connection failed."""
    monkeypatch.setattr(control, "fetch_status", AsyncMock(side_effect=failure))

    with pytest.raises(StudioControlError) as raised:
        await _progress()

    assert _KEY not in raised.value.message
    assert "Studio" in raised.value.message


async def test_a_failed_progress_read_never_shows_a_saved_argument(
    studio: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Studio's error can repeat what the model was loaded with, so a failed read
    masks the saved load arguments too."""
    studio.requested_load_options = dict(_SAVED)
    failure = StudioControlError(500, f"loaded with --hf-token {_TOKEN}")
    monkeypatch.setattr(control, "fetch_status", AsyncMock(side_effect=failure))

    with pytest.raises(StudioControlError) as raised:
        await _progress()

    assert _TOKEN not in raised.value.message


async def test_a_saved_request_the_schema_now_refuses_keeps_studios_error(
    studio: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A saved request that no longer validates must not replace Studio's error with
    a validation error, and its argument tokens are still masked with the key."""
    studio.requested_load_options = {**_SAVED, "retired_setting": "on"}
    failure = StudioControlError(500, f"bad key {_KEY} for --hf-token {_TOKEN}")
    monkeypatch.setattr(control, "fetch_status", AsyncMock(side_effect=failure))

    with pytest.raises(StudioControlError) as raised:
        await _progress()

    assert raised.value.status_code == 500
    assert _KEY not in raised.value.message
    assert _TOKEN not in raised.value.message


async def test_settings_studio_did_not_apply_never_show_a_sent_argument(
    studio: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Studio's report of what it loaded can repeat an argument the load sent; the
    failed view masks it as `begin_load` does."""
    studio.requested_load_options = {"saved": True}
    options = StudioLoadOptions(
        context_length=8192,
        lanes=1,
        gguf_variant="Q4_K_M",
        settings={"llama_extra_args": ("--hf-token", _TOKEN)},
    )
    monkeypatch.setattr(control, "saved_load_options", lambda raw: options)
    live = SimpleNamespace(
        active_model=_MODEL,
        context_length=8192,
        parallel_slots=1,
        gguf_variant=f"Q8_0 {_TOKEN}",
    )
    monkeypatch.setattr(control, "fetch_status", AsyncMock(return_value=live))

    view = await _progress()

    assert view.state == "failed" and view.job is not None
    assert view.job.error is not None
    assert _TOKEN not in view.job.error
    assert "GGUF variant" in view.job.error


async def test_a_failed_unload_never_shows_the_key(
    studio: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unload sends the key too, so its error masks it the same way."""
    monkeypatch.setattr(
        control,
        "unload_model",
        AsyncMock(side_effect=StudioControlError(500, f"bad key {_KEY}")),
    )
    endpoint = SimpleNamespace(models=[], endpoint_id=uuid4())

    with pytest.raises(StudioControlError) as raised:
        await control.unload(
            None,  # type: ignore[arg-type]
            None,  # type: ignore[arg-type]
            None,  # type: ignore[arg-type]
            None,
            object(),  # type: ignore[arg-type]
            None,
            endpoint,  # type: ignore[arg-type]
            "alias",
            jobs={},
        )

    assert _KEY not in raised.value.message
    assert raised.value.status_code == 500
