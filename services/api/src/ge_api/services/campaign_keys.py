"""Each campaign's stored key (`campaign_keys`), the rule `visibility.campaign_readable`
answers: the SQL that builds it and the triggers that rewrite it as a write commits."""

from __future__ import annotations

from ge_api.services.key_triggers import trigger_sql
from ge_api.services.task_keys import SIGNED_IN_KEY
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility

#: What a queued id is: a campaign to rewrite, or a row a campaign's rule reads.
CAMPAIGN, SOURCE = "campaign_keys", "campaign_sources"
#: Each table whose write changes a campaign's key: what the id it queues is, the id a
#: row `r` queues, and the columns an update must change before it queues one.
SOURCES: tuple[tuple[str, str, str, tuple[str, ...]], ...] = (
    # Review finding shown invalid (2026-11-30): a counter write does not pay for its
    # transition tables. 3,000 single-row writes, three passes on local Postgres: 0.13,
    # 0.19, 0.33 ms a statement with the update trigger, 0.15, 0.21, 0.29 ms without.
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


def _queue_sql(kind: str) -> str:
    """The function a table's triggers call: it queues the ids for this transaction's
    commit, once each, and takes no lock, so a write to the rule waits on no other."""
    return f"""CREATE FUNCTION refresh_{kind}(targets uuid[]) RETURNS void
LANGUAGE sql AS $$
    INSERT INTO campaign_key_pending (txid, source, id)
        SELECT DISTINCT txid_current(), {str(kind == SOURCE).lower()}, named.id
            FROM unnest(targets) AS named(id)
        ON CONFLICT DO NOTHING
$$"""


#: Name of the txid-scoped campaign-key settlement helper called in wave 1.
SETTLE_FOR_TX_FN = "settle_campaign_keys_for_tx"


def _settle_body(txid_expr: str) -> str:
    """Drain `campaign_key_pending` for *txid_expr* in sorted lock order."""
    return f"""    WITH taken AS (
        DELETE FROM campaign_key_pending WHERE txid = {txid_expr} RETURNING id, source)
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
        ON CONFLICT DO NOTHING;"""


# Review finding shown invalid (2026-12-01): no retry here and no ordered row locks in
# task writers. A write that takes two members out of id order can meet a campaign's
# share lock in a cycle; PostgreSQL ends one of the two with an error and its rollback
# leaves no key stale. Ordering task writers is a rule each new one would have to keep.
#: Drains all pending campaign-key ids for `p_txid` before any stored-page flag lock.
_SETTLE_FOR_TX = f"""CREATE OR REPLACE FUNCTION {SETTLE_FOR_TX_FN}(p_txid bigint)
RETURNS void
LANGUAGE plpgsql AS $$
DECLARE
    named uuid[];
    moved uuid[];
    targets uuid[];
BEGIN
    IF NOT EXISTS (SELECT 1 FROM campaign_key_pending p
            WHERE p.txid = p_txid) THEN
        RETURN;
    END IF;
{_settle_body("p_txid")}
END;
$$"""

#: Trigger wrapper delegating to `settle_campaign_keys_for_tx(NEW.txid)` at commit.
_SETTLE = f"""CREATE OR REPLACE FUNCTION settle_campaign_keys() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    PERFORM {SETTLE_FOR_TX_FN}(NEW.txid);
    RETURN NULL;
END;
$$"""

#: Pre-STA-1026 self-contained trigger function restored by downgrade.
_SETTLE_LEGACY = f"""CREATE OR REPLACE FUNCTION settle_campaign_keys() RETURNS trigger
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
{_settle_body("NEW.txid")}
    RETURN NULL;
END;
$$"""

#: Deferred, so it fires once the transaction's own statements are done; its first row
#: settles every id the transaction queued and the rest find none left.
_SETTLE_TRIGGER = """CREATE CONSTRAINT TRIGGER campaign_keys_settle
    AFTER INSERT ON campaign_key_pending DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION settle_campaign_keys()"""


def settle_functions_sql() -> tuple[str, str]:
    """The wave-1 txid helper and delegating trigger function for campaign keys."""
    return (_SETTLE_FOR_TX, _SETTLE)


def settle_downgrade_sql() -> tuple[str, str]:
    """Downgrade DDL restoring self-contained `settle_campaign_keys` before dropping
    the txid helper."""
    return (_SETTLE_LEGACY, f"DROP FUNCTION {SETTLE_FOR_TX_FN}(bigint)")


def campaign_key_sql(*, include_wave1_helper: bool = True) -> tuple[str, ...]:
    """Every statement that installs the stored keys: the functions, the commit-time
    trigger, then each source table's refresh function and triggers."""
    settle = settle_functions_sql() if include_wave1_helper else (_SETTLE,)
    return (
        _rows_sql(),
        _queue_sql(CAMPAIGN),
        _queue_sql(SOURCE),
        *settle,
        _SETTLE_TRIGGER,
        *(
            statement
            for kind, table, named, columns in SOURCES
            for statement in trigger_sql(kind, "id", table, named, columns)
        ),
    )
