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

# A frozen copy of `services/campaign_keys.py`, held equal to it by
# `test_the_installed_functions_and_triggers_are_the_ones_this_module_states`.
CAMPAIGN, SOURCE = "campaign_keys", "campaign_sources"
SOURCES = (
    (
        CAMPAIGN,
        "campaigns",
        "SELECT r.campaign_id",
        ("campaign_id", "status", "dataset_id", "custom_benchmark_id"),
    ),
    (SOURCE, "tasks", "SELECT r.task_id", ("task_id", "digest", "visibility", "state")),
    (
        SOURCE,
        "canonical_dataset_tasks",
        "SELECT r.dataset_id",
        ("dataset_id", "task_id", "task_digest"),
    ),
    (
        SOURCE,
        "custom_benchmarks",
        "SELECT r.benchmark_id",
        ("benchmark_id", "visibility", "archived_at", "deletion_started_at"),
    ),
)
EVENTS = (
    ("INSERT", "NEW TABLE AS {kind}_new_rows"),
    ("DELETE", "OLD TABLE AS {kind}_old_rows"),
    ("UPDATE", "OLD TABLE AS {kind}_old_rows\n    NEW TABLE AS {kind}_new_rows"),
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
QUEUE = """CREATE FUNCTION refresh_{kind}(targets uuid[]) RETURNS void
LANGUAGE sql AS $$
    INSERT INTO campaign_key_pending (txid, source, id)
        SELECT DISTINCT txid_current(), {source}, named.id
            FROM unnest(targets) AS named(id)
        ON CONFLICT DO NOTHING
$$"""
# Review finding shown invalid (2026-12-01): no retry here and no ordered row locks in
# task writers. A write that takes two members out of id order can meet a campaign's
# share lock in a cycle; PostgreSQL ends one of the two with an error and its rollback
# leaves no key stale. Ordering task writers is a rule each new one would have to keep.
SETTLE = """CREATE FUNCTION settle_campaign_keys() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    named uuid[];
    moved uuid[];
    targets uuid[];
BEGIN
    IF NOT EXISTS (SELECT 1 FROM campaign_key_pending p
            WHERE p.txid = NEW.txid AND p.source = NEW.source AND p.id = NEW.id) THEN
        RETURN NULL;
    END IF;
    WITH taken AS (
        DELETE FROM campaign_key_pending WHERE txid = NEW.txid RETURNING id, source)
    SELECT array_agg(id) FILTER (WHERE NOT source), array_agg(id) FILTER (WHERE source)
        INTO named, moved FROM taken;
    PERFORM 1 FROM tasks t WHERE t.task_id IN (
            SELECT m.task_id FROM campaigns c
                JOIN canonical_dataset_tasks m ON m.dataset_id = c.dataset_id
                WHERE c.campaign_id = ANY(named) OR c.dataset_id = ANY(moved))
        ORDER BY t.task_id FOR SHARE;
    SELECT array_agg(reached.id) INTO moved FROM (
        SELECT p.dataset_id AS id FROM canonical_dataset_publications p
            WHERE p.dataset_id = ANY(moved)
        UNION SELECT m.dataset_id FROM canonical_dataset_tasks m
            WHERE m.task_id = ANY(moved)
        UNION SELECT b.benchmark_id FROM custom_benchmarks b
            WHERE b.benchmark_id = ANY(moved)) reached;
    PERFORM pg_advisory_xact_lock(hashtextextended('campaign_keys:' || held.id, 0))
        FROM (SELECT unnest(moved) AS id
            UNION SELECT COALESCE(c.dataset_id, c.custom_benchmark_id) FROM campaigns c
                WHERE c.campaign_id = ANY(named)
            ORDER BY id) held;
    SELECT array_agg(reached.id ORDER BY reached.id) INTO targets FROM (
        SELECT unnest(named) AS id
        UNION SELECT c.campaign_id FROM campaigns c
            WHERE c.dataset_id = ANY(moved) OR c.custom_benchmark_id = ANY(moved)
        ) reached;
    PERFORM pg_advisory_xact_lock(hashtextextended('campaign_keys:' || held.id, 0))
        FROM unnest(targets) AS held(id);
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


def _refresh(kind: str, rows: str, named: str) -> str:
    """Queue every id *rows* name."""
    return f"""PERFORM refresh_{kind}(ARRAY(
            SELECT DISTINCT named.id FROM {rows} r
            CROSS JOIN LATERAL ({named}) AS named(id)))"""


def _function(kind: str, table: str, named: str, columns: tuple[str, ...]) -> str:
    """The table's refresh function: an update queues an id from each row whose
    *columns* changed."""
    listed = ", ".join(columns)
    moved = f"""(
                (SELECT {listed} FROM {kind}_old_rows
                    EXCEPT SELECT {listed} FROM {kind}_new_rows)
                UNION ALL
                (SELECT {listed} FROM {kind}_new_rows
                    EXCEPT SELECT {listed} FROM {kind}_old_rows)
            )"""
    return f"""CREATE FUNCTION {kind}_{table}() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        {_refresh(kind, f"{kind}_new_rows", named)};
    ELSIF TG_OP = 'DELETE' THEN
        {_refresh(kind, f"{kind}_old_rows", named)};
    ELSE
        {_refresh(kind, moved, named)};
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
    # The ids a transaction queues for the rewrite at its commit; no row outlives one.
    op.create_table(
        "campaign_key_pending",
        sa.Column("txid", sa.BigInteger(), primary_key=True, autoincrement=False),
        sa.Column("source", sa.Boolean(), primary_key=True),
        sa.Column("id", sa.Uuid(), primary_key=True),
    )
    op.execute(ROWS)
    op.execute(QUEUE.format(kind=CAMPAIGN, source="false"))
    op.execute(QUEUE.format(kind=SOURCE, source="true"))
    op.execute(SETTLE)
    op.execute(SETTLE_TRIGGER)
    for kind, table, named, columns in SOURCES:
        op.execute(_function(kind, table, named, columns))
        for event, rows in EVENTS:
            op.execute(
                f"CREATE TRIGGER {kind}_{event.lower()} AFTER {event}"
                f" ON {table}\n"
                f"    REFERENCING {rows.format(kind=kind)}\n"
                f"    FOR EACH STATEMENT EXECUTE FUNCTION {kind}_{table}()"
            )
    # After the triggers, so no write lands between this read and the first refresh.
    op.execute(BACKFILL)


def downgrade() -> None:
    """Drop the triggers, the functions and the two tables."""
    for kind, table, _named, _columns in reversed(SOURCES):
        for event, _rows in EVENTS:
            op.execute(f"DROP TRIGGER {kind}_{event.lower()} ON {table}")
        op.execute(f"DROP FUNCTION {kind}_{table}()")
    op.execute("DROP TRIGGER campaign_keys_settle ON campaign_key_pending")
    op.execute("DROP FUNCTION settle_campaign_keys()")
    op.execute(f"DROP FUNCTION refresh_{SOURCE}(uuid[])")
    op.execute(f"DROP FUNCTION refresh_{CAMPAIGN}(uuid[])")
    op.execute("DROP FUNCTION campaign_key_rows(uuid[])")
    op.drop_table("campaign_key_pending")
    op.drop_table("campaign_keys")
