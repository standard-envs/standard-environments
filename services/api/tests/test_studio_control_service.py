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


def _load_with(*arguments: str):
    """A load with these extra arguments."""
    from ge_core.adapters.studio_control import StudioLoadOptions

    return StudioLoadOptions(
        context_length=4096,
        lanes=1,
        settings={"cache_type_kv": "q8_0", "llama_extra_args": arguments},
    )


def test_a_loads_secrets_are_its_key_and_every_maskable_argument_value() -> None:
    """Flag names, repeats and values too short to replace safely are left out; no
    count of long paths can push a shorter key out of the set."""
    from ge_api.services.studio_control import _sent_secrets

    few = _sent_secrets(
        "endpoint-key-123",
        _load_with("--lora", "/private/a.gguf", "--k=v9", "--lora", "/private/a.gguf"),
    )
    assert few == ("endpoint-key-123", "/private/a.gguf")
    assert _sent_secrets(None, _load_with()) == ()
    # A value that itself starts with a dash is not a flag: a flag is lowercase
    # letters, digits and hyphens, and anything else is masked whole.
    assert _sent_secrets(None, _load_with("--api-key", "-privateToken123")) == (
        "-privateToken123",
    )
    # A value can be shaped like a flag (a lowercase hex key that starts with a
    # dash), so position decides: whatever follows a bare flag may be its value, and
    # is masked whole and by any part after `=`.
    for flag_shaped in ("-a1b2c3d4e5f6a7b8", "--private-token"):
        assert _sent_secrets(None, _load_with("--api-key", flag_shaped)) == (
            flag_shaped,
        )
    assert _sent_secrets(
        None, _load_with("--lora-scaled", "--api-key=Tok3n-Value")
    ) == ("--api-key=Tok3n-Value", "Tok3n-Value")
    # The flag that opens a list, and one that follows a value, keep their names.
    assert _sent_secrets(
        None, _load_with("--lora-scaled", "/private/a.gguf", "--mlock-pages")
    ) == ("/private/a.gguf",)

    paths = [f"/models/private/adapter-{index:03d}.gguf" for index in range(40)]
    secrets = _sent_secrets(None, _load_with(*paths, "--api-key=k3y-Sh0rter"))
    assert "k3y-Sh0rter" in secrets
    assert set(paths) <= set(secrets)


def test_an_error_too_large_to_scrub_within_budget_is_not_shown(monkeypatch) -> None:
    """Each secret is another pass over text the endpoint sizes: past the budget the
    text is replaced whole, never cut before scrubbing and never shown unscrubbed."""
    from ge_api.services import studio_control

    calls: list[int] = []

    def recording_scrub(text: str, secrets=()) -> str:
        """Record how much text the scrubber was handed."""
        calls.append(len(text))
        return text

    monkeypatch.setattr(studio_control, "scrub", recording_scrub)
    secrets = tuple(f"value-{index:05d}" for index in range(4000))

    shown = studio_control._truncate_error("llama-server exited", secrets)
    assert shown == "llama-server exited"
    assert calls == [len("llama-server exited")]

    withheld = studio_control._truncate_error("x" * 2_000_000, secrets)
    assert "x" * 10 not in withheld
    assert "too long" in withheld
    assert calls == [len("llama-server exited")]
    # One secret, the endpoint's key, is always within budget at the body limit.
    assert studio_control._truncate_error("x" * 2_000_000, secrets[:1]).startswith("x")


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
