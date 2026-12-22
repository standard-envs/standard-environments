"""Drop a public Analyze outcome in the commit that asks again (STA-1034, ADR-0061)."""

from alembic import op

revision = "1e2ab0933b2e"
down_revision = "6ed66c5b7f3e"
branch_labels = None
depends_on = None

#: Revision 1034ad5e001a's `settle_public_analyze()` body, frozen.
_BEFORE = """CREATE OR REPLACE FUNCTION settle_public_analyze() RETURNS trigger
LANGUAGE plpgsql SET jit = off AS $$
DECLARE
    changed uuid[];
    withdraw_ids uuid[];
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
    SELECT array_agg(source_id),
           COALESCE(array_agg(source_id) FILTER (WHERE withdraw), '{}'::uuid[])
    INTO changed, withdraw_ids FROM events;
    IF changed IS NULL THEN RETURN NULL; END IF;
    PERFORM pg_advisory_xact_lock(1034, 1);
    WITH affected AS (
        SELECT i.board_id, i.source_id = ANY(withdraw_ids) AS withdraw
        FROM public_analyze_inputs i
        WHERE i.source_id = ANY(changed)
        UNION ALL
        SELECT board_id, false FROM analyze_group_stats
        WHERE board_id = ANY(changed) OR benchmark_id = ANY(changed)
        UNION ALL
        SELECT board_id, false FROM analyze_model_stats
        WHERE board_id = ANY(changed) OR benchmark_id = ANY(changed)
    ), targets AS (
        SELECT board_id, bool_or(withdraw) AS withdraw FROM affected GROUP BY board_id
    ), closed AS (
        DELETE FROM public_analyze_boards b USING targets t
        WHERE b.board_id = t.board_id AND t.withdraw
    )
    INSERT INTO public_analyze_asks (board_id)
    SELECT board_id FROM targets
    ON CONFLICT (board_id) DO UPDATE SET generation = excluded.generation;
    RETURN NULL;
END $$"""

#: Each asked board also loses its outcome row, so the worker's next answer inserts one.
_AFTER = _BEFORE.replace(
    "AND t.withdraw\n    )\n",
    """AND t.withdraw
    ), stale AS (
        DELETE FROM public_analyze_states s USING targets t
        WHERE s.board_id = t.board_id
    )
""",
)


def upgrade() -> None:
    """Delete states in pass five, then ask once for every board denied so far."""
    # bounded: one function body, no rows read or written.
    op.execute(_AFTER)
    # bounded: the lock settlement and the worker take before writing asks.
    op.execute("SELECT pg_advisory_xact_lock(1034, 1)")
    # bounded: one ask per stored denial, at most one per live public main board.
    op.execute("""WITH denied AS (
        DELETE FROM public_analyze_states WHERE NOT waiting RETURNING board_id
    )
    INSERT INTO public_analyze_asks (board_id) SELECT board_id FROM denied
    ON CONFLICT (board_id) DO UPDATE SET generation = excluded.generation""")


def downgrade() -> None:
    """Restore pass five without the state delete; the asks need no undo."""
    # bounded: one function body, no rows read or written.
    op.execute(_BEFORE)
