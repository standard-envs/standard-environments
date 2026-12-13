"""Who may read an organization's plan and balance, and that the read holds no cost."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import pytest
from fastapi import HTTPException
from fastapi.routing import APIRoute

from ge_api.deps import require_session
from ge_api.routers import charges as routes
from ge_core.ports.identity import (
    BillingPlan,
    OrganizationKind,
    OrganizationRole,
    Principal,
    Role,
)

LAB = UUID("00000000-0000-4000-8000-0000000000aa")
ANN = Principal(user_id="ann", role=Role.CONTRIBUTOR)


def _session(
    kind: OrganizationKind | None,
    role: OrganizationRole | None,
    billing: SimpleNamespace | None = None,
) -> AsyncMock:
    """A session where the caller has *role* in an organization of *kind*."""
    session = AsyncMock()
    session.scalar.side_effect = [kind, role]
    result = MagicMock()
    result.one.return_value = billing
    session.execute.return_value = result
    return session


@pytest.mark.parametrize(
    ("kind", "role", "status"),
    [
        pytest.param(OrganizationKind.SHARED, None, 404, id="outsider"),
        pytest.param(None, None, 404, id="no such organization"),
        pytest.param(OrganizationKind.INTERNAL, None, 404, id="admin, no member row"),
        pytest.param(
            OrganizationKind.SHARED, OrganizationRole.MEMBER, 403, id="member"
        ),
        pytest.param(
            OrganizationKind.INTERNAL, OrganizationRole.OWNER, 403, id="internal owner"
        ),
    ],
)
async def test_only_an_owner_reads_a_balance(
    kind: OrganizationKind | None, role: OrganizationRole | None, status: int
) -> None:
    """A plain member is refused too, since the balance sums teammates' charges."""
    session = _session(kind, role)
    with pytest.raises(HTTPException) as refused:
        await routes.read_organization_balance(LAB, session, ANN)
    assert refused.value.status_code == status
    session.execute.assert_not_awaited()


@pytest.mark.parametrize("kind", [OrganizationKind.PERSONAL, OrganizationKind.SHARED])
async def test_an_owner_reads_the_plan_and_balance(kind: OrganizationKind) -> None:
    """Each field sent, so one that tells what a run cost us fails here."""
    row = {"organization_id": LAB, "plan": BillingPlan.PREPAID, "balance_cents": -250}
    session = _session(kind, OrganizationRole.OWNER, SimpleNamespace(**row))

    read = await routes.read_organization_balance(LAB, session, ANN)

    assert read.model_dump() == row
    [_, membership] = session.scalar.await_args_list
    assert {"ann", LAB} <= set(membership.args[0].compile().params.values())
    [statement] = session.execute.await_args.args
    assert LAB in statement.compile().params.values()
    assert set(statement.selected_columns.keys()) == set(row)


def test_an_api_key_cannot_read_a_balance() -> None:
    """The route takes a browser session only, so no key or CLI reaches it."""
    (route,) = (
        each
        for each in routes.router.routes
        if isinstance(each, APIRoute)
        and each.endpoint is routes.read_organization_balance
    )
    assert require_session in {each.call for each in route.dependant.dependencies}
