"""Drop an account's own page and board keys in the statement that narrows its list.

Revision ID: a5c9e1f3b7d2.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "a5c9e1f3b7d2"
down_revision: str | Sequence[str] | None = "c4a7e2d9b136"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: A list that lost a key drops the account's own page and board keys at once, skipping
#: a row another write holds; its ask's pass, under the key lock, restores what holds.
# The trigger cannot wait for the key lock under its caller's row locks, so a commit
# that narrows a list and leaves it its `user:` key takes that lock before it writes.
DROP = """CREATE OR REPLACE FUNCTION ask_analyze_page_keys_account() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NOT (NEW.permissions @> OLD.permissions) THEN
        WITH own AS (
            SELECT board_id, page_id, key FROM analyze_page_keys
            WHERE key = 'user:' || NEW.user_id FOR UPDATE SKIP LOCKED)
        DELETE FROM analyze_page_keys d USING own o
            WHERE d.board_id = o.board_id AND d.page_id = o.page_id AND d.key = o.key;
        WITH own AS (
            SELECT board_id, key FROM analyze_board_keys
            WHERE key = 'user:' || NEW.user_id FOR UPDATE SKIP LOCKED)
        DELETE FROM analyze_board_keys d USING own o
            WHERE d.board_id = o.board_id AND d.key = o.key;
    END IF;
    INSERT INTO analyze_page_key_asks (user_id) VALUES (NEW.user_id);
    RETURN NULL;
END;
$$"""
#: The function as revision `f4b8d2e6a371` created it: the ask alone.
ASK = """CREATE OR REPLACE FUNCTION ask_analyze_page_keys_account() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO analyze_page_key_asks (user_id) VALUES (NEW.user_id);
    RETURN NULL;
END;
$$"""


def upgrade() -> None:
    """Make the account trigger's function drop before it asks."""
    # Review findings shown invalid (2026-11-30). The drop takes keys that still hold:
    # a trigger cannot ask the page rule, and a kept key was the fail-open case. No
    # index leads with `key`: at 200,000 rows a table the two lookups take 25 ms
    # and lock only their matches, and production holds 56 page key rows.
    op.execute(DROP)


def downgrade() -> None:
    """Restore the function that only asks."""
    op.execute(ASK)
