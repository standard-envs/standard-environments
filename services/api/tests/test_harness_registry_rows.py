"""SN-U13: the harness registry is one row per image, shared by every API replica."""

from __future__ import annotations

import asyncio
import copy
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker
from starlette.requests import Request

from ge_core.config import get_settings
from ge_core.harbor import harness_registry


async def test_a_second_replica_reads_the_registry_the_first_one_built(
    isolated_engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Replicas on other hosts share the row, so one discovery serves both and
    neither writes a file (red before: each discovered and wrote its own)."""
    from ge_api import deps
    from ge_api.main import create_app

    discoveries = 0
    discover = harness_registry.discover_harness_registry

    def counting(**kwargs):
        """Count each discovery, then run the real one."""
        nonlocal discoveries
        discoveries += 1
        return discover(**kwargs)

    monkeypatch.setattr(harness_registry, "discover_harness_registry", counting)
    host = [tmp_path / "a"]
    base = get_settings()
    monkeypatch.setattr(
        deps, "get_settings", lambda: base.model_copy(update={"data_dir": host[0]})
    )
    replicas = []
    for _ in range(2):
        app = create_app()
        app.state.sessionmaker = async_sessionmaker(
            isolated_engine, expire_on_commit=False
        )
        replicas.append(app)

    first = await deps.get_harness_registry(
        Request({"type": "http", "app": replicas[0]})
    )
    host[0] = tmp_path / "b"
    second = await deps.get_harness_registry(
        Request({"type": "http", "app": replicas[1]})
    )

    assert first.freshness == second.freshness == "fresh"
    assert second.rows == first.rows
    assert discoveries == 1
    assert list(tmp_path.rglob("*")) == []


T0 = datetime(2026, 10, 2, 12, tzinfo=UTC)


@pytest.fixture(scope="module")
def discovered() -> dict[str, Any]:
    """One real snapshot of this image's Harbor, as production builds it."""
    return harness_registry.build_harness_registry(
        smoke_proof_path=None,
        seed_proof_path=get_settings().registry.smoke_proof_seed,
        now=T0,
    )


def _dated(snapshot: dict[str, Any], generated: datetime) -> dict[str, Any]:
    """*snapshot* as if built at *generated*, its digest kept intact."""
    dated = copy.deepcopy(snapshot)
    dated["generated_at"] = generated.isoformat().replace("+00:00", "Z")
    dated["digest"] = harness_registry._snapshot_digest(dated)
    return dated


def _replica(isolated_engine) -> Request:
    """A request on a fresh API app over the shared test database."""
    from ge_api.main import create_app

    app = create_app()
    app.state.sessionmaker = async_sessionmaker(isolated_engine, expire_on_commit=False)
    return Request({"type": "http", "app": app})


def _clock(monkeypatch: pytest.MonkeyPatch) -> list[datetime]:
    """One wall clock for the retry wait and the view's own freshness check."""
    from ge_api import deps

    wall = [T0]
    monkeypatch.setattr(deps, "_utcnow", lambda: wall[0])
    monkeypatch.setattr(harness_registry, "_utcnow", lambda: wall[0])
    return wall


async def test_a_first_build_that_fails_keeps_its_error_through_the_retry_wait(
    isolated_engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Any replica inside the wait reads the stored error; after it, one rebuilds."""
    from ge_api import deps

    calls = 0

    def fail(**kwargs):
        """Fail as a missing Harbor install would."""
        nonlocal calls
        calls += 1
        raise RuntimeError("pinned Harbor package is unavailable")

    monkeypatch.setattr(deps, "build_harness_registry", fail)
    wall = _clock(monkeypatch)
    first, second = _replica(isolated_engine), _replica(isolated_engine)

    registry = await deps.get_harness_registry(first)
    elsewhere = await deps.get_harness_registry(second)

    assert registry.freshness == elsewhere.freshness == "unavailable"
    assert registry.error == "RuntimeError: pinned Harbor package is unavailable"
    assert elsewhere.error == registry.error
    assert calls == 1
    wall[0] += timedelta(seconds=deps.HARNESS_REGISTRY_RETRY_SECONDS)
    await deps.get_harness_registry(second)
    assert calls == 2


async def test_a_failed_refresh_keeps_the_stale_rows_and_retries_single_flight(
    isolated_engine, monkeypatch: pytest.MonkeyPatch, discovered: dict[str, Any]
) -> None:
    """An expired snapshot whose rebuild fails is kept as stale; the next rebuild
    runs once while concurrent readers get the stale rows."""
    from ge_api import deps

    wall = _clock(monkeypatch)
    retry_started = threading.Event()
    release_retry = threading.Event()
    calls = 0

    def build(**kwargs):
        """Build, fail, then build again once released."""
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("Harbor unavailable")
        if calls == 3:
            retry_started.set()
            assert release_retry.wait(timeout=5)
        return _dated(discovered, kwargs["now"])

    monkeypatch.setattr(deps, "build_harness_registry", build)
    request = _replica(isolated_engine)

    fresh = await deps.get_harness_registry(request)
    wall[0] += timedelta(seconds=harness_registry.MAX_SNAPSHOT_AGE_SECONDS)
    stale = await deps.get_harness_registry(request)
    assert (await deps.get_harness_registry(request)) == stale
    assert (fresh.freshness, stale.freshness, calls) == ("fresh", "stale", 2)
    assert stale.rows == fresh.rows
    assert stale.error == "RuntimeError: Harbor unavailable"

    wall[0] += timedelta(seconds=deps.HARNESS_REGISTRY_RETRY_SECONDS)
    retrier = asyncio.create_task(deps.get_harness_registry(request))
    assert await asyncio.to_thread(retry_started.wait, 5)
    followers = await asyncio.gather(
        *(deps.get_harness_registry(request) for _ in range(3))
    )
    assert all(view.freshness == "stale" for view in followers)
    release_retry.set()

    assert (await retrier).freshness == "fresh"
    assert (await deps.get_harness_registry(request)).freshness == "fresh"
    assert calls == 3


async def test_expired_registry_is_not_admissible_during_refresh(
    isolated_engine, monkeypatch: pytest.MonkeyPatch, discovered: dict[str, Any]
) -> None:
    """A reader that gets the expired rows while a rebuild runs cannot route on them."""
    from ge_api import deps

    wall = _clock(monkeypatch)
    refresh_started = threading.Event()
    release_refresh = threading.Event()
    calls = 0

    def build(**kwargs):
        """Build one second short of expiry, then block the second build."""
        nonlocal calls
        calls += 1
        if calls == 2:
            refresh_started.set()
            assert release_refresh.wait(timeout=5)
        age = timedelta(seconds=harness_registry.MAX_SNAPSHOT_AGE_SECONDS - 1)
        return _dated(discovered, kwargs["now"] - age)

    monkeypatch.setattr(deps, "build_harness_registry", build)
    request = _replica(isolated_engine)

    await deps.get_harness_registry(request)
    wall[0] += timedelta(seconds=2)
    retrier = asyncio.create_task(deps.get_harness_registry(request))
    assert await asyncio.to_thread(refresh_started.wait, 5)
    follower = await deps.get_harness_registry(request)

    with pytest.raises(ValueError, match="evidence is not fresh"):
        follower.platform_litellm_plan(("goose",), "openrouter/openai/gpt-4.1")
    release_refresh.set()
    await retrier


async def test_an_unreadable_harbor_pin_is_an_unavailable_registry_not_a_500(
    isolated_engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review (layer 5): the image's registry key is derived from the Harbor pin,
    so a pin fault answers "unavailable" as any other registry fault does."""
    from ge_api import deps
    from ge_api.main import create_app
    from ge_core.harbor.pin import PinUnreadable

    def unreadable(_digest):
        """The harbor and rewardkit pins disagree."""
        raise PinUnreadable("harbor is not installed")

    monkeypatch.setattr(deps, "harness_registry_source_key", unreadable)
    app = create_app()
    app.state.sessionmaker = async_sessionmaker(isolated_engine, expire_on_commit=False)
    deps._harness_registry_identity.cache_clear()  # memoised for the process
    try:
        view = await deps.get_harness_registry(Request({"type": "http", "app": app}))
    finally:
        deps._harness_registry_identity.cache_clear()

    assert view.freshness == "unavailable"
    assert view.error == "PinUnreadable: harbor is not installed"
