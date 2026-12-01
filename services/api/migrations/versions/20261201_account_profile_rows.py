"""The owner's profile row for the replica: one account row, written by its own commit.

Revision ID: a7c3f1d9b2e4.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from ge_api.profile_schemas import profile_complete

revision: str = "a7c3f1d9b2e4"
down_revision: str | Sequence[str] | None = "5d81c3f9a2b7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: `profile_complete` as `profile_schemas.py` applies it: both names, no control chars,
#: and a LinkedIn `/in/` link (any host case, optional port, no backslash).
_COMPLETE = """CREATE FUNCTION account_profile_complete(first_name text, last_name text,
    linkedin_url text) RETURNS boolean LANGUAGE sql IMMUTABLE AS $$
    SELECT coalesce(
        btrim(first_name) <> '' AND char_length(first_name) <= 80
        AND btrim(last_name) <> '' AND char_length(last_name) <= 80
        AND first_name ~ '^[^[:cntrl:]]+$' AND last_name ~ '^[^[:cntrl:]]+$'
        AND (linkedin_url IS NULL OR (
            split_part(split_part(linkedin_url, '?', 1), '#', 1)
            ~* '^https://([a-z0-9-]+\.)*linkedin\.com(:[0-9]+)?/in/[^/]+/?$'
            AND linkedin_url ~ '^[^[:cntrl:]]+$'
            AND strpos(linkedin_url, chr(92)) = 0)),
        false)
$$;"""
_SYNC = """CREATE FUNCTION account_profile_row_sync() RETURNS trigger
LANGUAGE plpgsql AS $$ BEGIN
    INSERT INTO account_profile_rows (user_id, first_name, last_name, github_username,
        linkedin_url, website_url, profile_complete, record_gateway_calls)
    VALUES (NEW.user_id, NEW.first_name, NEW.last_name, NEW.github_username,
        NEW.linkedin_url, NEW.website_url,
        account_profile_complete(NEW.first_name, NEW.last_name, NEW.linkedin_url),
        NEW.record_gateway_calls)
    ON CONFLICT (user_id) DO UPDATE SET first_name = EXCLUDED.first_name,
        last_name = EXCLUDED.last_name, github_username = EXCLUDED.github_username,
        linkedin_url = EXCLUDED.linkedin_url, website_url = EXCLUDED.website_url,
        profile_complete = EXCLUDED.profile_complete,
        record_gateway_calls = EXCLUDED.record_gateway_calls;
    RETURN NEW;
END; $$;"""
_TRIGGER = """CREATE TRIGGER account_profile_row_after_write
    AFTER INSERT OR UPDATE OF first_name, last_name, github_username, linkedin_url,
        website_url, record_gateway_calls ON users
    FOR EACH ROW EXECUTE FUNCTION account_profile_row_sync();"""


def upgrade() -> None:
    """Project every account row, then keep it current in each writing transaction."""
    op.create_table(
        "account_profile_rows",
        sa.Column("user_id", sa.Text(), nullable=False),
        sa.Column("first_name", sa.Text(), nullable=True),
        sa.Column("last_name", sa.Text(), nullable=True),
        sa.Column("github_username", sa.Text(), nullable=True),
        sa.Column("linkedin_url", sa.Text(), nullable=True),
        sa.Column("website_url", sa.Text(), nullable=True),
        sa.Column(
            "profile_complete",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
        sa.Column(
            "record_gateway_calls",
            sa.Boolean(),
            nullable=False,
            server_default=sa.true(),
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.user_id"],
            name=op.f("fk_account_profile_rows_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("user_id", name=op.f("pk_account_profile_rows")),
    )
    op.execute(_COMPLETE)
    op.execute(_SYNC)
    op.execute(_TRIGGER)
    connection = op.get_bind()
    rows = connection.execute(
        sa.text(
            "SELECT user_id, first_name, last_name, github_username, linkedin_url,"
            " website_url, record_gateway_calls FROM users"
        )
    ).mappings()
    for row in rows:
        connection.execute(
            sa.text(
                "INSERT INTO account_profile_rows (user_id, first_name, last_name,"
                " github_username, linkedin_url, website_url, profile_complete,"
                " record_gateway_calls) VALUES (:user_id, :first_name, :last_name,"
                " :github_username, :linkedin_url, :website_url, :profile_complete,"
                " :record_gateway_calls)"
            ),
            {
                **row,
                "profile_complete": profile_complete(
                    row["first_name"], row["last_name"], row["linkedin_url"]
                ),
            },
        )


def downgrade() -> None:
    """Drop the projection; `users` keeps every field it was built from."""
    op.execute("DROP TRIGGER account_profile_row_after_write ON users")
    op.execute("DROP FUNCTION account_profile_row_sync()")
    op.drop_table("account_profile_rows")
    op.execute("DROP FUNCTION account_profile_complete(text, text, text)")
