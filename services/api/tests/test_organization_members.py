"""The caller's organization list: who sees the internal one, and who may read it."""

from __future__ import annotations

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import OrganizationInvitation
from ge_api.deps import require_session
from ge_api.routers import organizations as routes
from ge_core.ports.identity import (
    OrganizationKind,
    OrganizationRole,
    Principal,
    Role,
)


def _sql(statement: Any) -> str:
    """A statement as PostgreSQL text with its values inlined, on one line."""
    compiled = statement.compile(
        dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
    )
    return " ".join(str(compiled).split())


@pytest.mark.parametrize("role", list(Role))
async def test_the_internal_organization_is_listed_by_role(role: Role) -> None:
    """A dev needs no member row, and one left from before a demotion shows nothing."""
    session = AsyncMock()
    session.execute.return_value = []

    await routes.read_organizations(session, Principal(user_id="ann", role=role))

    (read,) = session.execute.await_args_list
    sql = _sql(read.args[0])
    joined = "organization_members.user_id = 'ann' WHERE "
    member = (
        "organizations.kind != 'internal' AND organization_members.role IS NOT NULL"
    )
    by_role = " OR organizations.kind = 'internal'"
    assert joined + member in sql
    assert (joined + member + by_role in sql) is (role in (Role.ADMIN, Role.DEV))


async def test_the_list_is_oldest_first_and_carries_no_invitations() -> None:
    """The web client reads both keys, and `invitations` as a list."""
    session = AsyncMock()
    session.execute.return_value = [
        SimpleNamespace(
            organization_id=UUID(int=number), name=name, kind=kind, role=role
        )
        for number, name, kind, role in (
            (2, "Ann", OrganizationKind.PERSONAL, OrganizationRole.OWNER),
            (1, "Lab", OrganizationKind.SHARED, OrganizationRole.MEMBER),
        )
    ]

    listed = await routes.read_organizations(
        session, Principal(user_id="ann", role=Role.CONTRIBUTOR)
    )

    (read,) = session.execute.await_args_list
    assert _sql(read.args[0]).endswith(
        "ORDER BY organizations.created_at, organizations.organization_id"
    )
    assert listed.model_dump(mode="json") == {
        "organizations": [
            {
                "organization_id": str(UUID(int=2)),
                "name": "Ann",
                "kind": "personal",
                "role": "owner",
            },
            {
                "organization_id": str(UUID(int=1)),
                "name": "Lab",
                "kind": "shared",
                "role": "member",
            },
        ],
        "invitations": [],
    }


@pytest.mark.parametrize("route", routes.router.routes, ids=lambda each: each.name)
def test_every_route_takes_a_browser_session(route: Any) -> None:
    """An API key cannot read who is in an organization."""
    assert require_session in {each.call for each in route.dependant.dependencies}


def test_the_migration_creates_the_mapped_table() -> None:
    """The migration's columns, check and unique index are the model's."""
    path = (
        Path(__file__).resolve().parents[1]
        / "migrations/versions/20261207_organization_invitations.py"
    )
    spec = spec_from_file_location("organization_invitations", path)
    assert spec is not None and spec.loader is not None
    migration = module_from_spec(spec)
    spec.loader.exec_module(migration)
    table: Any = OrganizationInvitation.__table__
    with patch.object(migration, "op", MagicMock(f=lambda name: name)) as op:
        migration.upgrade()

    created = op.create_table.call_args.args[1:]
    columns = [each for each in created if isinstance(each, sa.Column)]
    (check,) = (each for each in created if isinstance(each, sa.CheckConstraint))
    (model_check,) = (
        each for each in table.constraints if isinstance(each, sa.CheckConstraint)
    )
    (index,) = table.indexes
    assert [(c.name, c.nullable, c.primary_key) for c in columns] == [
        (c.name, c.nullable, c.primary_key) for c in table.columns
    ]
    assert (check.name, str(check.sqltext)) == (
        model_check.name,
        str(model_check.sqltext),
    )
    op.create_index.assert_called_once_with(
        index.name, table.name, [each.name for each in index.columns], unique=True
    )
