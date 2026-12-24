"""Give each public Analyze ask a second number, moved only by a change that may take
the answer away (STA-1542, ADR-0061)."""

import sqlalchemy as sa
from alembic import op

revision = "c81f4a6e2d07"
down_revision = "5b0e71c4da92"
branch_labels = None
depends_on = None

#: Revision 5b0e71c4da92's asks: every change moves the one generation.
_BEFORE = """    )
    INSERT INTO public_analyze_asks (board_id)
    SELECT board_id FROM targets
    ON CONFLICT (board_id) DO UPDATE SET generation = excluded.generation;"""
#: Only a change recorded as neither a withdrawal nor a rebuild leaves `access` alone. A
#: new row always takes a fresh one, so an answer read for a removed ask matches none.
_AFTER = """    ), moved AS (
        INSERT INTO public_analyze_asks (board_id)
        SELECT board_id FROM targets WHERE withdraw OR rebuilt
        ON CONFLICT (board_id) DO UPDATE
        SET generation = excluded.generation, access = excluded.access
    )
    INSERT INTO public_analyze_asks (board_id)
    SELECT board_id FROM targets WHERE NOT (withdraw OR rebuilt)
    ON CONFLICT (board_id) DO UPDATE SET generation = excluded.generation;"""
#: Revision 5b0e71c4da92's `settle_public_analyze()`, frozen, up to those asks.
_SETTLE = """CREATE OR REPLACE FUNCTION settle_public_analyze() RETURNS trigger
LANGUAGE plpgsql SET jit = off AS $$
DECLARE
    changed uuid[];
    withdraw_ids uuid[];
    rebuilt_ids uuid[];
BEGIN
    DELETE FROM public_analyze_markers WHERE txid = NEW.txid AND stage = NEW.stage;
    IF NEW.stage < 5 THEN
        INSERT INTO public_analyze_markers VALUES (NEW.txid, NEW.stage + 1)
        ON CONFLICT DO NOTHING;
        RETURN NULL;
    END IF;
    WITH events AS (
        DELETE FROM public_analyze_pending WHERE txid = NEW.txid
        RETURNING source_id, withdraw
    )
    SELECT COALESCE(array_agg(source_id), '{}'::uuid[]),
           COALESCE(array_agg(source_id) FILTER (WHERE withdraw), '{}'::uuid[])
    INTO changed, withdraw_ids FROM events;
    WITH events AS (
        DELETE FROM public_analyze_rebuilds WHERE txid = NEW.txid RETURNING source_id
    )
    SELECT COALESCE(array_agg(source_id), '{}'::uuid[]) INTO rebuilt_ids FROM events;
    changed := changed || rebuilt_ids;
    IF cardinality(changed) = 0 THEN RETURN NULL; END IF;
    PERFORM pg_advisory_xact_lock(1034, 1);
    WITH affected AS (
        SELECT i.board_id, i.source_id = ANY(withdraw_ids) AS withdraw,
               i.source_id = ANY(rebuilt_ids) AS rebuilt
        FROM public_analyze_inputs i
        WHERE i.source_id = ANY(changed)
        UNION ALL
        SELECT board_id, false, false FROM analyze_group_stats
        WHERE board_id = ANY(changed) OR benchmark_id = ANY(changed)
        UNION ALL
        SELECT board_id, false, false FROM analyze_model_stats
        WHERE board_id = ANY(changed) OR benchmark_id = ANY(changed)
    ), targets AS (
        SELECT board_id, bool_or(withdraw) AS withdraw, bool_or(rebuilt) AS rebuilt
        FROM affected GROUP BY board_id
    ), closed AS (
        DELETE FROM public_analyze_boards b USING targets t
        WHERE b.board_id = t.board_id AND (t.withdraw OR t.rebuilt)
        RETURNING b.board_id, b.key, b.benchmark_id, b.settings_id, b.group_id,
                  b.partition_id, b.is_default, t.withdraw
    ), stale AS (
        DELETE FROM public_analyze_states s USING targets t
        WHERE s.board_id = t.board_id AND (t.withdraw OR NOT s.waiting)
    ), waits AS (
        INSERT INTO public_analyze_states (board_id, key, benchmark_id, settings_id,
                                           group_id, partition_id, is_default, waiting)
        SELECT board_id, key, benchmark_id, settings_id, group_id, partition_id,
               is_default, true
        FROM closed WHERE NOT withdraw
        ON CONFLICT (board_id) DO NOTHING
{asks}
    RETURN NULL;
END $$"""


def upgrade() -> None:
    """Add the private number, then the body that moves it."""
    op.add_column(
        "public_analyze_asks",
        sa.Column(
            "access",
            sa.Uuid,
            nullable=False,
            server_default=sa.text("gen_random_uuid()"),
        ),
    )
    # bounded: one function body, no rows read or written.
    op.execute(_SETTLE.replace("{asks}", _AFTER))


def downgrade() -> None:
    """Restore the body, then drop the number nothing moves any more."""
    # bounded: one function body, no rows read or written.
    op.execute(_SETTLE.replace("{asks}", _BEFORE))
    op.drop_column("public_analyze_asks", "access")
