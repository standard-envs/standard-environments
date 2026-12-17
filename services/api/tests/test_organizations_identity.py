"""Unit tests for billing organizations, memberships, first sign-in, and backfill."""

from __future__ import annotations

import importlib.util
import re
import runpy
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
from ge_api.services.identity import (
    DatabasePrincipalRepository,
    _create_identity,
    _session_revoked,
    ensure_personal_organization,
)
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
#: Later migrations that add columns to these tables; the model maps them too.
_LATER_COLUMN_MIGRATIONS = (
    _MIGRATION_PATH.with_name("20261212_ledger_compute_charge.py"),
    _MIGRATION_PATH.with_name("20261213_stripe_prepaid.py"),
    _MIGRATION_PATH.with_name("20261214_stripe_usage_delivery.py"),
)


def _columns_added_later(table: str) -> dict[str, bool | None]:
    """Name and nullability of each column the later migrations add to *table*."""
    added: dict[str, bool | None] = {}
    for path in _LATER_COLUMN_MIGRATIONS:
        upgrade = runpy.run_path(str(path))["upgrade"]
        upgrade.__globals__["op"] = operations = MagicMock()
        upgrade()
        for call in operations.add_column.call_args_list:
            if call.args[0] == table:
                added[call.args[1].name] = call.args[1].nullable
    return added


def _load_migration() -> ModuleType:
    """Import the organizations Alembic migration directly without touching a DB."""
    spec = importlib.util.spec_from_file_location(
        "migration_20261203_organizations", _MIGRATION_PATH
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _normalize_sql(sql: str) -> str:
    """Collapse whitespace so predicate assertions survive formatting reflows."""
    return " ".join(sql.split())


def _run_migration(
    migration: ModuleType, action: str
) -> tuple[list[tuple[str, object]], dict[str, tuple[object, ...]]]:
    """Run migration `upgrade` or `downgrade` against a recording mock Alembic `op`."""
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
        getattr(migration, action)()
    return actions, created_tables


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
        "uq_organizations_stripe_customer_id",
        "ix_organization_members_user",
    }
    org_indexes = {str(idx.name): idx for idx in org_table.indexes}
    personal_idx = org_indexes["uq_organizations_personal_owner"]
    internal_idx = org_indexes["uq_organizations_internal_singleton"]
    stripe_idx = org_indexes["uq_organizations_stripe_customer_id"]
    assert personal_idx.unique is True
    assert str(personal_idx.dialect_options["postgresql"]["where"]) == (
        "kind = 'personal'"
    )
    assert internal_idx.unique is True
    assert str(internal_idx.dialect_options["postgresql"]["where"]) == (
        "kind = 'internal'"
    )

    assert stripe_idx.unique is True
    assert list(stripe_idx.columns.keys()) == ["stripe_customer_id"]
    assert str(stripe_idx.dialect_options["postgresql"]["where"]) == (
        "stripe_customer_id IS NOT NULL"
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
    checks = {
        constraint.name: str(constraint.sqltext)
        for constraint in org_table.constraints
        if isinstance(constraint, sa.CheckConstraint)
    }
    assert set(checks) == {
        "ck_organizations_name_present",
        "ck_organizations_personal_has_creator",
        "ck_organizations_stripe_customer_billable",
        "ck_organizations_stripe_usage_billable",
    }
    assert checks["ck_organizations_stripe_customer_billable"] == (
        "stripe_customer_id IS NULL OR kind <> 'internal'"
    )
    assert checks["ck_organizations_stripe_usage_billable"] == (
        "stripe_usage_from IS NULL OR kind <> 'internal'"
    )


async def test_ensure_personal_organization_compiles_idempotent_pg_inserts() -> None:
    """`ensure_personal_organization` writes conflict-safe org and owner statements."""
    session = MagicMock()
    session.execute = AsyncMock()

    await ensure_personal_organization(session, "user-1")

    assert session.execute.await_count == 2
    org_stmt, member_stmt = (call.args[0] for call in session.execute.await_args_list)
    org_compiled = org_stmt.compile(dialect=postgresql.dialect())
    org_sql = _normalize_sql(str(org_compiled))
    assert "INSERT INTO organizations" in org_sql
    assert "ON CONFLICT (created_by) WHERE kind = 'personal' DO NOTHING" in org_sql
    assert isinstance(org_compiled.params["organization_id"], UUID)
    assert org_compiled.params["name"] == PERSONAL_ORGANIZATION_NAME
    assert org_compiled.params["kind"] is OrganizationKind.PERSONAL
    assert org_compiled.params["created_by"] == "user-1"

    member_compiled = member_stmt.compile(dialect=postgresql.dialect())
    member_sql = _normalize_sql(str(member_compiled))
    assert (
        "INSERT INTO organization_members (organization_id, user_id, role)"
        in member_sql
    )
    assert "FROM organizations" in member_sql
    assert (
        "WHERE organizations.kind = %(kind_1)s "
        "AND organizations.created_by = %(created_by_1)s" in member_sql
    )
    assert "ON CONFLICT (organization_id, user_id) DO NOTHING" in member_sql
    assert member_compiled.params["kind_1"] is OrganizationKind.PERSONAL
    assert member_compiled.params["created_by_1"] == "user-1"
    assert OrganizationRole.OWNER.value in member_compiled.params.values()
    assert "user-1" in member_compiled.params.values()


async def test_create_identity_provisions_personal_organization_after_flush() -> None:
    """First sign-in flushes identity rows then provisions the personal organization."""
    order: list[str] = []
    session = MagicMock()
    session.execute = AsyncMock(return_value=MagicMock())
    session.add_all.side_effect = lambda _items: order.append("add_all")
    session.flush = AsyncMock(side_effect=lambda: order.append("flush"))
    stored = User(
        user_id="user-1", role=Role.CONTRIBUTOR, is_active=True, email="a@b.c"
    )
    session.execute.return_value.scalar_one_or_none.return_value = stored
    ensure_org = AsyncMock(side_effect=lambda *_a, **_k: order.append("ensure_org"))

    with (
        patch("ge_api.services.identity.ensure_personal_organization", ensure_org),
        patch("ge_api.services.identity.ensure_account_profile", AsyncMock()),
    ):
        user = await _create_identity(session, "oidc:x", "subject", "a@b.c")

    assert user is stored
    assert order == ["add_all", "flush", "ensure_org"]
    ensure_org.assert_awaited_once_with(session, "user-1")


async def test_create_identity_skips_organization_when_session_revoked() -> None:
    """A revoked first sign-in guards the INSERT SQL and provisions no organization."""
    session = MagicMock()
    session.execute = AsyncMock(return_value=MagicMock())
    session.execute.return_value.scalar_one_or_none.return_value = None
    session.flush = AsyncMock()
    ensure_org = AsyncMock()

    with patch("ge_api.services.identity.ensure_personal_organization", ensure_org):
        user = await _create_identity(
            session,
            "oidc:x",
            "subject",
            "a@b.c",
            session_revoked=_session_revoked("oidc:x", "sess-revoked"),
        )

    assert user is None
    compiled = session.execute.await_args.args[0].compile(dialect=postgresql.dialect())
    sql = _normalize_sql(str(compiled).lower())
    assert sql.startswith("insert into users")
    assert "not (exists (select" in sql
    assert "from session_revocations" in sql
    assert {"oidc:x", "sess-revoked"} <= set(compiled.params.values())
    session.add_all.assert_not_called()
    session.flush.assert_not_awaited()
    ensure_org.assert_not_awaited()


async def test_resolve_creates_personal_organization_inside_first_login_tx() -> None:
    """`resolve()` runs personal-org provisioning inside the first-sign-in tx."""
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
    ensure_org = AsyncMock(
        side_effect=lambda _s, uid: events.append(f"ensure_org:{uid}")
    )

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
        patch("ge_api.services.identity.ensure_personal_organization", ensure_org),
        patch("ge_api.services.identity.ensure_account_profile", AsyncMock()),
        patch.object(
            DatabasePrincipalRepository,
            "locked_principal",
            AsyncMock(return_value=MagicMock(user_id="user-new")),
        ),
    ):
        principal = await repo.resolve("oidc:workos", "sub-1", email="new@example.com")

    assert principal is not None
    assert events[:5] == [
        "begin",
        "add:['Identity', 'Contributor']",
        "flush",
        "ensure_org:user-new",
        "commit",
    ]


def test_organizations_migration_upgrade_creates_trigger_and_backfills() -> None:
    """Upgrade creates enums, tables, indexes, users trigger, and backfill in order."""
    migration = _load_migration()
    assert migration.down_revision == "a4c8f1d27b93"
    assert tuple(member.value for member in OrganizationKind) == migration.KIND_VALUES
    assert tuple(member.value for member in OrganizationRole) == migration.ROLE_VALUES
    assert "billing" not in migration.ROLE_VALUES

    actions, _ = _run_migration(migration, "upgrade")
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
        migration.ENSURE_PERSONAL_ORGANIZATION_FUNCTION_SQL,
        migration.ENSURE_PERSONAL_ORGANIZATION_TRIGGER_SQL,
        migration.BACKFILL_INTERNAL_ORGANIZATION_SQL,
        migration.BACKFILL_PERSONAL_ORGANIZATIONS_SQL,
        migration.BACKFILL_PERSONAL_MEMBERS_SQL,
        migration.BACKFILL_INTERNAL_MEMBERS_SQL,
    ]


def test_organizations_migration_columns_match_models() -> None:
    """Migration column names and nullability match the ORM table definitions."""
    migration = _load_migration()
    _, created_tables = _run_migration(migration, "upgrade")
    org_cols = {
        item.name: item.nullable
        for item in created_tables["organizations"]
        if isinstance(item, sa.Column)
    } | _columns_added_later("organizations")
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


def test_organizations_migration_downgrade_reverses_upgrade() -> None:
    """Downgrade drops the users trigger, function, tables, and enums in order."""
    migration = _load_migration()
    actions, _ = _run_migration(migration, "downgrade")
    assert actions == [
        ("execute", "DROP TRIGGER trg_users_personal_organization ON users"),
        ("execute", "DROP FUNCTION ensure_personal_organization()"),
        ("drop_index", ("ix_organization_members_user", "organization_members")),
        ("drop_table", "organization_members"),
        ("drop_index", ("uq_organizations_internal_singleton", "organizations")),
        ("drop_index", ("uq_organizations_personal_owner", "organizations")),
        ("drop_table", "organizations"),
        ("drop_enum", "organization_role"),
        ("drop_enum", "organization_kind"),
    ]


def test_personal_backfill_and_user_insert_trigger_sql() -> None:
    """Backfill correlates NOT EXISTS per user and trigger covers rollout sign-ins."""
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

    trigger_fn = _normalize_sql(migration.ENSURE_PERSONAL_ORGANIZATION_FUNCTION_SQL)
    assert (
        f"INSERT INTO organizations (name, kind, created_by) "
        f"VALUES ('{PERSONAL_ORGANIZATION_NAME}', "
        "'personal'::organization_kind, NEW.user_id) "
        "ON CONFLICT (created_by) WHERE kind = 'personal' DO NOTHING "
        "RETURNING organization_id INTO org_id;" in trigger_fn
    )
    assert (
        "IF org_id IS NULL THEN "
        "SELECT organization_id INTO org_id FROM organizations "
        "WHERE kind = 'personal'::organization_kind AND created_by = NEW.user_id; "
        "END IF;" in trigger_fn
    )
    assert (
        "IF org_id IS NOT NULL THEN "
        "INSERT INTO organization_members (organization_id, user_id, role) "
        "VALUES (org_id, NEW.user_id, 'owner'::organization_role) "
        "ON CONFLICT (organization_id, user_id) DO NOTHING; "
        "END IF;" in trigger_fn
    )

    trigger_sql = _normalize_sql(migration.ENSURE_PERSONAL_ORGANIZATION_TRIGGER_SQL)
    assert (
        trigger_sql == "CREATE TRIGGER trg_users_personal_organization "
        "AFTER INSERT ON users FOR EACH ROW "
        "EXECUTE FUNCTION ensure_personal_organization()"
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
        "WHERE kind = 'internal'::organization_kind )" in internal_sql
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
