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


async def test_a_failed_progress_write_does_not_end_the_follower(monkeypatch) -> None:
    """One failed row write leaves the follower running; the next tick stores it."""
    import asyncio
    from datetime import UTC, datetime
    from uuid import uuid4

    from ge_api.services import studio_control
    from ge_core.adapters.studio_control import StudioLoadProgress

    monkeypatch.setattr(studio_control, "_FOLLOW_SECONDS", 0)
    progress = StudioLoadProgress(
        phase="loading_weights", bytes_loaded=50, bytes_total=100, fraction=0.5
    )

    async def fetch(*_: object) -> StudioLoadProgress:
        """Answer every progress read with one running load's snapshot."""
        return progress

    monkeypatch.setattr(studio_control, "fetch_load_progress", fetch)
    job = studio_control.StudioLoadJob(
        load_request_id="r",
        gateway_alias="a",
        started_at=datetime.now(UTC),
        follow=(object(), object()),  # type: ignore[arg-type]
    )
    writes: list[object] = []

    class Session:
        """A session whose first write fails the way a dropped connection does."""

        async def __aenter__(self) -> Session:
            """Open the session."""
            return self

        async def __aexit__(self, *_: object) -> bool:
            """Close the session without swallowing an error."""
            return False

        async def execute(self, statement: object) -> None:
            """Fail the first write, then record each one."""
            writes.append(statement)
            if len(writes) == 1:
                raise ConnectionError("database went away")

        async def commit(self) -> None:
            """Commit, and let the load finish so the follower exits."""
            job.state = "loaded"

    await asyncio.wait_for(
        studio_control._follow_loads({uuid4(): job}, Session),  # type: ignore[arg-type]
        timeout=2,
    )
    assert len(writes) == 2
    assert job.stored == studio_control._stored_progress(job, progress)


async def test_a_failed_final_clear_is_written_again_by_the_follower(monkeypatch):
    """A load's last write clears its lease and progress, which is how its page hears
    it end; when that commit fails, the follower writes it again."""
    import asyncio
    from unittest.mock import AsyncMock, MagicMock
    from uuid import uuid4

    from ge_api.services import studio_control as control
    from ge_core.adapters.studio_control import StudioLoadOptions
    from ge_core.models.self_hosted import ServerKind

    monkeypatch.setattr(control, "_FOLLOW_SECONDS", 0)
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
        """A session whose first commit fails the way a database blip does."""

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
            """Fail the first commit only."""
            if len(clears) == 1:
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
    job = jobs[endpoint.endpoint_id]
    await asyncio.gather(job.task, return_exceptions=True)
    follower = control._followers.get(id(jobs))
    if follower is not None:
        await asyncio.wait_for(follower, timeout=2)
    assert job.state == "failed"
    assert len(clears) == 2


async def test_a_failed_progress_read_keeps_the_stored_progress(monkeypatch) -> None:
    """A failed read keeps the stored progress; only a real snapshot replaces it."""
    import asyncio
    from datetime import UTC, datetime
    from uuid import uuid4

    from ge_api.services import studio_control
    from ge_core.adapters.studio_control import StudioLoadProgress

    monkeypatch.setattr(studio_control, "_FOLLOW_SECONDS", 0)
    before = StudioLoadProgress("loading_weights", 50, 100, 0.5)
    after = StudioLoadProgress("loading_weights", 80, 100, 0.8)
    reads: list[Exception | StudioLoadProgress] = [ConnectionError("gone"), after]

    async def fetch(*_: object) -> StudioLoadProgress:
        """Fail the first read, then answer with newer progress."""
        value = reads.pop(0)
        if isinstance(value, Exception):
            raise value
        return value

    monkeypatch.setattr(studio_control, "fetch_load_progress", fetch)
    job = studio_control.StudioLoadJob(
        load_request_id="r",
        gateway_alias="a",
        started_at=datetime.now(UTC),
        follow=(object(), object()),  # type: ignore[arg-type]
        stored=before,
    )
    stored: list[StudioLoadProgress | None] = []

    async def store(_: object, __: object, held: object, progress: object) -> bool:
        """Record each write, then let the load finish."""
        stored.append(progress)  # type: ignore[arg-type]
        held.state = "loaded"  # type: ignore[attr-defined]
        return True

    monkeypatch.setattr(studio_control, "_store_progress", store)
    await asyncio.wait_for(
        studio_control._follow_loads({uuid4(): job}, None), timeout=2
    )  # type: ignore[arg-type]
    assert stored == [after]


async def test_a_load_whose_task_ended_while_loading_is_not_followed(monkeypatch):
    """A task can end with its job still loading (its endpoint deleted, or cancelled);
    nothing loads any more, so the follower stops reading Studio for it."""
    import asyncio
    from datetime import UTC, datetime
    from uuid import uuid4

    from ge_api.services import studio_control
    from ge_core.adapters.studio_control import StudioLoadProgress

    monkeypatch.setattr(studio_control, "_FOLLOW_SECONDS", 0)
    reads: list[object] = []

    async def fetch(*args: object) -> StudioLoadProgress:
        """Record each read Studio is asked for."""
        reads.append(args)
        return StudioLoadProgress("loading_weights", 50, 100, 0.5)

    monkeypatch.setattr(studio_control, "fetch_load_progress", fetch)
    ended = asyncio.create_task(asyncio.sleep(0))
    await ended
    job = studio_control.StudioLoadJob(
        load_request_id="r",
        gateway_alias="a",
        started_at=datetime.now(UTC),
        follow=(object(), object()),  # type: ignore[arg-type]
    )
    job.task = ended
    assert job.state == "loading"
    await asyncio.wait_for(
        studio_control._follow_loads({uuid4(): job}, None), timeout=2
    )  # type: ignore[arg-type]
    assert reads == []


async def test_an_adopted_follow_ends_at_a_normal_loads_lease(monkeypatch) -> None:
    """An adopted load has no task to bound it, so Studio stuck loading would be read
    forever; it ends at the lease a load started here gets."""
    import asyncio
    from datetime import UTC, datetime, timedelta
    from uuid import uuid4

    from ge_api.services import studio_control
    from ge_core.adapters.studio_control import StudioLoadProgress

    monkeypatch.setattr(studio_control, "_FOLLOW_SECONDS", 0)
    stuck = StudioLoadProgress("loading_weights", 50, 100, 0.5)

    async def fetch(*_: object) -> StudioLoadProgress:
        """Studio keeps reporting the same load in flight."""
        return stuck

    monkeypatch.setattr(studio_control, "fetch_load_progress", fetch)
    lease = timedelta(seconds=studio_control._SETTINGS_LEASE_SECONDS + 1)
    job = studio_control.StudioLoadJob(
        load_request_id="adopted",
        gateway_alias="a",
        started_at=datetime.now(UTC) - lease,
        follow=(object(), object()),  # type: ignore[arg-type]
        stored=stuck,
    )
    stored: list[StudioLoadProgress | None] = []

    async def store(_: object, __: object, held: object, progress: object) -> bool:
        """Record each write as the lease-guarded store would make it."""
        stored.append(progress)  # type: ignore[arg-type]
        held.stored = progress  # type: ignore[attr-defined]
        return True

    monkeypatch.setattr(studio_control, "_store_progress", store)
    jobs = {uuid4(): job}
    await asyncio.wait_for(studio_control._follow_loads(jobs, None), timeout=2)  # type: ignore[arg-type]
    assert stored == [None] and jobs == {}


async def test_one_slow_studio_does_not_hold_up_another_loads_progress(monkeypatch):
    """Endpoints are read together, so one unreachable Studio cannot delay the rest."""
    import asyncio
    from datetime import UTC, datetime
    from uuid import uuid4

    from ge_api.services import studio_control
    from ge_core.adapters.studio_control import StudioLoadProgress

    monkeypatch.setattr(studio_control, "_FOLLOW_SECONDS", 0)
    hang = asyncio.Event()
    fast = StudioLoadProgress("loading_weights", 10, 100, 0.1)

    async def fetch(_transport: object, target: str) -> StudioLoadProgress:
        """The slow Studio answers only once released; the other at once."""
        if target == "slow":
            await hang.wait()
        return fast

    monkeypatch.setattr(studio_control, "fetch_load_progress", fetch)
    stored: list[StudioLoadProgress | None] = []

    async def store(_: object, __: object, held: object, progress: object) -> bool:
        """Record each write and let the answered load finish."""
        stored.append(progress)  # type: ignore[arg-type]
        held.stored = progress  # type: ignore[attr-defined]
        held.state = "loaded"  # type: ignore[attr-defined]
        return True

    monkeypatch.setattr(studio_control, "_store_progress", store)

    def job(target: str) -> studio_control.StudioLoadJob:
        """A load followed from *target*."""
        return studio_control.StudioLoadJob(
            load_request_id=target,
            gateway_alias=target,
            started_at=datetime.now(UTC),
            follow=(object(), target),  # type: ignore[arg-type]
        )

    follower = asyncio.create_task(
        studio_control._follow_loads({uuid4(): job("slow"), uuid4(): job("fast")}, None)  # type: ignore[arg-type]
    )
    try:
        for _ in range(100):
            if stored:
                break
            await asyncio.sleep(0.01)
        assert stored == [fast]
    finally:
        hang.set()
        follower.cancel()


async def test_an_adopted_follow_ends_at_its_lease_when_studio_is_unreachable(
    monkeypatch,
) -> None:
    """A failing read cannot extend an adopted load's lease: it ends unread."""
    import asyncio
    from datetime import UTC, datetime, timedelta
    from uuid import uuid4

    from ge_api.services import studio_control
    from ge_core.adapters.studio_control import StudioLoadProgress

    monkeypatch.setattr(studio_control, "_FOLLOW_SECONDS", 0)

    async def fetch(*_: object) -> StudioLoadProgress:
        """Studio no longer answers."""
        raise ConnectionError("unreachable")

    monkeypatch.setattr(studio_control, "fetch_load_progress", fetch)
    lease = timedelta(seconds=studio_control._SETTINGS_LEASE_SECONDS + 1)
    job = studio_control.StudioLoadJob(
        load_request_id="adopted",
        gateway_alias="a",
        started_at=datetime.now(UTC) - lease,
        follow=(object(), object()),  # type: ignore[arg-type]
        stored=StudioLoadProgress("loading_weights", 50, 100, 0.5),
    )
    stored: list[StudioLoadProgress | None] = []

    async def store(_: object, __: object, held: object, progress: object) -> bool:
        """Record each write as the lease-guarded store would make it."""
        stored.append(progress)  # type: ignore[arg-type]
        held.stored = progress  # type: ignore[attr-defined]
        return True

    monkeypatch.setattr(studio_control, "_store_progress", store)
    jobs = {uuid4(): job}
    await asyncio.wait_for(studio_control._follow_loads(jobs, None), timeout=2)  # type: ignore[arg-type]
    assert stored == [None] and jobs == {}
