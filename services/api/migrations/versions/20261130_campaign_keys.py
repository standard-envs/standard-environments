"""Store each campaign's key, rewritten by triggers as the writer's transaction commits.

Revision ID: d2f7a9c4e6b1.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d2f7a9c4e6b1"
down_revision: str | Sequence[str] | None = "a5c9e1f3b7d2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# A frozen copy of `services/campaign_keys.py`, which
# `test_the_database_holds_the_functions_and_triggers_this_module_states` holds equal.
SOURCES = (
    (
        "campaigns",
        "SELECT r.campaign_id",
        ("campaign_id", "status", "dataset_id", "custom_benchmark_id"),
    ),
    (
        "tasks",
        "SELECT c.campaign_id FROM canonical_dataset_tasks m\n"
        "                JOIN campaigns c ON c.dataset_id = m.dataset_id\n"
        "                WHERE m.task_id = r.task_id",
        ("task_id", "digest", "visibility", "state"),
    ),
    (
        "canonical_dataset_tasks",
        "SELECT c.campaign_id FROM campaigns c\n"
        "                WHERE c.dataset_id = r.dataset_id",
        ("dataset_id", "task_id", "task_digest"),
    ),
    (
        "custom_benchmarks",
        "SELECT c.campaign_id FROM campaigns c\n"
        "                WHERE c.custom_benchmark_id = r.benchmark_id",
        ("benchmark_id", "visibility", "archived_at", "deletion_started_at"),
    ),
)
EVENTS = (
    ("INSERT", "NEW TABLE AS campaign_keys_new_rows"),
    ("DELETE", "OLD TABLE AS campaign_keys_old_rows"),
    (
        "UPDATE",
        "OLD TABLE AS campaign_keys_old_rows\n    NEW TABLE AS campaign_keys_new_rows",
    ),
)
KEYS = """SELECT c.campaign_id, 'audience:signed_in'
    FROM campaigns c
    WHERE {named}
        AND c.status <> 'starting'
        AND NOT EXISTS (SELECT 1 FROM canonical_dataset_tasks m
            JOIN tasks t ON t.task_id = m.task_id AND t.digest = m.task_digest
            WHERE m.dataset_id = c.dataset_id
                AND NOT (t.visibility = 'benchmark' OR (t.visibility = 'listed'
                    AND t.state = 'accepted')))
        AND (c.custom_benchmark_id IS NULL OR EXISTS (
            SELECT 1 FROM custom_benchmarks b
            WHERE b.benchmark_id = c.custom_benchmark_id AND b.visibility = 'public'
                AND b.archived_at IS NULL AND b.deletion_started_at IS NULL))"""
ROWS = f"""CREATE FUNCTION campaign_key_rows(targets uuid[])
RETURNS TABLE (campaign_id uuid, key text)
LANGUAGE sql STABLE AS $$
    {KEYS.format(named="c.campaign_id = ANY(targets)")}
$$"""
REFRESH = """CREATE FUNCTION refresh_campaign_keys(targets uuid[]) RETURNS void
LANGUAGE sql AS $$
    INSERT INTO campaign_key_pending (txid, campaign_id)
        SELECT DISTINCT txid_current(), named.id FROM unnest(targets) AS named(id)
        ON CONFLICT DO NOTHING
$$"""
SETTLE = """CREATE FUNCTION settle_campaign_keys() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    targets uuid[];
BEGIN
    WITH taken AS (
        DELETE FROM campaign_key_pending WHERE txid = NEW.txid RETURNING campaign_id)
    SELECT array_agg(campaign_id) INTO targets FROM taken;
    IF targets IS NULL THEN
        RETURN NULL;
    END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended('campaign_keys:' || held.id, 0))
        FROM (SELECT id FROM unnest(targets) AS named(id) ORDER BY id) held;
    DELETE FROM campaign_keys k WHERE k.campaign_id = ANY(targets) AND NOT EXISTS (
        SELECT 1 FROM campaign_key_rows(targets) w
        WHERE w.campaign_id = k.campaign_id AND w.key = k.key);
    INSERT INTO campaign_keys (campaign_id, key)
        SELECT w.campaign_id, w.key FROM campaign_key_rows(targets) w
        ON CONFLICT DO NOTHING;
    RETURN NULL;
END;
$$"""
SETTLE_TRIGGER = """CREATE CONSTRAINT TRIGGER campaign_keys_settle
    AFTER INSERT ON campaign_key_pending DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION settle_campaign_keys()"""
# Every campaign's key in one statement, which
# `test_the_backfill_writes_the_rows_the_triggers_kept` runs over stored campaigns.
BACKFILL = (
    f"INSERT INTO campaign_keys (campaign_id, key)\n    {KEYS.format(named='true')}"
)


def _refresh(rows: str, named: str) -> str:
    """Refresh every campaign *rows* name."""
    return f"""PERFORM refresh_campaign_keys(ARRAY(
            SELECT DISTINCT named.campaign_id FROM {rows} r
            CROSS JOIN LATERAL ({named}) AS named(campaign_id)))"""


def _function(table: str, named: str, columns: tuple[str, ...]) -> str:
    """The table's refresh function: an update names campaigns from each row whose
    *columns* changed."""
    listed = ", ".join(columns)
    moved = f"""(
                (SELECT {listed} FROM campaign_keys_old_rows
                    EXCEPT SELECT {listed} FROM campaign_keys_new_rows)
                UNION ALL
                (SELECT {listed} FROM campaign_keys_new_rows
                    EXCEPT SELECT {listed} FROM campaign_keys_old_rows)
            )"""
    return f"""CREATE FUNCTION campaign_keys_{table}() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        {_refresh("campaign_keys_new_rows", named)};
    ELSIF TG_OP = 'DELETE' THEN
        {_refresh("campaign_keys_old_rows", named)};
    ELSE
        {_refresh(moved, named)};
    END IF;
    RETURN NULL;
END;
$$"""


def upgrade() -> None:
    """Create the two tables, install the triggers, then write every campaign's key:
    a `CREATE TRIGGER` holds writers off its table until this commits."""
    # No foreign key to `campaigns`: its check would lock the campaign's row behind
    # a rewrite's advisory lock, and the `campaigns` delete trigger drops its keys.
    op.create_table(
        "campaign_keys",
        sa.Column("campaign_id", sa.Uuid(), primary_key=True),
        sa.Column("key", sa.Text(), primary_key=True),
    )
    # The campaigns a transaction rewrites at its commit; no row outlives one.
    op.create_table(
        "campaign_key_pending",
        sa.Column("txid", sa.BigInteger(), primary_key=True, autoincrement=False),
        sa.Column("campaign_id", sa.Uuid(), primary_key=True),
    )
    op.execute(ROWS)
    op.execute(REFRESH)
    op.execute(SETTLE)
    op.execute(SETTLE_TRIGGER)
    for table, named, columns in SOURCES:
        op.execute(_function(table, named, columns))
        for event, rows in EVENTS:
            op.execute(
                f"CREATE TRIGGER campaign_keys_{event.lower()} AFTER {event}"
                f" ON {table}\n"
                f"    REFERENCING {rows}\n"
                f"    FOR EACH STATEMENT EXECUTE FUNCTION campaign_keys_{table}()"
            )
    # After the triggers, so no write lands between this read and the first refresh.
    op.execute(BACKFILL)


def downgrade() -> None:
    """Drop the triggers, the functions and the two tables."""
    for table, _named, _columns in reversed(SOURCES):
        for event, _rows in EVENTS:
            op.execute(f"DROP TRIGGER campaign_keys_{event.lower()} ON {table}")
        op.execute(f"DROP FUNCTION campaign_keys_{table}()")
    op.execute("DROP TRIGGER campaign_keys_settle ON campaign_key_pending")
    op.execute("DROP FUNCTION settle_campaign_keys()")
    op.execute("DROP FUNCTION refresh_campaign_keys(uuid[])")
    op.execute("DROP FUNCTION campaign_key_rows(uuid[])")
    op.drop_table("campaign_key_pending")
    op.drop_table("campaign_keys")
