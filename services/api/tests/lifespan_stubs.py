"""Stubs that let the real API lifespan run with no database, LISTEN or Temporal."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

import ge_api.main as main_module
import ge_api.services.catalog_search as catalog_search
from ge_api.services.live_changes import live_wakes
from ge_api.services.worker_wakes import worker_wakes
from ge_core.config import get_settings


@dataclass
class LifespanStubs:
    """What the stubbed start-up dependencies saw, in the order they saw it."""

    events: list[str] = field(default_factory=list)
    listener_kwargs: dict[str, Any] = field(default_factory=dict)
    listener_connected: bool = False
    asked: list[tuple[object, ...]] = field(default_factory=list)
    sessionmaker: object = field(default_factory=object)


@pytest.fixture
def lifespan_stubs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Stub only the database, LISTEN and Temporal reaches; lifespan runs as built."""
    stubs = LifespanStubs()

    class Listener:
        """Keeps what lifespan hands the LISTEN connection and connects to nothing."""

        def __init__(self, *_args: object, **kwargs: Any) -> None:
            """Record the channels and callbacks lifespan wired."""
            stubs.listener_kwargs.update(kwargs)
            self.connected = stubs.listener_connected

        async def start(self) -> None:
            """Record the subscription."""
            stubs.events.append("listen")

        async def close(self) -> None:
            """Record the unsubscription."""
            stubs.events.append("unlisten")

    async def dispose_engine() -> None:
        """Record the end of the engine, which these tests never opened."""
        stubs.events.append("engine disposed")

    def ask(name: str):
        """A start-pass ask that records its name and starts nothing."""

        def asked(*args: object) -> None:
            """Record the ask."""
            stubs.asked.append((name, *args))

        return asked

    async def no_catalog_load(_holder: object) -> None:
        """Skip the first index load, which reads the database."""

    monkeypatch.setenv("GE_API_DATABASE_URL", "postgresql://stub@127.0.0.1:1/stub")
    monkeypatch.setenv("GE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(main_module, "get_sessionmaker", lambda *_: stubs.sessionmaker)
    monkeypatch.setattr(main_module, "TaskShareAuthorizationListener", Listener)
    monkeypatch.setattr(main_module, "dispose_engine", dispose_engine)
    monkeypatch.setattr(main_module, "schedule_live_report", lambda *_a, **_k: [])
    for name in ("owed", "waiting", "marked"):
        monkeypatch.setattr(main_module, f"ask_{name}_beside", ask(name))
    monkeypatch.setattr(main_module, "ask_cleanup_beside", ask("cleanup"))
    monkeypatch.setattr(
        main_module.SiteCountsPublisher, "_wake", lambda *_a, **_k: None
    )
    monkeypatch.setattr(main_module.CatalogSearchHolder, "start", no_catalog_load)
    monkeypatch.setattr(catalog_search._OnePass, "wake", lambda *_: None)
    get_settings.cache_clear()
    yield stubs
    # Lifespan leaves these process-wide singletons as a connected listener set them.
    worker_wakes.disconnect()
    live_wakes.resync()
    get_settings.cache_clear()
