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


def test_truncate_error_scrubs_only_the_head_of_an_endpoint_sized_message(
    monkeypatch,
) -> None:
    """The endpoint sizes the text and a load's arguments can be thousands of values,
    so the scrub reads a bounded head and the result still says it was cut."""
    from ge_api.services import studio_control

    scrubbed: list[int] = []

    def recording_scrub(text: str, secrets=()) -> str:
        """Record how much text the scrubber was handed."""
        scrubbed.append(len(text))
        return text

    monkeypatch.setattr(studio_control, "scrub", recording_scrub)
    result = studio_control._truncate_error("x" * 2_000_000, ("a-long-value-1",))

    assert scrubbed[0] <= 100_000
    assert scrubbed == [studio_control._SCRUB_WINDOW]
    assert result.endswith("...[truncated]")
    assert len(result) == studio_control._MAX_ERROR_LENGTH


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
