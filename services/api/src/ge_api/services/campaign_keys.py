"""Each campaign's stored key (`campaign_keys`), the rule `visibility.campaign_readable`
answers: the SQL that builds it and the triggers that rewrite it as a write commits."""

from __future__ import annotations

from ge_api.services.key_triggers import trigger_sql
from ge_api.services.task_keys import SIGNED_IN_KEY
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility

#: Each table whose write changes a campaign's key: the campaigns a row `r` names, and
#: the columns an update must change before it names any campaign.
SOURCES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    # Review finding shown invalid (2026-11-30): a counter write does not pay for its
    # transition tables. 3,000 single-row writes, three passes on local Postgres: 0.13,
    # 0.19, 0.33 ms a statement with the update trigger, 0.15, 0.21, 0.29 ms without.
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


def _keys_select(named: str) -> str:
    """The key of each campaign *named* matches that `campaign_readable` serves: the
    signed-in key, since the rule asks nothing about the viewer."""
    curated, listed = TaskVisibility.BENCHMARK.value, TaskVisibility.LISTED.value
    return f"""SELECT c.campaign_id, '{SIGNED_IN_KEY}'
    FROM campaigns c
    WHERE {named}
        AND c.status <> 'starting'
        AND NOT EXISTS (SELECT 1 FROM canonical_dataset_tasks m
            JOIN tasks t ON t.task_id = m.task_id AND t.digest = m.task_digest
            WHERE m.dataset_id = c.dataset_id
                AND NOT (t.visibility = '{curated}' OR (t.visibility = '{listed}'
                    AND t.state = '{ReviewState.ACCEPTED.value}')))
        AND (c.custom_benchmark_id IS NULL OR EXISTS (
            SELECT 1 FROM custom_benchmarks b
            WHERE b.benchmark_id = c.custom_benchmark_id AND b.visibility = 'public'
                AND b.archived_at IS NULL AND b.deletion_started_at IS NULL))"""


def _rows_sql() -> str:
    """The function that builds the named campaigns' keys."""
    return f"""CREATE FUNCTION campaign_key_rows(targets uuid[])
RETURNS TABLE (campaign_id uuid, key text)
LANGUAGE sql STABLE AS $$
    {_keys_select("c.campaign_id = ANY(targets)")}
$$"""


#: Names the campaigns this transaction rewrites at its commit, once each. It takes no
#: lock, so a write to the rule waits on no other writer of it.
_REFRESH = """CREATE FUNCTION refresh_campaign_keys(targets uuid[]) RETURNS void
LANGUAGE sql AS $$
    INSERT INTO campaign_key_pending (txid, campaign_id)
        SELECT DISTINCT txid_current(), named.id FROM unnest(targets) AS named(id)
        ON CONFLICT DO NOTHING
$$"""

#: At commit, rewrites every campaign the transaction named, under each one's advisory
#: lock in id order: its last locks, so it asks for no row lock while it holds one.
_SETTLE = """CREATE FUNCTION settle_campaign_keys() RETURNS trigger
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

#: Deferred, so it fires once the transaction's own statements are done; its first row
#: settles every campaign the transaction named and the rest find none left.
_SETTLE_TRIGGER = """CREATE CONSTRAINT TRIGGER campaign_keys_settle
    AFTER INSERT ON campaign_key_pending DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION settle_campaign_keys()"""


def campaign_key_sql() -> tuple[str, ...]:
    """Every statement that installs the stored keys: the functions, the commit-time
    trigger, then each source table's refresh function and triggers."""
    return (
        _rows_sql(),
        _REFRESH,
        _SETTLE,
        _SETTLE_TRIGGER,
        *(
            statement
            for table, named, columns in SOURCES
            for statement in trigger_sql(
                "campaign_keys", "campaign_id", table, named, columns
            )
        ),
    )
