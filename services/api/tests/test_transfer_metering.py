"""Unit tests for shared transfer metering recorder and ASGI response wrappers."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock, patch
from uuid import UUID, uuid4

import pytest
from fastapi import Request
from sqlalchemy import CheckConstraint, Table
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables import ComputeMarkup, ComputePrice, TransferUsageEvent
from ge_api.routers import skill_overlays
from ge_api.services.compute_accounting import Markup, compute_accounting_scope
from ge_api.services.local_transfer import LocalTransfer, record_upload
from ge_api.services.transfer_metering import (
    MeteredResponse,
    MeteredStreamingResponse,
    TransferMeta,
    record_transfer_event,
)
from ge_api.services.worker_wakes import QUEUE_CHANNEL, STRIPE_USAGE_SUBJECT
from ge_core.adapters.factory import Services
from ge_core.metering.payer import Payer
from ge_core.metering.pricing import TransferKind
from ge_core.metering.usage import PLATFORM_TRANSFER_ACCOUNT, PriceSource
from ge_core.models.market import LedgerEntryKind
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


async def test_local_ingress_records_org_bytes_and_zero_cost():
    """An accepted upload writes zero-priced ingress with the finalize key."""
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
    assert params["cost_micros"] == params["charge_micros"] == Decimal(0)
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


class _Rows:
    """Minimal stand-in for `sqlalchemy.Result`."""

    def __init__(self, items: list[Any]) -> None:
        """Store *items*."""
        self._items = items

    def one_or_none(self) -> Any:
        """Return first row or None."""
        return next(iter(self._items), None)


@dataclass
class _FakeSession:
    """In-memory mock `AsyncSession` for `record_transfer_event` tests."""

    prices: list[ComputePrice] = field(default_factory=list)
    markup: ComputeMarkup | None = None
    charges_from: datetime | None = None
    stripe_usage_from: datetime | None = None
    org_exists: bool = True
    watermarks: dict[UUID, Decimal] = field(default_factory=dict)
    event_keys: set[str] = field(default_factory=set)
    inserted_events: list[dict[str, Any]] = field(default_factory=list)
    ledger_entries: list[dict[str, Any]] = field(default_factory=list)
    stripe_deliveries: list[dict[str, Any]] = field(default_factory=list)
    wakes: list[tuple[str, str]] = field(default_factory=list)
    price_queries: list[str] = field(default_factory=list)

    async def scalars(self, stmt: Any) -> list[Any]:
        """Serve `compute_prices` lookups and record the compiled SQL."""
        compiled = stmt.compile(dialect=PG, compile_kwargs={"literal_binds": True})
        sql = str(compiled)
        if "FROM compute_prices" in sql:
            self.price_queries.append(sql)
            return list(self.prices)
        return []

    async def scalar(self, stmt: Any) -> Any:
        """Handle markup, event insert, watermark upsert, and ledger insert."""
        compiled = stmt.compile(dialect=PG)
        sql = str(compiled)
        params = compiled.params
        if "FROM compute_markups" in sql:
            return self.markup
        if sql.startswith("INSERT INTO transfer_usage_events"):
            key = params.get("event_key")
            if key is not None:
                if key in self.event_keys:
                    return None
                self.event_keys.add(key)
            event_id = uuid4()
            self.inserted_events.append({**params, "event_id": event_id})
            return event_id
        if sql.startswith("INSERT INTO transfer_ledger_watermarks"):
            org_id = params["organization_id"]
            added = Decimal(params["unposted_micros"])
            new_total = self.watermarks.get(org_id, Decimal(0)) + added
            self.watermarks[org_id] = new_total
            return new_total
        if sql.startswith("INSERT INTO ledger_entries"):
            entry_id = uuid4()
            self.ledger_entries.append({**params, "entry_id": entry_id})
            return entry_id
        raise AssertionError(f"unexpected scalar SQL: {sql}")

    async def execute(self, stmt: Any) -> Any:
        """Handle enrollment read, watermark decrement, Stripe outbox, and wakes."""
        compiled = stmt.compile(dialect=PG)
        sql = str(compiled)
        params = compiled.params
        if "FROM organizations" in sql:
            if not self.org_exists:
                return _Rows([])
            return _Rows([(self.charges_from, self.stripe_usage_from)])
        if sql.startswith("UPDATE transfer_ledger_watermarks"):
            org_id = params["organization_id_1"]
            self.watermarks[org_id] = Decimal(params["unposted_micros"])
            return None
        if sql.startswith("INSERT INTO stripe_usage_deliveries"):
            self.stripe_deliveries.append(dict(params))
            return None
        if sql.startswith("SELECT pg_notify"):
            self.wakes.append(tuple(params.values()))
            return None
        raise AssertionError(f"unexpected execute SQL: {sql}")


def _price_row(
    sku: str = "Network Internet Data Transfer Out from Americas to Americas",
    unit_price: str = "0.12",
    region: str = "us-east1",
) -> ComputePrice:
    """One `ComputePrice` catalog row."""
    return ComputePrice(
        price_id=uuid4(),
        source=PriceSource.CATALOG,
        sku=sku,
        sku_id="SKU-1",
        region=region,
        unit="gibibyte",
        unit_price=Decimal(unit_price),
        effective_from=date(2026, 12, 1),
        recorded_at=NOW,
    )


def _markup_row(multiplier: str = "1.25") -> ComputeMarkup:
    """One `ComputeMarkup` row."""
    return ComputeMarkup(
        markup_id=uuid4(),
        multiplier=Decimal(multiplier),
        effective_from=date(2026, 12, 8),
    )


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


async def test_sub_cent_accumulation_posts_exact_whole_cents_to_ledger() -> None:
    """Multiple sub-cent pulls accumulate in the watermark and debit whole cents."""
    session = _FakeSession(
        prices=[_price_row()],
        markup=_markup_row("1.25"),
        charges_from=NOW - timedelta(hours=1),
    )
    # 50 MiB @ $0.15/GiB = 7324.21875 micros (< 1 cent).
    fifty_mib = 50 * 1024 * 1024
    first = await record_transfer_event(
        cast(AsyncSession, session),
        _meta(event_key="req-1"),
        fifty_mib,
        occurred_at=NOW,
    )
    assert first.event_id is not None
    assert first.posted_cents == 0
    assert session.ledger_entries == []
    assert session.watermarks[UUID(ORG_ID)] == Decimal("150000") * 50 / 1024

    # Second 50 MiB crosses 10,000 micros (14,648.4375 -> 1 cent + 4,648.4375).
    second = await record_transfer_event(
        cast(AsyncSession, session),
        _meta(event_key="req-2"),
        fifty_mib,
        occurred_at=NOW,
    )
    assert second.event_id is not None
    assert second.posted_cents == 1
    assert len(session.ledger_entries) == 1
    entry = session.ledger_entries[0]
    assert entry["kind"] is LedgerEntryKind.TRANSFER_CHARGE
    assert entry["amount_usd_cents"] == 1
    assert entry["debit_account"] == f"organization:{ORG_ID}"
    assert entry["credit_account"] == PLATFORM_TRANSFER_ACCOUNT
    assert entry["ref_type"] == "transfer_usage_event"
    assert entry["ref_id"] == second.event_id
    assert entry["transaction_id"] == second.event_id
    assert session.watermarks[UUID(ORG_ID)] == Decimal("150000") * 100 / 1024 - 10_000

    # Replaying `req-2` is idempotent: no second row, watermark change, or ledger debit.
    dup = await record_transfer_event(
        cast(AsyncSession, session),
        _meta(event_key="req-2"),
        fifty_mib,
        occurred_at=NOW,
    )
    assert dup.event_id is None
    assert dup.posted_cents == 0
    assert len(session.inserted_events) == 2
    assert len(session.ledger_entries) == 1


@pytest.mark.parametrize(
    ("kwargs", "charges_from", "has_prices"),
    [
        pytest.param(
            {"payer": Payer.PLATFORM},
            NOW - timedelta(hours=1),
            True,
            id="platform-paid",
        ),
        pytest.param({}, None, True, id="unenrolled-org"),
        pytest.param({}, NOW + timedelta(hours=1), True, id="before-enrollment"),
        pytest.param({}, NOW - timedelta(hours=1), False, id="unpriced"),
        pytest.param(
            {
                "transfer_kind": TransferKind.INGRESS,
                "direction": "ingress",
                "feature": "task_push",
            },
            NOW - timedelta(hours=1),
            True,
            id="free-ingress",
        ),
    ],
)
async def test_recorder_skips_ledger_for_unbilled_or_unenrolled_transfers(
    kwargs: dict[str, Any], charges_from: datetime | None, has_prices: bool
) -> None:
    """Events still record, while watermarks and ledger stay untouched when unbilled."""
    session = _FakeSession(
        prices=[_price_row()] if has_prices else [],
        markup=_markup_row("1.25"),
        charges_from=charges_from,
    )
    recorded = await record_transfer_event(
        cast(AsyncSession, session), _meta(**kwargs), ONE_GIB, occurred_at=NOW
    )
    assert recorded.event_id is not None
    assert recorded.posted_cents == 0
    assert session.watermarks == {}
    assert session.ledger_entries == []


async def test_recorder_rejects_negative_bytes() -> None:
    """Negative byte counts raise ValueError before touching the database."""
    session = AsyncMock()
    with pytest.raises(ValueError, match="non-negative"):
        await record_transfer_event(session, _meta(), -1)
    session.scalar.assert_not_awaited()


async def test_transfer_charge_ignores_a_bound_compute_accounting_markup() -> None:
    """The default transfer recorder uses stored markup even with a compute policy."""
    session = _FakeSession(prices=[_price_row()], markup=_markup_row("1.25"))
    policy = SimpleNamespace(
        current_markup=AsyncMock(
            return_value=Markup(UUID(int=9), Decimal("9"), date(2026, 12, 18))
        )
    )

    with compute_accounting_scope(cast(Any, policy)):
        recorded = await record_transfer_event(
            cast(AsyncSession, session), _meta(), ONE_GIB, occurred_at=NOW
        )

    assert recorded.cost_micros == Decimal("120000")
    assert recorded.charge_micros == Decimal("150000")
    assert policy.current_markup.await_count == 0


async def test_transfer_rate_query_filters_by_transfer_sku_prefixes() -> None:
    """`_transfer_rates` filters `compute_prices` by the transfer kind's prefixes."""
    session = _FakeSession(prices=[_price_row()], markup=_markup_row("1.25"))
    await record_transfer_event(
        cast(AsyncSession, session), _meta(), ONE_GIB, occurred_at=NOW
    )
    assert len(session.price_queries) == 1
    sql = session.price_queries[0]
    assert "Network Internet Data Transfer Out from Americas to Americas" in sql
    assert "Network Data Transfer Out via Carrier Peering Network" in sql
    assert "LIKE" in sql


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


async def test_transfer_charge_enqueues_stripe_delivery_and_wakes_worker() -> None:
    """Whole-cent debits enqueue Stripe outbox + NOTIFY once when enrolled."""
    session = _FakeSession(
        prices=[_price_row()],
        markup=_markup_row("1.25"),
        charges_from=NOW - timedelta(hours=1),
        stripe_usage_from=NOW,
    )
    with patch("ge_api.services.transfer_metering.datetime", wraps=datetime) as clock:
        clock.now.return_value = NOW + timedelta(seconds=5)
        recorded = await record_transfer_event(
            cast(AsyncSession, session),
            _meta(event_key="stripe-1"),
            ONE_GIB,
            occurred_at=NOW,
        )
    assert recorded.posted_cents == 15
    assert len(session.ledger_entries) == 1
    entry_id = session.ledger_entries[0]["entry_id"]
    assert session.stripe_deliveries == [
        {
            "entry_id": entry_id,
            "attempt_id": None,
            "transfer_event_id": recorded.event_id,
            "organization_id": UUID(ORG_ID),
            "amount_usd_cents": 15,
            "identifier": f"ge:transfer:{recorded.event_id}",
            "event_occurred_at": NOW,
        }
    ]
    assert session.wakes == [(QUEUE_CHANNEL, STRIPE_USAGE_SUBJECT)]

    # Duplicate event_key replay is idempotent: no extra ledger, outbox, or wake.
    dup = await record_transfer_event(
        cast(AsyncSession, session),
        _meta(event_key="stripe-1"),
        ONE_GIB,
        occurred_at=NOW,
    )
    assert dup.event_id is None
    assert dup.posted_cents == 0
    assert len(session.ledger_entries) == 1
    assert len(session.stripe_deliveries) == 1
    assert len(session.wakes) == 1


async def test_transfer_stripe_clamps_future_ts_and_respects_boundaries() -> None:
    """Future occurred_at clamps to now; missing/pre-boundary orgs skip outbox."""
    future = NOW + timedelta(minutes=10)
    enrolled = _FakeSession(
        prices=[_price_row()],
        markup=_markup_row("1.25"),
        charges_from=NOW,
        stripe_usage_from=NOW,
    )
    with patch("ge_api.services.transfer_metering.datetime", wraps=datetime) as clock:
        clock.now.return_value = NOW
        await record_transfer_event(
            cast(AsyncSession, enrolled),
            _meta(event_key="future-1"),
            ONE_GIB,
            occurred_at=future,
        )
    assert enrolled.stripe_deliveries[0]["event_occurred_at"] == NOW

    for label, stripe_from in (
        ("unenrolled", None),
        ("before-stripe", NOW + timedelta(seconds=1)),
    ):
        sess = _FakeSession(
            prices=[_price_row()],
            markup=_markup_row("1.25"),
            charges_from=NOW - timedelta(hours=1),
            stripe_usage_from=stripe_from,
        )
        recorded = await record_transfer_event(
            cast(AsyncSession, sess),
            _meta(event_key=label),
            ONE_GIB,
            occurred_at=NOW,
        )
        assert recorded.posted_cents == 15
        assert len(sess.ledger_entries) == 1
        assert sess.stripe_deliveries == []
        assert sess.wakes == []

    # Active stripe_usage_from never enqueues when charges_from is unmet or org missing.
    for charges_from, org_exists in (
        (None, True),
        (NOW + timedelta(seconds=1), True),
        (NOW - timedelta(hours=1), False),
    ):
        blocked = _FakeSession(
            prices=[_price_row()],
            markup=_markup_row("1.25"),
            charges_from=charges_from,
            stripe_usage_from=NOW - timedelta(hours=1),
            org_exists=org_exists,
        )
        recorded = await record_transfer_event(
            cast(AsyncSession, blocked),
            _meta(event_key=f"blocked-{charges_from}-{org_exists}"),
            ONE_GIB,
            occurred_at=NOW,
        )
        assert recorded.posted_cents == 0
        assert blocked.watermarks == {}
        assert blocked.ledger_entries == []
        assert blocked.stripe_deliveries == []
        assert blocked.wakes == []


async def test_sub_cent_watermark_rollover_enqueues_on_first_eligible_cent() -> None:
    """Pre-boundary sub-cent remainder rides into the first post-boundary whole cent."""
    session = _FakeSession(
        prices=[_price_row()],
        markup=_markup_row("1.25"),
        charges_from=NOW - timedelta(hours=1),
        stripe_usage_from=NOW,
    )
    fifty_mib = 50 * 1024 * 1024
    first = await record_transfer_event(
        cast(AsyncSession, session),
        _meta(event_key="roll-1"),
        fifty_mib,
        occurred_at=NOW - timedelta(seconds=10),
    )
    assert first.posted_cents == 0
    assert session.ledger_entries == []
    assert session.stripe_deliveries == []
    assert session.wakes == []

    with patch("ge_api.services.transfer_metering.datetime", wraps=datetime) as clock:
        clock.now.return_value = NOW + timedelta(seconds=5)
        second = await record_transfer_event(
            cast(AsyncSession, session),
            _meta(event_key="roll-2"),
            fifty_mib,
            occurred_at=NOW,
        )
    assert second.posted_cents == 1
    assert len(session.ledger_entries) == 1
    assert session.stripe_deliveries == [
        {
            "entry_id": session.ledger_entries[0]["entry_id"],
            "attempt_id": None,
            "transfer_event_id": second.event_id,
            "organization_id": UUID(ORG_ID),
            "amount_usd_cents": 1,
            "identifier": f"ge:transfer:{second.event_id}",
            "event_occurred_at": NOW,
        }
    ]
    assert session.wakes == [(QUEUE_CHANNEL, STRIPE_USAGE_SUBJECT)]
