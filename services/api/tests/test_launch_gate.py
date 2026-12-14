"""The prepaid launch gate: who is refused, and the one read it makes."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import pytest
from fastapi import HTTPException
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import ComputeUsageActive
from ge_api.routers import analyses as analyses_router
from ge_api.routers import task_qa as task_qa_router
from ge_api.services.launch_gate import prepaid_refusal, require_prepaid_launch_balance
from ge_api.services.plugin_runs import BALANCE_EXHAUSTED, PluginRunRefused
from ge_core.ports.identity import BillingPlan
from ge_core.ports.meter import SpendRefused

NOW = datetime(2026, 12, 13, 12, tzinfo=UTC)
LAB = UUID("00000000-0000-4000-8000-0000000000aa")


def _session(
    row: SimpleNamespace | None, running: list[ComputeUsageActive] | None = None
) -> AsyncMock:
    """A session whose gate read returns *row* and whose open attempts are *running*."""
    session = AsyncMock()
    result = MagicMock()
    result.one_or_none.return_value = row
    session.execute.return_value = result
    session.scalars.return_value = running or []
    return session


def _running(seconds: int, *, started: datetime | None = None) -> ComputeUsageActive:
    """An open GCP Batch attempt billed 0.1 cent a second, running for *seconds*."""
    running_at = NOW - timedelta(seconds=seconds)
    return ComputeUsageActive(
        attempt_id=UUID(int=seconds),
        organization_id=str(LAB),
        user_id="ann",
        feature="harbor_run",
        lane="gcpbatch",
        subject_kind="job",
        subject_id="run-1",
        started_at=started or running_at,
        running_at=running_at,
        charge_micros_per_second=Decimal(1000),
        cost_micros_per_second=Decimal(800),
    )


def _row(
    *,
    charges_from: datetime | None = NOW - timedelta(days=1),
    plan: object = BillingPlan.PREPAID,
    balance_cents: int | None = 0,
) -> SimpleNamespace:
    """The organization and billing columns the gate selects."""
    return SimpleNamespace(
        organization_id=LAB,
        charges_from=charges_from,
        plan=plan,
        balance_cents=balance_cents,
    )


async def test_enrolled_prepaid_org_at_zero_balance_is_refused() -> None:
    """An enrolled prepaid organization with nothing left starts no new work."""
    with pytest.raises(SpendRefused) as refused:
        await require_prepaid_launch_balance(
            _session(_row()), user_id="ann", organization_id=LAB, now=NOW
        )
    assert refused.value.decision.allowed is False


@pytest.mark.parametrize(
    ("charges_from", "plan", "available", "refused"),
    [
        pytest.param(None, BillingPlan.PREPAID, -500, False, id="not enrolled"),
        pytest.param(NOW + timedelta(seconds=1), BillingPlan.PREPAID, -500, False,
                     id="enrolled from later"),
        pytest.param(NOW, BillingPlan.PREPAID, 0, True, id="enrolled from now"),
        pytest.param(NOW, "invoice", -500, False, id="another plan"),
        pytest.param(NOW, None, -500, False, id="no billing row"),
        pytest.param(NOW, BillingPlan.PREPAID, 1, False, id="one cent left"),
        pytest.param(NOW, BillingPlan.PREPAID, -1, True, id="overdrawn"),
    ],
)  # fmt: skip
def test_prepaid_refusal_rule(
    charges_from: datetime | None, plan: object, available: int, refused: bool
) -> None:
    """Only an enrolled prepaid organization at or below zero is refused."""
    reason = prepaid_refusal(
        charges_from=charges_from, plan=plan, available_cents=available, now=NOW
    )
    assert (reason is not None) is refused


@pytest.mark.parametrize(("seconds", "refused"), [(1000, True), (990, False)])
async def test_running_work_counts_against_the_balance(
    seconds: int, refused: bool
) -> None:
    """100 cents settled less 100 cents of running work leaves nothing; less 99 leaves
    one cent (STA-66 ruling)."""
    session = _session(_row(balance_cents=100), [_running(seconds)])
    if refused:
        with pytest.raises(SpendRefused):
            await require_prepaid_launch_balance(session, user_id="ann", now=NOW)
    else:
        assert await require_prepaid_launch_balance(session, user_id="ann", now=NOW)


async def test_running_work_is_read_for_the_organization_from_enrollment() -> None:
    """Only the organization's attempts launched since enrollment are debited, so only
    those are subtracted."""
    enrolled = NOW - timedelta(days=1)
    session = _session(_row(charges_from=enrolled, balance_cents=100))
    assert await require_prepaid_launch_balance(session, user_id="ann", now=NOW) == LAB
    [statement] = session.scalars.await_args.args
    sql = str(statement.compile(dialect=postgresql.dialect()))
    assert "compute_usage_active.organization_id = " in sql
    assert "compute_usage_active.started_at >= " in sql
    assert {str(LAB), enrolled} <= set(statement.compile().params.values())


@pytest.mark.parametrize(
    "row",
    [
        pytest.param(_row(charges_from=None, balance_cents=0), id="not enrolled"),
        pytest.param(_row(charges_from=NOW + timedelta(days=1)), id="enrolled later"),
        pytest.param(_row(plan="invoice"), id="another plan"),
        pytest.param(_row(plan=None, balance_cents=None), id="no billing row"),
    ],
)
async def test_an_organization_not_on_prepaid_reads_no_running_work(
    row: SimpleNamespace,
) -> None:
    """The running-work read is paid only by an enrolled prepaid organization."""
    session = _session(row, [_running(5000)])
    assert await require_prepaid_launch_balance(session, user_id="ann", now=NOW) == LAB
    session.scalars.assert_not_awaited()


async def test_refusal_names_no_amount() -> None:
    """A plain member may be refused, and may not read the balance (ADR-0043)."""
    with pytest.raises(SpendRefused) as refused:
        await require_prepaid_launch_balance(
            _session(_row(balance_cents=-1234)), user_id="ann", now=NOW
        )
    message = str(refused.value)
    assert not any(character.isdigit() for character in message)
    assert "$" not in message
    assert refused.value.decision.remaining_usd is None


async def test_allowed_launch_returns_the_organization_it_read() -> None:
    """The caller files the work under the organization whose balance was read."""
    session = _session(_row(balance_cents=500))
    assert await require_prepaid_launch_balance(session, user_id="ann", now=NOW) == LAB


async def test_an_organization_with_no_billing_row_is_still_returned() -> None:
    """The billing row is joined optionally, so attribution never loses the id."""
    session = _session(_row(charges_from=None, plan=None, balance_cents=None))
    assert await require_prepaid_launch_balance(session, user_id="ann", now=NOW) == LAB
    [statement] = session.execute.await_args.args
    sql = str(statement.compile(dialect=postgresql.dialect()))
    assert "LEFT OUTER JOIN organization_billing" in sql


async def test_no_user_and_no_organization_reads_nothing() -> None:
    """A platform launch has no payer to check."""
    session = _session(None)
    assert await require_prepaid_launch_balance(session, user_id=None) is None
    session.execute.assert_not_awaited()


async def test_no_organization_found_allows() -> None:
    """A user with no organization yet is not refused."""
    assert await require_prepaid_launch_balance(_session(None), user_id="ann") is None


async def test_a_named_organization_not_found_is_returned_as_named() -> None:
    """The caller stores what the gate returns, so a named organization it could not
    read is never swapped for the user's default, which was not checked."""
    session = _session(None)
    got = await require_prepaid_launch_balance(
        session, user_id="ann", organization_id=LAB
    )
    assert got == LAB


async def test_one_read_resolves_the_launch_organization() -> None:
    """With no organization given, the same read resolves the user's default one."""
    session = _session(_row(charges_from=None))
    await require_prepaid_launch_balance(session, user_id="ann")
    [statement] = session.execute.await_args.args
    sql = str(statement.compile(dialect=postgresql.dialect()))
    assert "launch_organization(" in sql
    assert "FOR UPDATE" not in sql
    assert "ann" in statement.compile().params.values()


async def test_a_given_organization_is_read_as_is() -> None:
    """A retry's kept organization is checked, not the user's current default."""
    session = _session(_row(charges_from=None))
    await require_prepaid_launch_balance(session, user_id="ann", organization_id=LAB)
    [statement] = session.execute.await_args.args
    sql = str(statement.compile(dialect=postgresql.dialect()))
    assert "launch_organization(" not in sql
    assert LAB in statement.compile().params.values()


@pytest.mark.parametrize(("code", "status"), [(BALANCE_EXHAUSTED, 402), ("busy", 409)])
def test_a_plugin_launch_answers_a_spent_organization_402(code: str, status: int):
    """Analyze's launch answers the gate's refusal 402; other refusals keep theirs."""
    answer = analyses_router._refused(PluginRunRefused("no credit", code=code))
    assert answer.status_code == status
    assert answer.detail == {"code": code, "message": "no credit"}


@pytest.mark.parametrize(("code", "status"), [(BALANCE_EXHAUSTED, 402), ("busy", 409)])
async def test_a_refinement_launch_answers_a_spent_organization_402(
    code: str, status: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The refinement launch answers the gate's refusal 402 and leaves the row alone."""
    from ge_api.services import plugin_runs, skill_refinement

    session_id = UUID(int=7)
    row = SimpleNamespace(session_id=session_id, status="prepared", analysis_id=LAB)
    monkeypatch.setattr(
        skill_refinement, "authorized_refinement", AsyncMock(return_value=row)
    )
    refused = PluginRunRefused("no credit", code=code)
    monkeypatch.setattr(
        plugin_runs, "launch_plugin_run", AsyncMock(side_effect=refused)
    )
    with pytest.raises(HTTPException) as answer:
        await task_qa_router.launch_refinement(
            session_id, UUID(int=8), *(MagicMock() for _ in range(5))
        )
    assert answer.value.status_code == status
    assert row.status == "prepared"
