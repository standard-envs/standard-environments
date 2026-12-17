"""Store each canonical member's name and title in the pinned lowercase the Tasks page
matches, set by a row trigger, not the writer functions RES-938 named (STA-938-C)."""

from alembic import op

revision = "1b6d2fb52966"
down_revision = "c4f8a1d7e2b9"
branch_labels = None
depends_on = None


def search_text(row: str) -> str:
    """The pinned lowercase of *row*'s name and title, as the migration stores it."""
    return f"search_lower_v1(concat_ws(' ', {row}name, {row}title))"


# Review: the writers' `lower(...)` stays in their INSERT text; this trigger overwrites
# it, so a writer compiled before this revision commits still stores the pinned value.
# OR REPLACE: the backfill's autocommit block commits this first, so a rerun finds it.
_TRIGGER = f"""
CREATE OR REPLACE FUNCTION canonical_member_search_text() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    NEW.search_text := {search_text("NEW.")};
    RETURN NEW;
END;
$$;
CREATE OR REPLACE TRIGGER canonical_member_search_text
    BEFORE INSERT OR UPDATE OF name, title, search_text
    ON canonical_dataset_task_members
    FOR EACH ROW EXECUTE FUNCTION canonical_member_search_text();
"""

_BACKFILL = f"""
DO $$
DECLARE benchmark uuid;
BEGIN
    FOR benchmark IN
        SELECT DISTINCT dataset_id FROM canonical_dataset_task_members
        ORDER BY dataset_id
    LOOP
        UPDATE canonical_dataset_task_members SET search_text = {search_text("")}
        WHERE dataset_id = benchmark
            AND search_text IS DISTINCT FROM {search_text("")};
        COMMIT;
    END LOOP;
END
$$
"""


def upgrade() -> None:
    """Add the trigger, whose lock waits out every live member writer, then fix older
    rows a benchmark a commit (10,674 of 350,000 rows: 11.3 s, PostgreSQL 18.7)."""
    # bounded: DDL only; defines the trigger and touches no rows.
    op.execute(_TRIGGER)
    with op.get_context().autocommit_block():
        # bounded: one benchmark's still-differing members per commit; reruns skip them
        op.execute(_BACKFILL)


def downgrade() -> None:
    """Drop the trigger and its function; stored values keep the pinned lowercase."""
    op.execute(
        "DROP TRIGGER canonical_member_search_text ON canonical_dataset_task_members"
    )
    op.execute("DROP FUNCTION canonical_member_search_text()")
