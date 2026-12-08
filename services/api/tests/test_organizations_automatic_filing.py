"""One shared organization per person, and launches filed under it by the database."""

from __future__ import annotations

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

import pytest
from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError

from ge_api.routers import organizations as routes
from ge_api.schemas import OrganizationCreate
from ge_api.services.identity import join_invited_organizations
from ge_api.services.workos_users import WorkOSUser
from ge_core.ports.identity import OrganizationRole, Principal, Role

ORGANIZATION = UUID(int=1)
INVITATION = UUID(int=2)
OTHER_INVITATION = UUID(int=3)
ANN = Principal(user_id="ann", role=Role.CONTRIBUTOR)
VERSIONS = Path(__file__).resolve().parents[1] / "migrations/versions"


def _refusal(sqlstate: str) -> IntegrityError:
    """The error SQLAlchemy raises when PostgreSQL refuses a statement."""
    refused = Exception("refused")
    refused.sqlstate = sqlstate  # type: ignore[attr-defined]
    return IntegrityError("INSERT", {}, refused)


@pytest.mark.parametrize(
    "waiting",
    [
        pytest.param([INVITATION, OTHER_INVITATION], id="two"),
        pytest.param([], id="none"),
    ],
)
async def test_a_first_sign_in_that_cannot_pick_joins_nothing(
    waiting: list[UUID],
) -> None:
    """Several invitations all stay pending, so the person picks which to accept."""
    session = AsyncMock()
    session.scalars.return_value = MagicMock(all=lambda: waiting)

    assert await join_invited_organizations(session, "ann", "ann@example.com") == []

    session.execute.assert_not_awaited()


async def _create(session: Any) -> object:
    """Ann creates an organization through the route."""
    return await routes.create_organization(
        OrganizationCreate(name="Acme"), session, ANN
    )


async def _accept(session: Any) -> object:
    """Ann accepts an invitation through the route, her email verified."""
    verified = WorkOSUser(id="user_ann", email="ann@example.com", email_verified=True)
    workos = MagicMock(provider="oidc:workos", get=AsyncMock(return_value=verified))
    return await routes.accept_organization_invitation(INVITATION, session, ANN, workos)


def _joining(error: IntegrityError) -> AsyncMock:
    """A session whose insert into `organization_members` raises *error*."""

    async def execute(statement: Any) -> MagicMock:
        """Claim the invitation and write the organization, but refuse the member."""
        if statement.is_insert and statement.table.name == "organization_members":
            raise error
        return MagicMock(all=lambda: [(ORGANIZATION, OrganizationRole.MEMBER)])

    return AsyncMock(execute=execute)


JOINS = pytest.mark.parametrize("join", [_create, _accept])


@JOINS
async def test_a_second_shared_organization_is_a_409(join: Any) -> None:
    """The trigger's refusal reaches the caller as a reason, not a 500."""
    with pytest.raises(HTTPException) as refused:
        await join(_joining(_refusal("23505")))

    assert (refused.value.status_code, refused.value.detail) == (
        409,
        "you can be in only one shared organization",
    )


@JOINS
async def test_another_database_refusal_is_not_called_a_second_organization(
    join: Any,
) -> None:
    """Only a unique violation means a second membership; the rest still raise."""
    with pytest.raises(IntegrityError):
        await join(_joining(_refusal("23503")))


def _migration(name: str) -> ModuleType:
    """One migration file, imported without a database."""
    spec = spec_from_file_location(f"migration_{name}", VERSIONS / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _executed(migration: ModuleType, action: str) -> list[str]:
    """The SQL a migration runs, each statement on one line."""
    with patch.object(migration, "op", MagicMock()) as op:
        getattr(migration, action)()
    return [" ".join(call.args[0].split()) for call in op.execute.call_args_list]


# No test may use a database (CLAUDE.md, Tests rule 5), so these read the SQL's rules.
def test_a_launch_files_under_the_shared_organization_before_the_personal_one() -> None:
    """Nobody's launch is NULL, an admin's is internal, a member's is the shared one."""
    function = _executed(_migration("20261208_one_shared_organization"), "upgrade")[0]

    assert function.startswith(
        "CREATE OR REPLACE FUNCTION launch_organization(p_user_id text) RETURNS uuid"
    )
    order = [
        "WHEN p_user_id IS NULL THEN NULL",
        "u.role IN ('admin', 'dev')",
        "o.kind = 'internal'::organization_kind",
        "ELSE COALESCE(",
        "m.user_id = p_user_id AND o.kind = 'shared'::organization_kind",
        "ORDER BY m.created_at, o.organization_id",
        "o.kind = 'personal'::organization_kind AND o.created_by = p_user_id",
    ]
    assert [function.index(each) for each in order] == sorted(
        function.index(each) for each in order
    )


def test_a_join_locks_the_person_before_looking_for_another_membership() -> None:
    """Two joins at once run one after the other, so the second sees the first."""
    check, trigger = _executed(
        _migration("20261208_one_shared_organization"), "upgrade"
    )[1:]

    order = [
        "o.kind = 'shared'::organization_kind",
        "pg_advisory_xact_lock(hashtextextended('org-member:' || NEW.user_id, 0))",
        "m.organization_id <> NEW.organization_id",
        "ERRCODE = 'unique_violation'",
    ]
    assert [check.index(each) for each in order] == sorted(
        check.index(each) for each in order
    )
    assert "BEFORE INSERT ON organization_members FOR EACH ROW" in trigger


def test_the_downgrade_files_launches_as_before() -> None:
    """It drops the trigger and its function, then restores the function it replaced."""
    before = _executed(_migration("20261203_organizations_launch_cols"), "upgrade")[0]

    *dropped, restored = _executed(
        _migration("20261208_one_shared_organization"), "downgrade"
    )

    assert [each.split()[:2] for each in dropped] == [
        ["DROP", "TRIGGER"],
        ["DROP", "FUNCTION"],
    ]
    assert restored == before.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION")
