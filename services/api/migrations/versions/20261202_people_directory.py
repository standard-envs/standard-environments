"""Publish the owner's People directory and grant `audience:owner` (c7d4e1a9b2f6).

Chains on 3c7f1a9d5e24. If #3200 merges first, rechain onto e6a3f9d12c84.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c7d4e1a9b2f6"
down_revision: str | Sequence[str] | None = "3c7f1a9d5e24"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Frozen body of `user_permission_keys` from `services/user_permissions.py`.
_KEYS = """CREATE OR REPLACE FUNCTION user_permission_keys(target text) RETURNS text[]
LANGUAGE sql STABLE AS $$
    SELECT CASE WHEN NOT u.is_active OR EXISTS (
            SELECT 1 FROM identities i JOIN identity_deletions d
                ON d.provider = i.provider AND d.subject = i.subject
            WHERE i.user_id = u.user_id
        ) THEN ARRAY[]::text[]
        ELSE
            CASE u.role
            WHEN 'contributor' THEN ARRAY['audience:public', 'audience:signed_in']
            WHEN 'lab' THEN ARRAY['audience:public', 'audience:signed_in']
            WHEN 'dev' THEN ARRAY['audience:public', 'audience:signed_in', 'audience:evidence']
            WHEN 'admin' THEN ARRAY['audience:public', 'audience:signed_in', 'audience:evidence', 'audience:owner']
            END
            || ('user:' || u.user_id)
            || CASE WHEN u.role IN ('admin', 'dev') THEN ARRAY[]::text[] ELSE
                ARRAY['bench:open'] ||
                ARRAY(SELECT 'bench_owner:' || b.benchmark_id FROM custom_benchmarks b
                    WHERE b.owner_id = u.user_id ORDER BY 1)
                || ARRAY(SELECT 'bench:' || held.benchmark_id FROM (
                    SELECT b.benchmark_id FROM custom_benchmarks b
                    WHERE b.owner_id = u.user_id
                    UNION SELECT s.benchmark_id FROM custom_benchmark_shares s
                    WHERE s.user_id = u.user_id) held ORDER BY 1)
            END
        END
    FROM users u WHERE u.user_id = target
$$"""  # noqa: E501

# What this revision replaces, for the downgrade.
_PREVIOUS_KEYS = _KEYS.replace(", 'audience:owner'", "")

_ROW_SYNC = """CREATE FUNCTION people_directory_row_sync() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO people_directory_rows (
        user_id, display_name, email, github_username, linkedin_url, website_url,
        role, is_active, created_at, has_identity, owner_key)
    VALUES (
        NEW.user_id, NEW.display_name, NEW.email, NEW.github_username,
        NEW.linkedin_url, NEW.website_url, NEW.role::text, NEW.is_active,
        NEW.created_at,
        EXISTS (SELECT 1 FROM identities i WHERE i.user_id = NEW.user_id),
        'audience:owner')
    ON CONFLICT (user_id) DO UPDATE SET
        display_name = EXCLUDED.display_name, email = EXCLUDED.email,
        github_username = EXCLUDED.github_username,
        linkedin_url = EXCLUDED.linkedin_url, website_url = EXCLUDED.website_url,
        role = EXCLUDED.role, is_active = EXCLUDED.is_active,
        created_at = EXCLUDED.created_at, has_identity = EXCLUDED.has_identity,
        owner_key = EXCLUDED.owner_key;
    RETURN NEW;
END;
$$"""

_ROW_TRIGGER = """CREATE TRIGGER people_directory_row_after_write
    AFTER INSERT OR UPDATE OF display_name, email, github_username, linkedin_url,
        website_url, role, is_active, created_at ON users
    FOR EACH ROW EXECUTE FUNCTION people_directory_row_sync()"""

_IDENTITY_SYNC = """CREATE FUNCTION people_directory_identity_sync() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    -- Review note (2026-12-02): this COALESCE does not abort. PostgreSQL 18.6
    -- ran INSERT, UPDATE and DELETE: NEW is null on DELETE and OLD is null
    -- on INSERT, so COALESCE reads the row that exists.
    account text := COALESCE(NEW.user_id, OLD.user_id);
BEGIN
    UPDATE people_directory_rows SET has_identity = EXISTS (
        SELECT 1 FROM identities i WHERE i.user_id = account)
        WHERE user_id = account;
    IF TG_OP = 'UPDATE' AND OLD.user_id IS DISTINCT FROM NEW.user_id THEN
        UPDATE people_directory_rows SET has_identity = EXISTS (
            SELECT 1 FROM identities i WHERE i.user_id = OLD.user_id)
            WHERE user_id = OLD.user_id;
    END IF;
    RETURN NULL;
END;
$$"""

_IDENTITY_TRIGGER = """CREATE TRIGGER people_directory_identity_after_write
    AFTER INSERT OR DELETE OR UPDATE OF user_id ON identities
    FOR EACH ROW EXECUTE FUNCTION people_directory_identity_sync()"""

# The settings default of `identity_sync_interval_seconds`. The next sync overwrites it.
_INTERVAL = 300


def upgrade() -> None:
    """Project accounts, then grant the owner key and refresh stored lists."""
    op.create_table(
        "people_directory_rows",
        sa.Column("user_id", sa.Text(), nullable=False),
        sa.Column("display_name", sa.Text(), nullable=True),
        sa.Column("email", sa.Text(), nullable=True),
        sa.Column("github_username", sa.Text(), nullable=True),
        sa.Column("linkedin_url", sa.Text(), nullable=True),
        sa.Column("website_url", sa.Text(), nullable=True),
        sa.Column("role", sa.Text(), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("has_identity", sa.Boolean(), nullable=False),
        sa.Column("owner_key", sa.Text(), nullable=False),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.user_id"],
            name=op.f("fk_people_directory_rows_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("user_id", name=op.f("pk_people_directory_rows")),
    )
    op.create_table(
        "people_invitations",
        sa.Column("invitation_id", sa.Text(), nullable=False),
        sa.Column("email", sa.Text(), nullable=False),
        sa.Column("state", sa.Text(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("owner_key", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("invitation_id", name=op.f("pk_people_invitations")),
    )
    op.create_table(
        "people_directory_state",
        sa.Column("state_id", sa.Text(), nullable=False),
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("interval_seconds", sa.Integer(), nullable=False),
        sa.Column("configured", sa.Boolean(), nullable=False),
        sa.Column("invitations_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("invitation_epoch", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("owner_key", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("state_id", name=op.f("pk_people_directory_state")),
    )
    op.execute(_ROW_SYNC)
    op.execute(_ROW_TRIGGER)
    op.execute(_IDENTITY_SYNC)
    op.execute(_IDENTITY_TRIGGER)
    op.execute(
        sa.text(
            "INSERT INTO people_directory_rows ("
            " user_id, display_name, email, github_username, linkedin_url,"
            " website_url, role, is_active, created_at, has_identity, owner_key)"
            " SELECT u.user_id, u.display_name, u.email, u.github_username,"
            " u.linkedin_url, u.website_url, u.role::text, u.is_active, u.created_at,"
            " EXISTS (SELECT 1 FROM identities i WHERE i.user_id = u.user_id),"
            " 'audience:owner' FROM users u"
        )
    )
    op.execute(
        sa.text(
            "INSERT INTO people_directory_state ("
            " state_id, checked_at, interval_seconds, configured, invitations_at,"
            " invitation_epoch, owner_key)"
            " SELECT 'directory', c.checked_at, :interval, true, NULL, 0, 'audience:owner'"
            " FROM identity_event_cursors c ORDER BY c.checked_at DESC LIMIT 1"
        ).bindparams(interval=_INTERVAL)
    )
    op.execute(_KEYS)
    op.execute("SELECT refresh_user_permissions(ARRAY(SELECT user_id FROM users))")


def downgrade() -> None:
    """Drop the projection and restore the permission function it replaced."""
    op.execute("DROP TRIGGER people_directory_identity_after_write ON identities")
    op.execute("DROP TRIGGER people_directory_row_after_write ON users")
    op.execute("DROP FUNCTION people_directory_identity_sync()")
    op.execute("DROP FUNCTION people_directory_row_sync()")
    op.drop_table("people_directory_state")
    op.drop_table("people_invitations")
    op.drop_table("people_directory_rows")
    op.execute(_PREVIOUS_KEYS)
    op.execute("SELECT refresh_user_permissions(ARRAY(SELECT user_id FROM users))")
