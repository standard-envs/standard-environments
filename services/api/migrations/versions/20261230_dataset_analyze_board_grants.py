"""Add dataset Analyze board triggers and pass-five discovery
(STA-1034-G4, ADR-0125)."""

from __future__ import annotations

from pathlib import Path
from runpy import run_path

from alembic import op

revision = "1034d4a7c8b2"
down_revision = "1034b6d2a8c3"
branch_labels = None
depends_on = None

_TRANSITIONS = {
    "INSERT": "NEW TABLE AS inserted",
    "DELETE": "OLD TABLE AS removed",
    "UPDATE": "OLD TABLE AS removed NEW TABLE AS inserted",
}

#: Three dataset stored-board tables whose writes record rebuilds.
_DATASET_REBUILDS = {
    "analyze_dataset_stats": (
        "board_id, dataset_id, group_id, partition_id, computed_at, "
        "trial_ids, run_group_ids, task_ids",
        "board_id, md5(dataset_id::text || '/' || group_id::text)::uuid",
    ),
    "analyze_dataset_judge_stats": (
        "board_id, dataset_id, computed_at, trial_ids, run_group_ids",
        "board_id, md5('judge/' || dataset_id::text)::uuid",
    ),
    "analyze_dataset_model_stats": (
        "board_id, dataset_id, settings_id, computed_at, "
        "trial_ids, run_group_ids, task_ids",
        "board_id",
    ),
}

#: Hide-on-change captures expanded for dataset group/setup ownership (before -> after).
_UPDATED_HIDES = {
    "leaderboard_groups": (
        (
            "custom_benchmark_id, group_id, definition",
            "custom_benchmark_id",
        ),
        (
            "custom_benchmark_id, dataset_id, group_id, kind, created_by, "
            "system_key, definition",
            "custom_benchmark_id, "
            "CASE WHEN dataset_id IS NOT NULL "
            "THEN md5(dataset_id::text || '/' || group_id::text)::uuid END, "
            "CASE WHEN dataset_id IS NOT NULL AND kind = 'public' "
            "THEN md5('dataset_auto/' || dataset_id::text)::uuid END",
        ),
    ),
    "leaderboard_model_settings": (
        ("id, custom_benchmark_id, kind", "id"),
        ("id, custom_benchmark_id, dataset_id, kind, created_by", "id"),
    ),
}


def _changed(columns: str) -> dict[str, str]:
    """Each event's rows whose *columns* changed, old and new."""
    old = f"SELECT {columns} FROM removed "
    new = f"SELECT {columns} FROM inserted "
    both = f"({old} EXCEPT ALL {new}) UNION ALL ({new} EXCEPT ALL {old})"
    return {"INSERT": new, "DELETE": old, "UPDATE": both}


def _simple_capture(table: str, columns: str, ids: str, withdraw: str = "true") -> str:
    """Create or replace a uniform capture function for *table*."""
    rows = _changed(columns)

    def queue(source: str) -> str:
        """Record affected ids with *withdraw*."""
        return f"""
        INSERT INTO public_analyze_pending (txid, source_id, withdraw)
        SELECT DISTINCT txid_current(), changed.id, {withdraw} FROM ({source}) delta
        CROSS JOIN LATERAL unnest(ARRAY[{ids}]) changed(id)
        WHERE changed.id IS NOT NULL ON CONFLICT DO NOTHING;"""

    return f"""CREATE OR REPLACE FUNCTION pa_{table}() RETURNS trigger
LANGUAGE plpgsql SET jit = off AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN {queue(rows["INSERT"])}
    ELSIF TG_OP = 'DELETE' THEN {queue(rows["DELETE"])}
    ELSE {queue(rows["UPDATE"])}
    END IF;
    IF FOUND THEN
        INSERT INTO public_analyze_markers VALUES (txid_current(), 1)
        ON CONFLICT DO NOTHING;
    END IF;
    RETURN NULL;
END $$"""


def _rebuild_capture(table: str, columns: str, ids: str) -> str:
    """Record a dataset stored board's write into `public_analyze_rebuilds`."""
    rows = _changed(columns)

    def queue(source: str) -> str:
        """Insert affected ids into the lock-free rebuild queue."""
        return f"""
        INSERT INTO public_analyze_rebuilds (txid, source_id)
        SELECT DISTINCT txid_current(), changed.id FROM ({source}) delta
        CROSS JOIN LATERAL unnest(ARRAY[{ids}]) changed(id)
        WHERE changed.id IS NOT NULL ON CONFLICT DO NOTHING;
        IF FOUND THEN
            INSERT INTO public_analyze_markers VALUES (txid_current(), 1)
            ON CONFLICT DO NOTHING;
        END IF;"""

    return f"""CREATE OR REPLACE FUNCTION pa_{table}() RETURNS trigger
LANGUAGE plpgsql SET jit = off AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN {queue(rows["INSERT"])}
    ELSIF TG_OP = 'DELETE' THEN {queue(rows["DELETE"])}
    ELSE {queue(rows["UPDATE"])}
    END IF;
    RETURN NULL;
END $$"""


def _publications_after() -> str:
    """Ask on dataset publication insert/update and withdraw on delete."""
    rows = _changed("dataset_id, name")

    def queue(source: str, bit: str) -> str:
        """Record affected dataset ids with *bit*."""
        return f"""
        INSERT INTO public_analyze_pending (txid, source_id, withdraw)
        SELECT DISTINCT txid_current(), changed.id, {bit} FROM ({source}) delta
        CROSS JOIN LATERAL unnest(ARRAY[dataset_id]) changed(id)
        WHERE changed.id IS NOT NULL ON CONFLICT DO NOTHING;
        IF FOUND THEN
            INSERT INTO public_analyze_markers VALUES (txid_current(), 1)
            ON CONFLICT DO NOTHING;
        END IF;"""

    return f"""CREATE OR REPLACE FUNCTION pa_canonical_dataset_publications()
RETURNS trigger LANGUAGE plpgsql SET jit = off AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN {queue(rows["INSERT"], "false")}
    ELSIF TG_OP = 'DELETE' THEN {queue(rows["DELETE"], "true")}
    ELSE {queue(rows["UPDATE"], "false")}
    END IF;
    RETURN NULL;
END $$"""


def _dataset_tasks_after() -> str:
    """Keep task_id as ask-only and withdraw dataset automatic groups on delete."""
    rows = _changed("dataset_id, task_id")
    auto_id = "md5('dataset_auto/' || dataset_id::text)::uuid"

    def queue(source: str, auto_bit: str) -> str:
        """Emit task_id with withdraw=false and dataset_auto with *auto_bit*."""
        return f"""
        INSERT INTO public_analyze_pending (txid, source_id, withdraw)
        SELECT DISTINCT txid_current(), changed.id, false FROM ({source}) delta
        CROSS JOIN LATERAL unnest(ARRAY[task_id]) changed(id)
        WHERE changed.id IS NOT NULL ON CONFLICT DO NOTHING;
        IF FOUND THEN
            INSERT INTO public_analyze_markers VALUES (txid_current(), 1)
            ON CONFLICT DO NOTHING;
        END IF;
        INSERT INTO public_analyze_pending (txid, source_id, withdraw)
        SELECT DISTINCT txid_current(), changed.id, {auto_bit} FROM ({source}) delta
        CROSS JOIN LATERAL unnest(ARRAY[{auto_id}]) changed(id)
        WHERE changed.id IS NOT NULL ON CONFLICT DO NOTHING;
        IF FOUND THEN
            INSERT INTO public_analyze_markers VALUES (txid_current(), 1)
            ON CONFLICT DO NOTHING;
        END IF;"""

    return f"""CREATE OR REPLACE FUNCTION pa_canonical_dataset_tasks() RETURNS trigger
LANGUAGE plpgsql SET jit = off AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN {queue(rows["INSERT"], "false")}
    ELSIF TG_OP = 'DELETE' THEN {queue(rows["DELETE"], "true")}
    ELSE {queue(rows["UPDATE"], "false")}
    END IF;
    RETURN NULL;
END $$"""


#: Revision 1034b6d2a8c3's `settle_public_analyze()` (`org_member:%` archive checks).
_PREVIOUS = run_path(str(Path(__file__).with_name("20261230_shared_analyze_grants.py")))
_SETTLE_BEFORE: str = _PREVIOUS["_SETTLE_AFTER"]

_DATASET_DISCOVERY = """        UNION ALL
        SELECT d.board_id, false, false, false FROM analyze_dataset_stats d
        JOIN canonical_dataset_publications dp USING (dataset_id)
        WHERE d.board_id = ANY(changed) OR d.dataset_id = ANY(changed)
        UNION ALL
        SELECT dm.board_id, false, false, false FROM analyze_dataset_model_stats dm
        JOIN canonical_dataset_publications dp USING (dataset_id)
        WHERE dm.board_id = ANY(changed)
           OR dm.dataset_id = ANY(changed)
           OR dm.settings_id = ANY(changed)
    ), targets AS ("""

#: Pass five with indexed dataset discovery on top of G3 (`1034b6d2a8c3`).
_SETTLE_AFTER = _SETTLE_BEFORE.replace("    ), targets AS (", _DATASET_DISCOVERY, 1)

#: Bounded idempotent seed for existing dataset boards lacking authorized outcomes.
_SEED_DATASET_ASKS = """
INSERT INTO public_analyze_asks (board_id)
SELECT m.board_id FROM (
    SELECT board_id, dataset_id FROM analyze_dataset_stats
    UNION ALL SELECT board_id, dataset_id FROM analyze_dataset_model_stats
) m
JOIN canonical_dataset_publications dp USING (dataset_id)
WHERE NOT EXISTS (
    SELECT 1 FROM analyze_board_grants g WHERE g.board_id = m.board_id
)
AND NOT EXISTS (
    SELECT 1 FROM analyze_board_states s WHERE s.board_id = m.board_id
)
ON CONFLICT DO NOTHING
"""


def upgrade() -> None:
    """Install dataset board triggers, extend pass-five discovery, and seed asks."""
    # bounded: sets session-local lock_timeout matching MIGRATION_LOCK_TIMEOUT_SECONDS.
    op.execute("SET LOCAL lock_timeout = '2s'")
    # bounded: function replacement locks no existing table.
    op.execute(_SETTLE_AFTER)
    for table, (_, after) in _UPDATED_HIDES.items():
        # bounded: one function body.
        op.execute(_simple_capture(table, *after))
    # bounded: one function body.
    op.execute(_publications_after())
    # bounded: one function body.
    op.execute(_dataset_tasks_after())
    for table, (columns, ids) in _DATASET_REBUILDS.items():
        # bounded: one function body.
        op.execute(_rebuild_capture(table, columns, ids))
        # bounded: DDL creating one statement trigger on the dataset board table.
        op.execute(
            f"CREATE TRIGGER pa_truncate_{table} AFTER TRUNCATE ON {table} "
            "FOR EACH STATEMENT EXECUTE FUNCTION pa_truncate()"
        )
        for event, transition in _TRANSITIONS.items():
            # bounded: DDL creating one statement trigger on the dataset board table.
            op.execute(
                f"CREATE TRIGGER pa_{event.lower()}_{table} "
                f"AFTER {event} ON {table} REFERENCING {transition} "
                f"FOR EACH STATEMENT EXECUTE FUNCTION pa_{table}()"
            )
    # bounded: inserts at most one ask per existing published dataset board lacking
    # grant/state rows; `ON CONFLICT DO NOTHING` makes reruns idempotent.
    op.execute(_SEED_DATASET_ASKS)


def downgrade() -> None:
    """Drop dataset board triggers and restore G3 (`1034b6d2a8c3`) pass-five bodies."""
    # bounded: sets session-local lock_timeout matching MIGRATION_LOCK_TIMEOUT_SECONDS.
    op.execute("SET LOCAL lock_timeout = '2s'")
    for table in _DATASET_REBUILDS:
        for event in (*_TRANSITIONS, "TRUNCATE"):
            # bounded: DDL dropping one named trigger installed by this revision.
            op.execute(f"DROP TRIGGER pa_{event.lower()}_{table} ON {table}")
        # bounded: DDL dropping one function installed by this revision.
        op.execute(f"DROP FUNCTION pa_{table}()")
    for table, (before, _) in _UPDATED_HIDES.items():
        # bounded: restores exact prior function body.
        op.execute(_simple_capture(table, *before))
    # bounded: restores exact prior function body.
    op.execute(
        _simple_capture(
            "canonical_dataset_publications", "dataset_id, name", "dataset_id", "false"
        )
    )
    # bounded: restores exact prior function body.
    op.execute(
        _simple_capture(
            "canonical_dataset_tasks", "dataset_id, task_id", "task_id", "false"
        )
    )
    # bounded: take the single pass-five transaction lock before retiring dataset rows.
    op.execute("SELECT pg_advisory_xact_lock(1034, 1)")
    # bounded: at most two audience grants per published dataset board.
    op.execute("DELETE FROM analyze_board_grants WHERE owner_kind = 'dataset'")
    # bounded: corresponding non-grant outcomes for published dataset boards.
    op.execute("DELETE FROM analyze_board_states WHERE owner_kind = 'dataset'")
    # bounded: outstanding asks for published dataset boards.
    op.execute(
        "DELETE FROM public_analyze_asks WHERE board_id IN ("
        "SELECT board_id FROM analyze_dataset_stats "
        "UNION ALL SELECT board_id FROM analyze_dataset_model_stats)"
    )
    # bounded: watched inputs for published dataset boards.
    op.execute(
        "DELETE FROM public_analyze_inputs WHERE board_id IN ("
        "SELECT board_id FROM analyze_dataset_stats "
        "UNION ALL SELECT board_id FROM analyze_dataset_model_stats)"
    )
    # bounded: restores G3's exact pass-five settlement body (`org_member:%`).
    op.execute(_SETTLE_BEFORE)
