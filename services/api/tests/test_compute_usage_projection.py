"""Month projections preserve the ledger's grouping and state rules."""

from datetime import UTC, date, datetime
from uuid import UUID

from ge_api.services.compute_usage import (
    AttemptFacts,
    AttemptNumbers,
    CloseFacts,
    MonthLines,
    PartCents,
    _view,
)
from ge_api.services.compute_usage_projection import month_document, month_index
from ge_core.metering.payer import AttemptOutcome, Payer


def test_month_document_sums_users_lanes_and_cloud_run_days() -> None:
    """Platform work is excluded from user-paid gap, not month or lane totals."""
    at = datetime(2026, 11, 10, 17, tzinfo=UTC)
    user = AttemptFacts(UUID(int=1), "user", "alice", "feature", "gcpbatch", at)
    platform = AttemptFacts(UUID(int=2), "platform", None, "feature", "cloudrun", at)
    close = CloseFacts(at, Payer.USER, AttemptOutcome.COMPLETED)
    views = [
        _view(
            user,
            close,
            AttemptNumbers(estimate=10, billed=8, allocated=9),
            date(2026, 11, 12),
        ),
        _view(platform, None, AttemptNumbers(estimate=5), date(2026, 11, 12)),
    ]
    document = month_document(
        MonthLines("2026-11", always_on_micros=42), {at.date(): 123}, views, None
    )
    assert document["totals"]["attempts"] == 2
    assert document["totals"]["estimate_cents"] == 15
    assert document["user_paid"]["estimate_cents"] == 10
    assert [(row["user_id"], row["estimate_cents"]) for row in document["users"]] == [
        ("alice", 10),
        ("platform", 5),
    ]
    assert [row["lane"] for row in document["accuracy"]] == ["cloudrun", "gcpbatch"]
    assert document["days"] == [
        {
            "day": "2026-11-10",
            "pool_micros": 123,
            "executions": 1,
            "unpriced": 0,
            "estimate_cents": 5,
        }
    ]
    assert document["close"] is None


def test_month_document_counts_an_open_user_attempt_as_user_paid() -> None:
    """An attempt a user still has open earns margin until its close says otherwise."""
    at = datetime(2026, 11, 10, 17, tzinfo=UTC)
    user = AttemptFacts(UUID(int=4), "user", "alice", "feature", "gcpbatch", at)
    document = month_document(
        MonthLines("2026-11"),
        {},
        [_view(user, None, AttemptNumbers(estimate=7), at.date())],
        None,
    )
    assert document["user_paid"]["estimate_cents"] == 7
    assert document["totals"]["estimate_cents"] == 7


def test_month_document_preserves_negative_cost_and_payer() -> None:
    """Negative adjustments count in totals, but platform-paid work adds no margin."""
    at = datetime(2026, 11, 10, 17, tzinfo=UTC)
    attempt = AttemptFacts(UUID(int=3), "user", "alice", "feature", "gcpbatch", at)
    close = CloseFacts(at, Payer.PLATFORM, AttemptOutcome.FAILED)
    numbers = AttemptNumbers(
        estimate=0, billed=-4, allocated=3, parts={"gpu:L4": PartCents(-4, 3)}
    )
    document = month_document(
        MonthLines("2026-11"), {}, [_view(attempt, close, numbers, at.date())], None
    )
    assert document["totals"]["billed_cents"] == -4
    assert document["totals"]["gpu_billed_cents"] == -4
    assert document["user_paid"]["billed_cents"] == 0
    assert document["accuracy"][0]["billed_attempts"] == 1


def test_month_document_keeps_a_pool_without_an_execution() -> None:
    """A Cloud Run bill day remains visible when no metered attempt ran that day."""
    document = month_document(MonthLines("2026-11"), {date(2026, 11, 2): 75}, [], None)
    assert document["days"] == [
        {
            "day": "2026-11-02",
            "pool_micros": 75,
            "executions": 0,
            "unpriced": 0,
            "estimate_cents": 0,
        }
    ]
    assert document["users"] == []
    assert document["accuracy"] == []


def test_month_document_preserves_service_cost_order() -> None:
    """JSONB must not alphabetize the REST list's descending service costs."""
    lines = MonthLines(
        "2026-11", always_on_by_service={"Z service": 900, "A service": 10}
    )
    document = month_document(lines, {}, [], None)
    assert document["lines"]["always_on_by_service"] == [
        ["Z service", 900],
        ["A service", 10],
    ]


def test_month_index_keeps_rest_order_and_dates() -> None:
    """The index holds month metadata without copying full billing documents."""
    rows = [("2026-11", False, date(2026, 11, 16)), ("2026-10", True, None)]
    assert month_index(rows) == [
        {"month": "2026-11", "closed": False, "latest_usage_date": "2026-11-16"},
        {"month": "2026-10", "closed": True, "latest_usage_date": None},
    ]
