"""Stored deferred roster verdicts (STA-391): a relay heartbeat that commits while a
rebuild runs."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from agent_verdict_support import (
    _built_rows,
    _endpoint,
    _params,
    _reads,
    _rebuild_session,
    _sql,
    _statements,
)

from ge_api.services import agent_verdict_rows as rows_service
from ge_api.services.agent_verdict_rows import VerdictRow, rebuild_viewer
from ge_api.services.relay_lapses import reconcile_relay_lapses
from ge_api.services.relay_slots import RELAY_LIVE
from ge_core.models.self_hosted import EndpointAccess, EndpointStatus


def _relay_read(monkeypatch, seen_ago: timedelta, **overrides: Any) -> Any:
    """Serve one relay, last heard *seen_ago* ago, as the build's endpoint read."""
    now = datetime.now(UTC)
    relay = _endpoint(EndpointAccess.RELAY, timedelta(minutes=10), at=now, **overrides)
    relay.last_seen_at = now - seen_ago
    _built_rows(monkeypatch, [VerdictRow("trial", "aider", 0, {"state": "available"})])

    async def endpoints(_session, *, user_id):
        """The viewer's relay as the build read it."""
        return [relay]

    monkeypatch.setattr(rows_service, "list_endpoints", endpoints)
    return relay


def _ran(session: Any, table: str, mode: str) -> list[int]:
    """The positions, across reads and statements, that lock *table* in *mode*."""
    return [
        i for i, sql in enumerate(session.ran) if f"FROM {table}" in sql and mode in sql
    ]


async def test_the_relays_are_locked_between_the_account_and_the_marker(
    monkeypatch,
) -> None:
    """A heartbeat holds its endpoint and marks at commit, and the lapse pass locks in
    `endpoint_id` order, so the rebuild takes account, relays in that order, marker."""
    relay = _relay_read(monkeypatch, RELAY_LIVE + timedelta(seconds=1))
    version = uuid4()
    session = _rebuild_session(
        "contributor", version, [], heartbeats=[(relay.endpoint_id, relay.last_seen_at)]
    )

    assert await rebuild_viewer(
        session, _reads(), "viewer", version, now=datetime.now(UTC)
    )

    account = _ran(session, "users", "FOR KEY SHARE")
    relays = _ran(session, "model_endpoints", "FOR SHARE")
    marker = _ran(session, "agent_verdict_viewers", "FOR UPDATE")
    assert account and relays and marker
    assert account[0] < relays[0] < marker[0]
    assert "ORDER BY model_endpoints.endpoint_id FOR SHARE" in session.ran[relays[0]]


async def test_a_heartbeat_reviving_a_relay_during_the_build_re_marks_the_viewer(
    monkeypatch,
) -> None:
    """The build read a stamp already past the cutoff; a heartbeat under the cutoff
    that commits meanwhile marks no one, so the rebuild re-marks instead of writing."""
    relay = _relay_read(monkeypatch, RELAY_LIVE + timedelta(seconds=1))
    version = uuid4()
    session = _rebuild_session(
        "contributor",
        version,
        [],
        heartbeats=[(relay.endpoint_id, datetime.now(UTC))],
    )

    wrote = await rebuild_viewer(
        session, _reads(), "viewer", version, now=datetime.now(UTC)
    )

    assert wrote is False
    statements = _statements(session)
    assert not any(isinstance(s, sa.Insert | sa.Update | sa.Delete) for s in statements)
    assert [s for s in session.ran if "agent_verdict_mark(" in s]
    assert _ran(session, "agent_verdict_viewers", "FOR UPDATE") == []
    session.commit.assert_awaited_once()


@pytest.mark.parametrize(
    ("seen_ago", "moved", "status", "locked"),
    [
        (RELAY_LIVE / 2, True, EndpointStatus.CONNECTED, False),
        (RELAY_LIVE + timedelta(seconds=1), False, EndpointStatus.CONNECTED, True),
        (RELAY_LIVE + timedelta(seconds=1), True, EndpointStatus.DISCONNECTED, False),
    ],
)
async def test_a_heartbeat_the_build_could_not_have_read_as_lapsed_writes(
    monkeypatch, seen_ago: timedelta, moved: bool, status: EndpointStatus, locked: bool
) -> None:
    """A stamp under the cutoff, an unmoved one, or a lapse stored as a status (revived
    by a marking status write) change nothing; only a lapsed relay is ever locked."""
    relay = _relay_read(monkeypatch, seen_ago, status=status)
    seen = datetime.now(UTC) if moved else relay.last_seen_at
    version = uuid4()
    session = _rebuild_session(
        "contributor", version, [], heartbeats=[(relay.endpoint_id, seen)]
    )

    assert await rebuild_viewer(
        session, _reads(), "viewer", version, now=datetime.now(UTC)
    )

    assert not [s for s in session.ran if "agent_verdict_mark(" in s]
    assert bool(_ran(session, "model_endpoints", "FOR SHARE")) is locked
    (marker,) = [s for s in _statements(session) if isinstance(s, sa.Update)]
    assert _params(marker)["dirty_version"] is None


async def test_the_lapse_pass_locks_the_relays_in_endpoint_id_order() -> None:
    """The lapse pass locks its silent relays in the order a rebuild share-locks them,
    so a viewer with two silent relays never deadlocks the two."""
    session = MagicMock()
    session.execute = AsyncMock(return_value=SimpleNamespace(rowcount=2))

    assert await reconcile_relay_lapses(session, now=datetime.now(UTC)) == 2

    ((statement,), _kwargs) = session.execute.await_args
    sql = " ".join(_sql(statement).split())
    assert re.search(
        r"WHERE model_endpoints\.endpoint_id IN \(SELECT model_endpoints\.endpoint_id "
        r"FROM model_endpoints WHERE .+ "
        r"ORDER BY model_endpoints\.endpoint_id FOR UPDATE\)$",
        sql,
    )
