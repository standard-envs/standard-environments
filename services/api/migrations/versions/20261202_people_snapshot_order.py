"""Order People snapshots and stop a user-row write from clearing has_identity.

Chains on c4e8a1d6f2b9. The snapshot counters stay off the replica.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e8c1a4d73b20"
down_revision: str | Sequence[str] | None = "c4e8a1d6f2b9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ROW_SYNC = """CREATE OR REPLACE FUNCTION people_directory_row_sync() RETURNS trigger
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
        created_at = EXCLUDED.created_at, owner_key = EXCLUDED.owner_key;
    RETURN NEW;
END;
$$"""

_PREVIOUS_ROW_SYNC = """CREATE OR REPLACE FUNCTION people_directory_row_sync()
RETURNS trigger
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


def upgrade() -> None:
    """Issue snapshot tokens and leave `has_identity` to the identity trigger.

    A seeded check time comes from the one cursor, and a cleared
    has_identity is repaired.
    """
    op.add_column(
        "people_directory_state",
        sa.Column("snapshot_issued", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "people_directory_state",
        sa.Column("snapshot_stored", sa.Integer(), nullable=False, server_default="0"),
    )
    op.execute(_ROW_SYNC)
    # A second provider cursor is a rotation; its time is not this sync.
    # An older non-null time is kept, so the newer old time would stick.
    op.execute(
        "UPDATE people_directory_state AS state SET checked_at = cursor.checked_at "
        "FROM (SELECT max(checked_at) AS checked_at FROM identity_event_cursors "
        "HAVING count(*) = 1) AS cursor "
        "WHERE state.state_id = 'directory' AND state.checked_at IS NULL "
        "AND cursor.checked_at IS NOT NULL"
    )
    # The repair's snapshot must start after in-flight identity triggers commit.
    # A later user-row write does not correct has_identity.
    op.execute("LOCK TABLE people_directory_rows IN SHARE ROW EXCLUSIVE MODE")
    op.execute(
        "UPDATE people_directory_rows AS row SET has_identity = "
        "EXISTS (SELECT 1 FROM identities AS i WHERE i.user_id = row.user_id)"
    )


def downgrade() -> None:
    """Restore the user-row trigger and drop the snapshot tokens.

    An unchecked directory stays unconfigured; its old flag was not kept.
    """
    op.execute(_PREVIOUS_ROW_SYNC)
    op.drop_column("people_directory_state", "snapshot_stored")
    op.drop_column("people_directory_state", "snapshot_issued")
