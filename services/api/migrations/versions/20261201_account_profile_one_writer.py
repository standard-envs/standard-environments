"""The profile projection has one writer: the API, not a database trigger.

Revision ID: c4e9a1b7d2f8.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "c4e9a1b7d2f8"
down_revision: str | Sequence[str] | None = "a7c3f1d9b2e4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: The trigger this migration retires, kept for a rollback.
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
    """Drop the trigger and its rules; `write_account_profile` owns the row now."""
    op.execute("DROP TRIGGER account_profile_row_after_write ON users")
    op.execute("DROP FUNCTION account_profile_row_sync()")
    op.execute("DROP FUNCTION account_profile_complete(text, text, text)")


def downgrade() -> None:
    """Restore the trigger and its rules for a rollback."""
    op.execute(_COMPLETE)
    op.execute(_SYNC)
    op.execute(_TRIGGER)
