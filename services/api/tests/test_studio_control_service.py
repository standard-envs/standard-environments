"""Unit tests for ge_api.services.studio_control wiring; no DB (review 1)."""

from __future__ import annotations

from ge_api.services.studio_control import _load_transport
from ge_core.adapters.self_hosted_probe import HttpxEndpointTransport
from ge_core.adapters.studio_control import STUDIO_LOAD_TIMEOUT_SECONDS


def test_load_transport_uses_the_studio_load_timeout_when_none_injected() -> None:
    transport = _load_transport(None)
    assert isinstance(transport, HttpxEndpointTransport)
    assert transport.timeout == STUDIO_LOAD_TIMEOUT_SECONDS
    assert transport.timeout > 60.0


def test_load_transport_passes_through_an_injected_transport() -> None:
    sentinel = object()
    assert _load_transport(sentinel) is sentinel


def test_truncate_error_bounds_a_long_message() -> None:
    from ge_api.services.studio_control import _MAX_ERROR_LENGTH, _truncate_error

    long_message = "x" * (_MAX_ERROR_LENGTH * 3)
    truncated = _truncate_error(long_message)
    assert len(truncated) == _MAX_ERROR_LENGTH
    assert truncated.endswith("[truncated]")


def test_truncate_error_leaves_a_short_message_untouched() -> None:
    from ge_api.services.studio_control import _truncate_error

    assert _truncate_error("short") == "short"


def test_registry_cap_evicts_the_oldest_terminal_jobs_first() -> None:
    from datetime import UTC, datetime, timedelta
    from uuid import uuid4

    from ge_api.services.studio_control import (
        _MAX_JOBS,
        StudioLoadJob,
        _enforce_registry_cap,
    )

    t0 = datetime(2026, 9, 16, tzinfo=UTC)
    oldest_id = uuid4()
    live_id = uuid4()
    jobs = {
        oldest_id: StudioLoadJob("req-0", "a", t0, state="failed"),
        live_id: StudioLoadJob("req-l", "a", t0, state="loading"),
    }
    for i in range(_MAX_JOBS):
        job = StudioLoadJob(f"req-{i + 1}", "a", t0 + timedelta(seconds=i + 1))
        job.state = "loaded"
        jobs[uuid4()] = job
    _enforce_registry_cap(jobs)
    assert len(jobs) == _MAX_JOBS
    assert oldest_id not in jobs
    assert live_id in jobs


async def test_load_reservation_never_waits_on_endpoint_or_target(monkeypatch) -> None:
    """Global admission is held only for nonblocking endpoint and database work."""
    from unittest.mock import AsyncMock, MagicMock
    from uuid import uuid4

    from ge_api.services import studio_control as control
    from ge_core.adapters.studio_control import StudioLoadOptions
    from ge_core.models.self_hosted import ServerKind

    session = AsyncMock()
    session.scalar.return_value = None
    endpoint = MagicMock(
        endpoint_id=uuid4(), revoked_at=None, server_kind=ServerKind.UNSLOTH_STUDIO
    )
    model = MagicMock(gateway_alias="alias", disappeared_at=None, model_id="muse")
    endpoint.models = [model]
    lock = AsyncMock()
    target = AsyncMock()
    monkeypatch.setattr(control, "_lock", lock)
    monkeypatch.setattr(control, "_target", target)
    monkeypatch.setattr(control, "probe_target_for_url", target)
    monkeypatch.setattr(control, "_endpoint_in_use", AsyncMock(return_value=False))

    def defer_task(coroutine):
        """Keep network execution out of this reservation-only test."""
        coroutine.close()
        return MagicMock()

    monkeypatch.setattr(control.asyncio, "create_task", defer_task)
    await control.begin_load(
        session,
        MagicMock(),
        MagicMock(),
        None,
        None,
        None,
        endpoint,
        "alias",
        StudioLoadOptions(128000, 1),
        jobs={},
        sessionmaker=MagicMock(),
    )
    lock.assert_awaited_once_with(session, endpoint, wait=False)
    target.assert_not_awaited()


def test_saved_options_restore_tuple_extra_arguments() -> None:
    """JSONB arrays rehydrate into the adapter's immutable option shape."""
    from ge_api.services import studio_control as control

    options = control.saved_load_options(
        {"context_length": 128000, "lanes": 1, "llama_extra_args": ["--flash-attn"]}
    )
    assert options.llama_extra_args == ("--flash-attn",)
