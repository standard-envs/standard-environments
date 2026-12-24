"""Mocked unit tests for the deadline-driven relay-lapse consumer and wakes."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from endpoint_reads_support import MemoryStore, endpoint_session, session_factory
from pydantic import SecretStr
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import EndpointModel, ModelEndpoint, RelaySlot
from ge_api.services import endpoints, relay_lapses, relay_plugin
from ge_api.services.ask_consumer import FIRST_BACKOFF_SECONDS, LAST_BACKOFF_SECONDS
from ge_api.services.endpoints import RELAY_LIVE
from ge_api.services.relay_plugin import PluginOp, PluginRequest
from ge_api.services.worker_wakes import LIVE_CHANNEL, QUEUE_CHANNEL, WorkerWakes
from ge_core.adapters.litellm_proxy import LiteLlmProxyError, VirtualKeyGrant
from ge_core.adapters.self_hosted_probe import HttpResponse, ProbedModel
from ge_core.models.self_hosted import EndpointAccess, EndpointStatus, ServerKind
from ge_core.ports.model_gateway import CatalogUnavailableReason


class _TransactionalFakeSession:
    """Fake AsyncSession modeling Postgres's commit-scoped pg_notify queue."""

    def __init__(self, endpoint: ModelEndpoint | None = None) -> None:
        """Start with empty pending and delivered notification lists."""
        self.endpoint = endpoint
        self.pending: list[tuple[str, str]] = []
        self.delivered: list[tuple[str, str]] = []
        self.executed: list[object] = []
        self.flushed = 0
        self.committed = 0
        self.rolled_back = 0

    async def execute(self, stmt, *_args, **_kwargs):
        """Record SQL statements and stage pg_notify calls until commit."""
        self.executed.append(stmt)
        sql = str(
            stmt.compile(
                dialect=postgresql.dialect(),
                compile_kwargs={"literal_binds": True},
            )
        )
        if "pg_notify(" in sql:
            args = sql.split("pg_notify(", 1)[1].split(")", 1)[0]
            parts = [part.strip().strip("'") for part in args.split(",", 1)]
            self.pending.append((parts[0], parts[1]))
        return SimpleNamespace(
            scalar_one_or_none=lambda: self.endpoint,
            scalar=lambda: None,
            scalars=lambda: SimpleNamespace(all=lambda: []),
            tuples=lambda: SimpleNamespace(all=lambda: []),
            rowcount=0,
        )

    async def scalar(self, stmt, *_args, **_kwargs):
        """Support scalar queries in tests that inspect generated SQL."""
        self.executed.append(stmt)
        return None

    async def scalars(self, stmt, *_args, **_kwargs):
        """Return the configured endpoint for relay plugin lookup queries."""
        self.executed.append(stmt)
        return [self.endpoint] if self.endpoint is not None else []

    async def refresh(self, _obj, _attrs=None, **_kwargs) -> None:
        """Accept row-locking refresh calls without touching a database."""

    async def flush(self) -> None:
        """Record session flushes."""
        self.flushed += 1

    async def commit(self) -> None:
        """Deliver staged notifications exactly as Postgres does at COMMIT."""
        self.committed += 1
        self.delivered.extend(self.pending)
        self.pending.clear()

    async def rollback(self) -> None:
        """Discard staged notifications exactly as Postgres does at ROLLBACK."""
        self.rolled_back += 1
        self.pending.clear()

    def add(self, _obj) -> None:
        """Accept added ORM objects."""


def _relay_endpoint(
    *,
    status: EndpointStatus = EndpointStatus.PENDING,
    last_seen_at: datetime | None = None,
    relay_lapsed_at: datetime | None = None,
    relay_run_id: str | None = None,
    access: EndpointAccess = EndpointAccess.RELAY,
) -> ModelEndpoint:
    """Build an in-memory relay ModelEndpoint with an attached slot."""
    endpoint = ModelEndpoint(
        endpoint_id=uuid4(),
        user_id="relay-owner",
        label="local-relay",
        access=access,
        connector_secret_ref="file:relay-token",
        status=status,
        last_seen_at=last_seen_at,
        relay_lapsed_at=relay_lapsed_at,
        relay_run_id=relay_run_id,
    )
    endpoint.slot = RelaySlot(port=40001)
    endpoint.models = []
    return endpoint


def _session_factory(sessions: list[object]):
    """Build a fake async_sessionmaker yielding sessions in order."""
    iterator = iter(sessions)

    class _Context:
        def __init__(self, session) -> None:
            """Hold the yielded fake session."""
            self._session = session

        async def __aenter__(self):
            """Enter the fake session context."""
            return self._session

        async def __aexit__(self, *_exc) -> None:
            """Exit the fake session context."""

    def factory():
        """Return the next configured fake session context."""
        return _Context(next(iterator))

    return factory


async def test_next_delay_returns_none_when_no_connected_relays() -> None:
    """With zero connected relays, _next_delay returns None for zero-scan sleep."""
    now = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
    session = SimpleNamespace(
        execute=AsyncMock(return_value=SimpleNamespace(one=lambda: (None, None, now)))
    )
    delay = await relay_lapses._next_delay(session)  # type: ignore[arg-type]

    assert delay is None
    stmt = session.execute.call_args.args[0]
    sql = str(
        stmt.compile(
            dialect=postgresql.dialect(),
            compile_kwargs={"literal_binds": True},
        )
    )
    assert "min(model_endpoints.last_seen_at)" in sql
    assert "bool_or(model_endpoints.last_seen_at IS NULL)" in sql
    assert "clock_timestamp()" in sql
    assert "model_endpoints.access = 'relay'" in sql
    assert "model_endpoints.status = 'connected'" in sql
    assert "model_endpoints.revoked_at IS NULL" in sql


async def test_next_delay_returns_zero_when_any_connected_relay_lacks_heartbeat() -> (
    None
):
    """A connected relay with last_seen_at IS NULL is due immediately."""
    now = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
    session = SimpleNamespace(
        execute=AsyncMock(return_value=SimpleNamespace(one=lambda: (now, True, now)))
    )
    assert await relay_lapses._next_delay(session) == 0.0  # type: ignore[arg-type]


async def test_next_delay_computes_remaining_seconds_and_clamps_overdue_to_zero() -> (
    None
):
    """_next_delay returns earliest + RELAY_LIVE - clock_timestamp(), clamped at 0."""
    now = datetime(2026, 12, 2, 12, 1, 0, tzinfo=UTC)
    fresh = now - timedelta(seconds=25)
    session = SimpleNamespace(
        execute=AsyncMock(return_value=SimpleNamespace(one=lambda: (fresh, False, now)))
    )
    expected = (fresh + RELAY_LIVE - now).total_seconds()
    assert await relay_lapses._next_delay(session) == pytest.approx(expected)  # type: ignore[arg-type]

    overdue = now - RELAY_LIVE - timedelta(seconds=10)
    overdue_session = SimpleNamespace(
        execute=AsyncMock(
            return_value=SimpleNamespace(one=lambda: (overdue, False, now))
        )
    )
    assert await relay_lapses._next_delay(overdue_session) == 0.0  # type: ignore[arg-type]


async def test_consumer_sleeps_indefinitely_when_idle_and_wakes_on_queue_notice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Idle consumer sleeps with delay=None and arms the deadline only after wake."""
    wakes = WorkerWakes()
    wakes.resync()
    monkeypatch.setattr(relay_lapses, "worker_wakes", wakes)

    db_now = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(relay_lapses, "database_now", AsyncMock(return_value=db_now))
    reconcile = AsyncMock(side_effect=[0, 0, 1])
    monkeypatch.setattr(relay_lapses, "reconcile_relay_lapses", reconcile)
    next_delay = AsyncMock(side_effect=[None, 42.5, None])
    monkeypatch.setattr(relay_lapses, "_next_delay", next_delay)

    sessions = [
        SimpleNamespace(commit=AsyncMock()),
        SimpleNamespace(commit=AsyncMock()),
        SimpleNamespace(commit=AsyncMock()),
    ]
    recorded_delays: list[float | None] = []
    wait_started = asyncio.Event()
    stop = asyncio.Event()

    real_wait = relay_lapses.wait_for_change

    async def tracking_wait(
        changed: asyncio.Event, stop_event: asyncio.Event, delay: float | None
    ) -> None:
        recorded_delays.append(delay)
        if len(recorded_delays) == 1:
            wait_started.set()
            await real_wait(changed, stop_event, delay)
            return
        if len(recorded_delays) == 2:
            # Simulate the armed deadline expiring immediately in the test.
            return
        stop_event.set()

    monkeypatch.setattr(relay_lapses, "wait_for_change", tracking_wait)

    task = asyncio.create_task(
        relay_lapses.relay_lapses(_session_factory(sessions), stop)
    )
    await asyncio.wait_for(wait_started.wait(), 1.0)
    assert reconcile.await_count == 1
    assert recorded_delays == [None]

    wakes.receive(None, 0, QUEUE_CHANNEL, relay_lapses.RELAY_LAPSE_SUBJECT)
    await asyncio.wait_for(task, 1.0)

    assert recorded_delays == [None, 42.5, None]
    assert reconcile.await_count == 3
    for session in sessions:
        session.commit.assert_awaited_once()


async def test_consumer_heartbeat_pushes_deadline_before_missed_heartbeat_lapses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A heartbeat pushes the armed deadline out; missing the next lapses the relay."""
    wakes = WorkerWakes()
    wakes.resync()
    monkeypatch.setattr(relay_lapses, "worker_wakes", wakes)

    db_now = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(relay_lapses, "database_now", AsyncMock(return_value=db_now))
    # Pass 1: relay connected (30s left). Pass 2: heartbeat pushed deadline out (150s).
    # Pass 3: no further heartbeat, so reconcile disconnects 1 relay and returns idle.
    reconcile = AsyncMock(side_effect=[0, 0, 1])
    monkeypatch.setattr(relay_lapses, "reconcile_relay_lapses", reconcile)
    monkeypatch.setattr(
        relay_lapses, "_next_delay", AsyncMock(side_effect=[30.0, 150.0, None])
    )

    sessions = [SimpleNamespace(commit=AsyncMock()) for _ in range(3)]
    recorded_delays: list[float | None] = []
    stop = asyncio.Event()

    async def advancing_wait(
        _changed: asyncio.Event, stop_event: asyncio.Event, delay: float | None
    ) -> None:
        recorded_delays.append(delay)
        if delay is None:
            stop_event.set()

    monkeypatch.setattr(relay_lapses, "wait_for_change", advancing_wait)

    await asyncio.wait_for(
        relay_lapses.relay_lapses(_session_factory(sessions), stop), 1.0
    )

    assert recorded_delays == [30.0, 150.0, None]
    assert reconcile.await_count == 3


async def test_consumer_skips_db_when_listener_down_and_backs_off_on_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Listener loss skips DB reads; failures back off and reset after a clean pass."""
    wakes = WorkerWakes()
    monkeypatch.setattr(relay_lapses, "worker_wakes", wakes)

    stop = asyncio.Event()
    rested: list[float] = []
    waits: list[float | None] = []

    async def fake_rest(_stop: asyncio.Event, seconds: float) -> None:
        rested.append(seconds)
        if len(rested) == 4:
            stop.set()

    async def fake_wait(
        _changed: asyncio.Event, _stop: asyncio.Event, delay: float | None
    ) -> None:
        waits.append(delay)
        if len(waits) == 1:
            # Listener reconnects before the next pass.
            wakes.resync()
            return
        if len(waits) == 2:
            return
        stop.set()

    monkeypatch.setattr(relay_lapses, "rest", fake_rest)
    monkeypatch.setattr(relay_lapses, "wait_for_change", fake_wait)

    db_now = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(relay_lapses, "database_now", AsyncMock(return_value=db_now))
    reconcile = AsyncMock(
        side_effect=[
            RuntimeError("db blip 1"),
            RuntimeError("db blip 2"),
            0,
            RuntimeError("db blip 3"),
            RuntimeError("db blip 4"),
        ]
    )
    monkeypatch.setattr(relay_lapses, "reconcile_relay_lapses", reconcile)
    monkeypatch.setattr(relay_lapses, "_next_delay", AsyncMock(return_value=None))

    sessions = [SimpleNamespace(commit=AsyncMock()) for _ in range(6)]
    await asyncio.wait_for(
        relay_lapses.relay_lapses(_session_factory(sessions), stop), 1.0
    )

    assert waits == [None, None]
    assert rested == [
        FIRST_BACKOFF_SECONDS,
        min(LAST_BACKOFF_SECONDS, FIRST_BACKOFF_SECONDS * 2),
        FIRST_BACKOFF_SECONDS,
        min(LAST_BACKOFF_SECONDS, FIRST_BACKOFF_SECONDS * 2),
    ]


def _plugin_request(
    op: PluginOp,
    short_id: str,
    *,
    run_id: str = "run-1",
    proxy_name: str = "models",
    proxy_type: str = "tcp",
    remote_port: int = 40001,
) -> PluginRequest:
    """Build an frps PluginRequest matching the server-plugin wire shape."""
    content: dict[str, object] = {
        "user": {
            "user": short_id,
            "metas": {"token": "secret-token"},
            "run_id": run_id,
        }
    }
    if op is PluginOp.NEW_PROXY:
        content.update(
            proxy_name=proxy_name,
            proxy_type=proxy_type,
            remote_port=remote_port,
        )
    return PluginRequest(op=op, content=content)


async def test_relay_plugin_notifies_queue_channel_on_commit_and_not_on_rollback() -> (
    None
):
    """NewProxy queues pg_notify on QUEUE_CHANNEL; rollback delivers nothing."""
    endpoint = _relay_endpoint(status=EndpointStatus.PENDING)
    short_id = str(endpoint.endpoint_id)[:8]
    store = SimpleNamespace(get=AsyncMock(return_value="secret-token"))
    session = _TransactionalFakeSession(endpoint)
    request = _plugin_request(PluginOp.NEW_PROXY, short_id)

    decision = await relay_plugin.decide(session, store, request)  # type: ignore[arg-type]
    assert decision.reject is False
    assert endpoint.status is EndpointStatus.CONNECTED
    assert session.delivered == []
    assert session.pending == [(QUEUE_CHANNEL, relay_lapses.RELAY_LAPSE_SUBJECT)]

    await session.rollback()
    assert session.delivered == []

    # Re-run from PENDING and commit: notice is delivered only at COMMIT.
    endpoint.status = EndpointStatus.PENDING
    await relay_plugin.decide(session, store, request)  # type: ignore[arg-type]
    assert session.delivered == []
    await session.commit()
    assert session.delivered == [(QUEUE_CHANNEL, relay_lapses.RELAY_LAPSE_SUBJECT)]


async def test_relay_plugin_lapsed_ping_notifies_only_when_restoring_disconnected() -> (
    None
):
    """Lapsed Ping notifies QUEUE_CHANNEL only on DISCONNECTED->CONNECTED."""
    now = datetime.now(UTC)
    store = SimpleNamespace(get=AsyncMock(return_value="secret-token"))

    # 1. Steady-state Ping while CONNECTED: no notifications at all.
    connected = _relay_endpoint(
        status=EndpointStatus.CONNECTED, last_seen_at=now, relay_run_id="run-1"
    )
    steady_session = _TransactionalFakeSession(connected)
    await relay_plugin.decide(
        steady_session,  # type: ignore[arg-type]
        store,  # type: ignore[arg-type]
        _plugin_request(PluginOp.PING, str(connected.endpoint_id)[:8]),
    )
    await steady_session.commit()
    assert steady_session.delivered == []

    # 2. Ping after reconcile marked DISCONNECTED restores CONNECTED and notifies
    # QUEUE_CHANNEL in the same transaction.
    lapsed = _relay_endpoint(
        status=EndpointStatus.DISCONNECTED,
        last_seen_at=now - RELAY_LIVE - timedelta(seconds=30),
        relay_lapsed_at=now - timedelta(seconds=5),
        relay_run_id="run-1",
    )
    restore_session = _TransactionalFakeSession(lapsed)
    await relay_plugin.decide(
        restore_session,  # type: ignore[arg-type]
        store,  # type: ignore[arg-type]
        _plugin_request(PluginOp.PING, str(lapsed.endpoint_id)[:8]),
    )
    assert restore_session.delivered == []
    await restore_session.commit()
    assert lapsed.status is EndpointStatus.CONNECTED
    assert restore_session.delivered == [
        (QUEUE_CHANNEL, relay_lapses.RELAY_LAPSE_SUBJECT)
    ]

    # 3. Ping recovering a lapsed relay before reconcile ran (was_connected=True):
    # emits LIVE_CHANNEL for owner UI, does not need a QUEUE_CHANNEL wake.
    pre_reconcile = _relay_endpoint(
        status=EndpointStatus.CONNECTED,
        last_seen_at=now - RELAY_LIVE - timedelta(seconds=30),
        relay_run_id="run-1",
    )
    pre_session = _TransactionalFakeSession(pre_reconcile)
    await relay_plugin.decide(
        pre_session,  # type: ignore[arg-type]
        store,  # type: ignore[arg-type]
        _plugin_request(PluginOp.PING, str(pre_reconcile.endpoint_id)[:8]),
    )
    await pre_session.commit()
    assert pre_session.delivered == [(LIVE_CHANNEL, "endpoints:relay-owner")]


async def test_refresh_endpoint_notifies_only_on_relay_transition_and_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """refresh_endpoint queues QUEUE_CHANNEL notify on relay->CONNECTED only."""
    monkeypatch.setattr(endpoints, "_lock", AsyncMock())
    monkeypatch.setattr(endpoints, "_aliases_taken", AsyncMock(return_value=set()))
    monkeypatch.setattr(endpoints, "_aliases_held", AsyncMock(return_value=set()))
    monkeypatch.setattr(
        endpoints, "_invalidate_studio_lane_facts", AsyncMock(return_value=0)
    )
    settings = SimpleNamespace(relay_host="127.0.0.1")
    prior = (
        datetime.now(UTC),
        endpoints.ProbeTarget("http://127.0.0.1:40001", None),
        endpoints.ProbeResult(ServerKind.OPENAI_COMPATIBLE, (), False),
    )

    # 1. Relay transitioning PENDING -> CONNECTED, then rolled back: delivers nothing.
    relay_rb = _relay_endpoint(status=EndpointStatus.PENDING)
    rb_session = _TransactionalFakeSession(relay_rb)
    await endpoints.refresh_endpoint(
        rb_session,  # type: ignore[arg-type]
        Mock(),
        settings,  # type: ignore[arg-type]
        None,
        relay_rb,
        prior_probe=prior,
    )
    assert rb_session.delivered == []
    assert rb_session.pending == [(QUEUE_CHANNEL, relay_lapses.RELAY_LAPSE_SUBJECT)]
    await rb_session.rollback()
    assert rb_session.delivered == []

    # 2. Relay transitioning PENDING -> CONNECTED, then committed: delivers on commit.
    relay_ok = _relay_endpoint(status=EndpointStatus.PENDING)
    ok_session = _TransactionalFakeSession(relay_ok)
    await endpoints.refresh_endpoint(
        ok_session,  # type: ignore[arg-type]
        Mock(),
        settings,  # type: ignore[arg-type]
        None,
        relay_ok,
        prior_probe=prior,
    )
    assert ok_session.delivered == []
    await ok_session.commit()
    assert ok_session.delivered == [(QUEUE_CHANNEL, relay_lapses.RELAY_LAPSE_SUBJECT)]

    # 3. Already-CONNECTED relay refresh: no wake needed.
    relay_same = _relay_endpoint(
        status=EndpointStatus.CONNECTED,
        last_seen_at=datetime.now(UTC) - timedelta(seconds=5),
    )
    same_session = _TransactionalFakeSession(relay_same)
    await endpoints.refresh_endpoint(
        same_session,  # type: ignore[arg-type]
        Mock(),
        settings,  # type: ignore[arg-type]
        None,
        relay_same,
        prior_probe=prior,
    )
    await same_session.commit()
    assert same_session.delivered == []

    # 4. Public URL endpoint transitioning PENDING -> CONNECTED: no relay wake.
    public = _relay_endpoint(
        status=EndpointStatus.PENDING, access=EndpointAccess.PUBLIC_URL
    )
    pub_session = _TransactionalFakeSession(public)
    await endpoints.refresh_endpoint(
        pub_session,  # type: ignore[arg-type]
        Mock(),
        settings,  # type: ignore[arg-type]
        None,
        public,
        prior_probe=prior,
    )
    await pub_session.commit()
    assert pub_session.delivered == []


_NOW = datetime(2026, 12, 2, 12, tzinfo=UTC)
_MADE_UP_PEM = "-----BEGIN CERTIFICATE-----\nmade-up\n-----END CERTIFICATE-----\n"


def test_connected_relay_with_no_heartbeat_is_disconnected() -> None:
    """A connected relay that has never been seen reads as disconnected."""
    endpoint = _relay_endpoint(status=EndpointStatus.CONNECTED, last_seen_at=None)
    assert endpoints.effective_status(endpoint, _NOW) is EndpointStatus.DISCONNECTED


def test_connected_relay_older_than_relay_live_is_disconnected() -> None:
    """A heartbeat older than RELAY_LIVE disconnects a connected relay."""
    seen = _NOW - RELAY_LIVE - timedelta(seconds=1)
    endpoint = _relay_endpoint(status=EndpointStatus.CONNECTED, last_seen_at=seen)
    assert endpoints.effective_status(endpoint, _NOW) is EndpointStatus.DISCONNECTED


def test_connected_relay_at_relay_live_stays_connected() -> None:
    """A heartbeat exactly RELAY_LIVE old is still inside the window."""
    endpoint = _relay_endpoint(
        status=EndpointStatus.CONNECTED, last_seen_at=_NOW - RELAY_LIVE
    )
    assert endpoints.effective_status(endpoint, _NOW) is EndpointStatus.CONNECTED


def test_fresh_relay_stays_connected() -> None:
    """A heartbeat inside RELAY_LIVE leaves a connected relay connected."""
    endpoint = _relay_endpoint(
        status=EndpointStatus.CONNECTED,
        last_seen_at=_NOW - timedelta(seconds=1),
    )
    assert endpoints.effective_status(endpoint, _NOW) is EndpointStatus.CONNECTED


def test_public_endpoint_without_heartbeat_stays_connected() -> None:
    """The heartbeat rule applies to relays; a public URL keeps its status."""
    endpoint = _relay_endpoint(
        status=EndpointStatus.CONNECTED,
        last_seen_at=None,
        access=EndpointAccess.PUBLIC_URL,
    )
    assert endpoints.effective_status(endpoint, _NOW) is EndpointStatus.CONNECTED


def test_pending_relay_keeps_pending() -> None:
    """A relay that is not connected is not rewritten as disconnected."""
    endpoint = _relay_endpoint(status=EndpointStatus.PENDING, last_seen_at=None)
    assert endpoints.effective_status(endpoint, _NOW) is EndpointStatus.PENDING


def _live_endpoint(
    *,
    last_seen_at: datetime | None = None,
    access: EndpointAccess = EndpointAccess.RELAY,
) -> ModelEndpoint:
    """A connected endpoint whose probe is fresh unless a test overrides it."""
    endpoint = _relay_endpoint(
        status=EndpointStatus.CONNECTED, last_seen_at=last_seen_at, access=access
    )
    endpoint.last_probe_at = _NOW - timedelta(minutes=1)
    return endpoint


def test_revoked_endpoint_is_not_live() -> None:
    """A revoked_at refuses a row that otherwise still says connected."""
    endpoint = _live_endpoint(last_seen_at=_NOW)
    endpoint.revoked_at = _NOW
    assert endpoints.endpoint_is_live(endpoint, _NOW) is False


def test_relay_with_no_probe_is_not_live() -> None:
    """A heartbeating relay with no probe is not runnable."""
    endpoint = _live_endpoint(last_seen_at=_NOW)
    endpoint.last_probe_at = None
    assert endpoints.endpoint_is_live(endpoint, _NOW) is False


def test_relay_probe_at_catalog_stale_is_live() -> None:
    """A relay probe exactly CATALOG_STALE old is still runnable."""
    endpoint = _live_endpoint(last_seen_at=_NOW)
    endpoint.last_probe_at = _NOW - endpoints.CATALOG_STALE
    assert endpoints.endpoint_is_live(endpoint, _NOW) is True


def test_relay_probe_past_catalog_stale_is_not_live() -> None:
    """A relay probe older than CATALOG_STALE is not runnable."""
    endpoint = _live_endpoint(last_seen_at=_NOW)
    endpoint.last_probe_at = _NOW - endpoints.CATALOG_STALE - timedelta(seconds=1)
    assert endpoints.endpoint_is_live(endpoint, _NOW) is False


def test_public_probe_past_catalog_fresh_is_not_live() -> None:
    """A public probe uses the fresh window, which is shorter than stale."""
    endpoint = _live_endpoint(last_seen_at=None, access=EndpointAccess.PUBLIC_URL)
    endpoint.last_probe_at = _NOW - endpoints.CATALOG_FRESH - timedelta(seconds=1)
    assert endpoints.endpoint_is_live(endpoint, _NOW) is False


def test_public_probe_at_catalog_fresh_is_live() -> None:
    """A public probe exactly CATALOG_FRESH old is still runnable."""
    endpoint = _live_endpoint(last_seen_at=None, access=EndpointAccess.PUBLIC_URL)
    endpoint.last_probe_at = _NOW - endpoints.CATALOG_FRESH
    assert endpoints.endpoint_is_live(endpoint, _NOW) is True


def _ca_settings(path: str | None) -> SimpleNamespace:
    """Settings whose relay CA path is the only field the reader uses."""
    return SimpleNamespace(relay=SimpleNamespace(tls_ca_file=path))


def test_relay_ca_pem_refuses_when_unconfigured() -> None:
    """Registration is refused when the platform has no TLS CA path."""
    with pytest.raises(endpoints.EndpointRefused, match="no TLS CA"):
        endpoints._relay_ca_pem(_ca_settings(None))


def test_relay_ca_pem_refuses_unreadable(tmp_path: Path) -> None:
    """Registration is refused when the configured CA path cannot be read."""
    missing = tmp_path / "missing.pem"
    with pytest.raises(endpoints.EndpointRefused, match="unreadable"):
        endpoints._relay_ca_pem(_ca_settings(str(missing)))


def test_relay_ca_pem_refuses_a_non_utf8_file(tmp_path: Path) -> None:
    """A CA file that is not UTF-8 is refused as unreadable."""
    path = tmp_path / "ca.pem"
    path.write_bytes(b"\xff\xfe not utf-8")
    with pytest.raises(endpoints.EndpointRefused, match="unreadable"):
        endpoints._relay_ca_pem(_ca_settings(str(path)))


def test_relay_ca_pem_refuses_a_non_pem(tmp_path: Path) -> None:
    """A file without a certificate header is refused."""
    path = tmp_path / "ca.txt"
    path.write_text("not a certificate\n", encoding="utf-8")
    with pytest.raises(endpoints.EndpointRefused, match="not a PEM"):
        endpoints._relay_ca_pem(_ca_settings(str(path)))


def test_relay_ca_pem_returns_a_pem(tmp_path: Path) -> None:
    """A PEM bundle is returned as the text the connector pins."""
    path = tmp_path / "ca.pem"
    path.write_text(_MADE_UP_PEM, encoding="utf-8")
    assert endpoints._relay_ca_pem(_ca_settings(str(path))) == _MADE_UP_PEM


# Review note: these decisions stay in this file. The STA-272C ruling adds them
# where endpoints are already covered, not in a new test module. Each case is a
# separate decision, so they are not one parameterized table. The file crosses
# 1,000 lines because that ruling put them here.
_MOMENT = datetime(2026, 12, 3, 13, tzinfo=UTC)
_FRESH = timedelta(minutes=30)
_PROTOCOL = "openai_compatible"


def _facts(**overrides: Any) -> endpoints.SelfHostedAliasFacts:
    """A certified self-hosted alias with the fields admission reads."""
    values: dict[str, Any] = {
        "alias": "sh-made-up",
        "model_id": "made-up",
        "endpoint_id": uuid4(),
        "endpoint_label": "bench",
        "judge_certified": True,
        "quantization": "Q4_K_M",
        "requires_quantization": False,
        "parallel_slots": 1,
        "loaded": True,
        "lane_bearing": False,
    }
    values.update(overrides)
    return endpoints.SelfHostedAliasFacts(**values)


def _model(**overrides: object) -> EndpointModel:
    """An unsaved model row with the columns the refusal and rename read."""
    row = EndpointModel(
        endpoint_id=uuid4(),
        model_id="made-up-model",
        display_name="Made up",
        gateway_alias="sh-made-up",
        quantization_unrecognized=False,
    )
    for key, value in overrides.items():
        setattr(row, key, value)
    return row


def _host_settings() -> Any:
    """Settings whose relay host is the only field a base URL reads."""
    return SimpleNamespace(relay=SimpleNamespace(internal_host="relay.internal"))


class _PassingJudge:
    """A transport whose completion is the fixed grading probe, passed."""

    async def post(
        self, _url: str, *, headers: Mapping[str, str], json_body: Mapping[str, Any]
    ) -> tuple[int, bytes]:
        """Return one schema-valid pass."""
        del headers, json_body
        content = json.dumps({"verdict": "pass", "reason": "ready"})
        body = json.dumps({"choices": [{"message": {"content": content}}]}).encode()
        return 200, body


class _FailingJudge:
    """A transport whose completion is the fixed grading probe, failed."""

    async def post(
        self, _url: str, *, headers: Mapping[str, str], json_body: Mapping[str, Any]
    ) -> tuple[int, bytes]:
        """Return one schema-valid fail."""
        del headers, json_body
        content = json.dumps({"verdict": "fail", "reason": "not ready"})
        body = json.dumps({"choices": [{"message": {"content": content}}]}).encode()
        return 200, body


class _RaisingJudge:
    """A transport whose completion raises before a verdict is read."""

    async def post(
        self, _url: str, *, headers: Mapping[str, str], json_body: Mapping[str, Any]
    ) -> tuple[int, bytes]:
        """Fail the probe after the key has been minted."""
        del headers, json_body
        raise RuntimeError("made-up judge failure")


class _CertifyProxy:
    """A gateway that issues one key and records when that key is revoked."""

    def __init__(
        self, *, revoke_error: bool = False, revoke_raises: BaseException | None = None
    ) -> None:
        """Start with no minted key. *revoke_error* is the gateway failure."""
        self.base_url = "https://gateway.invalid"
        self.revoke_error = revoke_error
        self.revoke_raises = revoke_raises
        self.minted: list[dict[str, Any]] = []
        self.revoked: list[str] = []

    async def mint_scoped_key(self, **kwargs: object) -> VirtualKeyGrant:
        """Remember the request and hand back a made-up key."""
        self.minted.append(dict(kwargs))
        return VirtualKeyGrant(
            secret=SecretStr("made-up-certify-key"),
            token_id="made-up-token",
            key_alias="made-up-certify",
        )

    async def revoke_virtual_key(self, token_id: str) -> None:
        """Remember the key the certification gives back."""
        self.revoked.append(token_id)
        if self.revoke_error:
            raise LiteLlmProxyError("made-up revoke failure")
        if self.revoke_raises is not None:
            raise self.revoke_raises


class _SamplingProxy:
    """A gateway that records a sampling registration, or refuses it."""

    def __init__(self, *, refuse: bool = False) -> None:
        """Start with no registration. *refuse* makes the gateway reject it."""
        self.refuse = refuse
        self.registered: list[Any] = []

    async def add_model(self, registration: Any) -> None:
        """Record the deployment, or refuse it."""
        if self.refuse:
            raise LiteLlmProxyError("made-up refusal")
        self.registered.append(registration)


def _freeze(monkeypatch: pytest.MonkeyPatch, moment: datetime) -> None:
    """Make the endpoint module's clock return one aware moment."""
    monkeypatch.setattr(
        endpoints, "datetime", SimpleNamespace(now=lambda _tz=None: moment)
    )


def test_unknown_quantization_is_refused_before_certification() -> None:
    """An unknown GGUF build is refused even when the model is also uncertified."""
    facts = _facts(requires_quantization=True, judge_certified=False)
    assert endpoints.judge_admission_refusal(facts) == (
        "self-hosted GGUF judge quantization is unknown; "
        "refresh the endpoint or declare it"
    )


def test_an_uncertified_judge_is_refused() -> None:
    """A known build still needs a passed certify-judge probe."""
    facts = _facts(judge_certified=False)
    assert endpoints.judge_admission_refusal(facts) == (
        "self-hosted judge model is not certified; run certify-judge first"
    )


def test_a_model_over_the_copied_budget_is_refused() -> None:
    """A certified model whose copied settings exceed the budget is refused."""
    facts = _facts(copied_over_budget=True)
    assert (
        endpoints.judge_admission_refusal(facts) == endpoints.OVER_COPIED_BUDGET_REFUSAL
    )


def test_a_certified_judge_with_a_known_build_is_admitted() -> None:
    """A certified model inside the copied budget is admitted."""
    assert endpoints.judge_admission_refusal(_facts()) is None


def test_a_known_build_needs_no_reproducibility_refusal() -> None:
    """A stored build stands in for the format hint."""
    row = _model(quantization="Q4_K_M", model_format="gguf")
    assert endpoints.model_reproducibility_refusal(row) is None


def test_a_rejected_build_is_refused() -> None:
    """A build the vocabulary rejected is refused until the owner declares one."""
    row = _model(quantization_unrecognized=True, model_format="gguf")
    refusal = endpoints.model_reproducibility_refusal(row)
    assert refusal is not None
    assert "does not recognize" in refusal


def test_an_unknown_gguf_build_is_refused() -> None:
    """A GGUF model with no build is refused."""
    refusal = endpoints.model_reproducibility_refusal(_model(model_format="gguf"))
    assert refusal is not None
    assert "quantization is unknown" in refusal


def test_a_non_gguf_model_needs_no_quantization() -> None:
    """A known other format is not asked for a GGUF build."""
    row = _model(model_format="safetensors")
    assert endpoints.model_reproducibility_refusal(row) is None


def test_frozen_quantization_is_reported_when_it_differs() -> None:
    """A frozen build that is not the model's now is one difference."""
    facts = _facts(quantization="Q4_K_M", context_length=None, sampling=None)
    found = endpoints.frozen_differences(
        facts,
        quantization="Q8_0",
        context_length=None,
        sampling=None,
        load_settings=None,
        parallel_slots=1,
        protocol=_PROTOCOL,
    )
    assert [
        (item.field, item.frozen, item.current, item.defines_round) for item in found
    ] == [("quantization", "Q8_0", "Q4_K_M", True)]


def test_frozen_context_length_is_reported_when_it_differs() -> None:
    """A frozen context window that is not the model's now is one difference."""
    facts = _facts(quantization="Q4_K_M", context_length=4096, sampling=None)
    found = endpoints.frozen_differences(
        facts,
        quantization="Q4_K_M",
        context_length=8192,
        sampling=None,
        load_settings=None,
        parallel_slots=1,
        protocol=_PROTOCOL,
    )
    windows = [item for item in found if item.field == "context_length"]
    assert [(item.frozen, item.current, item.defines_round) for item in windows] == [
        (8192, 4096, True)
    ]


def test_matching_frozen_facts_have_no_differences() -> None:
    """Equal build, sampling, settings and lanes report nothing."""
    facts = _facts(quantization="Q4_K_M", context_length=4096, sampling=None)
    found = endpoints.frozen_differences(
        facts,
        quantization="Q4_K_M",
        context_length=4096,
        sampling=None,
        load_settings=None,
        parallel_slots=1,
        protocol=_PROTOCOL,
    )
    assert found == []


def test_a_lane_change_does_not_define_a_round() -> None:
    """Parallel slots are reported and do not split a round."""
    facts = _facts(quantization="Q4_K_M", parallel_slots=1)
    found = endpoints.frozen_differences(
        facts,
        quantization="Q4_K_M",
        context_length=None,
        sampling=None,
        load_settings=None,
        parallel_slots=2,
        protocol=_PROTOCOL,
    )
    lanes = [item for item in found if item.field == "parallel_slots"]
    assert [(item.frozen, item.current, item.defines_round) for item in lanes] == [
        (2, 1, False)
    ]


def test_a_load_setting_keeps_its_round_flag() -> None:
    """A copied load setting reports whether it defines a round."""
    facts = _facts(quantization="Q4_K_M", load_settings={"speculative_type": "draft"})
    found = endpoints.frozen_differences(
        facts,
        quantization="Q4_K_M",
        context_length=None,
        sampling=None,
        load_settings={"speculative_type": "eagle"},
        parallel_slots=1,
        protocol=_PROTOCOL,
    )
    settings = [item for item in found if item.field == "speculative_type"]
    assert [(item.frozen, item.current, item.defines_round) for item in settings] == [
        ("eagle", "draft", False)
    ]


def test_frozen_sampling_is_compared_to_what_the_protocol_carries() -> None:
    """A frozen temperature the model no longer uses is reported."""
    facts = _facts(quantization="Q4_K_M", sampling={"temperature": 0.2})
    found = endpoints.frozen_differences(
        facts,
        quantization="Q4_K_M",
        context_length=None,
        sampling=None,
        load_settings=None,
        parallel_slots=1,
        protocol=_PROTOCOL,
    )
    temperatures = [item for item in found if item.field == "temperature"]
    assert [
        (item.frozen, item.current, item.defines_round) for item in temperatures
    ] == [(None, 0.2, True)]


def test_judge_sampling_carries_the_named_model() -> None:
    """The named self-hosted judge keeps the values its protocol sends."""
    facts = {"judge": _facts(sampling={"temperature": 0.2, "top_k": 40})}
    assert endpoints.judge_sampling(facts, "judge") == {"temperature": 0.2, "top_k": 40}


def test_judge_sampling_is_absent_when_the_model_is_not_self_hosted() -> None:
    """A missing judge, or one the catalog does not name, carries nothing."""
    facts = {"judge": _facts()}
    assert endpoints.judge_sampling(facts, None) is None
    assert endpoints.judge_sampling(facts, "other") is None


def test_a_public_endpoint_uses_its_url() -> None:
    """A public endpoint's base URL is the URL it registered."""
    endpoint = _relay_endpoint(access=EndpointAccess.PUBLIC_URL)
    endpoint.public_url = "https://made-up.example/v1"
    endpoint.slot = None
    assert endpoints.base_url_for(endpoint, _host_settings()) == (
        "https://made-up.example/v1"
    )


def test_a_relay_without_a_slot_has_no_base_url() -> None:
    """A relay that has not been given a port has no base URL."""
    endpoint = _relay_endpoint()
    endpoint.slot = None
    assert endpoints.base_url_for(endpoint, _host_settings()) is None


def test_a_relay_slot_builds_an_internal_url() -> None:
    """A relay slot's base URL is the platform host and the assigned port."""
    endpoint = _relay_endpoint()
    assert endpoints.base_url_for(endpoint, _host_settings()) == (
        "http://relay.internal:40001"
    )


def test_deployment_names_are_the_alias_alone() -> None:
    """A row with no legacy name deploys under its alias only."""
    row = _model(gateway_alias="sh-current")
    assert endpoints._deployment_names(row) == ("sh-current",)


def test_deployment_names_keep_a_legacy_alias() -> None:
    """A legacy name stays deployed beside the current alias."""
    row = _model(gateway_alias="sh-current", legacy_gateway_alias="sh-old")
    assert endpoints._deployment_names(row) == ("sh-current", "sh-old")


def test_a_fitting_alias_is_kept() -> None:
    """A name that already fits the build is left in place."""
    row = _model(quantization="Q4_K_M")
    fitting = endpoints.gateway_alias(row.endpoint_id, row.model_id, "Q4_K_M")
    row.gateway_alias = fitting
    assert endpoints._realias(row, set(), set(), build_changed=False) is None
    assert row.gateway_alias == fitting


def test_a_held_alias_waits() -> None:
    """A name a running job holds is not renamed."""
    row = _model(quantization="Q4_K_M", gateway_alias="sh-held-name")
    assert endpoints._realias(row, set(), {"sh-held-name"}, build_changed=True) is None
    assert row.gateway_alias == "sh-held-name"


def test_a_held_alias_still_retires_a_legacy_name() -> None:
    """A held name stays, and a legacy name the build left behind is retired."""
    row = _model(
        quantization="Q4_K_M",
        gateway_alias="sh-held-name",
        legacy_gateway_alias="sh-old-name",
    )
    rename = endpoints._realias(row, set(), {"sh-held-name"}, build_changed=True)
    assert rename is not None
    assert rename.retire == ["sh-old-name"]
    assert row.gateway_alias == "sh-held-name"
    assert row.legacy_gateway_alias is None


def test_a_legacy_name_is_retired_when_the_build_changes() -> None:
    """A build change drops a legacy name no running job holds."""
    row = _model(quantization="Q4_K_M", legacy_gateway_alias="sh-old-name")
    row.gateway_alias = endpoints.gateway_alias(row.endpoint_id, row.model_id, "Q4_K_M")
    rename = endpoints._realias(row, set(), set(), build_changed=True)
    assert rename is not None
    assert rename.retire == ["sh-old-name"]
    assert row.legacy_gateway_alias is None


def test_the_pre_quant_name_is_kept_when_the_build_is_unchanged() -> None:
    """The old derivation becomes the legacy name when the build did not change."""
    row = _model(quantization="Q4_K_M")
    previous = endpoints.legacy_gateway_alias(row.endpoint_id, row.model_id)
    row.gateway_alias = previous
    rename = endpoints._realias(row, set(), set(), build_changed=False)
    expected = endpoints.gateway_alias(row.endpoint_id, row.model_id, "Q4_K_M")
    assert rename is not None
    assert rename.retire == []
    assert row.gateway_alias == expected
    assert row.legacy_gateway_alias == previous


def test_a_changed_build_replaces_an_unfitting_alias() -> None:
    """A build change replaces an alias that no longer fits and retires it."""
    row = _model(quantization="Q4_K_M", gateway_alias="sh-previous-build")
    rename = endpoints._realias(row, set(), set(), build_changed=True)
    expected = endpoints.gateway_alias(row.endpoint_id, row.model_id, "Q4_K_M")
    assert rename is not None
    assert row.gateway_alias == expected
    assert rename.retire == ["sh-previous-build"]


def test_claim_left_is_half_the_reprobe_backoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A claim dated now has half the reprobe backoff left."""
    _freeze(monkeypatch, _MOMENT)
    left = endpoints._claim_left(_MOMENT)
    assert left == endpoints.REPROBE_BACKOFF.total_seconds() / 2


def test_claim_left_is_zero_once_half_the_backoff_has_passed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A claim older than half the backoff has no time left."""
    _freeze(monkeypatch, _MOMENT)
    claimed = _MOMENT - endpoints.REPROBE_BACKOFF / 2 - timedelta(seconds=1)
    assert endpoints._claim_left(claimed) == 0.0


def _due(monkeypatch: pytest.MonkeyPatch, **overrides: object) -> ModelEndpoint:
    """A connected relay whose last probe is older than the fresh window."""
    _freeze(monkeypatch, _MOMENT)
    endpoint = _relay_endpoint(status=EndpointStatus.CONNECTED)
    endpoint.revoked_at = None
    endpoint.probe_reason = None
    endpoint.last_probe_at = _MOMENT - _FRESH - timedelta(seconds=1)
    for key, value in overrides.items():
        setattr(endpoint, key, value)
    return endpoint


def test_a_stale_connected_relay_is_reprobed(monkeypatch: pytest.MonkeyPatch) -> None:
    """A connected relay with no stored reason is due once its probe is stale."""
    assert endpoints._reprobe_candidate(_due(monkeypatch), _FRESH) is True


def test_a_probe_exactly_one_window_old_is_not_due(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A probe as old as the window, and no older, waits."""
    endpoint = _due(monkeypatch, last_probe_at=_MOMENT - _FRESH)
    assert endpoints._reprobe_candidate(endpoint, _FRESH) is False


def test_a_revoked_relay_is_not_reprobed(monkeypatch: pytest.MonkeyPatch) -> None:
    """A revoked relay is not a re-probe candidate."""
    endpoint = _due(monkeypatch, revoked_at=_MOMENT)
    assert endpoints._reprobe_candidate(endpoint, _FRESH) is False


def test_a_disconnected_relay_is_not_reprobed(monkeypatch: pytest.MonkeyPatch) -> None:
    """A relay that is not connected is not a re-probe candidate."""
    endpoint = _due(monkeypatch, status=EndpointStatus.PENDING)
    assert endpoints._reprobe_candidate(endpoint, _FRESH) is False


def test_a_relay_with_a_stored_probe_reason_is_not_reprobed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stored probe reason keeps the relay off the re-probe list."""
    endpoint = _due(monkeypatch, probe_reason="catalog drift")
    assert endpoints._reprobe_candidate(endpoint, _FRESH) is False


def test_a_relay_that_has_never_been_probed_is_not_reprobed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A relay with no probe time is not treated as stale."""
    endpoint = _due(monkeypatch, last_probe_at=None)
    assert endpoints._reprobe_candidate(endpoint, _FRESH) is False


# Review note: these session cases stay in this file. The STA-272D ruling adds
# them where endpoints are already covered. The re-probe WHERE and the advisory
# locks are executed, not pinned: the session answers by the selected column,
# and the asserts are the ids, the count, and the refusal.
_KEY = "sk-made-up-key"


def _relay_settings(ca_file: str, *, enabled: bool = True) -> Any:
    """Relay settings complete enough to register, apart from *enabled*."""
    return SimpleNamespace(
        relay=SimpleNamespace(
            enabled=enabled,
            public_host="relay.made-up.example",
            public_port=7000,
            internal_host="relay.internal",
            tls_ca_file=ca_file,
            port_range="40000-40002",
        )
    )


def _ca_file(tmp_path: Path) -> str:
    """A PEM file the relay registration check accepts."""
    path = tmp_path / "ca.pem"
    path.write_text("-----BEGIN CERTIFICATE-----\nmade-up\n", encoding="utf-8")
    return str(path)


async def _register(
    session: Any, store: MemoryStore, settings: Any, **kwargs: Any
) -> Any:
    """Register one endpoint for a fixed user, with no gateway proxy."""
    return await endpoints.create_endpoint(
        session,
        store,
        settings,
        user_id="owner",
        label=None,
        **kwargs,
    )


class _AskedTransport:
    """Records each probe request and then times out, so no server is contacted."""

    def __init__(self) -> None:
        """Start with no requests."""
        self.asked: list[str] = []

    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        resolved_ip: str,
        server_hostname: str,
        json_body: Mapping[str, Any] | None = None,
    ) -> HttpResponse:
        """Remember *url* and time out before a response is read."""
        del method, headers, resolved_ip, server_hostname, json_body
        self.asked.append(url)
        raise TimeoutError


class _PublicResolver(endpoints.Resolver):
    """Resolves every host to one public address."""

    async def resolve(self, host: str) -> tuple[str, ...]:
        """One globally routable address, so a public URL is allowed to be probed."""
        del host
        return ("1.1.1.1",)


def _public_endpoint(**overrides: object) -> ModelEndpoint:
    """A public endpoint row a re-probe read returns."""
    endpoint = _relay_endpoint(
        status=EndpointStatus.CONNECTED, access=EndpointAccess.PUBLIC_URL
    )
    endpoint.public_url = "https://made-up.example/v1"
    endpoint.slot = None
    endpoint.connector_secret_ref = None
    endpoint.revoked_at = None
    endpoint.probe_reason = None
    endpoint.probe_requested_at = None
    endpoint.last_probe_at = _MOMENT - endpoints.CATALOG_FRESH - timedelta(seconds=1)
    for key, value in overrides.items():
        setattr(endpoint, key, value)
    return endpoint


# Review note: the no-time claim needs the claim instant and one minute later,
# because _claim_left reads the clock again. A lost claim's fall-through needs
# one later moment inside the fresh window, so refresh stands down. Extra reads
# stay on the last moment.
def _moments(monkeypatch: pytest.MonkeyPatch, moments: list[datetime]) -> None:
    """Make the endpoint clock return each moment, then stay on the last one."""
    pending = iter(moments)
    last = moments[-1]

    def now(_tz: object = None) -> datetime:
        """The next scripted moment."""
        nonlocal last
        last = next(pending, last)
        return last

    monkeypatch.setattr(endpoints, "datetime", SimpleNamespace(now=now))


async def test_a_refused_public_url_leaves_no_secret() -> None:
    """A public URL the policy rejects is refused and its key is destroyed."""
    store = MemoryStore()
    with pytest.raises(endpoints.EndpointRefused, match="HTTPS origin"):
        await _register(
            endpoint_session(),
            store,
            _host_settings(),
            access=EndpointAccess.PUBLIC_URL,
            public_url="http://made-up.example/v1",
            upstream_api_key=_KEY,
        )
    assert store.held == {}
    assert store.destroyed == store.issued
    assert store.issued


async def test_a_public_endpoint_needs_an_https_url() -> None:
    """A public endpoint with no URL is refused before a row is inserted."""
    with pytest.raises(
        endpoints.EndpointRefused, match="a public endpoint needs its HTTPS URL"
    ):
        await _register(
            endpoint_session(),
            MemoryStore(),
            _host_settings(),
            access=EndpointAccess.PUBLIC_URL,
            public_url="",
        )


async def test_a_public_endpoint_keeps_its_validated_url() -> None:
    """A public registration keeps the stripped URL and no connector bundle."""
    endpoint, bundle = await _register(
        endpoint_session(),
        MemoryStore(),
        _host_settings(),
        access=EndpointAccess.PUBLIC_URL,
        public_url="https://made-up.example/v1/",
    )
    assert bundle is None
    assert endpoint.public_url == "https://made-up.example/v1"
    assert endpoint.label == "Public model server"


async def test_a_relay_endpoint_is_refused_when_the_relay_is_off(
    tmp_path: Path,
) -> None:
    """A relay registration is refused while the platform relay is disabled."""
    with pytest.raises(endpoints.EndpointRefused, match="relay is not configured"):
        await _register(
            endpoint_session(port=40000),
            MemoryStore(),
            _relay_settings(_ca_file(tmp_path), enabled=False),
            access=EndpointAccess.RELAY,
            local_port=11434,
        )


async def test_a_relay_endpoint_needs_a_local_port(tmp_path: Path) -> None:
    """A relay registration without a local port is refused."""
    with pytest.raises(
        endpoints.EndpointRefused, match="needs the server's local port"
    ):
        await _register(
            endpoint_session(port=40000),
            MemoryStore(),
            _relay_settings(_ca_file(tmp_path)),
            access=EndpointAccess.RELAY,
            local_port=0,
        )


async def test_a_relay_endpoint_carries_the_assigned_port(tmp_path: Path) -> None:
    """The bundle reports the port the slot read returned."""
    store = MemoryStore()
    endpoint, bundle = await _register(
        endpoint_session(port=40000),
        store,
        _relay_settings(_ca_file(tmp_path)),
        access=EndpointAccess.RELAY,
        local_port=11434,
    )
    assert bundle is not None
    # Review note: 40000 is the port the unpatched slot read returns. Setting
    # assigned_port to 0, or adding one to it, fails this assert.
    assert bundle.assigned_port == 40000
    assert bundle.relay_host == "relay.made-up.example"
    assert "BEGIN CERTIFICATE" in bundle.ca_pem
    ref = endpoint.connector_secret_ref
    assert ref == store.issued[0]
    assert store.held[ref] in bundle.frpc_toml
    assert endpoint.label == "Self-hosted server"
    assert store.destroyed == []


async def test_a_relay_with_no_free_port_destroys_its_token(tmp_path: Path) -> None:
    """A relay registration that finds no free port destroys the token it stored."""
    store = MemoryStore()
    with pytest.raises(endpoints.EndpointRefused, match="no free relay port"):
        await _register(
            endpoint_session(port=None),
            store,
            _relay_settings(_ca_file(tmp_path)),
            access=EndpointAccess.RELAY,
            local_port=11434,
        )
    assert store.held == {}
    assert store.destroyed == store.issued
    assert store.issued


async def test_a_stale_endpoint_is_handed_to_defer() -> None:
    """Each id the stale read returns is handed to defer."""
    endpoint_id = uuid4()
    handed: list[Any] = []
    result = await endpoints.reprobe_stale_endpoints(
        endpoint_session(endpoint_ids=[endpoint_id]),
        MemoryStore(),
        _host_settings(),
        None,
        user_id="owner",
        defer=lambda *_args: handed.append(_args),
        sessions=session_factory(endpoint_session()),
    )
    assert result == 1
    assert [item[2] for item in handed] == [f"re-probe of {endpoint_id}"]
    assert endpoint_id in handed[0][1].args


async def test_reprobe_reports_how_many_endpoints_it_hands_off() -> None:
    """The count matches the stale ids, and each id is bound into its deferred call."""
    ids = [uuid4(), uuid4()]
    handed: list[Any] = []
    result = await endpoints.reprobe_stale_endpoints(
        endpoint_session(endpoint_ids=ids),
        MemoryStore(),
        _host_settings(),
        None,
        user_id="owner",
        defer=lambda *_args: handed.append(_args),
        sessions=session_factory(endpoint_session()),
    )
    assert result == 2
    assert [arg for item in handed for arg in item[1].args if arg in ids] == ids


async def _reprobe(
    monkeypatch: pytest.MonkeyPatch,
    endpoint: ModelEndpoint,
    *,
    claim: Any,
    moments: list[datetime],
) -> _AskedTransport:
    """Run one re-probe of *endpoint* and return the transport it could ask."""
    _moments(monkeypatch, moments)
    transport = _AskedTransport()
    session = endpoint_session(endpoint=endpoint, claim=claim)
    await endpoints._reprobe(
        session_factory(session),
        MemoryStore(),
        _host_settings(),
        None,
        endpoint.endpoint_id,
        user_id=endpoint.user_id,
        gate=asyncio.Semaphore(1),
        transport=transport,
        resolver=_PublicResolver(),
    )
    return transport


async def test_a_revoked_endpoint_is_not_probed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A revoked endpoint is left alone and its server is not asked."""
    endpoint = _public_endpoint(revoked_at=_MOMENT, status=EndpointStatus.REVOKED)
    transport = await _reprobe(
        monkeypatch, endpoint, claim=endpoint.endpoint_id, moments=[_MOMENT]
    )
    assert transport.asked == []
    assert endpoint.probe_requested_at is None


async def test_a_claim_another_process_holds_is_not_probed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A claim update that matches nothing does not probe."""

    # Review note: the lost claim is the update returning nothing. _unclaimed is
    # SQL, so it stays executed, not pinned (STA-272D). A database test is barred.
    endpoint = _public_endpoint()
    not_due = _MOMENT - timedelta(seconds=1)
    transport = await _reprobe(
        monkeypatch,
        endpoint,
        claim=None,
        moments=[_MOMENT, _MOMENT, _MOMENT, _MOMENT, not_due],
    )
    assert transport.asked == []
    assert endpoint.probe_requested_at is None


async def test_a_claim_with_no_time_left_is_released(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A claim that used its probe budget is cleared and the server is not asked."""
    endpoint = _public_endpoint()
    later = _MOMENT + endpoints.REPROBE_BACKOFF / 2
    transport = await _reprobe(
        monkeypatch,
        endpoint,
        claim=endpoint.endpoint_id,
        moments=[_MOMENT, _MOMENT, later],
    )
    assert transport.asked == []
    assert endpoint.probe_requested_at is None


# Review note: refresh and edit decisions stay beside the other endpoint
# session tests. A second file would split one module's fakes across two.
def _failed_probe(
    moment: datetime,
) -> tuple[datetime, CatalogUnavailableReason, endpoints.ProbeResult]:
    """A probe that timed out, dated at *moment*."""
    reason = CatalogUnavailableReason.PROVIDER_TIMEOUT
    return (moment, reason, endpoints.ProbeResult(None, (), False, reason))


async def _refresh(
    endpoint: ModelEndpoint,
    *,
    transport: _AskedTransport | None = None,
    skip_if_fresh: timedelta | None = None,
    expected_routing: tuple[str | None, str | None] | None = None,
    prior_probe: tuple[datetime, CatalogUnavailableReason, endpoints.ProbeResult]
    | None = None,
) -> _AskedTransport:
    """Refresh *endpoint* on the fake session and return the transport it could ask."""
    asked = transport or _AskedTransport()
    await endpoints.refresh_endpoint(
        endpoint_session(),
        MemoryStore(),
        _host_settings(),
        None,
        endpoint,
        transport=asked,
        resolver=_PublicResolver(),
        skip_if_fresh=skip_if_fresh,
        expected_routing=expected_routing,
        prior_probe=prior_probe,
    )
    return asked


async def test_a_revoked_refresh_does_not_probe() -> None:
    """A revoked endpoint's refresh raises and does not ask its server."""
    endpoint = _public_endpoint(revoked_at=_MOMENT)
    transport = _AskedTransport()
    with pytest.raises(endpoints.EndpointRefused, match="cannot be refreshed"):
        await _refresh(endpoint, transport=transport)
    assert transport.asked == []


async def test_a_fresh_endpoint_is_not_refreshed() -> None:
    """A probe still inside the fresh window is not run again."""
    endpoint = _public_endpoint(
        last_probe_at=datetime.now(UTC), status=EndpointStatus.CONNECTED
    )
    transport = _AskedTransport()
    with pytest.raises(endpoints.ProbeSuperseded, match="read it later"):
        await _refresh(
            endpoint, transport=transport, skip_if_fresh=endpoints.CATALOG_FRESH
        )
    assert transport.asked == []


async def test_a_newer_edit_is_not_refreshed() -> None:
    """A refresh whose routing no longer matches the edit does not probe."""
    endpoint = _public_endpoint()
    transport = _AskedTransport()
    with pytest.raises(endpoints.EditSuperseded, match="newer edit"):
        await _refresh(
            endpoint,
            transport=transport,
            expected_routing=("https://other.example/v1", None),
        )
    assert transport.asked == []


async def test_a_newer_prior_probe_supersedes_this_one() -> None:
    """A probe that started before a committed probe is dropped."""
    endpoint = _public_endpoint(probed_at=_MOMENT + timedelta(seconds=1))
    with pytest.raises(endpoints.ProbeSuperseded, match="newer probe"):
        await _refresh(endpoint, prior_probe=_failed_probe(_MOMENT))


async def test_a_failed_probe_disconnects_a_public_endpoint() -> None:
    """A failed probe clears the catalog date and marks a public server down."""
    endpoint = _public_endpoint(
        status=EndpointStatus.CONNECTED,
        last_probe_at=_MOMENT,
        probed_at=None,
        relay_lapsed_at=_MOMENT,
    )
    await _refresh(endpoint, prior_probe=_failed_probe(_MOMENT))
    assert endpoint.status is EndpointStatus.DISCONNECTED
    assert endpoint.last_probe_at is None
    assert endpoint.relay_lapsed_at is None
    assert endpoint.probe_reason == "provider_timeout"


async def test_a_settled_relay_keeps_its_status_through_a_failed_probe() -> None:
    """A heartbeat read under the lock keeps the status the probe would clear."""
    endpoint = _relay_endpoint(status=EndpointStatus.CONNECTED, last_seen_at=None)

    async def publish(row: ModelEndpoint) -> None:
        """A heartbeat that committed while the probe ran."""
        row.last_seen_at = _MOMENT + timedelta(seconds=1)

    session = endpoint_session(on_refresh=publish)
    await endpoints.refresh_endpoint(
        session,
        MemoryStore(),
        _host_settings(),
        None,
        endpoint,
        transport=_AskedTransport(),
        resolver=_PublicResolver(),
        prior_probe=_failed_probe(_MOMENT),
    )
    assert endpoint.status is EndpointStatus.CONNECTED
    assert endpoint.last_seen_at == _MOMENT + timedelta(seconds=1)
    assert endpoint.probe_reason == "provider_timeout"


def _successful_probe(
    moment: datetime,
) -> tuple[datetime, endpoints.ProbeTarget, endpoints.ProbeResult]:
    """An empty catalog that succeeded, dated at *moment*."""
    return (
        moment,
        endpoints.ProbeTarget("http://127.0.0.1:40001", None),
        endpoints.ProbeResult(ServerKind.OPENAI_COMPATIBLE, (), False),
    )


async def test_a_settled_relay_keeps_its_heartbeat_through_a_successful_probe() -> None:
    """A heartbeat read under the lock keeps last_seen_at when the probe succeeds."""
    heartbeat = _MOMENT + timedelta(seconds=1)
    endpoint = _relay_endpoint(
        status=EndpointStatus.CONNECTED, last_seen_at=None, relay_run_id="run-1"
    )

    async def publish(row: ModelEndpoint) -> None:
        """A heartbeat that committed while the probe ran."""
        row.last_seen_at = heartbeat

    await endpoints.refresh_endpoint(
        endpoint_session(on_refresh=publish),
        MemoryStore(),
        _host_settings(),
        None,
        endpoint,
        prior_probe=_successful_probe(_MOMENT),
    )
    assert endpoint.status is EndpointStatus.CONNECTED
    assert endpoint.last_seen_at == heartbeat


async def test_a_replaced_connector_discards_the_catalog() -> None:
    """A relay run id that changes under the lock discards what the probe read."""
    endpoint = _relay_endpoint(
        status=EndpointStatus.CONNECTED, last_seen_at=None, relay_run_id="run-1"
    )

    async def publish(row: ModelEndpoint) -> None:
        """Another connector took the endpoint while the probe ran."""
        row.relay_run_id = "run-2"

    stale = ProbedModel(model_id="stale-model", display_name="Stale")
    _endpoint, result = await endpoints.refresh_endpoint(
        endpoint_session(on_refresh=publish),
        MemoryStore(),
        _host_settings(),
        None,
        endpoint,
        prior_probe=(
            _MOMENT,
            endpoints.ProbeTarget("http://127.0.0.1:40001", None),
            endpoints.ProbeResult(ServerKind.OPENAI_COMPATIBLE, (stale,), False),
        ),
    )
    assert result.reason is CatalogUnavailableReason.CONNECTOR_REPLACED
    assert endpoint.probe_reason == "connector_replaced"
    assert [model.model_id for model in endpoint.models] == []


async def test_a_failed_probe_leaves_a_pending_relay_pending() -> None:
    """A relay that has never connected stays pending when a probe fails."""
    endpoint = _relay_endpoint(status=EndpointStatus.PENDING, last_seen_at=None)
    await _refresh(endpoint, prior_probe=_failed_probe(_MOMENT))
    assert endpoint.status is EndpointStatus.PENDING


async def test_update_refuses_a_revoked_endpoint() -> None:
    """A revoked endpoint cannot be edited."""
    endpoint = _public_endpoint(revoked_at=_MOMENT)
    with pytest.raises(endpoints.EndpointRefused, match="endpoint is revoked"):
        await endpoints.update_endpoint(
            endpoint_session(), MemoryStore(), _host_settings(), endpoint=endpoint
        )


async def test_update_refuses_a_public_url_on_a_relay() -> None:
    """A relay endpoint rejects a public URL before the row changes."""
    endpoint = _relay_endpoint()
    with pytest.raises(endpoints.EndpointRefused, match="takes no public URL"):
        await endpoints.update_endpoint(
            endpoint_session(),
            MemoryStore(),
            _host_settings(),
            endpoint=endpoint,
            public_url="https://made-up.example/v1",
        )
    assert endpoint.public_url is None


async def test_update_refuses_a_blank_label() -> None:
    """A label that strips to nothing is refused."""
    endpoint = _public_endpoint()
    with pytest.raises(endpoints.EndpointRefused, match="label cannot be blank"):
        await endpoints.update_endpoint(
            endpoint_session(),
            MemoryStore(),
            _host_settings(),
            endpoint=endpoint,
            label="   ",
        )
    assert endpoint.label == "local-relay"


async def test_update_refuses_a_bad_url_before_storing_a_secret() -> None:
    """An invalid public URL is refused and nothing is stored."""
    store = MemoryStore()
    endpoint = _public_endpoint()
    with pytest.raises(endpoints.EndpointRefused, match="HTTPS origin"):
        await endpoints.update_endpoint(
            endpoint_session(),
            store,
            _host_settings(),
            endpoint=endpoint,
            public_url="http://made-up.example/v1",
            upstream_api_key=_KEY,
        )
    assert store.issued == []
    assert endpoint.upstream_key_secret_ref is None
    assert endpoint.public_url == "https://made-up.example/v1"


async def test_a_routing_edit_clears_the_probe_and_the_judge_mark() -> None:
    """A new URL drops the catalog date and a certification of the old route."""
    model = _model(
        judge_certified_at=_MOMENT,
        judge_certification_reason="held",
        model_format="gguf",
        quantization="Q4_K_M",
        quantization_unrecognized=True,
        rejected_quantization_digest="made-up-digest",
    )
    endpoint = _public_endpoint(
        last_probe_at=_MOMENT, confirmed_server_kind=ServerKind.OPENAI_COMPATIBLE
    )
    endpoint.models = [model]
    session = endpoint_session()
    _endpoint, _old, reprobe = await endpoints.update_endpoint(
        session,
        MemoryStore(),
        _host_settings(),
        endpoint=endpoint,
        public_url="https://made-up.example/v2",
    )
    assert reprobe is True
    assert endpoint.last_probe_at is None
    assert endpoint.probe_reason == "edited; refresh models"
    assert model.judge_certified_at is None
    assert model.judge_certification_reason == (
        "the endpoint route changed; certify again"
    )
    assert endpoint.confirmed_server_kind is None
    assert model.model_format is None
    assert model.quantization is None
    assert model.quantization_unrecognized is False
    assert model.rejected_quantization_digest is None
    assert session.increments.get("studio_loaded_facts_version") == 1


async def test_certify_refuses_a_revoked_endpoint() -> None:
    """A revoked endpoint cannot certify a judge, and the mark stays."""
    model = _model(judge_certified_at=_MOMENT)
    endpoint = _public_endpoint(revoked_at=_MOMENT)
    endpoint.models = [model]
    with pytest.raises(endpoints.EndpointRefused, match="cannot certify"):
        await endpoints.certify_endpoint_judge(
            endpoint_session(),
            None,
            endpoint,
            gateway_alias_value=model.gateway_alias,
        )
    assert model.judge_certified_at == _MOMENT


async def test_certify_refuses_a_missing_model() -> None:
    """An alias the endpoint does not serve is not found."""
    endpoint = _public_endpoint()
    with pytest.raises(endpoints.EndpointNotFound, match="sh-missing"):
        await endpoints.certify_endpoint_judge(
            endpoint_session(), None, endpoint, gateway_alias_value="sh-missing"
        )


async def test_certify_refuses_a_disappeared_model() -> None:
    """A model the server no longer serves cannot be certified."""
    model = _model(disappeared_at=_MOMENT, judge_certified_at=None)
    endpoint = _public_endpoint()
    endpoint.models = [model]
    with pytest.raises(endpoints.EndpointNotFound, match="sh-made-up"):
        await endpoints.certify_endpoint_judge(
            endpoint_session(),
            None,
            endpoint,
            gateway_alias_value=model.gateway_alias,
        )
    assert model.judge_certified_at is None


async def test_a_passing_certification_is_stored_and_the_key_is_revoked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A passing probe records the mark, and the scoped key does not survive it."""
    model = _model(judge_certified_at=None)
    endpoint = _public_endpoint()
    endpoint.models = [model]
    proxy: Any = _CertifyProxy()
    session = endpoint_session()
    _freeze(monkeypatch, _MOMENT)
    row, result = await endpoints.certify_endpoint_judge(
        session,
        proxy,
        endpoint,
        gateway_alias_value=model.gateway_alias,
        transport=_PassingJudge(),
    )
    assert row is model
    assert result.passed is True
    assert model.judge_certified_at == _MOMENT
    assert (
        model.judge_certification_reason
        == "exact RewardKit-shaped structured output parsed"
    )
    assert proxy.revoked == ["made-up-token"]
    assert session.increments.get("studio_loaded_facts_version") == 1


async def test_a_failed_certification_clears_the_mark_and_revokes_the_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed probe clears an existing mark, and the scoped key is still revoked."""
    model = _model(judge_certified_at=_MOMENT, judge_certification_reason="held")
    endpoint = _public_endpoint()
    endpoint.models = [model]
    proxy: Any = _CertifyProxy()
    session = endpoint_session()
    _freeze(monkeypatch, _MOMENT)
    _row, result = await endpoints.certify_endpoint_judge(
        session,
        proxy,
        endpoint,
        gateway_alias_value=model.gateway_alias,
        transport=_FailingJudge(),
    )
    assert result.passed is False
    assert model.judge_certified_at is None
    assert (
        model.judge_certification_reason == "the model failed the fixed grading probe"
    )
    assert proxy.revoked == ["made-up-token"]
    assert session.increments.get("studio_loaded_facts_version") == 1


async def test_a_judge_error_still_revokes_the_key() -> None:
    """A probe that raises still gives the key back and leaves the mark."""
    model = _model(judge_certified_at=_MOMENT, judge_certification_reason="held")
    endpoint = _public_endpoint()
    endpoint.models = [model]
    proxy: Any = _CertifyProxy()
    session = endpoint_session()
    with pytest.raises(RuntimeError, match="made-up judge failure"):
        await endpoints.certify_endpoint_judge(
            session,
            proxy,
            endpoint,
            gateway_alias_value=model.gateway_alias,
            transport=_RaisingJudge(),
        )
    assert proxy.revoked == ["made-up-token"]
    assert model.judge_certified_at == _MOMENT
    assert model.judge_certification_reason == "held"
    assert session.increments.get("studio_loaded_facts_version") is None


async def test_a_revoke_error_still_records_the_certification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A revoke the gateway rejects still leaves the recorded mark."""
    model = _model(judge_certified_at=None)
    endpoint = _public_endpoint()
    endpoint.models = [model]
    proxy: Any = _CertifyProxy(revoke_error=True)
    _freeze(monkeypatch, _MOMENT)
    _row, result = await endpoints.certify_endpoint_judge(
        endpoint_session(),
        proxy,
        endpoint,
        gateway_alias_value=model.gateway_alias,
        transport=_PassingJudge(),
    )
    assert result.passed is True
    assert model.judge_certified_at == _MOMENT
    assert proxy.revoked == ["made-up-token"]


async def test_an_unexpected_revoke_error_leaves_the_mark_unrecorded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A revoke error other than the gateway's escapes, and no mark is stored."""
    model = _model(judge_certified_at=None)
    endpoint = _public_endpoint()
    endpoint.models = [model]
    proxy: Any = _CertifyProxy(revoke_raises=RuntimeError("made-up revoke crash"))
    _freeze(monkeypatch, _MOMENT)
    with pytest.raises(RuntimeError, match="made-up revoke crash"):
        await endpoints.certify_endpoint_judge(
            endpoint_session(),
            proxy,
            endpoint,
            gateway_alias_value=model.gateway_alias,
            transport=_PassingJudge(),
        )
    assert model.judge_certified_at is None
    assert proxy.revoked == ["made-up-token"]


async def test_certify_refuses_when_the_gateway_is_unconfigured() -> None:
    """No gateway means no key is minted and an existing mark stays."""
    model = _model(judge_certified_at=_MOMENT, judge_certification_reason="held")
    endpoint = _public_endpoint()
    endpoint.models = [model]
    with pytest.raises(endpoints.EndpointRefused, match="not configured"):
        await endpoints.certify_endpoint_judge(
            endpoint_session(),
            None,
            endpoint,
            gateway_alias_value=model.gateway_alias,
            transport=_PassingJudge(),
        )
    assert model.judge_certified_at == _MOMENT
    assert model.judge_certification_reason == "held"


async def test_certify_refuses_an_unknown_gguf_build() -> None:
    """An unknown GGUF build is refused before a key is minted."""
    model = _model(
        model_format="gguf",
        judge_certified_at=_MOMENT,
        judge_certification_reason="held",
    )
    endpoint = _public_endpoint()
    endpoint.models = [model]
    proxy: Any = _CertifyProxy()
    with pytest.raises(endpoints.EndpointRefused, match="quantization is unknown"):
        await endpoints.certify_endpoint_judge(
            endpoint_session(),
            proxy,
            endpoint,
            gateway_alias_value=model.gateway_alias,
            transport=_PassingJudge(),
        )
    assert proxy.minted == []
    assert model.judge_certified_at == _MOMENT
    assert model.judge_certification_reason == "held"


async def test_two_fact_fence_bumps_add() -> None:
    """Two increments of one are two, so a second bump cannot hide as one."""
    # Review note, shown invalid: AskedSession is the code under test.
    # A last-write recorder reports 1, so == 1 would hide a second bump.
    session = endpoint_session()
    statement = sa.update(ModelEndpoint).values(
        studio_loaded_facts_version=ModelEndpoint.studio_loaded_facts_version + 1
    )
    await session.execute(statement)
    await session.execute(statement)
    assert session.increments.get("studio_loaded_facts_version") == 2


async def test_a_certification_mints_a_key_for_that_alias_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The temporary key names that alias, costs a cent, and lasts ten minutes."""
    model = _model(judge_certified_at=None)
    endpoint = _public_endpoint()
    endpoint.models = [model]
    proxy: Any = _CertifyProxy()
    _freeze(monkeypatch, _MOMENT)
    await endpoints.certify_endpoint_judge(
        endpoint_session(),
        proxy,
        endpoint,
        gateway_alias_value=model.gateway_alias,
        transport=_PassingJudge(),
    )
    minted = proxy.minted[0]
    assert minted["models"] == (model.gateway_alias,)
    # Review note, shown invalid: 0.01 and 10m are the pinned request.
    # Reading the production constant would stay green if that constant changed.
    assert minted["max_budget_usd"] == 0.01
    assert minted["duration"] == "10m"
    assert minted["metadata"]["purpose"] == "judge-certification"
    assert str(minted["alias"]).startswith(f"ge-certify-{model.gateway_alias}-")


async def test_declare_refuses_a_revoked_endpoint() -> None:
    """A revoked endpoint cannot have a quantization declared."""
    endpoint = _public_endpoint(revoked_at=_MOMENT)
    with pytest.raises(endpoints.EndpointRefused, match="endpoint is revoked"):
        await endpoints.declare_model_quantization(
            endpoint_session(), endpoint, gateway_alias="sh-made-up", value="Q4_K_M"
        )


async def test_declare_refuses_a_missing_model() -> None:
    """Declaring a quantization for an unknown alias is not found."""
    endpoint = _public_endpoint()
    with pytest.raises(endpoints.EndpointNotFound, match="sh-missing"):
        await endpoints.declare_model_quantization(
            endpoint_session(), endpoint, gateway_alias="sh-missing", value="Q4_K_M"
        )


async def test_declare_refuses_a_quantization_on_a_non_gguf_model() -> None:
    """A GGUF quantization cannot be declared for another format."""
    model = _model(model_format="safetensors")
    endpoint = _public_endpoint()
    endpoint.models = [model]
    with pytest.raises(endpoints.EndpointRefused, match="not a GGUF model"):
        await endpoints.declare_model_quantization(
            endpoint_session(),
            endpoint,
            gateway_alias=model.gateway_alias,
            value="Q4_K_M",
        )
    assert model.declared_quantization is None


async def test_a_declared_quantization_clears_the_unrecognized_mark() -> None:
    """The owner's build replaces a mark the server's report left."""
    model = _model(model_format="gguf", quantization_unrecognized=True)
    endpoint = _public_endpoint()
    endpoint.models = [model]
    await endpoints.declare_model_quantization(
        endpoint_session(),
        endpoint,
        gateway_alias=model.gateway_alias,
        value="Q4_K_M",
    )
    assert model.declared_quantization == "Q4_K_M"
    assert model.quantization_unrecognized is False


async def test_clearing_a_declaration_restores_a_rejected_report() -> None:
    """Clearing the override puts the server's rejected report back in force."""
    model = _model(
        model_format="gguf",
        declared_quantization="Q4_K_M",
        rejected_quantization_digest="made-up-digest",
        quantization_unrecognized=False,
    )
    endpoint = _public_endpoint()
    endpoint.models = [model]
    await endpoints.declare_model_quantization(
        endpoint_session(), endpoint, gateway_alias=model.gateway_alias, value=None
    )
    assert model.declared_quantization is None
    assert model.quantization_unrecognized is True


async def test_a_declaration_that_changes_the_build_drops_certification() -> None:
    """A new effective build clears a judge certification of the old one."""
    model = _model(
        model_format="gguf",
        judge_certified_at=_MOMENT,
        judge_certification_reason="held",
    )
    endpoint = _public_endpoint()
    endpoint.models = [model]
    await endpoints.declare_model_quantization(
        endpoint_session(),
        endpoint,
        gateway_alias=model.gateway_alias,
        value="Q4_K_M",
    )
    assert model.judge_certified_at is None
    assert model.judge_certification_reason == "the served model changed; certify again"


async def test_the_same_declared_build_keeps_its_certification() -> None:
    """Declaring the build a run already uses leaves the certification."""
    model = _model(
        model_format="gguf",
        declared_quantization="Q4_K_M",
        judge_certified_at=_MOMENT,
        judge_certification_reason="held",
    )
    endpoint = _public_endpoint()
    endpoint.models = [model]
    await endpoints.declare_model_quantization(
        endpoint_session(),
        endpoint,
        gateway_alias=model.gateway_alias,
        value="Q4_K_M",
    )
    assert model.judge_certified_at == _MOMENT


async def test_a_changed_sampling_is_stored_and_clears_certification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A new sampling value replaces the stored one and drops the judge mark."""
    model = _model(judge_certified_at=_MOMENT, judge_certification_reason="held")
    endpoint = _public_endpoint()
    endpoint.models = [model]
    session = endpoint_session()
    session.scalar_answers["count(DISTINCT job_submissions.job_id)"] = 0
    asked = AsyncMock(wraps=session.execute)
    monkeypatch.setattr(session, "execute", asked)
    await endpoints.set_model_sampling(
        session,
        MemoryStore(),
        _host_settings(),
        None,
        endpoint,
        gateway_alias=model.gateway_alias,
        sampling={"temperature": 0.2},
    )
    # Alone, unlike a launch: it must see every run that froze the old values.
    key = {"key": f"endpoint-sampling:{endpoint.endpoint_id}"}
    [lock] = [call.args[0] for call in asked.await_args_list if key in call.args]
    assert lock.text == "SELECT pg_advisory_xact_lock(hashtext(:key))"
    assert model.sampling == {"temperature": 0.2}
    assert model.judge_certified_at is None
    assert model.judge_certification_reason == "the served model changed; certify again"
    assert session.increments.get("studio_loaded_facts_version") == 1


async def test_a_changed_sampling_is_registered_on_the_gateway() -> None:
    """A new sampling value is written onto the gateway deployment."""
    # Review note, shown invalid: an unconfigured gateway is already covered.
    # test_a_changed_sampling_is_stored_and_clears_certification passes proxy None.
    model = _model(sampling={"temperature": 0.1})
    endpoint = _public_endpoint()
    endpoint.models = [model]
    session = endpoint_session()
    session.scalar_answers["count(DISTINCT job_submissions.job_id)"] = 0
    proxy: Any = _SamplingProxy()
    await endpoints.set_model_sampling(
        session,
        MemoryStore(),
        _host_settings(),
        proxy,
        endpoint,
        gateway_alias=model.gateway_alias,
        sampling={"temperature": 0.2},
        resolver=_PublicResolver(),
    )
    assert model.sampling == {"temperature": 0.2}
    assert [item.alias for item in proxy.registered] == [model.gateway_alias]
    assert proxy.registered[0].sampling == {"temperature": 0.2}


async def test_a_refused_registration_restores_the_previous_sampling() -> None:
    """A gateway refusal puts the stored sampling back and keeps the mark."""
    model = _model(
        sampling={"temperature": 0.1},
        judge_certified_at=_MOMENT,
        judge_certification_reason="held",
    )
    endpoint = _public_endpoint()
    endpoint.models = [model]
    session = endpoint_session()
    session.scalar_answers["count(DISTINCT job_submissions.job_id)"] = 0
    with pytest.raises(endpoints.EndpointRefused, match="did not confirm"):
        await endpoints.set_model_sampling(
            session,
            MemoryStore(),
            _host_settings(),
            _SamplingProxy(refuse=True),
            endpoint,
            gateway_alias=model.gateway_alias,
            sampling={"temperature": 0.2},
            resolver=_PublicResolver(),
        )
    assert model.sampling == {"temperature": 0.1}
    assert model.judge_certified_at == _MOMENT
    assert model.disappeared_at is not None
    assert session.increments.get("studio_loaded_facts_version") is None


async def test_a_refused_registration_restores_an_empty_sampling() -> None:
    """A gateway refusal puts an empty sampling back and leaves the mark."""
    # Review note, shown invalid: an empty dict does not stay on the column,
    # so the empty sampling this refusal restores is None.
    model = _model(
        sampling=None,
        judge_certified_at=_MOMENT,
        judge_certification_reason="held",
    )
    endpoint = _public_endpoint()
    endpoint.models = [model]
    session = endpoint_session()
    session.scalar_answers["count(DISTINCT job_submissions.job_id)"] = 0
    with pytest.raises(endpoints.EndpointRefused, match="did not confirm"):
        await endpoints.set_model_sampling(
            session,
            MemoryStore(),
            _host_settings(),
            _SamplingProxy(refuse=True),
            endpoint,
            gateway_alias=model.gateway_alias,
            sampling={"temperature": 0.2},
            resolver=_PublicResolver(),
        )
    assert model.sampling is None
    assert model.judge_certified_at == _MOMENT
    assert model.disappeared_at is not None
    assert session.increments.get("studio_loaded_facts_version") is None


async def test_sampling_refuses_a_revoked_endpoint() -> None:
    """A revoked endpoint cannot have its sampling changed."""
    endpoint = _public_endpoint(revoked_at=_MOMENT)
    with pytest.raises(endpoints.EndpointRefused, match="endpoint is revoked"):
        await endpoints.set_model_sampling(
            endpoint_session(),
            MemoryStore(),
            _host_settings(),
            None,
            endpoint,
            gateway_alias="sh-made-up",
            sampling={"temperature": 0.2},
        )


async def test_sampling_refuses_a_missing_model() -> None:
    """Sampling for an alias the endpoint does not serve is not found."""
    endpoint = _public_endpoint()
    with pytest.raises(endpoints.EndpointNotFound, match="sh-missing"):
        await endpoints.set_model_sampling(
            endpoint_session(),
            MemoryStore(),
            _host_settings(),
            None,
            endpoint,
            gateway_alias="sh-missing",
            sampling={"temperature": 0.2},
        )


async def test_sampling_refuses_reasoning_the_server_does_not_report() -> None:
    """Reasoning cannot be set when the server reports no switch."""
    model = _model(supports_reasoning=False)
    endpoint = _public_endpoint()
    endpoint.models = [model]
    with pytest.raises(endpoints.EndpointRefused, match="no reasoning switch"):
        await endpoints.set_model_sampling(
            endpoint_session(),
            MemoryStore(),
            _host_settings(),
            None,
            endpoint,
            gateway_alias=model.gateway_alias,
            sampling={"reasoning": "on"},
        )
    assert model.sampling is None


async def test_sampling_refuses_while_a_run_is_unfinished() -> None:
    """A queued or running job freezes the sampling it already read."""
    model = _model()
    endpoint = _public_endpoint()
    endpoint.models = [model]
    session = endpoint_session()
    session.scalar_answers["count(DISTINCT job_submissions.job_id)"] = 2
    with pytest.raises(endpoints.EndpointRefused, match="2 unfinished"):
        await endpoints.set_model_sampling(
            session,
            MemoryStore(),
            _host_settings(),
            None,
            endpoint,
            gateway_alias=model.gateway_alias,
            sampling={"temperature": 0.2},
        )
    assert model.sampling is None


async def test_an_unchanged_sampling_keeps_the_certification() -> None:
    """A repeated save does not clear a certification of the same sampling."""
    model = _model(judge_certified_at=_MOMENT)
    endpoint = _public_endpoint()
    endpoint.models = [model]
    session = endpoint_session()
    # A repeated save returns before this count. Answering 0 lets a mutant
    # that skips that return reach the certification clear.
    session.scalar_answers["count(DISTINCT job_submissions.job_id)"] = 0
    await endpoints.set_model_sampling(
        session,
        MemoryStore(),
        _host_settings(),
        None,
        endpoint,
        gateway_alias=model.gateway_alias,
        sampling={},
    )
    assert model.judge_certified_at == _MOMENT
