"""Create billing `organizations` and `organization_members` tables and backfill."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "c6e2f8a19b4d"
down_revision: str | Sequence[str] | None = "a4c8f1d27b93"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

KIND_ENUM = "organization_kind"
KIND_VALUES = ("personal", "shared", "internal")
ROLE_ENUM = "organization_role"
ROLE_VALUES = ("owner", "member")

ENSURE_PERSONAL_ORGANIZATION_FUNCTION_SQL = """
CREATE FUNCTION ensure_personal_organization() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    org_id uuid;
BEGIN
    INSERT INTO organizations (name, kind, created_by)
    VALUES ('Personal', 'personal'::organization_kind, NEW.user_id)
    ON CONFLICT (created_by) WHERE kind = 'personal' DO NOTHING
    RETURNING organization_id INTO org_id;
    IF org_id IS NULL THEN
        SELECT organization_id INTO org_id
        FROM organizations
        WHERE kind = 'personal'::organization_kind AND created_by = NEW.user_id;
    END IF;
    IF org_id IS NOT NULL THEN
        INSERT INTO organization_members (organization_id, user_id, role)
        VALUES (org_id, NEW.user_id, 'owner'::organization_role)
        ON CONFLICT (organization_id, user_id) DO NOTHING;
    END IF;
    RETURN NEW;
END;
$$
""".strip()

ENSURE_PERSONAL_ORGANIZATION_TRIGGER_SQL = """
CREATE TRIGGER trg_users_personal_organization
AFTER INSERT ON users FOR EACH ROW
EXECUTE FUNCTION ensure_personal_organization()
""".strip()

BACKFILL_INTERNAL_ORGANIZATION_SQL = """
INSERT INTO organizations (name, kind, created_by)
SELECT 'Standard Environments', 'internal'::organization_kind, NULL
WHERE NOT EXISTS (
    SELECT 1 FROM organizations WHERE kind = 'internal'::organization_kind
)
""".strip()

BACKFILL_PERSONAL_ORGANIZATIONS_SQL = """
INSERT INTO organizations (name, kind, created_by)
SELECT 'Personal', 'personal'::organization_kind, u.user_id
FROM users u
WHERE NOT EXISTS (
    SELECT 1
    FROM organizations o
    WHERE o.kind = 'personal'::organization_kind AND o.created_by = u.user_id
)
""".strip()

BACKFILL_PERSONAL_MEMBERS_SQL = """
INSERT INTO organization_members (organization_id, user_id, role)
SELECT o.organization_id, o.created_by, 'owner'::organization_role
FROM organizations o
WHERE o.kind = 'personal'::organization_kind AND o.created_by IS NOT NULL
ON CONFLICT (organization_id, user_id) DO NOTHING
""".strip()

BACKFILL_INTERNAL_MEMBERS_SQL = """
INSERT INTO organization_members (organization_id, user_id, role)
SELECT
    o.organization_id,
    u.user_id,
    CASE
        WHEN u.role = 'admin' THEN 'owner'::organization_role
        ELSE 'member'::organization_role
    END
FROM users u
JOIN organizations o ON o.kind = 'internal'::organization_kind
WHERE u.role IN ('admin', 'dev')
ON CONFLICT (organization_id, user_id) DO NOTHING
""".strip()


def upgrade() -> None:
    """Create organization tables, enums, partial unique indexes, and backfill."""
    # Migration runs at deploy; unit tests verify the DDL and backfill SQL text.
    bind = op.get_bind()
    postgresql.ENUM(*KIND_VALUES, name=KIND_ENUM).create(bind, checkfirst=False)
    postgresql.ENUM(*ROLE_VALUES, name=ROLE_ENUM).create(bind, checkfirst=False)
    op.create_table(
        "organizations",
        sa.Column(
            "organization_id",
            sa.Uuid(),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column(
            "kind",
            postgresql.ENUM(*KIND_VALUES, name=KIND_ENUM, create_type=False),
            nullable=False,
        ),
        sa.Column(
            "created_by",
            sa.Text(),
            sa.ForeignKey("users.user_id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "char_length(btrim(name)) > 0",
            name=op.f("ck_organizations_name_present"),
        ),
        sa.CheckConstraint(
            "kind <> 'personal' OR created_by IS NOT NULL",
            name=op.f("ck_organizations_personal_has_creator"),
        ),
    )
    op.create_index(
        "uq_organizations_personal_owner",
        "organizations",
        ["created_by"],
        unique=True,
        postgresql_where=sa.text("kind = 'personal'"),
    )
    op.create_index(
        "uq_organizations_internal_singleton",
        "organizations",
        ["kind"],
        unique=True,
        postgresql_where=sa.text("kind = 'internal'"),
    )
    op.create_table(
        "organization_members",
        sa.Column(
            "organization_id",
            sa.Uuid(),
            sa.ForeignKey("organizations.organization_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "user_id",
            sa.Text(),
            sa.ForeignKey("users.user_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "role",
            postgresql.ENUM(*ROLE_VALUES, name=ROLE_ENUM, create_type=False),
            nullable=False,
            server_default="member",
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
    )
    op.create_index(
        "ix_organization_members_user",
        "organization_members",
        ["user_id"],
    )
    op.execute(ENSURE_PERSONAL_ORGANIZATION_FUNCTION_SQL)
    op.execute(ENSURE_PERSONAL_ORGANIZATION_TRIGGER_SQL)
    op.execute(BACKFILL_INTERNAL_ORGANIZATION_SQL)
    op.execute(BACKFILL_PERSONAL_ORGANIZATIONS_SQL)
    op.execute(BACKFILL_PERSONAL_MEMBERS_SQL)
    op.execute(BACKFILL_INTERNAL_MEMBERS_SQL)


def downgrade() -> None:
    """Drop trigger, function, `organization_members`, `organizations`, and enums."""
    op.execute("DROP TRIGGER trg_users_personal_organization ON users")
    op.execute("DROP FUNCTION ensure_personal_organization()")
    op.drop_index("ix_organization_members_user", table_name="organization_members")
    op.drop_table("organization_members")
    op.drop_index("uq_organizations_internal_singleton", table_name="organizations")
    op.drop_index("uq_organizations_personal_owner", table_name="organizations")
    op.drop_table("organizations")
    bind = op.get_bind()
    postgresql.ENUM(name=ROLE_ENUM).drop(bind, checkfirst=False)
    postgresql.ENUM(name=KIND_ENUM).drop(bind, checkfirst=False)
