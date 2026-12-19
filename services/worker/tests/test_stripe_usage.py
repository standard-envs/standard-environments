"""Stripe usage requests, durable outcomes, and worker wake behavior."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import parse_qs
from uuid import uuid4

import httpx
import pytest
import sqlalchemy as sa
from pydantic import SecretStr
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.evaluator import _EvaluatorCompiler
from sqlalchemy.sql import operators

from ge_api.db.tables import StripeUsageDelivery
from ge_api.services.stripe_client import StripeClient, stripe_http
from ge_api.services.worker_wakes import WorkerWakes, wait_for_change
from ge_worker import main
from ge_worker.service import JobService
from ge_worker.settings import WorkerSettings
from ge_worker.stripe_usage import drain_stripe_usage

NOW = datetime(2026, 12, 14, 12, tzinfo=UTC)
EVENT = "compute_charge_cents"
CUSTOMER = "cus_prepaid"


class _Database:
    """Mock a session whose connection is checked out only during a transaction."""

    def __init__(self, *reads: Any) -> None:
        """Supply the scalar results and track all executed statements."""
        self.connected = False
        self.session = MagicMock(spec=AsyncSession)
        self.session.begin.side_effect = self.transaction
        self.session.scalar.side_effect = self.read
        self.reads = iter(reads)
        self.sessionmaker = MagicMock(side_effect=self.open)

    @asynccontextmanager
    async def open(self) -> AsyncIterator[AsyncSession]:
        """Close the connection on exit if a read opened an implicit transaction."""
        try:
            yield self.session
        finally:
            self.connected = False

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[None]:
        """Commit an explicit transaction before its next caller step."""
        try:
            yield
        finally:
            self.connected = False

    async def read(self, _stmt: Any) -> Any:
        """Start a read transaction and return its fixture result."""
        self.connected = True
        return next(self.reads)

    def outcome(self) -> dict[str, Any]:
        """Read values from the single outbox outcome write."""
        self.session.execute.assert_awaited_once()
        args = self.session.execute.await_args.args
        stmt = args[0].compile(dialect=postgresql.dialect())
        assert str(stmt).startswith("UPDATE stripe_usage_deliveries")
        return dict(stmt.params)


def _pending(**overrides: Any) -> StripeUsageDelivery:
    """Build a row with the default values for an enqueued charge."""
    attempt_id = uuid4()
    return StripeUsageDelivery(
        **{
            "entry_id": uuid4(),
            "attempt_id": attempt_id,
            "organization_id": uuid4(),
            "amount_usd_cents": 67,
            "identifier": f"ge:attempt:{attempt_id}",
            "event_occurred_at": NOW - timedelta(seconds=30),
            "attempts": 0,
            "status": "pending",
            "created_at": NOW,
            "updated_at": NOW,
        }
        | overrides
    )


async def test_grant_funded_org_saves_a_customer_and_sends_whole_cents() -> None:
    """Use the same customer creation key as Checkout and the returned customer ID."""
    delivery = _pending()
    db = _Database(delivery, None, CUSTOMER, None, None)
    requests: list[httpx.Request] = []

    def send(request: httpx.Request) -> httpx.Response:
        """Record both Stripe requests while no database connection is held."""
        assert not db.connected
        requests.append(request)
        if request.url.path == "/v1/customers":
            return httpx.Response(200, json={"id": CUSTOMER})
        return httpx.Response(202)

    async with stripe_http(
        "meter-test-key", transport=httpx.MockTransport(send)
    ) as http:
        assert (
            await drain_stripe_usage(
                db.sessionmaker,
                StripeClient(http),
                EVENT,
                asyncio.Event(),
                clock=lambda: NOW,
            )
            is None
        )

    customer, meter = requests
    assert customer.url.path == "/v1/customers"
    assert (
        customer.headers["Idempotency-Key"]
        == f"create-customer:{delivery.organization_id}"
    )
    assert (meter.method, meter.url.path) == ("POST", "/v1/billing/meter_events")
    assert meter.headers["Idempotency-Key"] == f"stripe-meter:{delivery.identifier}"
    assert parse_qs(meter.content.decode()) == {
        "event_name": [EVENT],
        "identifier": [delivery.identifier],
        "timestamp": [str(int((NOW - timedelta(seconds=30)).timestamp()))],
        "payload[stripe_customer_id]": [CUSTOMER],
        "payload[value]": ["67"],
    }
    assert db.session.scalar.await_count == 5
    posted = db.outcome()
    assert (posted["status"], posted["sent_at"], posted["last_error"]) == (
        "sent",
        NOW,
        None,
    )


@pytest.mark.parametrize(
    ("http_status", "attempts", "retry_after", "delay", "expected_status"),
    [
        (429, 0, "90", 90, "pending"),
        (503, 2, None, 20, "pending"),
        (None, 1, None, 10, "pending"),
        (400, 0, None, None, "failed_permanent"),
        (409, 0, None, None, "failed_permanent"),
    ],
)
async def test_delivery_records_the_stripe_outcome(
    http_status: int | None,
    attempts: int,
    retry_after: str | None,
    delay: int | None,
    expected_status: str,
) -> None:
    """Persist only retryable failures with a deadline and incremented retry count."""
    db = _Database(_pending(attempts=attempts), CUSTOMER, None, None)
    requests: list[str] = []

    def send(request: httpx.Request) -> httpx.Response:
        """Report the selected outcome with a response body that must stay private."""
        assert not db.connected
        requests.append(request.url.path)
        if http_status is None:
            raise httpx.ReadTimeout("stripe detail", request=request)
        return httpx.Response(
            http_status,
            headers={"Retry-After": retry_after} if retry_after else None,
            json={
                "error": {"code": "idempotency_key_in_use", "message": "stripe detail"}
            },
        )

    async with stripe_http(
        "meter-test-key", transport=httpx.MockTransport(send)
    ) as http:
        await drain_stripe_usage(
            db.sessionmaker,
            StripeClient(http),
            EVENT,
            asyncio.Event(),
            clock=lambda: NOW,
        )

    assert requests == ["/v1/billing/meter_events"]
    posted = db.outcome()
    assert posted["status"] == expected_status
    assert posted["attempts"] == attempts + int(delay is not None)
    assert posted["next_attempt_at"] == (
        NOW + timedelta(seconds=delay) if delay else None
    )
    assert posted["sent_at"] is None
    assert "stripe detail" not in posted["last_error"]


async def test_customer_creation_conflicting_with_checkout_is_retried() -> None:
    """A concurrent create can finish before the worker next reads the customer."""
    db = _Database(_pending(), None, None, None)

    def conflict(request: httpx.Request) -> httpx.Response:
        """Return Stripe's in-progress idempotency response only to customer create."""
        assert not db.connected
        assert request.url.path == "/v1/customers"
        return httpx.Response(409, json={"error": {"code": "idempotency_key_in_use"}})

    async with stripe_http(
        "meter-test-key", transport=httpx.MockTransport(conflict)
    ) as http:
        await drain_stripe_usage(
            db.sessionmaker,
            StripeClient(http),
            EVENT,
            asyncio.Event(),
            clock=lambda: NOW,
        )

    posted = db.outcome()
    assert (posted["status"], posted["next_attempt_at"]) == (
        "pending",
        NOW + timedelta(seconds=5),
    )


async def test_expired_usage_never_reaches_stripe() -> None:
    """An expired outbox row is terminal before any customer lookup or HTTP call."""
    db = _Database(_pending(event_occurred_at=NOW - timedelta(days=35)), None, None)
    stripe = AsyncMock(spec=StripeClient)
    await drain_stripe_usage(
        db.sessionmaker, stripe, EVENT, asyncio.Event(), clock=lambda: NOW
    )
    assert db.session.scalar.await_count == 3
    assert not stripe.method_calls
    posted = db.outcome()
    assert (posted["status"], posted["last_error"]) == (
        "failed_permanent",
        "Stripe meter timestamp expired",
    )


class _OutboxQuery(_EvaluatorCompiler):
    """Evaluate the drain's predicates and sort keys on delivery fixtures."""

    def visit_textclause(self, clause: Any) -> Any:
        """Apply the pending index predicate."""
        assert clause.text == "status = 'pending'"
        return lambda row: row.status == "pending"

    def visit_unary(self, clause: Any) -> Any:
        """Keep ascending values and rank missing deadlines as the query specifies."""
        value = self.process(clause.element)
        if clause.modifier is operators.asc_op:
            return value
        assert clause.modifier in (operators.nulls_first_op, operators.nulls_last_op)
        last = clause.modifier is operators.nulls_last_op
        return lambda row: ((value(row) is None) == last, value(row))


async def test_drain_sends_overdue_retry_before_fresh_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Send due retries first, then fresh rows, leaving future retries scheduled."""
    due = NOW + timedelta(seconds=90)
    fresh = _pending(next_attempt_at=None)
    older = _pending(next_attempt_at=None, created_at=NOW - timedelta(seconds=2))
    exact = _pending(attempts=1, next_attempt_at=NOW)
    overdue = _pending(attempts=1, next_attempt_at=NOW - timedelta(seconds=5))
    rows = [
        fresh,
        _pending(attempts=1, next_attempt_at=due + timedelta(seconds=10)),
        exact,
        older,
        overdue,
        _pending(attempts=1, next_attempt_at=due),
    ]
    query = _OutboxQuery(StripeUsageDelivery)
    delivered = []

    async def read(stmt: Any) -> Any:
        """Apply the actual filter and ordering or aggregate to the pending rows."""
        matches = query.process(stmt.whereclause)
        candidates = [row for row in rows if matches(row)]
        selected = stmt.column_descriptions[0]["expr"]
        if selected is not StripeUsageDelivery:
            assert selected.compare(sa.func.min(StripeUsageDelivery.next_attempt_at))
            return min((row.next_attempt_at for row in candidates), default=None)
        for key in reversed(stmt._order_by_clauses):
            candidates.sort(key=query.process(key))
        return candidates[0] if candidates else None

    async def deliver(
        _db: Any, _stripe: Any, _event: str, row: StripeUsageDelivery, _clock: Any
    ) -> None:
        """Record each send and remove the delivery from pending work."""
        assert row.status == "pending"
        delivered.append(row.identifier)
        row.status = "sent"

    db = _Database()
    db.session.scalar.side_effect = read
    monkeypatch.setattr("ge_worker.stripe_usage._deliver", deliver)
    deadline = await drain_stripe_usage(
        db.sessionmaker,
        AsyncMock(spec=StripeClient),
        EVENT,
        asyncio.Event(),
        clock=lambda: NOW,
    )
    assert delivered == [
        overdue.identifier,
        exact.identifier,
        older.identifier,
        fresh.identifier,
    ]
    assert deadline == due


async def test_draining_waits_until_the_row_deadline() -> None:
    """A retry in the future leaves the row alone and returns its exact deadline."""
    due = NOW + timedelta(seconds=90)
    db = _Database(None, due)
    stripe = AsyncMock(spec=StripeClient)
    assert (
        await drain_stripe_usage(
            db.sessionmaker, stripe, EVENT, asyncio.Event(), clock=lambda: NOW
        )
        == due
    )
    assert db.session.scalar.await_count == 2
    db.session.execute.assert_not_awaited()
    assert not stripe.method_calls


async def test_supervisor_subscribes_before_start_and_has_no_idle_timer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A notice committed during startup causes another read, then idle waits."""
    wakes = WorkerWakes()
    monkeypatch.setattr(main, "worker_wakes", wakes)
    waits: list[tuple[bool, float | None]] = []
    stop = asyncio.Event()
    reads = 0

    async def drain(*_args: Any) -> None:
        """Deliver a notice on the first read, before the consumer begins waiting."""
        nonlocal reads
        reads += 1
        if reads == 1:
            wakes.receive(None, 0, "ge_worker_queues", "queue:stripe-usage")

    async def wait(
        changed: asyncio.Event, stopped: asyncio.Event, delay: float | None
    ) -> None:
        """Record each wait and end the second one via real shutdown handling."""
        waits.append((changed.is_set(), delay))
        if len(waits) == 2:
            stop.set()
        assert changed.is_set() or stop.is_set()
        await wait_for_change(changed, stopped, delay)

    monkeypatch.setattr(main, "drain_stripe_usage", drain)
    monkeypatch.setattr(main, "wait_for_change", wait)
    settings = WorkerSettings(
        _env_file=None,
        stripe_meter_secret_key=SecretStr("meter-test-key"),
        stripe_meter_event_name=EVENT,
    )
    await main._supervise_stripe_usage_drain(MagicMock(), settings, stop)
    assert reads == 2
    assert waits == [(True, None), (False, None)]


@pytest.mark.parametrize(
    ("event_name", "due"), [(EVENT, True), (EVENT, False), ("", True)]
)
async def test_deployment_reconcile_only_notifies_for_enabled_due_usage(
    event_name: str, due: bool
) -> None:
    """Recover a Stripe wake on the existing tick even when provider scans are off."""
    db = _Database(due)
    service = JobService.__new__(JobService)
    service._sessionmaker = db.sessionmaker
    service._settings = WorkerSettings(
        _env_file=None,
        reconcile_interval_seconds=0,
        stripe_meter_secret_key=SecretStr("meter-test-key"),
        stripe_meter_event_name=event_name,
    )
    await service.reconcile_remote_lanes()

    assert db.session.scalar.await_count == int(bool(event_name))
    if event_name and due:
        db.session.execute.assert_awaited_once()
        notice = db.session.execute.await_args.args[0].compile(
            dialect=postgresql.dialect()
        )
        assert list(notice.params.values()) == [
            "ge_worker_queues",
            "queue:stripe-usage",
        ]
    else:
        db.session.execute.assert_not_awaited()


async def test_transfer_delivery_row_sends_without_attempt_id() -> None:
    """Worker delivers a transfer outbox row with attempt_id=None by identifier."""
    event_id = uuid4()
    delivery = _pending(
        attempt_id=None,
        transfer_event_id=event_id,
        identifier=f"ge:transfer:{event_id}",
        amount_usd_cents=15,
    )
    db = _Database(delivery, CUSTOMER, None, None)
    requests: list[httpx.Request] = []

    def send(request: httpx.Request) -> httpx.Response:
        """Capture the Stripe meter request while no DB connection is open."""
        assert not db.connected
        requests.append(request)
        return httpx.Response(202)

    async with stripe_http(
        "meter-test-key", transport=httpx.MockTransport(send)
    ) as http:
        assert (
            await drain_stripe_usage(
                db.sessionmaker,
                StripeClient(http),
                EVENT,
                asyncio.Event(),
                clock=lambda: NOW,
            )
            is None
        )

    assert len(requests) == 1
    meter = requests[0]
    assert (meter.method, meter.url.path) == ("POST", "/v1/billing/meter_events")
    assert meter.headers["Idempotency-Key"] == f"stripe-meter:ge:transfer:{event_id}"
    assert parse_qs(meter.content.decode()) == {
        "event_name": [EVENT],
        "identifier": [f"ge:transfer:{event_id}"],
        "timestamp": [str(int((NOW - timedelta(seconds=30)).timestamp()))],
        "payload[stripe_customer_id]": [CUSTOMER],
        "payload[value]": ["15"],
    }
    posted = db.outcome()
    assert (posted["status"], posted["sent_at"], posted["last_error"]) == (
        "sent",
        NOW,
        None,
    )
