"""File launches under the account's shared organization, and allow only one per
person."""

from collections.abc import Sequence

from alembic import op

revision: str = "5b8e2d6f4a13"
down_revision: str | Sequence[str] | None = "f3b9c4a1d72e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# The oldest membership wins, in case someone joined two before the trigger existed.
# Review finding (keep API-key launches personal), left as is: whatever a person
# launches, by key or in the app, goes to their organization (ADR-0014).
LAUNCH_ORGANIZATION_SQL = """
CREATE OR REPLACE FUNCTION launch_organization(p_user_id text) RETURNS uuid
LANGUAGE sql STABLE AS $$
SELECT CASE
    WHEN p_user_id IS NULL THEN NULL
    WHEN EXISTS (
        SELECT 1
        FROM users u
        WHERE u.user_id = p_user_id AND u.role IN ('admin', 'dev')
    ) THEN (
        SELECT o.organization_id
        FROM organizations o
        WHERE o.kind = 'internal'::organization_kind
        LIMIT 1
    )
    ELSE COALESCE(
        (
            SELECT o.organization_id
            FROM organization_members m
            JOIN organizations o ON o.organization_id = m.organization_id
            WHERE m.user_id = p_user_id AND o.kind = 'shared'::organization_kind
            ORDER BY m.created_at, o.organization_id
            LIMIT 1
        ),
        (
            SELECT o.organization_id
            FROM organizations o
            WHERE o.kind = 'personal'::organization_kind AND o.created_by = p_user_id
            LIMIT 1
        )
    )
END
$$
""".strip()

# Before this migration: the personal organization, whatever else the account is in.
PERSONAL_LAUNCH_ORGANIZATION_SQL = """
CREATE OR REPLACE FUNCTION launch_organization(p_user_id text) RETURNS uuid
LANGUAGE sql STABLE AS $$
SELECT CASE
    WHEN p_user_id IS NULL THEN NULL
    WHEN EXISTS (
        SELECT 1
        FROM users u
        WHERE u.user_id = p_user_id AND u.role IN ('admin', 'dev')
    ) THEN (
        SELECT o.organization_id
        FROM organizations o
        WHERE o.kind = 'internal'::organization_kind
        LIMIT 1
    )
    ELSE (
        SELECT o.organization_id
        FROM organizations o
        WHERE o.kind = 'personal'::organization_kind AND o.created_by = p_user_id
        LIMIT 1
    )
END
$$
""".strip()

# The lock makes a second join wait, so its check sees what the first one committed.
ONE_SHARED_ORGANIZATION_SQL = """
CREATE FUNCTION one_shared_organization() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM organizations o
        WHERE o.organization_id = NEW.organization_id
            AND o.kind = 'shared'::organization_kind
    ) THEN
        RETURN NEW;
    END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended('org-member:' || NEW.user_id, 0));
    IF EXISTS (
        SELECT 1
        FROM organization_members m
        JOIN organizations o ON o.organization_id = m.organization_id
        WHERE m.user_id = NEW.user_id
            AND m.organization_id <> NEW.organization_id
            AND o.kind = 'shared'::organization_kind
    ) THEN
        RAISE EXCEPTION 'a person can be in only one shared organization'
            USING ERRCODE = 'unique_violation';
    END IF;
    RETURN NEW;
END;
$$
""".strip()

# Review finding (also check updates, and accounts already in several), left as is: no
# code moves a membership, and production had no shared organization on 2026-12-07.
ONE_SHARED_ORGANIZATION_TRIGGER_SQL = """
CREATE TRIGGER trg_organization_members_one_shared
BEFORE INSERT ON organization_members
FOR EACH ROW EXECUTE FUNCTION one_shared_organization()
""".strip()


def upgrade() -> None:
    """File launches under the shared organization and refuse a second one."""
    op.execute(LAUNCH_ORGANIZATION_SQL)
    op.execute(ONE_SHARED_ORGANIZATION_SQL)
    op.execute(ONE_SHARED_ORGANIZATION_TRIGGER_SQL)


def downgrade() -> None:
    """Allow any number again, and file launches under the personal organization."""
    op.execute(
        "DROP TRIGGER trg_organization_members_one_shared ON organization_members"
    )
    op.execute("DROP FUNCTION one_shared_organization()")
    op.execute(PERSONAL_LAUNCH_ORGANIZATION_SQL)
