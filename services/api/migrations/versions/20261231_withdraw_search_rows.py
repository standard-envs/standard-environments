"""Remove packed search rows when a pinned task loses its signed-in readers."""

from alembic import op

revision = "4d2c9b7ea615"
down_revision = "7b1d5e0c93af"
branch_labels = None
depends_on = None

# The lock and delete order match `zero_search_build._write_benchmark`. Each delete is a
# later statement than the lock, so it reads the rows a build committed meanwhile.
_NARROW = """CREATE FUNCTION benchmark_search_withdraw_narrow() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE dataset_ids uuid[];
BEGIN
    IF NOT EXISTS (SELECT 1 FROM withdrawn WHERE key = 'audience:signed_in') THEN
        RETURN NULL;
    END IF;
    dataset_ids := ARRAY(
        SELECT DISTINCT c.dataset_id FROM withdrawn w
        JOIN canonical_dataset_tasks c ON c.task_id = w.task_id
        WHERE w.key = 'audience:signed_in'
        ORDER BY c.dataset_id);
    PERFORM pg_advisory_xact_lock(hashtextextended('zero-search:' || id, 0))
        FROM unnest(dataset_ids) AS id;
    DELETE FROM benchmark_search_words WHERE dataset_id = ANY(dataset_ids);
    DELETE FROM benchmark_search_facets WHERE dataset_id = ANY(dataset_ids);
    DELETE FROM benchmark_search_digests WHERE dataset_id = ANY(dataset_ids);
    PERFORM mark_benchmark_search_stale(dataset_ids);
    RETURN NULL;
END;
$$"""
_TRIGGER = """CREATE TRIGGER benchmark_search_withdraw_narrow AFTER DELETE ON task_keys
    REFERENCING OLD TABLE AS withdrawn
    FOR EACH STATEMENT EXECUTE FUNCTION benchmark_search_withdraw_narrow()"""


def upgrade() -> None:
    """Withdraw packed rows in the commit that takes a pinned task from its readers."""
    op.execute(_NARROW)
    op.execute(_TRIGGER)


def downgrade() -> None:
    """Drop the trigger before the function it calls."""
    op.execute("DROP TRIGGER benchmark_search_withdraw_narrow ON task_keys")
    op.execute("DROP FUNCTION benchmark_search_withdraw_narrow()")
