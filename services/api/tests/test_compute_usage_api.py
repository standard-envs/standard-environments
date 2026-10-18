"""The owner reads per-user months, lines, accuracy and attempts (R15-R18)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import pytest

from ge_api.db.tables import (
    ComputeBillLine,
    ComputeUsageAmount,
    ComputeUsageAttempt,
    ComputeUsageClose,
)
from ge_api.testing import as_user
from ge_core.metering.cost_classes import CostClass
from ge_core.metering.payer import PAYER_RULE_VERSION, AttemptOutcome, Payer
from ge_core.metering.usage import AmountKind, UsageSource

OWNER = "dev-admin"
SEPT = "2026-09"
#: 2026-09-14 10:00 in Los Angeles, the bill's day.
T0 = datetime(2026, 9, 14, 17, tzinfo=UTC)
BASE = "/admin/compute-usage"


async def _attempt(
    session,  # noqa: ANN001
    *,
    user: str | None = "dev-contributor",
    lane: str = "gcpbatch",
    feature: str = "harbor_run",
    started: datetime = T0,
    minutes: float | None = 30,
    estimate: int | None = None,
    billed: int | None = None,
    allocated: int | None = None,
    payer: Payer = Payer.USER,
) -> UUID:
    """An attempt with whichever of its numbers are given (None minutes: open)."""
    attempt = ComputeUsageAttempt(
        attempt_key=f"ge-{uuid4()}-agent",
        source=UsageSource.LIVE,
        user_id=user,
        feature=feature,
        lane=lane,
        subject_kind="job",
        subject_id=str(uuid4()),
        phase="agent",
        machine_type="n2-standard-4",
        vcpus=Decimal(4),
        memory_mib=16384,
        provisioning_model="STANDARD",
        started_at=started,
    )
    session.add(attempt)
    await session.flush()
    if minutes is not None:
        session.add(
            ComputeUsageClose(
                attempt_id=attempt.attempt_id,
                running_at=started,
                ended_at=started + timedelta(minutes=minutes),
                outcome=AttemptOutcome.COMPLETED,
                payer=payer,
                payer_rule_version=PAYER_RULE_VERSION,
            )
        )
    account = f"user:{user}" if user else "platform:compute"
    for kind, cents in (
        (AmountKind.ESTIMATE, estimate),
        (AmountKind.ALLOCATED, allocated),
    ):
        if cents is not None:
            session.add(
                ComputeUsageAmount(
                    attempt_id=attempt.attempt_id,
                    kind=kind,
                    account=account,
                    cents=cents,
                    booked_month=SEPT,
                    **(
                        _run(lane, started.date())
                        if kind is AmountKind.ALLOCATED
                        else {}
                    ),
                )
            )
    if billed is not None:
        line = _line(billed * 10_000, CostClass.RUN_COMPUTE)
        session.add(line)
        await session.flush()
        session.add(
            ComputeUsageAmount(
                attempt_id=attempt.attempt_id,
                kind=AmountKind.BILLED,
                account=account,
                cents=billed,
                booked_month=SEPT,
                bill_line_id=line.line_id,
            )
        )
    await session.flush()
    return attempt.attempt_id


#: One allocation run per (service, day), as `allocate_day` writes it.
_RUNS: dict[tuple[str, date], UUID] = {}


def _run(lane: str, day: date) -> dict[str, object]:
    """The allocation fields of *lane*'s service's run for *day*."""
    service = "Cloud Run" if lane == "cloudrun" else "Compute Engine"
    return {
        "allocation_run_id": _RUNS.setdefault((service, day), uuid4()),
        "allocation_service": service,
        "allocation_date": day,
    }


def _line(
    micros: int,
    cost_class: CostClass,
    *,
    service: str = "Compute Engine",
    usage_date: date = date(2026, 9, 14),
) -> ComputeBillLine:
    """One September bill line."""
    return ComputeBillLine(
        line_key=uuid4().hex,
        usage_date=usage_date,
        invoice_month=SEPT,
        booked_month=SEPT,
        service=service,
        sku="sku",
        sku_id="id",
        usage_amount=Decimal(1),
        usage_unit="hour",
        cost_micros=micros,
        credits_micros=0,
        cost_class=cost_class,
        cost_class_version="v",
        exported_at=datetime(2026, 9, 30, tzinfo=UTC),
        import_run_id=uuid4(),
    )


@pytest.mark.parametrize("user", ["dev-dev", "dev-contributor"])
async def test_only_the_owner_reads_the_books(client, users, user: str) -> None:
    """A dev's or contributor's call to any read route is refused."""
    for path in (
        "/months",
        f"/months/{SEPT}",
        f"/months/{SEPT}/users",
        f"/months/{SEPT}/cloud-run-days",
    ):
        response = await client.get(BASE + path, headers=as_user(user))
        assert response.status_code == 403, path


async def test_a_month_lists_each_user_with_three_numbers_at_the_markup(
    client, session, users
) -> None:
    """Two users: estimate, billed, allocated, each beside its price at 2.0."""
    await _attempt(session, estimate=40, billed=42, allocated=45)
    await _attempt(session, user="dev-reviewer", estimate=10, billed=9, allocated=11)

    rows = (
        await client.get(f"{BASE}/months/{SEPT}/users", headers=as_user(OWNER))
    ).json()

    by_user = {row["user_id"]: row for row in rows}
    assert set(by_user) == {"dev-contributor", "dev-reviewer"}
    first = by_user["dev-contributor"]
    assert (
        first["estimate_cents"],
        first["billed_cents"],
        first["allocated_cents"],
    ) == (
        40,
        42,
        45,
    )
    assert (
        first["estimate_at_markup_cents"],
        first["billed_at_markup_cents"],
        first["allocated_at_markup_cents"],
    ) == (80, 84, 90)
    months = (await client.get(f"{BASE}/months", headers=as_user(OWNER))).json()
    assert months["markup"]["multiplier"] == "2.0"
    assert months["months"][0] == {
        "month": SEPT,
        "closed": False,
        "ended": True,
        "latest_usage_date": "2026-09-14",
    }


async def test_the_lines_view_shows_each_line_and_the_gap(
    client, session, users
) -> None:
    """Platform, always-on by service, unattributed, and margin less always-on."""
    session.add_all(
        [
            _line(1_000_000, CostClass.PLATFORM),
            _line(3_000_000, CostClass.ALWAYS_ON, service="Cloud SQL"),
            _line(500_000, CostClass.ALWAYS_ON),
            _line(200_000, CostClass.UNATTRIBUTED),
        ]
    )
    await _attempt(session, estimate=500, billed=500, allocated=500)

    body = (await client.get(f"{BASE}/months/{SEPT}", headers=as_user(OWNER))).json()

    lines = body["lines"]
    assert (lines["platform_micros"], lines["unattributed_micros"]) == (
        1_000_000,
        200_000,
    )
    assert lines["always_on_by_service"] == {
        "Cloud SQL": 3_000_000,
        "Compute Engine": 500_000,
    }
    # $5.00 at 2.0 leaves $5.00 margin, less $3.50 always-on.
    assert body["gap"]["estimate_micros"] == 1_500_000
    assert body["close"] is None


async def test_the_gap_counts_only_what_users_pay(client, session, users) -> None:
    """PR 1053 review: platform-paid compute earns no margin, so only the user's $5.00
    counts; at 2.0 that is $5.00 of margin, not $8.00."""
    await _attempt(session, estimate=500)
    await _attempt(session, estimate=300, payer=Payer.PLATFORM)

    body = (await client.get(f"{BASE}/months/{SEPT}", headers=as_user(OWNER))).json()

    assert body["gap"]["estimate_micros"] == 5_000_000
    assert body["totals"]["estimate_cents"] == 800


async def test_a_batch_lane_waiting_on_its_bill_is_still_billed_per_run(
    client, session, users
) -> None:
    """PR 1053 review: a Batch lane with no bill matched yet is waiting on the export,
    so only a lane whose attempts are never billed per run says so."""
    await _attempt(session, estimate=40, allocated=45)
    await _attempt(
        session, lane="cloudrun", feature="run-analysis", estimate=3, allocated=4
    )

    rows = (
        await client.get(f"{BASE}/months/{SEPT}/accuracy", headers=as_user(OWNER))
    ).json()

    assert {row["lane"]: row["billed_per_run"] for row in rows} == {
        "cloudrun": False,
        "gcpbatch": True,
    }


async def test_accuracy_sets_estimate_against_billed_and_allocated_per_lane(
    client, session, users
) -> None:
    """Batch has both comparisons; Cloud Run, never billed per run, only allocated."""
    await _attempt(session, estimate=40, billed=42, allocated=45)
    await _attempt(
        session, lane="cloudrun", feature="run-analysis", estimate=3, allocated=4
    )

    rows = (
        await client.get(f"{BASE}/months/{SEPT}/accuracy", headers=as_user(OWNER))
    ).json()

    by_lane = {row["lane"]: row for row in rows}
    assert (
        by_lane["gcpbatch"]["estimate_for_billed_cents"],
        by_lane["gcpbatch"]["billed_cents"],
    ) == (40, 42)
    assert by_lane["gcpbatch"]["allocated_cents"] == 45
    assert by_lane["cloudrun"]["billed_attempts"] == 0
    assert (
        by_lane["cloudrun"]["estimate_for_allocated_cents"],
        by_lane["cloudrun"]["allocated_cents"],
    ) == (3, 4)


async def test_cloud_run_days_set_the_jobs_pool_beside_metered_estimates(
    client, session, users
) -> None:
    """Q33: a day whose pool has no metered execution shows the pool beside zero."""
    await _attempt(session, lane="cloudrun", feature="run-analysis", estimate=3)
    await _attempt(session, lane="cloudrun", feature="task_qa", estimate=None)
    await _attempt(session, estimate=40)  # a Batch attempt is not in the pool
    for micros, day in ((50_000, date(2026, 9, 14)), (90_000, date(2026, 9, 15))):
        session.add(
            _line(micros, CostClass.RUN_COMPUTE, service="Cloud Run", usage_date=day)
        )
    session.add(_line(70_000, CostClass.ALWAYS_ON, service="Cloud Run"))
    await session.flush()

    rows = (
        await client.get(f"{BASE}/months/{SEPT}/cloud-run-days", headers=as_user(OWNER))
    ).json()

    assert rows == [
        {
            "day": "2026-09-14",
            "pool_micros": 50_000,
            "executions": 2,
            "unpriced": 1,
            "estimate_cents": 3,
        },
        {
            "day": "2026-09-15",
            "pool_micros": 90_000,
            "executions": 0,
            "unpriced": 0,
            "estimate_cents": 0,
        },
    ]


async def test_a_user_month_drills_to_features_then_attempts(
    client, session, users
) -> None:
    """Features with totals, then attempts with their outcome and payer rule."""
    await _attempt(session, estimate=40, billed=42, allocated=45)
    await _attempt(session, lane="cloudrun", feature="run-analysis", estimate=3)

    features = (
        await client.get(
            f"{BASE}/months/{SEPT}/users/dev-contributor/features",
            headers=as_user(OWNER),
        )
    ).json()
    assert [(f["feature"], f["estimate_cents"]) for f in features] == [
        ("harbor_run", 40),
        ("run-analysis", 3),
    ]
    page = (
        await client.get(
            f"{BASE}/months/{SEPT}/users/dev-contributor/attempts",
            params={"feature": "harbor_run"},
            headers=as_user(OWNER),
        )
    ).json()
    (attempt,) = page["attempts"]
    assert (attempt["outcome"], attempt["payer"]) == ("completed", "user")
    assert attempt["payer_rule_version"] == PAYER_RULE_VERSION
    assert attempt["billed"] == {"cents": 42, "at_markup_cents": 84, "state": "value"}


async def test_a_long_user_month_pages_newest_first(client, session, users) -> None:
    """Fifty-one attempts: the first page holds the newest fifty."""
    for minute in range(51):
        await _attempt(session, started=T0 + timedelta(minutes=minute), estimate=1)

    url = f"{BASE}/months/{SEPT}/users/dev-contributor/attempts"
    first = (await client.get(url, headers=as_user(OWNER))).json()
    second = (await client.get(url, params={"page": 2}, headers=as_user(OWNER))).json()

    assert (first["total"], len(first["attempts"]), len(second["attempts"])) == (
        51,
        50,
        1,
    )
    assert first["attempts"][0]["started_at"] > first["attempts"][-1]["started_at"]
    assert second["attempts"][0]["started_at"] == T0.isoformat().replace("+00:00", "Z")


async def test_a_number_with_no_value_names_why(client, session, users) -> None:
    """Unpriced, not billed per run, pending export and running each read as such;
    none reads as zero."""
    session.add(_line(1, CostClass.ALWAYS_ON, usage_date=date(2026, 9, 14)))
    await _attempt(session, started=T0 - timedelta(days=5), estimate=None, billed=7)
    await _attempt(session, lane="cloudrun", feature="run-analysis", estimate=3)
    await _attempt(session, estimate=5)
    await _attempt(session, minutes=None)

    page = (
        await client.get(
            f"{BASE}/months/{SEPT}/users/dev-contributor/attempts",
            headers=as_user(OWNER),
        )
    ).json()

    states = [
        (a["estimate"]["state"], a["billed"]["state"], a["allocated"]["state"])
        for a in sorted(page["attempts"], key=lambda a: (a["lane"], a["outcome"]))
    ]
    assert ("unpriced", "value", "unmatched") in states
    assert ("value", "not_billed_per_run", "pending_export") in states
    assert ("value", "pending_export", "pending_export") in states
    assert ("running", "running", "running") in states
    assert all(a["estimate"]["cents"] != 0 for a in page["attempts"])


def test_a_real_zero_sorts_above_a_missing_number() -> None:
    """PR 1053 review: an attempt priced at 0 cents ranks above one with no estimate."""
    from types import SimpleNamespace

    from ge_api.services.compute_usage import _SORTS

    priced = SimpleNamespace(
        estimate=SimpleNamespace(cents=0), billed=SimpleNamespace(cents=0)
    )
    missing = SimpleNamespace(
        estimate=SimpleNamespace(cents=None), billed=SimpleNamespace(cents=None)
    )
    for sort in ("estimate", "billed"):
        assert _SORTS[sort](priced) > _SORTS[sort](missing)


def test_a_group_counts_its_unmatched_attempts_beside_its_sums() -> None:
    """PR 1053 review: an attempt whose bill never matched adds 0 to the billed sum, so
    the group counts it, and the page never shows that 0 as a known amount."""
    from types import SimpleNamespace

    from ge_api.services.compute_usage import Number, NumberState, Totals

    view = SimpleNamespace(
        close=object(),
        estimate=Number(40, NumberState.VALUE),
        billed=Number(None, NumberState.UNMATCHED),
        allocated=Number(45, NumberState.VALUE),
        parts={},
    )
    totals = Totals()
    totals.add(view)  # type: ignore[arg-type]

    assert (totals.billed_cents, totals.unmatched) == (0, 1)


def test_a_negative_billed_adjustment_sorts_above_a_missing_number() -> None:
    """PR 1053 review: a restatement can leave an attempt billed below zero, and that
    known amount still ranks above one with no billed number."""
    from types import SimpleNamespace

    from ge_api.services.compute_usage import _SORTS

    negative = SimpleNamespace(billed=SimpleNamespace(cents=-500))
    missing = SimpleNamespace(billed=SimpleNamespace(cents=None))
    assert _SORTS["billed"](negative) > _SORTS["billed"](missing)


async def test_a_month_past_the_drivers_parameter_limit_still_reads(
    session, users
) -> None:
    """PR 1053 review: asyncpg binds at most 32,767 parameters per query, so a month's
    amounts are selected by the month's own attempts in SQL, not by a listed id each."""
    import sqlalchemy as sa

    from ge_api.services.compute_usage import attempt_views

    count = 32_800
    await session.execute(
        sa.insert(ComputeUsageAttempt),
        [
            {
                "attempt_key": f"ge-{n}-agent",
                "source": UsageSource.LIVE,
                "user_id": "dev-contributor",
                "feature": "harbor_run",
                "lane": "gcpbatch",
                "subject_kind": "job",
                "subject_id": str(n),
                "phase": "agent",
                "machine_type": "n2-standard-4",
                "vcpus": Decimal(4),
                "memory_mib": 16384,
                "provisioning_model": "STANDARD",
                "started_at": T0,
            }
            for n in range(count)
        ],
    )
    await session.flush()

    assert len(await attempt_views(session, SEPT)) == count


async def test_an_attempts_gpu_dollars_are_shown_as_gpu(client, session, users) -> None:
    """Q12 (principal, 2026-10-18): billed and allocated amounts are listed by part, and
    a person's month says how much was GPU, so a GPU charge reads as one."""
    attempt_id = await _attempt(session, estimate=100)
    for sku, cents in (
        ("Nvidia L4 GPU running in Americas", 60),
        ("G2 Instance Core running in Americas", 30),
    ):
        line = _line(cents * 10_000, CostClass.RUN_COMPUTE)
        line.sku = sku
        session.add(line)
        await session.flush()
        session.add(
            ComputeUsageAmount(
                attempt_id=attempt_id,
                kind=AmountKind.BILLED,
                account="user:dev-contributor",
                cents=cents,
                booked_month=SEPT,
                bill_line_id=line.line_id,
            )
        )
    for part, cents in (("gpu:Nvidia L4 GPU", 55), ("cpu", 25)):
        session.add(
            ComputeUsageAmount(
                attempt_id=attempt_id,
                kind=AmountKind.ALLOCATED,
                account="user:dev-contributor",
                cents=cents,
                booked_month=SEPT,
                part=part,
                **_run("gcpbatch", date(2026, 9, 14)),
            )
        )
    await session.flush()

    page = (
        await client.get(
            f"{BASE}/months/{SEPT}/users/dev-contributor/attempts",
            headers=as_user(OWNER),
        )
    ).json()
    users_ = (
        await client.get(f"{BASE}/months/{SEPT}/users", headers=as_user(OWNER))
    ).json()

    (attempt,) = page["attempts"]
    assert attempt["parts"] == [
        {"part": "cpu", "billed_cents": 30, "allocated_cents": 25},
        {"part": "gpu:Nvidia L4 GPU", "billed_cents": 60, "allocated_cents": 55},
    ]
    (person,) = [row for row in users_ if row["user_id"] == "dev-contributor"]
    assert (person["gpu_billed_cents"], person["gpu_allocated_cents"]) == (60, 55)
