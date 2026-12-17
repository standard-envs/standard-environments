"""Month projections preserve the ledger's grouping and state rules."""

from datetime import UTC, date, datetime
from uuid import UUID

from ge_api.db.tables import ComputeUsageAttempt, ComputeUsageClose
from ge_api.routers.compute_usage import _attempt
from ge_api.services.compute_usage import (
    AttemptFacts,
    AttemptNumbers,
    CloseFacts,
    Markup,
    MonthLines,
    OrganizationFacts,
    PartCents,
    TransferEventFacts,
    _view,
    summarize_transfer_month,
    transfer_billed_cents,
)
from ge_api.services.compute_usage_projection import (
    attempt_document,
    attempt_view_rows,
    month_document,
    month_index,
)
from ge_core.metering.payer import AttemptOutcome, Payer
from ge_core.metering.usage import UsageSource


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


def test_month_document_groups_per_user_features_in_rest_order() -> None:
    """Per-user features rank by estimate desc then name and sum to user totals."""
    at = datetime(2026, 11, 10, 17, tzinfo=UTC)
    a1 = AttemptFacts(UUID(int=10), "k1", "alice", "zeta", "gcpbatch", at)
    a2 = AttemptFacts(UUID(int=11), "k2", "alice", "alpha", "gcpbatch", at)
    a3 = AttemptFacts(UUID(int=12), "k3", None, "ingest", "cloudrun", at)
    close = CloseFacts(at, Payer.USER, AttemptOutcome.COMPLETED)
    views = [
        _view(a1, close, AttemptNumbers(estimate=20, billed=15), at.date()),
        _view(a2, close, AttemptNumbers(estimate=20, billed=10), at.date()),
        _view(a3, None, AttemptNumbers(estimate=5), at.date()),
    ]
    document = month_document(MonthLines("2026-11"), {}, views, None)
    assert [
        (r["feature"], r["estimate_cents"]) for r in document["user_features"]["alice"]
    ] == [
        ("alpha", 20),
        ("zeta", 20),
    ]
    assert sum(r["estimate_cents"] for r in document["user_features"]["alice"]) == 40
    assert [
        (r["feature"], r["attempts"]) for r in document["user_features"]["platform"]
    ] == [("ingest", 1)]


def test_month_document_groups_people_by_organization() -> None:
    """Each organization holds only its own attempts' people and features."""
    at = datetime(2026, 11, 10, 17, tzinfo=UTC)
    lab, home = str(UUID(int=71)), str(UUID(int=72))

    def view(number: int, user: str | None, cents: int, organization: str | None):
        """One open attempt of *user*'s, under *organization*."""
        facts = AttemptFacts(
            UUID(int=number), f"k{number}", user, "runs", "gcpbatch", at, organization
        )
        return _view(facts, None, AttemptNumbers(estimate=cents), at.date())

    views = [
        view(1, "alice", 10, lab),
        view(2, "bob", 20, lab),
        view(3, "alice", 5, home),
        view(4, None, 1, None),
    ]
    named = {
        lab: OrganizationFacts("Lab", "shared", "bob"),
        home: OrganizationFacts("Personal", "personal", "alice"),
    }
    document = month_document(MonthLines("2026-11"), {}, views, None, named)

    assert [
        (row["organization_id"], row["name"], row["kind"], row["created_by"])
        for row in document["organizations"]
    ] == [
        (lab, "Lab", "shared", "bob"),
        (home, "Personal", "personal", "alice"),
        ("platform", None, None, None),
    ]
    assert [
        (
            row["attempts"],
            row["estimate_cents"],
            [(user["user_id"], user["estimate_cents"]) for user in row["users"]],
            {
                user: [feature["estimate_cents"] for feature in features]
                for user, features in row["user_features"].items()
            },
        )
        for row in document["organizations"]
    ] == [
        (2, 30, [("bob", 20), ("alice", 10)], {"alice": [10], "bob": [20]}),
        (1, 5, [("alice", 5)], {"alice": [5]}),
        (1, 1, [("platform", 1)], {"platform": [1]}),
    ]
    # The month's own people still count every organization's attempts.
    assert [(row["user_id"], row["estimate_cents"]) for row in document["users"]] == [
        ("bob", 20),
        ("alice", 15),
        ("platform", 1),
    ]


def test_attempt_view_rows_preserves_snapshot_guard_and_sort_keys() -> None:
    """A late close stays omitted; sort keys separate zero from missing cents."""
    at_early = datetime(2026, 11, 10, 17, 0, 0, 1, tzinfo=UTC)
    at_late = datetime(2026, 11, 10, 17, 0, 0, 2, tzinfo=UTC)
    id_open, id_closed = UUID(int=21), UUID(int=22)
    open_view = _view(
        AttemptFacts(id_open, "k-open", None, "ingest", "cloudrun", at_early),
        None,
        AttemptNumbers(estimate=0, billed=None, allocated=None),
        at_early.date(),
    )
    closed_view = _view(
        AttemptFacts(id_closed, "k-closed", "alice", "runs", "gcpbatch", at_late),
        CloseFacts(at_late, Payer.USER, AttemptOutcome.COMPLETED),
        AttemptNumbers(
            estimate=None, billed=-4, allocated=3, parts={"gpu:L4": PartCents(-4, 3)}
        ),
        at_late.date(),
    )
    attempt_open = ComputeUsageAttempt(
        attempt_id=id_open,
        attempt_key="k-open",
        user_id=None,
        feature="ingest",
        lane="cloudrun",
        phase="run",
        machine_type="n2-standard-4",
        source=UsageSource.LIVE,
        started_at=at_early,
        approximations=["boot"],
    )
    late_close = ComputeUsageClose(
        attempt_id=id_open,
        running_at=at_early,
        ended_at=at_late,
        outcome=AttemptOutcome.COMPLETED,
        reason="late",
        payer=Payer.USER,
        payer_rule_version="v1",
        machine_type="override",
        approximations=["close_flag"],
    )
    attempt_closed = ComputeUsageAttempt(
        attempt_id=id_closed,
        attempt_key="k-closed",
        user_id="alice",
        feature="runs",
        lane="gcpbatch",
        phase="run",
        machine_type="a2-highgpu-1g",
        source=UsageSource.LIVE,
        started_at=at_late,
        approximations=["b"],
    )
    close_closed = ComputeUsageClose(
        attempt_id=id_closed,
        running_at=at_early,
        ended_at=at_late,
        outcome=AttemptOutcome.COMPLETED,
        reason=None,
        payer=Payer.USER,
        payer_rule_version="v1",
        machine_type=None,
        approximations=["a"],
    )
    projected = attempt_view_rows(
        "2026-11",
        [closed_view, open_view],
        {
            id_open: (attempt_open, late_close),
            id_closed: (attempt_closed, close_closed),
        },
        version=2,
        owner_key="audience:owner",
    )
    assert [row["user_id"] for row in projected] == ["alice", "platform"]
    # Microsecond keys sort strictly in UTC microsecond order.
    assert projected[0]["started_at_key"] > projected[1]["started_at_key"]
    # Zero estimate sets has_estimate=True; missing estimate sets has_estimate=False.
    assert (projected[0]["has_estimate"], projected[0]["estimate_cents"]) == (False, 0)
    assert (projected[1]["has_estimate"], projected[1]["estimate_cents"]) == (True, 0)
    assert (projected[0]["has_billed"], projected[0]["billed_cents"]) == (True, -4)
    assert (projected[1]["has_billed"], projected[1]["billed_cents"]) == (False, 0)
    # Late close on an open view is omitted from the document.
    open_doc = projected[1]["document"]
    assert open_doc["ended_at"] is None
    assert open_doc["reason"] is None
    assert open_doc["machine_type"] == "n2-standard-4"
    assert open_doc["approximations"] == ["boot"]
    # Closed view merges approximations sorted and formats UTC with trailing Z.
    closed_doc = projected[0]["document"]
    assert closed_doc["approximations"] == ["a", "b"]
    assert closed_doc["started_at"].endswith("Z")
    assert closed_doc["parts"] == [
        {"part": "gpu:L4", "billed_cents": -4, "allocated_cents": 3}
    ]


def test_attempt_document_matches_rest_attempt_serializer_for_closed_attempt() -> None:
    """Stored attempt projection and REST `_attempt` both match hand-built literals."""
    from decimal import Decimal

    started = datetime(2026, 11, 10, 10, 0, 1, 125000, tzinfo=UTC)
    running = datetime(2026, 11, 10, 10, 0, 5, tzinfo=UTC)
    ended = datetime(2026, 11, 10, 10, 5, 0, tzinfo=UTC)
    aid = UUID("00000000-0000-4000-8000-000000000099")
    view = _view(
        AttemptFacts(aid, "k-closed", "alice", "runs", "gcpbatch", started),
        CloseFacts(ended_at=ended, payer=Payer.USER, outcome=AttemptOutcome.FAILED),
        AttemptNumbers(
            estimate=15,
            billed=-15,
            allocated=0,
            parts={"gpu:L4": PartCents(billed=-15, allocated=0)},
        ),
        date(2026, 11, 15),
    )
    attempt = ComputeUsageAttempt(
        attempt_id=aid,
        attempt_key="k-closed",
        user_id="alice",
        feature="runs",
        lane="gcpbatch",
        phase="agent",
        machine_type="n2-standard-4",
        source=UsageSource.LIVE,
        started_at=started,
        approximations=["fallback_shape"],
    )
    close = ComputeUsageClose(
        attempt_id=aid,
        running_at=running,
        ended_at=ended,
        outcome=AttemptOutcome.FAILED,
        reason="agent_failed",
        payer=Payer.USER,
        payer_rule_version="2026-12-02.1",
        machine_type="g2-standard-4",
        approximations=["launch_to_terminal"],
    )
    markup = Markup(
        markup_id=UUID("00000000-0000-4000-8000-000000000001"),
        multiplier=Decimal("1.5"),
        effective_from=date(2026, 8, 1),
    )
    expected_base = {
        "attempt_id": "00000000-0000-4000-8000-000000000099",
        "attempt_key": "k-closed",
        "feature": "runs",
        "lane": "gcpbatch",
        "phase": "agent",
        "machine_type": "g2-standard-4",
        "source": "live",
        "started_at": "2026-11-10T10:00:01.125000Z",
        "running_at": "2026-11-10T10:00:05Z",
        "ended_at": "2026-11-10T10:05:00Z",
        "outcome": "failed",
        "reason": "agent_failed",
        "payer": "user",
        "payer_rule_version": "2026-12-02.1",
        "approximations": ["fallback_shape", "launch_to_terminal"],
        "charge_cents": None,
        "parts": [{"part": "gpu:L4", "billed_cents": -15, "allocated_cents": 0}],
    }
    assert attempt_document(view, attempt, close) == {
        **expected_base,
        "estimate": {"cents": 15, "state": "value"},
        "billed": {"cents": -15, "state": "value"},
        "allocated": {"cents": 0, "state": "value"},
    }
    assert _attempt(view, attempt, close, markup).model_dump(mode="json") == {
        **expected_base,
        "estimate": {"cents": 15, "at_markup_cents": 23, "state": "value"},
        "billed": {"cents": -15, "at_markup_cents": -23, "state": "value"},
        "allocated": {"cents": 0, "at_markup_cents": 0, "state": "value"},
    }


def test_attempt_document_ignores_close_row_when_view_snapshot_is_open() -> None:
    """When `view.close` is None, neither stored nor REST leaks close-row fields."""
    from decimal import Decimal

    started = datetime(2026, 11, 10, 10, 0, 1, tzinfo=UTC)
    running = datetime(2026, 11, 10, 10, 0, 5, tzinfo=UTC)
    ended = datetime(2026, 11, 10, 10, 5, 0, tzinfo=UTC)
    aid = UUID("00000000-0000-4000-8000-000000000098")
    open_view = _view(
        AttemptFacts(aid, "k-open", "alice", "runs", "gcpbatch", started),
        None,
        AttemptNumbers(estimate=10, billed=None, allocated=None, parts={}),
        date(2026, 11, 9),
    )
    attempt = ComputeUsageAttempt(
        attempt_id=aid,
        attempt_key="k-open",
        user_id="alice",
        feature="runs",
        lane="gcpbatch",
        phase="agent",
        machine_type="n2-standard-4",
        source=UsageSource.LIVE,
        started_at=started,
        approximations=["fallback_shape"],
    )
    late_close = ComputeUsageClose(
        attempt_id=aid,
        running_at=running,
        ended_at=ended,
        outcome=AttemptOutcome.FAILED,
        reason="agent_failed",
        payer=Payer.USER,
        payer_rule_version="2026-12-02.1",
        machine_type="g2-standard-4",
        approximations=["launch_to_terminal"],
    )
    markup = Markup(
        markup_id=UUID("00000000-0000-4000-8000-000000000001"),
        multiplier=Decimal("1.5"),
        effective_from=date(2026, 8, 1),
    )
    expected_base = {
        "attempt_id": "00000000-0000-4000-8000-000000000098",
        "attempt_key": "k-open",
        "feature": "runs",
        "lane": "gcpbatch",
        "phase": "agent",
        "machine_type": "n2-standard-4",
        "source": "live",
        "started_at": "2026-11-10T10:00:01Z",
        "running_at": None,
        "ended_at": None,
        "outcome": "running",
        "reason": None,
        "payer": None,
        "payer_rule_version": None,
        "approximations": ["fallback_shape"],
        "charge_cents": None,
        "parts": [],
    }
    assert attempt_document(open_view, attempt, late_close) == {
        **expected_base,
        "estimate": {"cents": 10, "state": "value"},
        "billed": {"cents": None, "state": "running"},
        "allocated": {"cents": None, "state": "running"},
    }
    assert _attempt(open_view, attempt, late_close, markup).model_dump(mode="json") == {
        **expected_base,
        "estimate": {"cents": 10, "at_markup_cents": 15, "state": "value"},
        "billed": {"cents": None, "at_markup_cents": None, "state": "running"},
        "allocated": {"cents": None, "at_markup_cents": None, "state": "running"},
    }


def test_month_document_includes_owner_transfer_reconciliation() -> None:
    """VIEWS_VERSION=5 adds owner-only `transfer` summary beside unchanged lines."""
    from decimal import Decimal

    at = datetime(2026, 12, 14, 17, tzinfo=UTC)
    events = [
        TransferEventFacts(
            organization_id=str(UUID(int=1)),
            user_id="alice",
            feature="task_pull",
            direction="egress",
            transfer_kind="api_egress",
            bytes=1024**3,
            cost_micros=Decimal("120000"),
            charge_micros=Decimal("150000"),
            payer=Payer.USER,
            occurred_at=at,
        ),
        TransferEventFacts(
            organization_id=str(UUID(int=1)),
            user_id="alice",
            feature="vm_transfer",
            direction="egress",
            transfer_kind="ar_inter_region_us",
            bytes=2 * 1024**3,
            cost_micros=None,
            charge_micros=None,
            payer=Payer.USER,
            occurred_at=at,
        ),
        TransferEventFacts(
            organization_id=str(UUID(int=1)),
            user_id="alice",
            feature="task_push",
            direction="ingress",
            transfer_kind="ingress",
            bytes=512 * 1024**2,
            cost_micros=Decimal(0),
            charge_micros=Decimal(0),
            payer=Payer.USER,
            occurred_at=at,
        ),
    ]
    summary = summarize_transfer_month(events, billed_cents=14)
    document = month_document(
        MonthLines("2026-12", always_on_micros=140_000),
        {},
        [],
        None,
        transfer=summary,
    )
    assert document["lines"]["always_on_micros"] == 140_000
    assert document["transfer"] == {
        "estimated_cost_cents": 12,
        "charged_cents": 15,
        "billed_cents": 14,
        "unpriced_events": 1,
        "by_category": {
            "api_egress": {
                "events": 1,
                "bytes": 1024**3,
                "estimated_cost_cents": 12,
                "charged_cents": 15,
                "unpriced_events": 0,
            },
            "ingress": {
                "events": 1,
                "bytes": 512 * 1024**2,
                "estimated_cost_cents": 0,
                "charged_cents": 0,
                "unpriced_events": 0,
            },
            "vm_inter_region": {
                "events": 1,
                "bytes": 2 * 1024**3,
                "estimated_cost_cents": 0,
                "charged_cents": 0,
                "unpriced_events": 1,
            },
        },
    }


async def test_transfer_billed_cents_counts_cloud_nat_processing_only() -> None:
    """Owner reconciliation bills 1,852 GiB of Cloud NAT processing as 8,334 cents."""

    class _Result:
        """Minimal SQLAlchemy result exposing `.tuples()`."""

        def tuples(self) -> list[tuple[str, str, None, int]]:
            """Grouped export bill lines including four rejected NAT SKUs."""
            return [
                (
                    "Networking",
                    "Networking Cloud Nat Data Processing",
                    None,
                    83_340_000,
                ),
                (
                    "Networking",
                    "Networking Cloud Nat Gateway Uptime",
                    None,
                    140_000,
                ),
                ("Networking", "Networking Cloud NAT IP Usage", None, 50_000),
                (
                    "Networking",
                    "Networking Private Nat Data Processing",
                    None,
                    4_500_000,
                ),
                (
                    "Networking",
                    "Networking Private Nat Gateway Uptime",
                    None,
                    450_000,
                ),
            ]

    class _Session:
        """Minimal session returning grouped bill-line query rows."""

        async def execute(self, _stmt: object) -> _Result:
            """Return fixed bill-line rows."""
            return _Result()

    session = _Session()
    assert (
        await transfer_billed_cents(session, "2026-11")  # type: ignore[arg-type]
        == 8334
    )
