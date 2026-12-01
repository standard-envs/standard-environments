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
        ).settings,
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
    assert _sent_secrets(None, _load_with().settings) == ()

    # No count of long paths pushes a shorter key out of the set.
    paths = [f"/models/private/adapter-{index:03d}.gguf" for index in range(40)]
    many = _sent_secrets(None, _load_with(*paths, "--api-key=k3y-Sh0rter").settings)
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


async def test_load_reservation_never_waits_on_endpoint_or_target(monkeypatch) -> None:
    """Global admission holds nonblocking database work; network starts after commit."""
    from unittest.mock import AsyncMock, MagicMock
    from uuid import uuid4

    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.orm import Session

    from ge_api.services import studio_control as control
    from ge_core.adapters.studio_control import StudioLoadOptions
    from ge_core.models.self_hosted import ServerKind

    session = AsyncMock(spec=AsyncSession)
    session.get.return_value = None
    session.sync_session = Session()
    endpoint = MagicMock(
        endpoint_id=uuid4(),
        user_id="owner",
        revoked_at=None,
        studio_load_expires_at=None,
        server_kind=ServerKind.UNSLOTH_STUDIO,
    )
    model = MagicMock(gateway_alias="alias", disappeared_at=None, model_id="muse")
    endpoint.models = [model]
    lock, target = AsyncMock(), AsyncMock()
    create_task = MagicMock(side_effect=AssertionError("task started before commit"))
    monkeypatch.setattr(control, "_lock", lock)
    monkeypatch.setattr(control, "_target", target)
    monkeypatch.setattr(control.asyncio, "create_task", create_task)
    jobs = {}
    try:
        snapshot = await control.begin_load(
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
            sessionmaker=MagicMock(),
        )
        lock.assert_awaited_once_with(session, endpoint, wait=False)
        session.refresh.assert_awaited_once_with(
            endpoint, ["studio_load_expires_at"], with_for_update=True
        )
        target.assert_not_awaited()
        create_task.assert_not_called()
        assert jobs == {}
        assert snapshot.state == "loading"
        assert snapshot.model_id == "muse"
    finally:
        session.sync_session.close()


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


async def _load_whose_clear_fails(monkeypatch, *, failures: int | None, lease_until):
    """Run terminal persistence with a controlled number of database failures."""
    import asyncio
    from uuid import uuid4

    from ge_api.services import studio_control as control

    endpoint_id, factory = uuid4(), object()
    clears: list[tuple] = []

    async def finish(*args, **kwargs) -> None:
        """Record actual persistence attempts and fail before the configured success."""
        clears.append((args, kwargs))
        if failures is None or len(clears) <= failures:
            raise ConnectionError("database went away")

    monkeypatch.setattr(control, "_finish_load", finish)
    task = asyncio.create_task(
        control._finish_with_backoff(
            factory,
            endpoint_id,
            "req-failed",
            lease_until,
            "failed",
            "unreachable",
            clear_loaded=True,
        )
    )
    return task, clears


async def test_a_failed_final_clear_is_retried_with_doubling_delay_until_it_lands(
    monkeypatch,
):
    """Terminal persistence retries at 1, 2 and 4 seconds and stops once committed."""
    import asyncio
    from datetime import UTC, datetime, timedelta

    delays = _backoff_log(monkeypatch)
    task, clears = await _load_whose_clear_fails(
        monkeypatch, failures=3, lease_until=datetime.now(UTC) + timedelta(minutes=1)
    )
    await asyncio.wait_for(task, timeout=5)
    assert delays == [1.0, 2.0, 4.0]
    assert len(clears) == 4
    assert all(
        args[2] == "req-failed" and args[4:] == ("failed", "unreachable")
        for args, _kwargs in clears
    )
    assert all(
        kwargs == {"clear_loaded": True, "expected_routing": None}
        for _args, kwargs in clears
    )
    assert task.done()


async def test_a_final_clear_stops_retrying_when_its_lease_lapses(monkeypatch):
    """Failure retries stop at lease expiry and no sleep exceeds its remaining life."""
    import asyncio
    from datetime import UTC, datetime, timedelta

    from ge_api.services import studio_control as control

    now = datetime(2026, 11, 23, tzinfo=UTC)
    delays = _backoff_log(monkeypatch)

    class Clock:
        """Advance time only by the backoff waits the service requested."""

        @staticmethod
        def now(_timezone):
            """Return a deterministic clock after the recorded waits."""
            return now + timedelta(seconds=sum(delays))

    monkeypatch.setattr(control, "datetime", Clock)
    task, clears = await _load_whose_clear_fails(
        monkeypatch, failures=None, lease_until=now + timedelta(seconds=0.2)
    )
    await asyncio.wait_for(task, timeout=5)
    assert delays == [0.2]
    assert max(delays) <= 0.2
    assert task.done()
    assert len(clears) == 2
