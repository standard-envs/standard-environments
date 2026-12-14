"""Accounts are sent what they are charged, and nothing it could be worked out from."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import pytest
from fastapi import HTTPException
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import ComputeCharge, ComputeChargeTotal, ComputeUsageActive
from ge_api.routers import charges as routes
from ge_api.services import compute_charges as charges
from ge_api.services.compute_usage import (
    AttemptFacts,
    AttemptNumbers,
    AttemptView,
    CloseFacts,
    Totals,
    TransferEventFacts,
    _view,
)
from ge_core.metering.payer import AttemptOutcome, Payer
from ge_core.metering.usage import BILL_DAY, month_of
from ge_core.ports.identity import OrganizationKind, OrganizationRole, Principal, Role

#: 2026-12-08 10:00 in Los Angeles, the bill's day.
LAUNCHED = datetime(2026, 12, 8, 18, tzinfo=UTC)
LAB = "00000000-0000-4000-8000-0000000000aa"
STUDIO = "00000000-0000-4000-8000-0000000000bb"
INTERNAL = "00000000-0000-4000-8000-0000000000cc"
ANN = Principal(user_id="ann", role=Role.CONTRIBUTOR)


def _attempt(
    subject: str = "run",
    *,
    cents: int | None = 2,
    payer: Payer | None = Payer.USER,
    user: str | None = "ann",
    organization: str | None = LAB,
    feature: str = "harbor_run",
    launched: datetime = LAUNCHED,
) -> AttemptView:
    """One attempt that charges *cents* (None: no price), still open with no *payer*."""
    facts = AttemptFacts(
        UUID(int=1),
        "key",
        user,
        feature,
        "cloudrun",
        launched,
        organization,
        "job",
        subject,
        None if cents is None else Decimal(cents * 100),
    )
    ended = launched + timedelta(seconds=100)
    close = (
        CloseFacts(ended, payer, AttemptOutcome.COMPLETED, launched) if payer else None
    )
    # What it cost us: never the charge, so a row that shows it is caught.
    return _view(facts, close, AttemptNumbers(estimate=977), launched.date())


def _run(subject: str, cents: int, state: str, **changed: Any) -> dict[str, Any]:
    """The stored row of one of ann's runs at the lab."""
    return {
        "month": "2026-12",
        "organization_id": LAB,
        "user_id": "ann",
        "feature": "harbor_run",
        "subject_kind": "job",
        "subject_id": subject,
        "launched_at": LAUNCHED,
        "charge_cents": cents,
        "state": state,
        **changed,
    }


def _total(cents: int, runs: int, running: int, **changed: Any) -> dict[str, Any]:
    """The stored total of ann's runs at the lab."""
    return {
        "month": "2026-12",
        "organization_id": LAB,
        "user_id": "ann",
        "feature": "harbor_run",
        "charge_cents": cents,
        "runs": runs,
        "running": running,
        **changed,
    }


def test_a_run_is_charged_for_all_its_attempts_together() -> None:
    """A retry is not a separate price, and the run was launched with its first."""
    later = LAUNCHED + timedelta(hours=1)
    totals, runs = charges.charge_rows(
        "2026-12",
        [
            _attempt(cents=5, launched=later),
            _attempt(cents=2),
            _attempt(cents=9, payer=Payer.PLATFORM),
        ],
    )
    assert runs == [_run("run", 7, "charged")]
    assert totals == [_total(7, 1, 0)]


@pytest.mark.parametrize(
    ("views", "cents", "state"),
    [
        pytest.param([_attempt(payer=None)], 0, "running", id="running"),
        pytest.param(
            [_attempt(cents=4), _attempt(payer=None)], 4, "running", id="one still runs"
        ),
        pytest.param([_attempt(cents=0)], 0, "charged", id="charged nothing"),
        pytest.param(
            [_attempt(payer=Payer.PLATFORM)], 0, "not_charged", id="the platform pays"
        ),
        pytest.param([_attempt(cents=None)], 0, "not_charged", id="no price"),
    ],
)
def test_a_run_says_whether_it_is_charged(
    views: list[AttemptView], cents: int, state: str
) -> None:
    """The amount so far, and why there may be none."""
    totals, runs = charges.charge_rows("2026-12", views)
    assert runs == [_run("run", cents, state)]
    assert totals == [_total(cents, 1, int(state == "running"))]


@pytest.mark.parametrize(
    "view",
    [
        pytest.param(_attempt(user=None), id="no user"),
        pytest.param(
            _attempt(launched=LAUNCHED - timedelta(days=1)), id="before charges"
        ),
    ],
)
def test_an_attempt_no_account_is_shown(view: AttemptView) -> None:
    """Only an admin sees it."""
    assert charges.charge_rows("2026-12", [view]) == ([], [])


def test_totals_split_by_organization_person_and_kind_of_work() -> None:
    """A session that changed organization is charged where each attempt ran."""
    totals, runs = charges.charge_rows(
        "2026-12",
        [
            _attempt(cents=1),
            _attempt(cents=2, organization=None),
            _attempt(cents=3, user="bob"),
            _attempt(cents=4, feature="task_qa"),
        ],
    )
    assert totals == [
        _total(1, 1, 0),
        _total(2, 1, 0, organization_id="platform"),
        _total(3, 1, 0, user_id="bob"),
        _total(4, 1, 0, feature="task_qa"),
    ]
    assert [run["charge_cents"] for run in runs] == [1, 2, 3, 4]


def test_the_admins_total_is_what_accounts_are_charged() -> None:
    """One rule: the admins' figure adds up the same attempts' charges."""
    views = [_attempt(cents=5), _attempt(cents=9, payer=Payer.PLATFORM), _attempt()]
    admins = Totals()
    for view in views:
        admins.add(view)
    [total] = charges.charge_rows("2026-12", views)[0]
    assert admins.charged_cents == total["charge_cents"] == 7


def test_the_stored_rows_hold_no_cost() -> None:
    """Every column, since Zero sends an account its whole rows."""
    assert set(ComputeChargeTotal.__table__.columns.keys()) == set(_total(0, 0, 0))
    assert set(ComputeCharge.__table__.columns.keys()) == set(_run("", 0, ""))


async def test_a_month_writes_only_the_rows_that_changed() -> None:
    """An unchanged row is left alone, and rows no attempt gives any more go at once."""
    session = AsyncMock()
    stored = {
        "compute_charge_totals": [
            _total(2, 1, 0),
            _total(1, 1, 0, user_id="gone"),
            _total(1, 1, 0, user_id="left"),
        ],
        "compute_charges": [_run("run", 2, "charged")],
    }
    written: list[tuple[str, str, Any]] = []

    def answer(statement: Any, rows: Any = None) -> MagicMock:
        """The stored rows of the table read; a write is kept."""
        compiled = statement.compile(dialect=postgresql.dialect())
        if not statement.is_select:
            written.append(
                (
                    statement.table.name,
                    str(compiled).split()[0],
                    rows or compiled.params,
                )
            )
            return MagicMock()
        [table] = statement.get_final_froms()
        assert "2026-12" in compiled.params.values()
        return MagicMock(mappings=lambda: stored[table.name])

    session.execute.side_effect = answer
    await charges.sync_charges(
        session, "2026-12", [_attempt(), _attempt("new", cents=4)]
    )
    [total, removed, run] = written
    assert total == ("compute_charge_totals", "INSERT", [_total(6, 2, 0)])
    assert removed[:2] == ("compute_charge_totals", "DELETE")
    assert [set(row.values()) for row in removed[2]] == [
        {"2026-12", LAB, "gone", "harbor_run"},
        {"2026-12", LAB, "left", "harbor_run"},
    ]
    assert run == ("compute_charges", "INSERT", [_run("new", 4, "charged")])


@pytest.mark.parametrize("already_alerted", [False, True])
async def test_spend_alert_uses_organization_totals_and_only_new_claims(
    already_alerted: bool,
) -> None:
    """Only a newly claimed organization over the threshold can produce an alert."""
    session = AsyncMock()
    views = [
        _attempt(cents=6_000),
        _attempt("other", cents=4_001, user="bob", feature="task_qa"),
        _attempt("boundary", cents=10_000, organization=STUDIO),
        _attempt("unassigned", cents=20_000, organization=None),
        _attempt("internal", cents=30_000, organization=INTERNAL),
    ]
    claimed = [] if already_alerted else [(LAB, 10_001)]

    def execute(statement: Any, parameters: Any = None) -> MagicMock:
        """Return empty charge tables and expose the parameters of the alert insert."""
        if statement.is_select:
            return MagicMock(mappings=lambda: [])
        if statement.table.name == "compute_spend_alerts":
            assert parameters == [
                {
                    "month": "2026-12",
                    "organization_id": LAB,
                    "threshold_cents": 10_000,
                    "charged_cents": 10_001,
                }
            ]
            return MagicMock(all=lambda: claimed)
        return MagicMock()

    session.execute.side_effect = execute
    alerts = await charges.sync_charges(
        session,
        "2026-12",
        views,
        spend_alert_threshold_cents=10_000,
        excluded_organizations={INTERNAL},
    )

    if already_alerted:
        assert alerts == []
    else:
        [alert] = alerts
        assert (alert.month, alert.organization_id, alert.charged_cents) == (
            "2026-12",
            LAB,
            10_001,
        )


def _organization(
    kind: OrganizationKind | None, role: OrganizationRole | None
) -> AsyncMock:
    """A session where the caller has *role* in an organization of *kind*."""
    session = AsyncMock()
    session.scalar.side_effect = [kind, role]
    return session


@pytest.mark.parametrize(
    ("kind", "role", "status"),
    [
        pytest.param(OrganizationKind.SHARED, None, 404, id="outsider"),
        pytest.param(None, None, 404, id="no such organization"),
        pytest.param(
            OrganizationKind.SHARED, OrganizationRole.MEMBER, 403, id="member"
        ),
        pytest.param(
            OrganizationKind.INTERNAL, OrganizationRole.OWNER, 403, id="internal owner"
        ),
    ],
)
async def test_only_an_owner_reads_an_organizations_charges(
    kind: OrganizationKind | None, role: OrganizationRole | None, status: int
) -> None:
    """Both reads, and neither asks for a charge first."""
    lab = UUID(LAB)
    for read in (
        lambda session: routes.read_organization_charges(lab, session, ANN),
        lambda session: routes.read_charge_runs(
            "2026-12", session, ANN, organization_id=lab
        ),
        lambda session: routes.read_in_flight_charges(
            session, ANN, organization_id=lab
        ),
    ):
        session = _organization(kind, role)
        with pytest.raises(HTTPException) as refused:
            await read(session)
        assert refused.value.status_code == status
        session.execute.assert_not_awaited()
        session.scalars.assert_not_awaited()


async def test_an_owner_reads_every_persons_total() -> None:
    """Each field sent, so one that tells what a run cost us fails here."""
    session = _organization(OrganizationKind.SHARED, OrganizationRole.OWNER)
    row = _total(7, 2, 1, user_id="bob")
    session.scalars.side_effect = [[ComputeChargeTotal(**row)], []]
    read = await routes.read_organization_charges(UUID(LAB), session, ANN)
    assert read.model_dump() == {"totals": [{**row, "in_flight_cents": 0}]}
    [totals_stmt, active_stmt] = [
        call.args[0] for call in session.scalars.await_args_list
    ]
    assert LAB in totals_stmt.compile().params.values()
    assert LAB in active_stmt.compile().params.values()


async def test_an_account_reads_its_own_charges() -> None:
    """Its totals, and a page of its runs, never by a name the request gives."""
    session = AsyncMock()
    total, run = _total(7, 2, 1), _run("run", 7, "charged")
    session.scalars.side_effect = [
        [ComputeChargeTotal(**total)],
        [],
        [ComputeCharge(**run)],
        [],
    ]
    session.scalar.return_value = 51
    own = await routes.read_charges(session, ANN)
    assert own.model_dump() == {"totals": [{**total, "in_flight_cents": 0}]}
    page = await routes.read_charge_runs("2026-12", session, ANN, user_id="bob", page=2)
    assert page.model_dump() == {
        "runs": [{**run, "in_flight_cents": 0}],
        "page": 2,
        "page_size": 50,
        "total": 51,
    }
    [totals, active, runs, runs_active] = [
        set(call.args[0].compile().params.values())
        for call in session.scalars.await_args_list
    ]
    assert "ann" in totals
    assert "ann" in active
    assert {"ann", "bob"} <= runs
    assert "ann" in runs_active


def _active(
    subject: str = "run-1",
    *,
    user: str | None = "ann",
    organization: str | None = LAB,
    feature: str = "harbor_run",
    lane: str = "gcpbatch",
    started: datetime = LAUNCHED,
    running: datetime | None = LAUNCHED,
    charge_rate: Decimal | None = Decimal(1000),
    cost_rate: Decimal | None = Decimal(800),
    attempt_int: int = 1,
) -> ComputeUsageActive:
    """One active attempt matching `compute_usage_active` schema constraints."""
    return ComputeUsageActive(
        attempt_id=UUID(int=attempt_int),
        organization_id=organization,
        user_id=user,
        feature=feature,
        lane=lane,
        subject_kind="job",
        subject_id=subject,
        started_at=started,
        running_at=running,
        charge_micros_per_second=charge_rate,
        cost_micros_per_second=cost_rate,
    )


def test_compute_in_flight_handles_edges_and_grouping() -> None:
    """Pure in-flight aggregation filters edge rows and sums multi-attempt runs."""
    now = LAUNCHED + timedelta(seconds=100)
    rows = [
        _active("run-1", attempt_int=1, running=LAUNCHED, charge_rate=Decimal(1000)),
        _active(
            "run-1",
            attempt_int=2,
            running=LAUNCHED + timedelta(seconds=90),
            charge_rate=Decimal(1000),
        ),
        _active("queued", attempt_int=3, running=None, charge_rate=Decimal(1000)),
        _active("platform-user", attempt_int=4, user=None, running=LAUNCHED),
        _active(
            "old", attempt_int=5, started=LAUNCHED - timedelta(days=2), running=LAUNCHED
        ),
        _active(
            "other-month",
            attempt_int=6,
            started=LAUNCHED + timedelta(days=35),
            running=LAUNCHED + timedelta(days=35),
        ),
        _active(
            "platform-org",
            attempt_int=7,
            organization=None,
            feature="task_qa",
            lane="cloudrun",
            running=LAUNCHED,
            charge_rate=Decimal(200),
        ),
    ]
    summary = charges.compute_in_flight(
        rows, now=now, month="2026-12", include_people=True
    )
    # run-1: 100s->10c + 10s (60s min)->6c = 16c; queued: 0c; cloudrun 100s->2c
    assert summary.total_in_flight_cents == 18
    assert summary.by_feature_cents == {"harbor_run": 16, "task_qa": 2}
    assert summary.by_person_cents == {"ann": 18}
    assert summary.by_run == {
        ("2026-12", LAB, "ann", "harbor_run", "job", "run-1"): 16,
        ("2026-12", LAB, "ann", "harbor_run", "job", "queued"): 0,
        ("2026-12", "platform", "ann", "task_qa", "job", "platform-org"): 2,
    }
    viewer_only = charges.compute_in_flight(
        rows, now=now, month="2026-12", include_people=False
    )
    assert viewer_only.by_person_cents == {}


@pytest.mark.parametrize("launched_from", [None, LAUNCHED])
async def test_in_flight_can_skip_work_launched_before_a_time(
    launched_from: datetime | None,
) -> None:
    """The prepaid gate reads only attempts launched from enrollment on; others read
    every open attempt."""
    session = AsyncMock()
    session.scalars.return_value = []
    await charges.in_flight_charges(
        session, organization_id=UUID(LAB), launched_from=launched_from
    )
    [statement] = session.scalars.await_args.args
    sql = str(statement.compile(dialect=postgresql.dialect()))
    assert ("compute_usage_active.started_at >= " in sql) is (launched_from is not None)
    if launched_from is not None:
        assert launched_from in statement.compile().params.values()


async def test_in_flight_endpoint_exposes_only_integer_cents() -> None:
    """`GET /charges/in-flight` leaks zero cost, rate, markup, timestamp, or shape."""
    session = _organization(OrganizationKind.SHARED, OrganizationRole.OWNER)
    started = datetime.now(UTC) - timedelta(seconds=100)
    active = _active(
        "run-live",
        user="bob",
        started=started,
        running=started,
        charge_rate=Decimal(1000),
        cost_rate=Decimal(800),
    )
    session.scalars.return_value = [active]
    resp = await routes.read_in_flight_charges(
        session,
        ANN,
        organization_id=UUID(LAB),
        month=month_of(started.astimezone(BILL_DAY)),
    )
    payload = resp.model_dump()
    assert set(payload.keys()) == {
        "as_of",
        "total_in_flight_cents",
        "by_feature_cents",
        "by_person_cents",
        "by_run",
    }
    assert payload["total_in_flight_cents"] >= 10
    assert payload["by_person_cents"]["bob"] == payload["total_in_flight_cents"]
    [item] = payload["by_run"]
    assert set(item.keys()) == {
        "month",
        "organization_id",
        "user_id",
        "feature",
        "subject_kind",
        "subject_id",
        "in_flight_cents",
    }
    forbidden = {
        "cost_micros_per_second",
        "charge_micros_per_second",
        "markup",
        "running_at",
        "machine_type",
        "region",
    }
    assert forbidden.isdisjoint(payload.keys())
    assert forbidden.isdisjoint(item.keys())


async def test_rest_charges_include_in_flight_even_when_projection_lags() -> None:
    """REST `/charges` and `/charges/runs` attach live in-flight cents even if persisted
    totals/runs still show running=0 or non-running state before `sync_charges` runs."""
    started = datetime.now(UTC) - timedelta(seconds=100)
    month = month_of(started.astimezone(BILL_DAY))
    active = _active(
        "run-live", started=started, running=started, charge_rate=Decimal(1000)
    )
    session = AsyncMock()
    lagging_total = _total(7, 1, 0, month=month)
    session.scalars.side_effect = [[ComputeChargeTotal(**lagging_total)], [active]]
    resp = await routes.read_charges(session, ANN)
    assert resp.totals[0].in_flight_cents >= 10
    assert session.scalars.await_count == 2

    session2 = AsyncMock()
    running_row = _run("run-live", 4, "running", month=month)
    session2.scalar.return_value = 1
    session2.scalars.side_effect = [[ComputeCharge(**running_row)], [active]]
    page = await routes.read_charge_runs(month, session2, ANN, page=1)
    assert page.runs[0].charge_cents == 4
    assert page.runs[0].in_flight_cents >= 10


async def test_a_page_past_the_last_run_is_empty() -> None:
    """Not asked for: the database refuses an offset it cannot hold."""
    session = AsyncMock()
    session.scalar.return_value = 50
    for page in (2, 10**30):
        read = await routes.read_charge_runs("2026-12", session, ANN, page=page)
        assert (read.runs, read.total) == ([], 50)
    session.scalars.assert_not_awaited()


def test_charge_rows_merges_transfer_events_with_compute_without_pk_collisions() -> (
    None
):
    """Sub-cent pulls aggregate into one monthly row per feature with no cost leak."""
    later = LAUNCHED + timedelta(hours=2)
    transfers = [
        # Two sub-cent task pulls totaling 15,000 micros -> 2 cents (half-up from 1.5c).
        TransferEventFacts(
            organization_id=LAB,
            user_id="ann",
            feature="task_pull",
            direction="egress",
            transfer_kind="api_egress",
            bytes=50 * 1024 * 1024,
            cost_micros=Decimal("6000"),
            charge_micros=Decimal("7500"),
            payer=Payer.USER,
            occurred_at=LAUNCHED,
        ),
        TransferEventFacts(
            organization_id=LAB,
            user_id="ann",
            feature="task_pull",
            direction="egress",
            transfer_kind="api_egress",
            bytes=50 * 1024 * 1024,
            cost_micros=Decimal("6000"),
            charge_micros=Decimal("7500"),
            payer=Payer.USER,
            occurred_at=later,
        ),
        # Same feature as compute (`harbor_run`): merges total without duplicate PK.
        TransferEventFacts(
            organization_id=LAB,
            user_id="ann",
            feature="harbor_run",
            direction="egress",
            transfer_kind="api_egress",
            bytes=1024**3,
            cost_micros=Decimal("120000"),
            charge_micros=Decimal("150000"),
            payer=Payer.USER,
            occurred_at=later,
        ),
        # Free ingress, platform-paid, unpriced, and pre-cutoff transfers stay excluded.
        TransferEventFacts(
            organization_id=LAB,
            user_id="ann",
            feature="task_push",
            direction="ingress",
            transfer_kind="ingress",
            bytes=1024**3,
            cost_micros=Decimal(0),
            charge_micros=Decimal(0),
            payer=Payer.USER,
            occurred_at=LAUNCHED,
        ),
        TransferEventFacts(
            organization_id=LAB,
            user_id="ann",
            feature="task_pull",
            direction="egress",
            transfer_kind="api_egress",
            bytes=1024**3,
            cost_micros=Decimal("120000"),
            charge_micros=Decimal("150000"),
            payer=Payer.PLATFORM,
            occurred_at=LAUNCHED,
        ),
        TransferEventFacts(
            organization_id=LAB,
            user_id="ann",
            feature="task_pull",
            direction="egress",
            transfer_kind="api_egress",
            bytes=1024**3,
            cost_micros=None,
            charge_micros=None,
            payer=Payer.USER,
            occurred_at=LAUNCHED,
        ),
        TransferEventFacts(
            organization_id=LAB,
            user_id="ann",
            feature="task_pull",
            direction="egress",
            transfer_kind="api_egress",
            bytes=1024**3,
            cost_micros=Decimal("120000"),
            charge_micros=Decimal("150000"),
            payer=Payer.USER,
            occurred_at=LAUNCHED - timedelta(days=1),
        ),
    ]
    totals, runs = charges.charge_rows("2026-12", [_attempt(cents=5)], transfers)
    by_feature = {row["feature"]: row for row in totals}
    assert len(totals) == len(by_feature) == 2
    assert by_feature["harbor_run"] == _total(20, 2, 0)
    assert by_feature["task_pull"] == _total(2, 1, 0, feature="task_pull")
    # Every run row has a unique composite PK and zero cost/markup/rate keys (ADR-0020).
    run_keys = [
        (
            r["month"],
            r["organization_id"],
            r["user_id"],
            r["feature"],
            r["subject_kind"],
            r["subject_id"],
        )
        for r in runs
    ]
    assert len(run_keys) == len(set(run_keys)) == 3
    transfer_run = next(r for r in runs if r["feature"] == "task_pull")
    assert transfer_run == {
        "month": "2026-12",
        "organization_id": LAB,
        "user_id": "ann",
        "feature": "task_pull",
        "subject_kind": "transfer_month",
        "subject_id": "2026-12",
        "launched_at": later,
        "charge_cents": 2,
        "state": "charged",
    }
    assert sum(r["charge_cents"] for r in runs) == sum(
        t["charge_cents"] for t in totals
    )
    assert sum(t["runs"] for t in totals) == len(runs)
