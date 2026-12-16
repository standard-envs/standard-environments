"""Store the pinned name and title that GET /tasks searches outside the index."""

from alembic import op

revision = "3df9c1a670b2"
down_revision = "c4e8a91b2d70"
branch_labels = None
depends_on = None


def search_text(row: str) -> str:
    """Lower the same two fields as the canonical member trigger."""
    return f"search_lower_v1(concat_ws(' ', {row}name, {row}title))"


# Review #4093: the 1 MiB normalization benchmark is synthetic. Code rule 12
# requires a dated incident for a title cap. Keep the complete name and title
# searchable with the same pinned rule as canonical members (STA-938-C).
_TRIGGER = f"""
CREATE OR REPLACE FUNCTION task_search_text() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    NEW.search_text := {search_text("NEW.")};
    RETURN NEW;
END;
$$;
CREATE OR REPLACE TRIGGER task_search_text
    BEFORE INSERT OR UPDATE OF name, title, search_text ON tasks
    FOR EACH ROW EXECUTE FUNCTION task_search_text();
"""

# Capture IDs so moving a task between organizations cannot skip it. Assigning
# NULL fires the trigger, which fills the value from the locked row.
_BACKFILL = f"""
DO $$
DECLARE task_ids uuid[];
BEGIN
    FOR task_ids IN
        SELECT array_agg(task_id) FROM tasks
        GROUP BY org, (created_at AT TIME ZONE 'UTC')::date
    LOOP
        UPDATE tasks SET search_text = NULL
        WHERE task_id = ANY(task_ids)
            AND search_text IS DISTINCT FROM {search_text("")};
        COMMIT;
    END LOOP;
END
$$
"""


def upgrade() -> None:
    """Commit replayable DDL first, then fill one organization's day per transaction."""
    # bounded: nullable column without a default, no table rewrite
    op.execute("ALTER TABLE tasks ADD COLUMN IF NOT EXISTS search_text text")
    # bounded: replace the function and trigger on replay after a partial backfill
    op.execute(_TRIGGER)
    with op.get_context().autocommit_block():
        # bounded: only differing tasks from one organization and creation day
        op.execute(_BACKFILL)
    # bounded: planner statistics for the new search predicate
    op.execute("ANALYZE tasks (search_text)")


def downgrade() -> None:
    """Remove the derived field and its writer."""
    op.execute("DROP TRIGGER task_search_text ON tasks")
    op.execute("DROP FUNCTION task_search_text()")
    op.execute("ALTER TABLE tasks DROP COLUMN search_text")
