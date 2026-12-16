"""Order wave-1 campaign-key settlement before stored-page flag row locks (STA-1026).

Revision ID: c4f8a1d7e2b9.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "c4f8a1d7e2b9"
down_revision: str | Sequence[str] | None = "cbb7dcfb00ba"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Frozen copy of `services/campaign_keys.py` and `services/stored_page_flags.py`, held
# equal by `test_the_installed_functions_and_triggers_are_the_ones_this_module_states`.
_SETTLE_FOR_TX_FN = "settle_campaign_keys_for_tx"
_STORED_PAGE_TABLES: tuple[str, ...] = (
    "analyze_group_stats",
    "analyze_model_stats",
    "analyze_dataset_model_stats",
    "analyze_dataset_stats",
)
_MARKED = (
    "EXISTS (SELECT 1 FROM analyze_board_parts p"
    " WHERE p.board_id = g.board_id AND p.part = '[\"stale\"]')"
)
_BY_FAMILY = (
    "EXISTS (SELECT 1 FROM tasks t WHERE t.task_id = ANY(g.task_ids) AND EXISTS"
    " (SELECT 1 FROM score_refresh_queue q WHERE q.task_org = t.org"
    " AND q.task_name = t.name AND q.failed_at {failed} OFFSET 0))"
)
_QUEUED = _BY_FAMILY.format(failed="IS NULL")
_STALE = _BY_FAMILY.format(failed="IS NOT NULL")


def _settle_body(txid_expr: str) -> str:
    """Shared campaign-key settlement body for *txid_expr*."""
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


_SETTLE_FOR_TX = f"""CREATE OR REPLACE FUNCTION {_SETTLE_FOR_TX_FN}(p_txid bigint)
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

_SETTLE = f"""CREATE OR REPLACE FUNCTION settle_campaign_keys() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    PERFORM {_SETTLE_FOR_TX_FN}(NEW.txid);
    RETURN NULL;
END;
$$"""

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


def _flag_functions(*, ordered_keys_first: bool) -> tuple[str, str]:
    """Build `refresh_stored_page_flags` and `refresh_stored_page_mark_flag` DDL."""
    updating = f"{_QUEUED} OR {_MARKED}"
    preamble = (
        f" PERFORM {_SETTLE_FOR_TX_FN}(txid_current());\n" if ordered_keys_first else ""
    )
    queue = "\n".join(
        f""" UPDATE {table} g SET scores_updating = {updating}, scores_stale = {_STALE}
 WHERE g.task_ids && ARRAY(SELECT task_id FROM tasks WHERE tasks.org = v_org
   AND tasks.name = v_name)
  AND (g.scores_updating, g.scores_stale) IS DISTINCT FROM ({updating}, {_STALE});"""
        for table in _STORED_PAGE_TABLES
    )
    mark = "\n".join(
        f""" UPDATE {table} g SET scores_updating = {updating}
 WHERE g.board_id = v_board AND g.scores_updating IS DISTINCT FROM ({updating});"""
        for table in _STORED_PAGE_TABLES
    )
    return (
        f"""CREATE OR REPLACE FUNCTION refresh_stored_page_flags() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE v_org text; v_name text;
BEGIN
{preamble} IF TG_OP = 'DELETE' THEN v_org := OLD.task_org; v_name := OLD.task_name;
 ELSE v_org := NEW.task_org; v_name := NEW.task_name; END IF;
{queue}
 RETURN NULL;
END $$;""",
        f"""CREATE OR REPLACE FUNCTION refresh_stored_page_mark_flag() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE v_board uuid;
BEGIN
{preamble} IF TG_OP = 'DELETE' THEN v_board := OLD.board_id;
 ELSE v_board := NEW.board_id; END IF;
{mark}
 RETURN NULL;
END $$;""",
    )


def upgrade() -> None:
    """Install `settle_campaign_keys_for_tx` and invoke it before flag updates."""
    # No lock_timeout of its own: env.py's `bound_lock_waits` sets a 2 s one on every
    # migration transaction, and CREATE OR REPLACE FUNCTION takes no table lock.
    statements = (_SETTLE_FOR_TX, _SETTLE, *_flag_functions(ordered_keys_first=True))
    for statement in statements:
        op.execute(statement)  # bounded: static DDL replacing wave-1 functions


def downgrade() -> None:
    """Restore prior flag and settle functions before dropping the txid helper."""
    for statement in (
        *_flag_functions(ordered_keys_first=False),
        _SETTLE_LEGACY,
        f"DROP FUNCTION {_SETTLE_FOR_TX_FN}(bigint)",
    ):
        op.execute(statement)  # bounded: static DDL restoring wave-1 functions
