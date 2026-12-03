"""Unit tests for billing organizations, memberships, first sign-in, and backfill."""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import Organization, OrganizationMember
from ge_api.db.tables.identity import User
from ge_api.db.tables.orgs import Org, OrgMember
from ge_api.services.identity import DatabasePrincipalRepository, _create_identity
from ge_core.models.user import OrganizationKind as ModelOrganizationKind
from ge_core.models.user import OrganizationRole as ModelOrganizationRole
from ge_core.ports.identity import (
    INTERNAL_ORGANIZATION_NAME,
    PERSONAL_ORGANIZATION_NAME,
    OrganizationKind,
    OrganizationRole,
    Role,
)

_MIGRATION_PATH = (
    Path(__file__).resolve().parents[1]
    / "migrations"
    / "versions"
    / "20261203_organizations.py"
)


def _load_migration() -> ModuleType:
    """Import the organizations Alembic migration directly without touching a DB."""
    spec = importlib.util.spec_from_file_location(
        "migration_20261203_organizations", _MIGRATION_PATH
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_organization_enums_are_flat_and_reexported() -> None:
    """Kind has personal/shared/internal; role is flat owner/member with no billing."""
    assert [member.value for member in OrganizationKind] == [
        "personal",
        "shared",
        "internal",
    ]
    assert [member.value for member in OrganizationRole] == ["owner", "member"]
    assert "billing" not in {member.value for member in OrganizationRole}
    assert ModelOrganizationKind is OrganizationKind
    assert ModelOrganizationRole is OrganizationRole


def test_organization_tables_never_collide_with_task_orgs() -> None:
    """Billing organizations and task orgs share no table, index, or enum names."""
    org_table = Organization.__table__
    member_table = OrganizationMember.__table__
    task_org_table = Org.__table__
    task_member_table = OrgMember.__table__
    assert isinstance(org_table, sa.Table)
    assert isinstance(member_table, sa.Table)
    assert isinstance(task_org_table, sa.Table)
    assert isinstance(task_member_table, sa.Table)

    assert org_table.name == "organizations"
    assert member_table.name == "organization_members"
    assert org_table.name != task_org_table.name
    assert member_table.name != task_member_table.name

    billing_indexes = {idx.name for idx in org_table.indexes} | {
        idx.name for idx in member_table.indexes
    }
    task_indexes = {idx.name for idx in task_org_table.indexes} | {
        idx.name for idx in task_member_table.indexes
    }
    assert billing_indexes.isdisjoint(task_indexes)
    assert billing_indexes == {
        "uq_organizations_personal_owner",
        "uq_organizations_internal_singleton",
        "ix_organization_members_user",
    }
    org_indexes = {str(idx.name): idx for idx in org_table.indexes}
    personal_idx = org_indexes["uq_organizations_personal_owner"]
    internal_idx = org_indexes["uq_organizations_internal_singleton"]
    assert personal_idx.unique is True
    assert str(personal_idx.dialect_options["postgresql"]["where"]) == (
        "kind = 'personal'"
    )
    assert internal_idx.unique is True
    assert str(internal_idx.dialect_options["postgresql"]["where"]) == (
        "kind = 'internal'"
    )

    assert isinstance(org_table.c.kind.type, sa.Enum)
    assert isinstance(member_table.c.role.type, sa.Enum)
    assert org_table.c.kind.type.name == "organization_kind"
    assert member_table.c.role.type.name == "organization_role"
    assert org_table.c.created_by.nullable is True
    assert list(member_table.primary_key.columns.keys()) == [
        "organization_id",
        "user_id",
    ]
    org_fks = {
        fk.parent.name: (fk.target_fullname, fk.ondelete)
        for fk in org_table.foreign_keys
    }
    assert org_fks == {"created_by": ("users.user_id", "RESTRICT")}
    member_fks = {
        fk.parent.name: (fk.target_fullname, fk.ondelete)
        for fk in member_table.foreign_keys
    }
    assert member_fks == {
        "organization_id": ("organizations.organization_id", "CASCADE"),
        "user_id": ("users.user_id", "CASCADE"),
    }
    check_names = {
        constraint.name
        for constraint in org_table.constraints
        if isinstance(constraint, sa.CheckConstraint)
    }
    assert check_names == {
        "ck_organizations_name_present",
        "ck_organizations_personal_has_creator",
    }


async def test_create_identity_adds_personal_organization_and_owner_membership() -> (
    None
):
    """First sign-in creates one personal organization and owner row before flush."""
    order: list[str] = []
    session = MagicMock()
    session.execute = AsyncMock(return_value=MagicMock())

    def record_add_all(items: list[object]) -> None:
        """Track add_all ordering relative to flush."""
        order.append("add_all")

    async def record_flush() -> None:
        """Track flush ordering relative to add_all."""
        order.append("flush")

    session.add_all.side_effect = record_add_all
    session.flush = AsyncMock(side_effect=record_flush)
    stored = User(
        user_id="user-1", role=Role.CONTRIBUTOR, is_active=True, email="a@b.c"
    )
    session.execute.return_value.scalar_one_or_none.return_value = stored

    with patch("ge_api.services.identity.ensure_account_profile", AsyncMock()):
        user = await _create_identity(session, "oidc:x", "subject", "a@b.c")

    assert user is stored
    assert order == ["add_all", "flush"]
    added = [item for call in session.add_all.call_args_list for item in call.args[0]]
    orgs = [item for item in added if isinstance(item, Organization)]
    members = [item for item in added if isinstance(item, OrganizationMember)]
    assert len(orgs) == 1
    assert len(members) == 1
    org, member = orgs[0], members[0]
    assert isinstance(org.organization_id, UUID)
    assert org.name == PERSONAL_ORGANIZATION_NAME
    assert org.kind is OrganizationKind.PERSONAL
    assert org.created_by == "user-1"
    assert member.organization_id == org.organization_id
    assert member.user_id == "user-1"
    assert member.role is OrganizationRole.OWNER


async def test_create_identity_skips_organization_when_session_revoked() -> None:
    """A revoked first sign-in inserts no user and adds no organization rows."""
    session = MagicMock()
    session.execute = AsyncMock(return_value=MagicMock())
    session.execute.return_value.scalar_one_or_none.return_value = None
    session.flush = AsyncMock()

    user = await _create_identity(
        session,
        "oidc:x",
        "subject",
        "a@b.c",
        session_revoked=sa.exists(),
    )

    assert user is None
    session.add_all.assert_not_called()
    session.flush.assert_not_awaited()


async def test_resolve_creates_personal_organization_inside_first_login_tx() -> None:
    """`resolve()` writes the personal org and owner inside the first-sign-in tx."""
    events: list[str] = []
    stored = User(
        user_id="user-new",
        role=Role.CONTRIBUTOR,
        is_active=True,
        email="new@example.com",
    )

    class _Tx:
        """Minimal async transaction context recording begin/exit order."""

        async def __aenter__(self) -> None:
            """Record transaction start."""
            events.append("begin")

        async def __aexit__(self, *_exc: object) -> None:
            """Record transaction commit."""
            events.append("commit")

    session = MagicMock()
    session.begin.return_value = _Tx()
    state_result = MagicMock()
    state_result.one.return_value = (None, False)
    insert_result = MagicMock()
    insert_result.scalar_one_or_none.return_value = stored
    session.execute = AsyncMock(side_effect=[state_result, state_result, insert_result])
    session.add_all.side_effect = lambda items: events.append(
        f"add:{[type(item).__name__ for item in items]}"
    )
    session.flush = AsyncMock(side_effect=lambda: events.append("flush"))

    class _SessionCtx:
        """Async context manager yielding the mocked session."""

        async def __aenter__(self) -> MagicMock:
            """Return the mocked session."""
            return session

        async def __aexit__(self, *_exc: object) -> None:
            """No-op close."""

    repo = DatabasePrincipalRepository(lambda: _SessionCtx())  # type: ignore[arg-type]
    with (
        patch("ge_api.services.identity.identity_lock", AsyncMock()),
        patch("ge_api.services.identity.ensure_account_profile", AsyncMock()),
        patch.object(
            DatabasePrincipalRepository,
            "locked_principal",
            AsyncMock(return_value=MagicMock(user_id="user-new")),
        ),
    ):
        principal = await repo.resolve("oidc:workos", "sub-1", email="new@example.com")

    assert principal is not None
    assert events[:4] == [
        "begin",
        "add:['Identity', 'Contributor', 'Organization', 'OrganizationMember']",
        "flush",
        "commit",
    ]


def test_organizations_migration_ddl_backfill_order_and_downgrade() -> None:
    """Migration creates enums, tables, indexes, and idempotent backfill in order."""
    migration = _load_migration()
    assert migration.down_revision == "a4c8f1d27b93"
    assert tuple(member.value for member in OrganizationKind) == migration.KIND_VALUES
    assert tuple(member.value for member in OrganizationRole) == migration.ROLE_VALUES
    assert "billing" not in migration.ROLE_VALUES

    actions: list[tuple[str, object]] = []
    created_tables: dict[str, tuple[object, ...]] = {}
    bind = object()

    class _FakeEnum(postgresql.ENUM):
        """Record Postgres enum create/drop calls while staying a real TypeEngine."""

        def create(self, bind: Any, checkfirst: bool = True, **kw: Any) -> None:
            """Record enum creation."""
            assert bind is not None
            assert checkfirst is False
            actions.append(("create_enum", (self.name, tuple(self.enums))))

        def drop(self, bind: Any, checkfirst: bool = True, **kw: Any) -> None:
            """Record enum drop."""
            assert bind is not None
            assert checkfirst is False
            actions.append(("drop_enum", self.name))

    fake_op = MagicMock()
    fake_op.get_bind.return_value = bind
    fake_op.f.side_effect = lambda name: name

    def record_create_table(name: str, *items: object) -> None:
        """Capture table creation order and column/constraint objects."""
        actions.append(("create_table", name))
        created_tables[name] = items

    fake_op.create_table.side_effect = record_create_table
    fake_op.create_index.side_effect = lambda name, table, cols, **kw: actions.append(
        (
            "create_index",
            (
                name,
                table,
                tuple(cols),
                kw.get("unique", False),
                str(kw["postgresql_where"]) if "postgresql_where" in kw else None,
            ),
        )
    )
    fake_op.execute.side_effect = lambda sql: actions.append(("execute", sql))
    fake_op.drop_index.side_effect = lambda name, *, table_name: actions.append(
        ("drop_index", (name, table_name))
    )
    fake_op.drop_table.side_effect = lambda name: actions.append(("drop_table", name))

    with (
        patch.object(migration, "op", fake_op),
        patch.object(migration.postgresql, "ENUM", _FakeEnum),
    ):
        migration.upgrade()

    assert actions[:7] == [
        ("create_enum", ("organization_kind", ("personal", "shared", "internal"))),
        ("create_enum", ("organization_role", ("owner", "member"))),
        ("create_table", "organizations"),
        (
            "create_index",
            (
                "uq_organizations_personal_owner",
                "organizations",
                ("created_by",),
                True,
                "kind = 'personal'",
            ),
        ),
        (
            "create_index",
            (
                "uq_organizations_internal_singleton",
                "organizations",
                ("kind",),
                True,
                "kind = 'internal'",
            ),
        ),
        ("create_table", "organization_members"),
        (
            "create_index",
            (
                "ix_organization_members_user",
                "organization_members",
                ("user_id",),
                False,
                None,
            ),
        ),
    ]
    executed = [payload for kind, payload in actions[7:] if kind == "execute"]
    assert executed == [
        migration.BACKFILL_INTERNAL_ORGANIZATION_SQL,
        migration.BACKFILL_PERSONAL_ORGANIZATIONS_SQL,
        migration.BACKFILL_PERSONAL_MEMBERS_SQL,
        migration.BACKFILL_INTERNAL_MEMBERS_SQL,
    ]

    # Verify migration column names and nullability match the ORM models.
    org_cols = {
        item.name: item.nullable
        for item in created_tables["organizations"]
        if isinstance(item, sa.Column)
    }
    assert org_cols == {
        col.name: col.nullable for col in Organization.__table__.columns
    }
    member_cols = {
        item.name: item.nullable
        for item in created_tables["organization_members"]
        if isinstance(item, sa.Column)
    }
    assert member_cols == {
        col.name: col.nullable for col in OrganizationMember.__table__.columns
    }

    actions.clear()
    with (
        patch.object(migration, "op", fake_op),
        patch.object(migration.postgresql, "ENUM", _FakeEnum),
    ):
        migration.downgrade()

    assert actions == [
        ("drop_index", ("ix_organization_members_user", "organization_members")),
        ("drop_table", "organization_members"),
        ("drop_index", ("uq_organizations_internal_singleton", "organizations")),
        ("drop_index", ("uq_organizations_personal_owner", "organizations")),
        ("drop_table", "organizations"),
        ("drop_enum", "organization_role"),
        ("drop_enum", "organization_kind"),
    ]


def _normalize_sql(sql: str) -> str:
    """Collapse whitespace so predicate assertions survive formatting reflows."""
    return " ".join(sql.split())


def test_personal_backfill_correlates_not_exists_per_user() -> None:
    """Personal backfill NOT EXISTS must correlate on each user's created_by."""
    migration = _load_migration()
    normalized = _normalize_sql(migration.BACKFILL_PERSONAL_ORGANIZATIONS_SQL)
    match = re.search(r"WHERE NOT EXISTS \((.*)\)$", normalized)
    assert match is not None
    subquery = match.group(1)
    assert "FROM organizations o" in subquery
    assert (
        "WHERE o.kind = 'personal'::organization_kind AND o.created_by = u.user_id"
        in subquery
    )


def test_organizations_backfill_sql_is_idempotent_and_maps_roles() -> None:
    """Backfill SQL seeds Standard Environments, personal orgs, and admin/dev roles."""
    migration = _load_migration()

    internal_sql = _normalize_sql(migration.BACKFILL_INTERNAL_ORGANIZATION_SQL)
    assert (
        f"SELECT '{INTERNAL_ORGANIZATION_NAME}', 'internal'::organization_kind, NULL"
        in internal_sql
    )
    assert (
        "WHERE NOT EXISTS ( SELECT 1 FROM organizations "
        "WHERE kind = 'internal'::organization_kind )"
        in internal_sql
        or "WHERE NOT EXISTS (SELECT 1 FROM organizations "
        "WHERE kind = 'internal'::organization_kind)"
        in internal_sql
    )

    personal_sql = _normalize_sql(migration.BACKFILL_PERSONAL_ORGANIZATIONS_SQL)
    assert (
        f"SELECT '{PERSONAL_ORGANIZATION_NAME}', "
        "'personal'::organization_kind, u.user_id FROM users u" in personal_sql
    )

    personal_members_sql = _normalize_sql(migration.BACKFILL_PERSONAL_MEMBERS_SQL)
    assert (
        "SELECT o.organization_id, o.created_by, 'owner'::organization_role "
        "FROM organizations o "
        "WHERE o.kind = 'personal'::organization_kind AND o.created_by IS NOT NULL"
        in personal_members_sql
    )
    assert "ON CONFLICT (organization_id, user_id) DO NOTHING" in personal_members_sql

    internal_members_sql = _normalize_sql(migration.BACKFILL_INTERNAL_MEMBERS_SQL)
    assert (
        "JOIN organizations o ON o.kind = 'internal'::organization_kind"
        in internal_members_sql
    )
    assert "WHERE u.role IN ('admin', 'dev')" in internal_members_sql
    assert (
        "WHEN u.role = 'admin' THEN 'owner'::organization_role "
        "ELSE 'member'::organization_role" in internal_members_sql
    )
    assert "ON CONFLICT (organization_id, user_id) DO NOTHING" in internal_members_sql
    assert "billing" not in internal_members_sql
