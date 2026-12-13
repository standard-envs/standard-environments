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

from ge_api.db.tables import ComputeCharge, ComputeChargeTotal
from ge_api.routers import charges as routes
from ge_api.services import compute_charges as charges
from ge_api.services.compute_usage import (
    AttemptFacts,
    AttemptNumbers,
    AttemptView,
    CloseFacts,
    Totals,
    _view,
)
from ge_core.metering.payer import AttemptOutcome, Payer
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
    session.scalars.return_value = [ComputeChargeTotal(**row)]
    read = await routes.read_organization_charges(UUID(LAB), session, ANN)
    assert read.model_dump() == {"totals": [row]}
    [statement] = session.scalars.await_args.args
    assert LAB in statement.compile().params.values()


async def test_an_account_reads_its_own_charges() -> None:
    """Its totals, and a page of its runs, never by a name the request gives."""
    session = AsyncMock()
    total, run = _total(7, 2, 1), _run("run", 7, "charged")
    session.scalars.side_effect = [
        [ComputeChargeTotal(**total)],
        [ComputeCharge(**run)],
    ]
    session.scalar.return_value = 51
    own = await routes.read_charges(session, ANN)
    assert own.model_dump() == {"totals": [total]}
    page = await routes.read_charge_runs("2026-12", session, ANN, user_id="bob", page=2)
    assert page.model_dump() == {"runs": [run], "page": 2, "page_size": 50, "total": 51}
    [totals, runs] = [
        set(call.args[0].compile().params.values())
        for call in session.scalars.await_args_list
    ]
    assert "ann" in totals
    assert {"ann", "bob"} <= runs


async def test_a_page_past_the_last_run_is_empty() -> None:
    """Not asked for: the database refuses an offset it cannot hold."""
    session = AsyncMock()
    session.scalar.return_value = 50
    for page in (2, 10**30):
        read = await routes.read_charge_runs("2026-12", session, ANN, page=page)
        assert (read.runs, read.total) == ([], 50)
    session.scalars.assert_not_awaited()
