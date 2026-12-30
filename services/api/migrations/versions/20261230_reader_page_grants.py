"""Withdraw ordinary-reader leaderboard grants in pass five (STA-881)."""

from collections.abc import Iterator
from pathlib import Path
from runpy import run_path

import sqlalchemy as sa
from alembic import op

revision = "881ae12f63b4"
down_revision = "870b4f16be38"
branch_labels = None
depends_on = None

_PAGES = ("analyze_reader_group_stats", "analyze_reader_model_stats")
_VERSIONS = Path(__file__).parent
_G1 = run_path(str(_VERSIONS / "20261230_authorized_analyze_board_grants.py"))
_G4 = run_path(str(_VERSIONS / "20261230_dataset_analyze_board_grants.py"))
_PUBLIC = run_path(str(_VERSIONS / "20261217_public_analyze_status.py"))

# Raw benchmark ids and the score queue's family ids already reach owner boards.
_EXTRA_IDS = {
    "run_groups": "md5('reader_page/' || custom_benchmark_id::text)::uuid",
    "tasks": "md5('reader_family/' || jsonb_build_array(org,name)::text)::uuid",
    "task_shares": "md5('reader_task/' || task_id::text)::uuid",
}
# These changes have different withdrawal rules from the owner captures.
_READER_SOURCES = {
    "custom_benchmark_shares": (
        "benchmark_id, user_id, can_edit",
        "md5('reader_page/' || benchmark_id::text)::uuid",
    ),
    "users": ("user_id, permissions", "md5('reader_user/' || user_id)::uuid"),
    "trial_outcomes": (
        "trial_id, root_agent_job_id",
        "md5('reader_root/' || root_agent_job_id::text)::uuid",
    ),
}

_READER_SETTLE = """
    IF cardinality(withdraw_ids) + cardinality(archived_ids) > 0 THEN
        reader_truncated := md5('reader_truncate')::uuid = ANY(withdraw_ids);
        WITH reader_targets AS (
            SELECT i.board_id FROM analyze_reader_page_inputs i
            WHERE i.source_id = ANY(withdraw_ids) OR i.source_id = ANY(archived_ids)
               OR reader_truncated
            UNION
            SELECT g.board_id FROM analyze_reader_page_grants g
            WHERE reader_truncated OR (
                g.board_id = ANY(changed)
                AND (g.board_id = ANY(withdraw_ids) OR g.page_id = ANY(withdraw_ids))
            )
        ), withdrawn AS (
            DELETE FROM analyze_reader_page_grants g USING reader_targets t
            WHERE g.board_id = t.board_id
        )
        INSERT INTO analyze_reader_page_asks (board_id)
        SELECT board_id FROM reader_targets
        ON CONFLICT (board_id) DO UPDATE SET generation = excluded.generation;
    END IF;"""
_SETTLE_BEFORE: str = _G4["_SETTLE_AFTER"]
_LOCK = "PERFORM pg_advisory_xact_lock(1034, 1);"
_SETTLE_AFTER = _SETTLE_BEFORE.replace(
    "DECLARE", "DECLARE\n    reader_truncated boolean;", 1
).replace(_LOCK, _LOCK + _READER_SETTLE, 1)
_TRUNCATE_BEFORE = next(
    sql
    for sql in _PUBLIC["triggers"]()
    if sql.startswith("CREATE FUNCTION pa_truncate")
).replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1)
# Decide which reader watches exist after waiting for the publisher, not at TRUNCATE.
_TRUNCATE_AFTER = _TRUNCATE_BEFORE.replace(
    "FROM public_analyze_inputs",
    "FROM public_analyze_inputs\n"
    "            UNION ALL SELECT txid_current(), md5('reader_truncate')::uuid, true",
)

# Definition edits and new links already carry both sides in reader_change_asks.
_DEFINITIONS = """CREATE FUNCTION reader_page_definition() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO public_analyze_pending (txid, source_id, withdraw)
    SELECT txid_current(), md5('reader_page/' || id::text)::uuid, true
    FROM unnest(NEW.benchmark_ids) id
    UNION ALL
    SELECT txid_current(), md5('reader_group/' || id::text)::uuid, true
    FROM unnest(NEW.group_ids) id
    UNION ALL
    SELECT txid_current(), md5('reader_truncate')::uuid, true WHERE NEW.everything
    ON CONFLICT DO NOTHING;
    IF FOUND THEN
        INSERT INTO public_analyze_markers VALUES (txid_current(), 1)
        ON CONFLICT DO NOTHING;
    END IF;
    RETURN NULL;
END $$"""
_DEFINITION_TRIGGER = """CREATE TRIGGER reader_page_definition
    AFTER INSERT ON reader_change_asks FOR EACH ROW
    WHEN (NEW.source IN ('custom_benchmarks', 'custom_benchmark_tasks',
        'benchmark_membership_snapshots', 'leaderboard_groups',
        'leaderboard_model_settings', 'leaderboard_model_groups',
        'run_group_jobs', 'run_group_attempt_executions'))
    EXECUTE FUNCTION reader_page_definition()"""

# A surviving partition can replace its evidence before the page row is flushed.
_OBSOLETE = """CREATE FUNCTION reader_page_obsolete() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'UPDATE' THEN
        DELETE FROM analyze_board_parts
        WHERE board_id = OLD.board_id AND (
            NEW.board_id <> OLD.board_id
            OR starts_with(part, '["pageEvidence", "' || OLD.page_id::text || '",')
        );
    END IF;
    INSERT INTO public_analyze_pending (txid, source_id, withdraw)
    SELECT txid_current(), OLD.board_id,
           TG_OP = 'DELETE' OR OLD.board_id <> NEW.board_id
    UNION ALL
    SELECT txid_current(), OLD.page_id, true
    WHERE TG_OP = 'UPDATE' AND OLD.board_id = NEW.board_id
    ON CONFLICT DO NOTHING;
    IF FOUND THEN
        INSERT INTO public_analyze_markers VALUES (txid_current(), 1)
        ON CONFLICT DO NOTHING;
    END IF;
    RETURN NULL;
END $$"""


def _page_triggers(table: str) -> Iterator[str]:
    """Clean up removed boards and superseded versions for one reader page table."""
    yield (
        f"CREATE TRIGGER analyze_board_parts_drop AFTER DELETE ON {table} "
        "REFERENCING OLD TABLE AS gone FOR EACH STATEMENT "
        "EXECUTE FUNCTION analyze_board_parts_drop()"
    )
    yield (
        f"CREATE TRIGGER reader_page_delete AFTER DELETE ON {table} "
        "FOR EACH ROW EXECUTE FUNCTION reader_page_obsolete()"
    )
    yield (
        f"CREATE TRIGGER reader_page_replace AFTER UPDATE ON {table} FOR EACH ROW "
        "WHEN (OLD.board_id <> NEW.board_id OR (OLD.page_id IS NOT NULL "
        "AND OLD.page_id IS DISTINCT FROM NEW.page_id)) "
        "EXECUTE FUNCTION reader_page_obsolete()"
    )
    yield f"""CREATE FUNCTION reader_truncate_{table}() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    DELETE FROM analyze_board_parts p USING {table} g WHERE p.board_id = g.board_id;
    INSERT INTO public_analyze_pending (txid, source_id, withdraw)
    SELECT txid_current(), board_id, true FROM {table} ON CONFLICT DO NOTHING;
    IF FOUND THEN
        INSERT INTO public_analyze_markers VALUES (txid_current(), 1)
        ON CONFLICT DO NOTHING;
    END IF;
    RETURN NULL;
END $$"""
    yield (
        f"CREATE TRIGGER reader_page_truncate BEFORE TRUNCATE ON {table} "
        f"FOR EACH STATEMENT EXECUTE FUNCTION reader_truncate_{table}()"
    )


def _functions(*, restore: bool) -> Iterator[str]:
    """Render the original captures and flag SQL with the requested table set."""
    wave = run_path(str(_VERSIONS / "20261216_ordered_wave1_keys_before_flags.py"))
    flags = wave["_flag_functions"]
    if not restore:
        flags.__globals__["_STORED_PAGE_TABLES"] += _PAGES
    yield from flags(ordered_keys_first=True)
    yield _SETTLE_BEFORE if restore else _SETTLE_AFTER
    yield _TRUNCATE_BEFORE if restore else _TRUNCATE_AFTER
    for table, extra in _EXTRA_IDS.items():
        if table in _G1["_UPDATED_SIMPLE"]:
            columns, ids = _G1["_UPDATED_SIMPLE"][table][1]
        else:
            columns, ids = _G1["_NEW_HIDES"][table]
        if not restore:
            ids = f"{ids}, {extra}"
        yield _G1["_simple_capture"](table, columns, ids)


def _triggers(*, restore: bool) -> Iterator[str]:
    """Install or remove reader-only events while sharing the existing marker chain."""
    for table, (columns, ids) in _READER_SOURCES.items():
        function = f"reader_page_{table}"
        if not restore:
            yield _G1["_simple_capture"](table, columns, ids).replace(
                f"pa_{table}()", f"{function}()", 1
            )
        for event, transition in _G1["_TRANSITIONS"].items():
            trigger = f"reader_page_{event.lower()}_{table}"
            if restore:
                yield f"DROP TRIGGER {trigger} ON {table}"
            else:
                yield (
                    f"CREATE TRIGGER {trigger} AFTER {event} ON {table} "
                    f"REFERENCING {transition} FOR EACH STATEMENT "
                    f"EXECUTE FUNCTION {function}()"
                )
        if restore:
            yield f"DROP FUNCTION {function}()"
    if restore:
        yield "DROP TRIGGER reader_page_definition ON reader_change_asks"
        yield "DROP FUNCTION reader_page_definition()"
        for table in _PAGES:
            for name in (
                "analyze_board_parts_drop",
                "reader_page_delete",
                "reader_page_replace",
                "reader_page_truncate",
            ):
                yield f"DROP TRIGGER {name} ON {table}"
            yield f"DROP FUNCTION reader_truncate_{table}()"
        yield "DROP FUNCTION reader_page_obsolete()"
    else:
        yield _DEFINITIONS
        yield _DEFINITION_TRIGGER
        yield _OBSOLETE
        for table in _PAGES:
            yield from _page_triggers(table)
        yield (
            "CREATE TRIGGER reader_page_wake AFTER INSERT OR UPDATE "
            "ON analyze_reader_page_asks FOR EACH ROW "
            "EXECUTE FUNCTION wake_analyze_page_key_asks()"
        )


def upgrade() -> None:
    """Create empty reader tables and extend the existing settlement passes."""
    op.create_table(
        "analyze_reader_page_grants",
        sa.Column("board_id", sa.Uuid, primary_key=True),
        sa.Column("key", sa.Text, primary_key=True),
        sa.Column("page_id", sa.Uuid, nullable=False),
        sa.Column("benchmark_id", sa.Uuid, nullable=False),
        sa.Column("settings_id", sa.Uuid),
        sa.Column("group_id", sa.Uuid),
        sa.Column("partition_id", sa.Text),
        sa.Column("is_default", sa.Boolean, nullable=False),
        sa.Column("group_position", sa.Integer),
        sa.Column("updating", sa.Boolean, nullable=False, server_default=sa.false()),
    )
    op.create_index(
        "ix_analyze_reader_page_grants_selection",
        "analyze_reader_page_grants",
        ["benchmark_id", "settings_id", "group_id", "partition_id"],
    )
    op.create_table(
        "analyze_reader_page_inputs",
        sa.Column("source_id", sa.Uuid, primary_key=True),
        sa.Column("board_id", sa.Uuid, primary_key=True),
    )
    op.create_index(
        "ix_analyze_reader_page_inputs_board",
        "analyze_reader_page_inputs",
        ["board_id"],
    )
    op.create_table(
        "analyze_reader_page_asks",
        sa.Column("board_id", sa.Uuid, primary_key=True),
        sa.Column("generation", sa.BigInteger, sa.Identity(), nullable=False),
    )
    for ddl in (*_functions(restore=False), *_triggers(restore=False)):
        # bounded: one trigger or function definition per statement.
        op.execute(ddl)


def downgrade() -> None:
    """Restore the post-G4 callbacks before removing the private reader tables."""
    for ddl in (*_triggers(restore=True), *_functions(restore=True)):
        # bounded: one trigger or function definition per statement.
        op.execute(ddl)
    op.drop_table("analyze_reader_page_asks")
    op.drop_table("analyze_reader_page_inputs")
    op.drop_table("analyze_reader_page_grants")
