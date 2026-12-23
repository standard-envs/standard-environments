"""Unit tests for shared transfer metering recorder and ASGI response wrappers."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
from fastapi import Request
from sqlalchemy import CheckConstraint, Table
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables import TransferUsageEvent
from ge_api.routers import skill_overlays
from ge_api.services.local_transfer import LocalTransfer, record_upload
from ge_api.services.transfer_metering import (
    MeteredResponse,
    MeteredStreamingResponse,
    RecordedTransfer,
    TransferMeta,
    record_transfer_event,
)
from ge_core.adapters.factory import Services
from ge_core.metering.payer import Payer
from ge_core.ports.identity import Principal, Role
from ge_core.ports.storage import ObjectStorage

PG = postgresql.dialect()
ORG_ID = "00000000-0000-4000-8000-0000000000aa"
NOW = datetime(2026, 12, 14, 18, 0, tzinfo=UTC)
ONE_GIB = 1024**3


def _allowed_transfer_values(column: str) -> set[str]:
    """Read the literals in the transfer table's CHECK for a given column."""
    expected = f"ck_transfer_usage_events_{column}_known"
    table = TransferUsageEvent.__table__
    assert isinstance(table, Table)
    (constraint,) = (item for item in table.constraints if item.name == expected)
    assert isinstance(constraint, CheckConstraint)
    clause = str(constraint.sqltext)
    prefix = f"{column} IN ("
    assert clause.startswith(prefix) and clause.endswith(")")
    return {item.strip().strip("'") for item in clause[len(prefix) : -1].split(",")}


@pytest.mark.parametrize("classification", list(LocalTransfer))
def test_local_transfer_classification_fits_the_stored_checks(classification):
    """Every pair available to local upload and download routes fits the schema."""
    feature, subject_kind = classification.value
    assert feature in _allowed_transfer_values("feature")
    assert subject_kind in _allowed_transfer_values("subject_kind")


async def test_skill_upload_emits_a_valid_ingress_pair(monkeypatch):
    """An accepted skill archive uses only classifications the ledger can store."""
    overlay_id = UUID(int=42)
    principal = Principal(user_id="u1", role=Role.CONTRIBUTOR)
    session = AsyncMock(spec=AsyncSession)
    session.scalar.side_effect = [UUID(ORG_ID), UUID(int=99)]

    async def body():
        """Deliver compressed input in two chunks."""
        yield b"first"
        yield b"second"

    async def store(_db, _storage, chunks, **kwargs):
        """Consume the archive body and return the persisted skill identity."""
        assert b"".join([chunk async for chunk in chunks]) == b"firstsecond"
        return SimpleNamespace(
            overlay_id=overlay_id,
            owner_id="u1",
            manifest_digest="sha256:" + "a" * 64,
            folders=["demo"],
            file_count=1,
            unpacked_bytes=3,
            label=None,
            created_at=NOW,
        )

    monkeypatch.setattr(skill_overlays, "store_skill_overlay", store)
    response = await skill_overlays.upload_skill_overlay(
        principal,
        session,
        Mock(spec=ObjectStorage),
        Mock(spec=Request, stream=body),
        Mock(spec=Services, **{"settings.identity.api_key_prefix": "test-"}),
        None,
        label=None,
        allow=None,
    )

    assert response.overlay_id == overlay_id
    params = session.scalar.await_args.args[0].compile(dialect=PG).params
    assert (params["feature"], params["subject_kind"]) == (
        "task_push",
        "upload_session",
    )
    assert params["subject_id"] == str(overlay_id)
    assert params["bytes"] == 11


async def test_local_ingress_records_org_bytes_and_no_price():
    """An accepted upload writes unpriced ingress with the finalize key."""
    organization_id = UUID(ORG_ID)
    upload_id = UUID(int=42)
    session = AsyncMock(spec=AsyncSession)
    session.scalar.side_effect = [organization_id, UUID(int=99)]

    await record_upload(
        session, "u1", LocalTransfer.TASK_PUSH, UUID(int=7), 24, upload_id=upload_id
    )

    assert session.scalar.await_count == 2
    params = session.scalar.await_args.args[0].compile(dialect=PG).params
    assert params["event_key"] == f"upload:{upload_id}"
    assert params["organization_id"] == ORG_ID
    assert params["user_id"] == "u1"
    assert params["direction"] == "ingress"
    assert params["bytes"] == 24
    assert not {"cost_micros", "charge_micros"} & params.keys()
    session.execute.assert_not_awaited()


@pytest.mark.parametrize(
    ("n_bytes", "insert", "recorded"),
    [(24, UUID(int=99), True), (24, SQLAlchemyError("down"), False), (0, None, False)],
    ids=["recorded", "failed", "empty"],
)
async def test_an_upload_says_whether_its_event_was_recorded(
    n_bytes: int, insert: UUID | Exception | None, recorded: bool
) -> None:
    """A failed event is reported and never raised, so it cannot fail the upload."""
    session = AsyncMock(spec=AsyncSession)
    session.scalar.side_effect = [insert]

    told = await record_upload(
        session, "u1", LocalTransfer.TRACE_PUSH, "s", n_bytes, organization_id=None
    )

    assert told is recorded


def _meta(**overrides: Any) -> TransferMeta:
    """Default user-paid `task_pull` transfer metadata."""
    base: dict[str, Any] = {
        "user_id": "alice",
        "organization_id": ORG_ID,
        "feature": "task_pull",
        "subject_kind": "task",
        "subject_id": str(uuid4()),
    }
    return TransferMeta(**(base | overrides))


async def test_the_default_records_the_bytes_with_no_price() -> None:
    """With no writer bound an event stores what moved and names no amount."""
    session = AsyncMock(spec=AsyncSession)
    session.scalar.return_value = UUID(int=99)

    recorded = await record_transfer_event(
        session, _meta(subject_id="t1"), ONE_GIB, occurred_at=NOW
    )

    assert recorded == RecordedTransfer(UUID(int=99), None, None, 0)
    insert = session.scalar.await_args.args[0].compile(dialect=PG)
    assert insert.params == {
        "event_key": None,
        "user_id": "alice",
        "organization_id": ORG_ID,
        "feature": "task_pull",
        "direction": "egress",
        "transfer_kind": "api_egress",
        "subject_kind": "task",
        "subject_id": "t1",
        "bytes": ONE_GIB,
        "region": "us-east1",
        "payer": Payer.USER,
        "occurred_at": NOW,
    }
    assert "ON CONFLICT" not in str(insert)
    session.execute.assert_not_awaited()


async def test_a_repeated_event_key_records_no_second_event() -> None:
    """The insert skips a key already stored, so a retried upload counts once."""
    session = AsyncMock(spec=AsyncSession)
    session.scalar.return_value = None

    recorded = await record_transfer_event(session, _meta(event_key="pull-1"), 24)

    assert recorded == RecordedTransfer(None, None, None, 0)
    insert = str(session.scalar.await_args.args[0].compile(dialect=PG))
    assert "ON CONFLICT (event_key) DO NOTHING" in insert


async def test_recorder_rejects_negative_bytes() -> None:
    """Negative byte counts raise ValueError before touching the database."""
    session = AsyncMock()
    with pytest.raises(ValueError, match="non-negative"):
        await record_transfer_event(session, _meta(), -1)
    session.scalar.assert_not_awaited()


async def _run_asgi(
    response: Any,
    *,
    method: str = "GET",
    fail_on_body_chunk: int | None = None,
) -> tuple[int, list[bytes]]:
    """Invoke a Starlette ASGI response and return `(status, body_chunks)`."""
    scope: dict[str, Any] = {
        "type": "http",
        "method": method,
        "path": "/download",
        "headers": [],
    }
    status = 0
    chunks: list[bytes] = []
    body_index = 0

    disconnected = asyncio.Event()

    async def receive() -> dict[str, Any]:
        """Block until the ASGI task group cancels `listen_for_disconnect`."""
        await disconnected.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        """Capture response status/chunks and optionally fail mid-stream."""
        nonlocal status, body_index
        if message["type"] == "http.response.start":
            status = int(message["status"])
        elif message["type"] == "http.response.body":
            body_index += 1
            if fail_on_body_chunk is not None and body_index == fail_on_body_chunk:
                raise ConnectionResetError("client disconnected")
            if message.get("body"):
                chunks.append(bytes(message["body"]))

    await response(scope, receive, send)
    return status, chunks


async def test_metered_streaming_response_counts_exact_bytes_including_disconnect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Streaming wrapper records exact transmitted bytes on finish and disconnect."""
    recorded: list[tuple[TransferMeta, int]] = []

    async def fake_record(_session: Any, meta: TransferMeta, n_bytes: int) -> None:
        """Capture recorded transfer calls."""
        recorded.append((meta, n_bytes))

    monkeypatch.setattr(
        "ge_api.services.transfer_metering.record_transfer_event", fake_record
    )

    @asynccontextmanager
    async def factory() -> AsyncIterator[AsyncMock]:
        """Yield a dummy session with a nested transaction context."""
        session = AsyncMock()

        @asynccontextmanager
        async def tx() -> AsyncIterator[None]:
            yield

        session.begin = tx
        yield session

    async def chunks() -> AsyncIterator[bytes]:
        """Emit three chunks totaling 10 bytes."""
        yield b"abc"
        yield b"defg"
        yield b"hij"

    meta = _meta()
    resp = MeteredStreamingResponse(
        chunks(),
        transfer=meta,
        session_factory=cast(async_sessionmaker[AsyncSession], factory),
    )
    status, body = await _run_asgi(resp, method="GET")
    assert status == 200
    assert b"".join(body) == b"abcdefghij"
    assert recorded == [(meta, 10)]

    # Mid-stream client disconnect on chunk 2 records only chunk 1 (3 bytes).
    recorded.clear()
    resp_drop = MeteredStreamingResponse(
        chunks(),
        transfer=meta,
        session_factory=cast(async_sessionmaker[AsyncSession], factory),
    )
    with pytest.raises(ConnectionResetError):
        await _run_asgi(resp_drop, method="GET", fail_on_body_chunk=2)
    assert recorded == [(meta, 3)]


async def test_metered_response_skips_head_and_non_2xx_and_fails_open_on_db_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HEAD and non-2xx responses are never billed; DB errors never break downloads."""
    recorded: list[int] = []

    async def fake_record(_session: Any, _meta: TransferMeta, n_bytes: int) -> None:
        """Capture byte counts."""
        recorded.append(n_bytes)

    monkeypatch.setattr(
        "ge_api.services.transfer_metering.record_transfer_event", fake_record
    )

    @asynccontextmanager
    async def factory() -> AsyncIterator[AsyncMock]:
        """Yield a dummy session."""
        session = AsyncMock()

        @asynccontextmanager
        async def tx() -> AsyncIterator[None]:
            yield

        session.begin = tx
        yield session

    sf = cast(async_sessionmaker[AsyncSession], factory)
    meta = _meta(feature="harness_pull")
    # Normal 200 GET records exact bytes.
    status, body = await _run_asgi(
        MeteredResponse(b"hello world", transfer=meta, session_factory=sf), method="GET"
    )
    assert status == 200 and b"".join(body) == b"hello world"
    assert recorded == [11]

    # HEAD probe and 404 response record nothing.
    recorded.clear()
    await _run_asgi(
        MeteredResponse(b"hello world", transfer=meta, session_factory=sf),
        method="HEAD",
    )
    await _run_asgi(
        MeteredResponse(b"missing", status_code=404, transfer=meta, session_factory=sf),
        method="GET",
    )
    assert recorded == []

    # DB error during metering is logged and does not break the download.
    async def broken_record(*_args: Any, **_kwargs: Any) -> None:
        """Simulate a database outage."""
        raise RuntimeError("db unavailable")

    monkeypatch.setattr(
        "ge_api.services.transfer_metering.record_transfer_event", broken_record
    )
    status, body = await _run_asgi(
        MeteredResponse(b"payload", transfer=meta, session_factory=sf), method="GET"
    )
    assert status == 200 and b"".join(body) == b"payload"
