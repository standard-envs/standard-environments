"""Number each public Analyze board's changes that may take its answer away (STA-1542).

Needs Postgres 18: an older server refuses `RETURNING WITH (OLD ...)` as a syntax error."""

import sqlalchemy as sa
from alembic import op

revision = "e7a2c94d1b06"
down_revision = "5b0e71c4da92"
branch_labels = None
depends_on = None

#: Revision 5b0e71c4da92's asks: every change moves the one generation.
_BEFORE = """    )
    INSERT INTO public_analyze_asks (board_id)
    SELECT board_id FROM targets
    ON CONFLICT (board_id) DO UPDATE SET generation = excluded.generation;"""
#: Only a change recorded as neither a withdrawal nor a rebuild leaves `access` alone. A
#: new ask always moves it, so an answer read for a removed ask matches none.
_AFTER = """    ), asked AS (
        INSERT INTO public_analyze_asks (board_id)
        SELECT board_id FROM targets
        ON CONFLICT (board_id) DO UPDATE SET generation = excluded.generation
        RETURNING WITH (OLD AS was) board_id, was.board_id IS NULL AS added
    )
    INSERT INTO public_analyze_access (board_id)
    SELECT t.board_id FROM targets t JOIN asked a USING (board_id)
    WHERE t.withdraw OR t.rebuilt OR a.added
    ON CONFLICT (board_id) DO UPDATE SET access = excluded.access;"""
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
    """Add the private numbers in a table of their own, then the body that moves them."""
    op.create_table(
        "public_analyze_access",
        sa.Column("board_id", sa.Uuid, primary_key=True),
        sa.Column("access", sa.BigInteger, sa.Identity(), nullable=False),
    )
    # bounded: one function body, no rows read and no existing table locked.
    op.execute(_SETTLE.replace("{asks}", _AFTER))


def downgrade() -> None:
    """Restore the body, then drop the numbers nothing moves any more."""
    # bounded: one function body, no rows read or written.
    op.execute(_SETTLE.replace("{asks}", _BEFORE))
    op.drop_table("public_analyze_access")
