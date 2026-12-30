"""Wave-1 stored-page flag trigger functions, draining pending campaign keys before
taking any stored-page row lock (STA-1026, ADR-0054)."""

from __future__ import annotations

from ge_api.services.campaign_keys import SETTLE_FOR_TX_FN

#: Preserve the original lock order and the pre-reader flag definitions.
OWNER_PAGE_TABLES: tuple[str, ...] = (
    "analyze_group_stats",
    "analyze_model_stats",
    "analyze_dataset_model_stats",
    "analyze_dataset_stats",
)
STORED_PAGE_TABLES = (
    *OWNER_PAGE_TABLES,
    "analyze_reader_group_stats",
    "analyze_reader_model_stats",
)

_MARKED = (
    "EXISTS (SELECT 1 FROM analyze_board_parts p"
    " WHERE p.board_id = g.board_id AND p.part = '[\"stale\"]')"
)
# Per-task `OFFSET 0` probe avoids queue-first joins under stale stats (9c4e7a2d5f18).
_BY_FAMILY = (
    "EXISTS (SELECT 1 FROM tasks t WHERE t.task_id = ANY(g.task_ids) AND EXISTS"
    " (SELECT 1 FROM score_refresh_queue q WHERE q.task_org = t.org"
    " AND q.task_name = t.name AND q.failed_at {failed} OFFSET 0))"
)
_QUEUED = _BY_FAMILY.format(failed="IS NULL")
_STALE = _BY_FAMILY.format(failed="IS NOT NULL")


def stored_page_flag_sql(
    *, ordered_keys_first: bool = True, readers: bool = True
) -> tuple[str, str]:
    """Return queue and mark flag trigger DDL over all stored-page tables, draining
    campaign keys first when *ordered_keys_first* is True."""
    tables = STORED_PAGE_TABLES if readers else OWNER_PAGE_TABLES
    updating = f"{_QUEUED} OR {_MARKED}"
    # Review note (PR 4073): Tests rule 5 forbids database tests in the unit suite, so
    # automated tests verify DDL parity and SQL invariants without a database; the live
    # concurrent queue/mark vs campaign-key path was verified on migrated PG 18.7
    # (20/20 to 0/20 40P01 deadlocks in the STA-1026 real-schema proof).
    preamble = (
        f" PERFORM {SETTLE_FOR_TX_FN}(txid_current());\n" if ordered_keys_first else ""
    )
    queue = "\n".join(
        f""" UPDATE {table} g SET scores_updating = {updating}, scores_stale = {_STALE}
 WHERE g.task_ids && ARRAY(SELECT task_id FROM tasks WHERE tasks.org = v_org
   AND tasks.name = v_name)
  AND (g.scores_updating, g.scores_stale) IS DISTINCT FROM ({updating}, {_STALE});"""
        for table in tables
    )
    mark = "\n".join(
        f""" UPDATE {table} g SET scores_updating = {updating}
 WHERE g.board_id = v_board AND g.scores_updating IS DISTINCT FROM ({updating});"""
        for table in tables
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


def stored_page_flag_downgrade_sql() -> tuple[str, str]:
    """Return pre-STA-1026 (`9c4e7a2d5f18`) flag functions without keys-first."""
    return stored_page_flag_sql(ordered_keys_first=False, readers=False)
