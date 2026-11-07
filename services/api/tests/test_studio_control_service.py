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


def test_a_loads_secrets_are_its_key_and_every_maskable_argument_token() -> None:
    """Nothing reads which token is a flag, since a key can be shaped like one and sit
    anywhere: every token and part after `=` the scrubber can replace is masked."""
    from ge_api.services.studio_control import _sent_secrets

    secrets = _sent_secrets(
        "endpoint-key-123",
        _load_with(
            "--mlock",
            "--api-key",
            "-a1b2c3d4e5f6a7b8",
            "--lora-scaled",
            "/private/a.gguf",
            "--token=Tok3n-Value",
            "--port",
            "9",
            "--lora-scaled",
            "/private/a.gguf",
        ),
    )
    assert secrets[0] == "endpoint-key-123"
    # `--mlock`, `--port` and `9` are too short to replace safely; repeats count once.
    assert sorted(secrets[1:]) == sorted(
        [
            "--api-key",
            "-a1b2c3d4e5f6a7b8",
            "--lora-scaled",
            "/private/a.gguf",
            "--token=Tok3n-Value",
            "Tok3n-Value",
        ]
    )
    assert _sent_secrets(None, _load_with()) == ()

    # No count of long paths pushes a shorter key out of the set.
    paths = [f"/models/private/adapter-{index:03d}.gguf" for index in range(40)]
    many = _sent_secrets(None, _load_with(*paths, "--api-key=k3y-Sh0rter"))
    assert "k3y-Sh0rter" in many
    assert set(paths) <= set(many)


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
    assert options.settings["llama_extra_args"] == ("--flash-attn",)


def test_saved_request_round_trips_through_registry_options() -> None:
    """All explicit fields survive the API request, saved JSON and adapter payload."""
    from ge_api.schemas import StudioLoadRequest
    from ge_api.services.studio_control import saved_load_options

    request = StudioLoadRequest(
        context_length=128000,
        lanes=2,
        gguf_variant="Q4_K_M",
        cache_type_kv="q8_0",
        speculative_type="off",
        gpu_memory_mode="auto",
        llama_extra_args=["--flash-attn", "on"],
    )
    options = saved_load_options(request.model_dump())
    restored = StudioLoadRequest.model_validate(
        {
            "context_length": options.context_length,
            "lanes": options.lanes,
            "gguf_variant": options.gguf_variant,
            **options.settings,
        }
    )
    assert restored == request
    assert options.settings == request.settings()
    assert options.to_request("muse", "test-load")["llama_extra_args"] == [
        "--flash-attn",
        "on",
    ]


def _backoff_log(monkeypatch) -> list[float]:
    """Record the delays the Studio service sleeps and yield instead of waiting them."""
    import asyncio
    import sys

    from ge_api.services import studio_control as control

    delays: list[float] = []
    real_sleep = asyncio.sleep

    async def sleep(delay: float, result: object = None) -> object:
        """Note a sleep the Studio service makes; every other caller sleeps as usual."""
        if sys._getframe(1).f_globals["__name__"] != control.__name__:
            return await real_sleep(delay, result)
        delays.append(delay)
        return await real_sleep(0, result)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    return delays


async def _load_whose_clear_fails(monkeypatch, *, failures: int | None):
    """Start a load that fails before anything is sent, on a session whose clear of the
    lease fails `failures` times (every time when None); returns the job and writes."""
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
    endpoint.models = [
        MagicMock(gateway_alias="alias", disappeared_at=None, model_id="muse")
    ]
    monkeypatch.setattr(control, "_lock", AsyncMock())
    monkeypatch.setattr(control, "_endpoint_in_use", AsyncMock(return_value=False))
    # The endpoint cannot be reached, so the load fails before anything is sent.
    unreachable = AsyncMock(side_effect=ConnectionError("unreachable"))
    monkeypatch.setattr(control, "probe_target_for_url", unreachable)
    clears: list[object] = []

    class Session:
        """A session whose commit fails the way a database blip does."""

        async def __aenter__(self) -> Session:
            """Open the session."""
            return self

        async def __aexit__(self, *_: object) -> bool:
            """Close the session without swallowing an error."""
            return False

        async def execute(self, statement: object) -> None:
            """Record each write."""
            clears.append(statement)

        async def commit(self) -> None:
            """Fail the first `failures` commits, or every one."""
            if failures is None or len(clears) <= failures:
                raise ConnectionError("database went away")

    jobs: dict = {}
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
        jobs=jobs,
        sessionmaker=Session,  # type: ignore[arg-type]
    )
    return jobs[endpoint.endpoint_id], clears


async def test_a_failed_final_clear_is_retried_with_doubling_delay_until_it_lands(
    monkeypatch,
):
    """A load's last write clears its lease, which is how its page hears it end; when
    that commit fails the task writes it again after a failure-only backoff, with no
    clock running once it lands."""
    import asyncio

    delays = _backoff_log(monkeypatch)
    job, clears = await _load_whose_clear_fails(monkeypatch, failures=3)
    await asyncio.wait_for(asyncio.gather(job.task, return_exceptions=True), timeout=5)
    assert delays == [1.0, 2.0, 4.0]
    assert job.state == "failed"
    assert len(clears) == 4


async def test_a_final_clear_stops_retrying_when_its_lease_lapses(monkeypatch):
    """A failing clear is retried only until its lease lapses, which frees the endpoint
    on its own, and no wait runs past the lease; the task then ends."""
    import asyncio

    from ge_api.services import studio_control as control

    monkeypatch.setattr(control, "_SETTINGS_LEASE_SECONDS", 0.2)
    delays = _backoff_log(monkeypatch)
    job, clears = await _load_whose_clear_fails(monkeypatch, failures=None)
    await asyncio.wait_for(asyncio.gather(job.task, return_exceptions=True), timeout=5)
    assert delays and max(delays) <= 0.2
    assert job.task.done()
    assert len(clears) > 3
