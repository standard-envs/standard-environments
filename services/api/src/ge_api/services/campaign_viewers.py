"""Commit-time `campaign_viewers` trigger registry, rolling bridge, and pass-4 settle.
Maintains sparse participant rows in ADR-0054 pass 4 with sorted pair advisory locks."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from ge_api.db.tables import Campaign, CampaignTask, RunGroup, User

#: 2-arg advisory lock namespace (`objsubid = 2`), disjoint from 1525–1527 and 1-arg.
VIEWER_LOCK_CLASS = 1528
#: Terminal ADR-0054 commit pass for `campaign_viewers` settlement.
VIEWER_PASS_STAGE = 4

_OLD_ROWS = "cv_old_rows"
_NEW_ROWS = "cv_new_rows"

TriggerEvent = Literal["INSERT", "UPDATE", "DELETE"]


@dataclass(frozen=True, slots=True)
class ViewerSource:
    """One table whose changes capture `(campaign_id, user_id)` pairs for pass 4."""

    table: str
    function_name: str
    trigger_prefix: str
    events: tuple[TriggerEvent, ...]
    campaign_column: str | None
    user_column: str
    key_columns: tuple[str, ...]
    where_clause: str | None
    prune_stored_by: str | None = None


#: Single registry of participant sources and pre-repair delete prunes.
VIEWER_SOURCES: tuple[ViewerSource, ...] = (
    ViewerSource(
        table=Campaign.__tablename__,
        function_name=f"campaign_viewer_capture_{Campaign.__tablename__}",
        trigger_prefix=f"cv_{Campaign.__tablename__}",
        events=("INSERT", "UPDATE", "DELETE"),
        campaign_column="campaign_id",
        user_column="started_by",
        key_columns=("campaign_id", "started_by"),
        where_clause=None,
        prune_stored_by="campaign_id",
    ),
    ViewerSource(
        table=RunGroup.__tablename__,
        function_name=f"campaign_viewer_capture_{RunGroup.__tablename__}",
        trigger_prefix=f"cv_{RunGroup.__tablename__}",
        events=("INSERT", "UPDATE", "DELETE"),
        campaign_column="campaign_id",
        user_column="submitted_by",
        key_columns=("group_id", "campaign_id", "submitted_by"),
        where_clause="campaign_id IS NOT NULL",
    ),
    ViewerSource(
        table=CampaignTask.__tablename__,
        function_name=f"campaign_viewer_capture_{CampaignTask.__tablename__}",
        trigger_prefix=f"cv_{CampaignTask.__tablename__}",
        events=("INSERT", "UPDATE", "DELETE"),
        campaign_column="campaign_id",
        user_column="contributor_user_id",
        key_columns=("campaign_id", "task_id", "contributor_user_id"),
        where_clause="contributor_user_id IS NOT NULL",
    ),
    ViewerSource(
        table=User.__tablename__,
        function_name=f"campaign_viewer_capture_{User.__tablename__}",
        trigger_prefix=f"cv_{User.__tablename__}",
        events=("DELETE",),
        campaign_column=None,
        user_column="user_id",
        key_columns=(),
        where_clause=None,
        prune_stored_by="user_id",
    ),
)


def _enqueue_cte(pairs_sql: str, *, extra_cte: str = "") -> str:
    """Insert distinct pairs into `campaign_viewer_pending` and a pass-1 marker."""
    return (
        f"WITH {extra_cte}pairs(campaign_id, user_id) AS ({pairs_sql}), "
        "queued AS ("
        "INSERT INTO campaign_viewer_pending (txid, campaign_id, user_id) "
        "SELECT pg_current_xact_id(), campaign_id, user_id FROM pairs "
        "ON CONFLICT DO NOTHING RETURNING campaign_id"
        ") "
        "INSERT INTO campaign_viewer_markers (txid, stage) "
        "SELECT pg_current_xact_id(), 1 WHERE EXISTS (SELECT 1 FROM queued) "
        "ON CONFLICT DO NOTHING;"
    )


def _delete_pairs_sql(source: ViewerSource) -> str:
    """Build the `DELETE` pair query, unioning stored rows to prune extras."""
    where = f" WHERE {source.where_clause}" if source.where_clause else ""
    arms: list[str] = []
    if source.campaign_column is not None:
        arms.append(
            f"SELECT {source.campaign_column}, {source.user_column}"
            f" FROM {_OLD_ROWS}{where}"
        )
    if source.prune_stored_by is not None:
        col = source.prune_stored_by
        arms.append(
            "SELECT cv.campaign_id, cv.user_id FROM campaign_viewers cv "
            f"JOIN {_OLD_ROWS} o ON o.{col} = cv.{col}"
        )
    if len(arms) == 1:
        return arms[0].replace("SELECT ", "SELECT DISTINCT ", 1)
    return " UNION ".join(arms)


def _source_function_sql(source: ViewerSource) -> str:
    """Build the PL/pgSQL statement trigger function for one `VIEWER_SOURCES` entry."""
    where = f" WHERE {source.where_clause}" if source.where_clause else ""
    branches: list[str] = []

    if "INSERT" in source.events:
        assert source.campaign_column is not None
        insert_pairs = (
            f"SELECT DISTINCT {source.campaign_column}, {source.user_column}"
            f" FROM {_NEW_ROWS}{where}"
        )
        branches.append(
            f"    IF TG_OP = 'INSERT' THEN\n"
            f"        IF NOT EXISTS (SELECT 1 FROM {_NEW_ROWS}) THEN\n"
            "            RETURN NULL;\n"
            "        END IF;\n"
            f"        {_enqueue_cte(insert_pairs)}"
        )

    if "DELETE" in source.events:
        kw = "ELSIF" if branches else "IF"
        delete_pairs = _delete_pairs_sql(source)
        branches.append(
            f"    {kw} TG_OP = 'DELETE' THEN\n"
            f"        IF NOT EXISTS (SELECT 1 FROM {_OLD_ROWS}) THEN\n"
            "            RETURN NULL;\n"
            "        END IF;\n"
            f"        {_enqueue_cte(delete_pairs)}"
        )

    if "UPDATE" in source.events:
        assert source.campaign_column is not None
        cols = ", ".join(source.key_columns)
        changed = (
            f"changed AS ("
            f"(SELECT {cols} FROM {_OLD_ROWS}{where}"
            f" EXCEPT SELECT {cols} FROM {_NEW_ROWS}{where})"
            f" UNION ALL "
            f"(SELECT {cols} FROM {_NEW_ROWS}{where}"
            f" EXCEPT SELECT {cols} FROM {_OLD_ROWS}{where})"
            "), "
        )
        update_pairs = (
            f"SELECT DISTINCT {source.campaign_column}, {source.user_column}"
            " FROM changed"
        )
        branches.append(
            "    ELSE\n"
            f"        IF NOT EXISTS (SELECT 1 FROM {_NEW_ROWS}) THEN\n"
            "            RETURN NULL;\n"
            "        END IF;\n"
            f"        {_enqueue_cte(update_pairs, extra_cte=changed)}"
        )

    body = "\n".join(branches) + "\n    END IF;"
    return (
        f"CREATE OR REPLACE FUNCTION {source.function_name}() RETURNS trigger\n"
        "LANGUAGE plpgsql AS $$\n"
        "BEGIN\n"
        f"{body}\n"
        "    RETURN NULL;\n"
        "END;\n"
        "$$"
    )


def _source_trigger_sql(source: ViewerSource, event: TriggerEvent) -> str:
    """Build one `AFTER <event>` statement trigger with transition tables."""
    if event == "INSERT":
        referencing = f"NEW TABLE AS {_NEW_ROWS}"
    elif event == "DELETE":
        referencing = f"OLD TABLE AS {_OLD_ROWS}"
    else:
        referencing = f"OLD TABLE AS {_OLD_ROWS} NEW TABLE AS {_NEW_ROWS}"
    return (
        f"CREATE TRIGGER {source.trigger_prefix}_{event.lower()}"
        f" AFTER {event} ON {source.table}\n"
        f"    REFERENCING {referencing}\n"
        f"    FOR EACH STATEMENT EXECUTE FUNCTION {source.function_name}()"
    )


#: Rolling-version bridge redirecting top-level inserts to pass-4 settlement.
BRIDGE_FN = (
    "CREATE OR REPLACE FUNCTION campaign_viewer_bridge_insert() RETURNS trigger\n"
    "LANGUAGE plpgsql AS $$\n"
    "BEGIN\n"
    "    INSERT INTO campaign_viewer_pending (txid, campaign_id, user_id)\n"
    "    VALUES (pg_current_xact_id(), NEW.campaign_id, NEW.user_id)\n"
    "    ON CONFLICT DO NOTHING;\n"
    "    INSERT INTO campaign_viewer_markers (txid, stage)\n"
    "    VALUES (pg_current_xact_id(), 1)\n"
    "    ON CONFLICT DO NOTHING;\n"
    "    RETURN NULL;\n"
    "END;\n"
    "$$"
)

BRIDGE_TRIGGER = (
    "CREATE TRIGGER cv_campaign_viewers_legacy_bridge\n"
    "    BEFORE INSERT ON campaign_viewers\n"
    "    FOR EACH ROW\n"
    "    WHEN (pg_trigger_depth() = 0)\n"
    "    EXECUTE FUNCTION campaign_viewer_bridge_insert()"
)

DESIRED_VIEWERS_CTE = (
    "    desired AS (\n"
    "        SELECT\n"
    "            c.campaign_id,\n"
    "            t.user_id,\n"
    "            left(\n"
    "                encode(\n"
    "                    sha256(convert_to(\n"
    "                        c.campaign_id::text || ':' || t.user_id, 'UTF8'\n"
    "                    )),\n"
    "                    'hex'\n"
    "                ),\n"
    "                16\n"
    "            ) AS contributor_ref,\n"
    "            COALESCE((\n"
    "                SELECT jsonb_agg(g.group_id::text ORDER BY g.group_id)\n"
    "                FROM run_groups g\n"
    "                WHERE g.campaign_id = c.campaign_id\n"
    "                  AND g.submitted_by = t.user_id\n"
    "            ), '[]'::jsonb) AS group_ids,\n"
    "            (t.user_id = c.started_by) AS is_starter\n"
    "        FROM targets t\n"
    "        JOIN campaigns c ON c.campaign_id = t.campaign_id\n"
    "        WHERE t.user_id = c.started_by\n"
    "           OR EXISTS (\n"
    "               SELECT 1 FROM run_groups g\n"
    "               WHERE g.campaign_id = c.campaign_id\n"
    "                 AND g.submitted_by = t.user_id\n"
    "           )\n"
    "           OR EXISTS (\n"
    "               SELECT 1 FROM campaign_tasks ct\n"
    "               WHERE ct.campaign_id = c.campaign_id\n"
    "                 AND ct.contributor_user_id = t.user_id\n"
    "           )\n"
    "    ),\n"
)

#: Terminal ADR-0054 pass-4 hopper and sorted-lock READ COMMITTED recompute.
SETTLE_CAMPAIGN_VIEWERS_FN = (
    "CREATE OR REPLACE FUNCTION settle_campaign_viewers() RETURNS trigger\n"
    "LANGUAGE plpgsql AS $$\n"
    "DECLARE\n"
    "    v_campaigns uuid[];\n"
    "    v_users text[];\n"
    "BEGIN\n"
    "    DELETE FROM campaign_viewer_markers\n"
    "    WHERE txid = NEW.txid AND stage = NEW.stage;\n"
    "    IF NOT FOUND THEN\n"
    "        RETURN NULL;\n"
    "    END IF;\n"
    f"    IF NEW.stage < {VIEWER_PASS_STAGE} THEN\n"
    "        INSERT INTO campaign_viewer_markers (txid, stage)\n"
    "        VALUES (NEW.txid, NEW.stage + 1)\n"
    "        ON CONFLICT DO NOTHING;\n"
    "        RETURN NULL;\n"
    "    END IF;\n"
    "    WITH drained AS (\n"
    "        DELETE FROM campaign_viewer_pending\n"
    "        WHERE txid = NEW.txid\n"
    "        RETURNING campaign_id, user_id\n"
    "    )\n"
    "    SELECT array_agg(campaign_id ORDER BY campaign_id, user_id),\n"
    "           array_agg(user_id ORDER BY campaign_id, user_id)\n"
    "    INTO v_campaigns, v_users\n"
    "    FROM drained;\n"
    "    IF v_campaigns IS NULL THEN\n"
    "        RETURN NULL;\n"
    "    END IF;\n"
    f"    PERFORM pg_advisory_xact_lock({VIEWER_LOCK_CLASS}, ordered.lock_key)\n"
    "    FROM (\n"
    "        SELECT DISTINCT hashtext(\n"
    "            p.campaign_id::text || ':' || p.user_id\n"
    "        ) AS lock_key\n"
    "        FROM unnest(v_campaigns, v_users) AS p(campaign_id, user_id)\n"
    "        ORDER BY lock_key\n"
    "        OFFSET 0\n"
    "    ) ordered;\n"
    "    WITH targets(campaign_id, user_id) AS (\n"
    "        SELECT DISTINCT p.campaign_id, p.user_id\n"
    "        FROM unnest(v_campaigns, v_users) AS p(campaign_id, user_id)\n"
    "    ),\n" + DESIRED_VIEWERS_CTE + "    upserted AS (\n"
    "        INSERT INTO campaign_viewers (\n"
    "            campaign_id, user_id, contributor_ref, group_ids, is_starter\n"
    "        )\n"
    "        SELECT campaign_id, user_id, contributor_ref, group_ids, is_starter\n"
    "        FROM desired\n"
    "        ORDER BY campaign_id, user_id\n"
    "        ON CONFLICT (campaign_id, user_id) DO UPDATE\n"
    "        SET contributor_ref = EXCLUDED.contributor_ref,\n"
    "            group_ids = EXCLUDED.group_ids,\n"
    "            is_starter = EXCLUDED.is_starter\n"
    "        WHERE (\n"
    "            campaign_viewers.contributor_ref,\n"
    "            campaign_viewers.group_ids,\n"
    "            campaign_viewers.is_starter\n"
    "        ) IS DISTINCT FROM (\n"
    "            EXCLUDED.contributor_ref,\n"
    "            EXCLUDED.group_ids,\n"
    "            EXCLUDED.is_starter\n"
    "        )\n"
    "    )\n"
    "    DELETE FROM campaign_viewers cv\n"
    "    USING targets t\n"
    "    WHERE cv.campaign_id = t.campaign_id\n"
    "      AND cv.user_id = t.user_id\n"
    "      AND NOT EXISTS (\n"
    "          SELECT 1 FROM desired d\n"
    "          WHERE d.campaign_id = t.campaign_id\n"
    "            AND d.user_id = t.user_id\n"
    "      );\n"
    "    RETURN NULL;\n"
    "END;\n"
    "$$"
)

SETTLE_TRIGGER = (
    "CREATE CONSTRAINT TRIGGER campaign_viewer_marker_step\n"
    "    AFTER INSERT ON campaign_viewer_markers\n"
    "    DEFERRABLE INITIALLY DEFERRED\n"
    "    FOR EACH ROW EXECUTE FUNCTION settle_campaign_viewers()"
)


def campaign_viewers_sql() -> tuple[str, ...]:
    """Every DDL statement installing the pass-4 settle trigger, legacy bridge, and
    source capture triggers for `campaign_viewers`."""
    statements: list[str] = [
        SETTLE_CAMPAIGN_VIEWERS_FN,
        "ALTER FUNCTION settle_campaign_viewers() SET jit = off",
        SETTLE_TRIGGER,
        BRIDGE_FN,
        "ALTER FUNCTION campaign_viewer_bridge_insert() SET jit = off",
        BRIDGE_TRIGGER,
    ]
    for source in VIEWER_SOURCES:
        statements.append(_source_function_sql(source))
        statements.append(f"ALTER FUNCTION {source.function_name}() SET jit = off")
        for event in source.events:
            statements.append(_source_trigger_sql(source, event))
    return tuple(statements)


def campaign_viewers_downgrade_sql() -> tuple[str, ...]:
    """Every DDL statement dropping all triggers and functions added by
    `campaign_viewers_sql` in reverse order."""
    statements: list[str] = []
    for source in reversed(VIEWER_SOURCES):
        for event in reversed(source.events):
            statements.append(
                f"DROP TRIGGER IF EXISTS {source.trigger_prefix}_{event.lower()}"
                f" ON {source.table}"
            )
        statements.append(f"DROP FUNCTION IF EXISTS {source.function_name}()")
    statements.extend(
        (
            "DROP TRIGGER IF EXISTS cv_campaign_viewers_legacy_bridge"
            " ON campaign_viewers",
            "DROP FUNCTION IF EXISTS campaign_viewer_bridge_insert()",
            "DROP TRIGGER IF EXISTS campaign_viewer_marker_step"
            " ON campaign_viewer_markers",
            "DROP FUNCTION IF EXISTS settle_campaign_viewers()",
        )
    )
    return tuple(statements)
