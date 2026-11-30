"""Each campaign's stored key (`campaign_keys`), the rule `visibility.campaign_readable`
answers: the SQL that builds it and the triggers that rewrite it in a write's commit."""

from __future__ import annotations

from ge_api.services.key_triggers import trigger_sql
from ge_api.services.task_keys import SIGNED_IN_KEY
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility

#: Each table whose write changes a campaign's key: the campaigns a row `r` names, and
#: the columns an update must change before it names any campaign.
SOURCES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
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


#: Rewrites the named campaigns' keys under each one's advisory lock, taken in id order:
#: a refresh waits out another writer of the campaign's rule, then reads what it wrote.
_REFRESH = """CREATE FUNCTION refresh_campaign_keys(targets uuid[]) RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
    IF cardinality(targets) = 0 THEN
        RETURN;
    END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended('campaign_keys:' || held.id, 0))
        FROM (SELECT DISTINCT id FROM unnest(targets) AS named(id) ORDER BY id) held;
    DELETE FROM campaign_keys k WHERE k.campaign_id = ANY(targets) AND NOT EXISTS (
        SELECT 1 FROM campaign_key_rows(targets) w
        WHERE w.campaign_id = k.campaign_id AND w.key = k.key);
    INSERT INTO campaign_keys (campaign_id, key)
        SELECT w.campaign_id, w.key FROM campaign_key_rows(targets) w
        ON CONFLICT DO NOTHING;
END;
$$"""


def campaign_key_sql() -> tuple[str, ...]:
    """Every statement that installs the stored keys: the two functions, then each
    source table's refresh function and triggers."""
    return (
        _rows_sql(),
        _REFRESH,
        *(
            statement
            for table, named, columns in SOURCES
            for statement in trigger_sql(
                "campaign_keys", "campaign_id", table, named, columns
            )
        ),
    )
