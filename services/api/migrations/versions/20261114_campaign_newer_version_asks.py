"""Ask for a campaign group's stored row when an input of its newer task versions
moves. Revision ID: e9cb8dc66a24."""

from alembic import op

revision = "e9cb8dc66a24"
down_revision = "fcc1fa9bc54b"
branch_labels = None
depends_on = None

#: The text `str(uuid)` writes, which `newer_version_task_ids` compares `rerun_of` to.
_UUID_TEXT = "^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
#: The groups `_newer_versions` stores a list for, by the same three fields, that
#: `{match}` ties to the written row `r`, whether or not their row holds the list yet.
_STORING = """SELECT g.group_id FROM run_groups g
    WHERE g.campaign_id IS NOT NULL AND g.custom_benchmark_id IS NOT NULL
    AND g.comparison_id IS NULL AND {match}"""


def _named_source(row: str) -> str:
    """The group *row*'s `rerun_of` names, or NULL when it is not the uuid text, so
    the cast never fails and the match stays an index lookup."""
    rerun_of = f"{row}.launch_request ->> 'rerun_of'"
    return f"CASE WHEN {rerun_of} ~ '{_UUID_TEXT}' THEN ({rerun_of})::uuid END"


#: Per table the list reads and the calculator does not: its groups, the rows an insert
#: or delete asks for, the columns whose update asks, and the key an update pairs on.
ASK_TABLES: tuple[tuple[str, str, str, tuple[str, ...], tuple[str, ...]], ...] = (
    # Review finding shown invalid (coalesce per-cell asks): production flips each tile
    # in its own drain commit, so K flips queue K x G small asks that a pass reads as G
    # groups (`drain_asks` selects them distinct); an insert skipped because an ask is
    # pending would lose a change a pass has already read past, so the queue appends.
    (
        "campaign_tasks",
        _STORING.format(match="g.campaign_id = r.campaign_id"),
        # The list holds only open tiles, so a claim's new rows ask nothing.
        "r.state = 'open'",
        ("state = 'open'", "task_id"),
        ("campaign_id", "task_id"),
    ),
    # Review finding shown invalid (asks every stored group of the benchmark): the plan
    # asks on a membership change, only the benchmark's Community campaign groups are
    # asked, one ask per group per statement, and no measured incident needs a narrower
    # match. A pushed fix moves a member to its new version by updating the row.
    (
        "custom_benchmark_tasks",
        _STORING.format(match="g.custom_benchmark_id = r.benchmark_id"),
        "TRUE",
        ("task_id", "task_digest", "ordinal"),
        ("benchmark_id", "task_id"),
    ),
)

# Review finding shown invalid (add a `campaigns` ask). Ending cancels each group
# (`_end`), firing the `run_groups` update ask; completing closes every open tile.
# Unpublish, archive and delete end live campaigns. A pin runs what its join granted;
# a published benchmark holds no unapproved generated task. No other check moves it.

#: Row asks, each named apart from a table's other asks: the table, the name, the event,
#: the `WHEN` that calls the function, and the groups the written row `r` names.
ROW_ASKS: tuple[tuple[str, str, str, str, str], ...] = (
    # A rerun's tasks leave its source's list. Only a `rerun_of` in the uuid text the
    # list matches calls the function, so the cast never fails; the match uses an index.
    (
        "run_groups",
        "rerun_source",
        "INSERT",
        f"NEW.launch_request ->> 'rerun_of' ~ '{_UUID_TEXT}'",
        _STORING.format(match="g.group_id = (r.launch_request ->> 'rerun_of')::uuid"),
    ),
    # The rerun routes name the source in an update after `finalize_run_group` flushes.
    # A changed `rerun_of` asks the source it names and the one it named before.
    (
        "run_groups",
        "rerun_source_named",
        "UPDATE OF launch_request",
        "(OLD.launch_request ->> 'rerun_of') IS DISTINCT FROM "
        "(NEW.launch_request ->> 'rerun_of')",
        _STORING.format(
            match=f"g.group_id IN ({_named_source('r')}, {_named_source('OLD')})"
        ),
    ),
    # A failed slot's retry decision that starts no replacement writes nothing else.
    (
        "run_group_attempt_executions",
        "retry_decision",
        "UPDATE",
        "OLD.automatic_retry_decision IS DISTINCT FROM NEW.automatic_retry_decision",
        _STORING.format(match="g.group_id = r.group_id"),
    ),
)


def _function(
    table: str, groups: str, rows: str, columns: tuple[str, ...], key: tuple[str, ...]
) -> str:
    """The table's statement ask: one ask per group per statement that inserts, deletes
    or updates a row that can move its list, however many rows the statement wrote."""
    old = ", ".join(f"o.{column}" for column in columns)
    new = ", ".join(f"n.{column}" for column in columns)
    return f"""
CREATE FUNCTION run_group_ask_{table}() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'UPDATE' THEN
        INSERT INTO run_group_summary_asks (group_id)
        SELECT DISTINCT asked.group_id FROM (
            SELECT {", ".join(key)} FROM ask_old_rows o
            FULL JOIN ask_new_rows n USING ({", ".join(key)})
            WHERE ({old}) IS DISTINCT FROM ({new})
        ) AS r CROSS JOIN LATERAL ({groups}) AS asked(group_id);
    ELSIF TG_OP = 'DELETE' THEN
        INSERT INTO run_group_summary_asks (group_id)
        SELECT DISTINCT asked.group_id FROM ask_old_rows r
        CROSS JOIN LATERAL ({groups}) AS asked(group_id) WHERE {rows};
    ELSE
        INSERT INTO run_group_summary_asks (group_id)
        SELECT DISTINCT asked.group_id FROM ask_new_rows r
        CROSS JOIN LATERAL ({groups}) AS asked(group_id) WHERE {rows};
    END IF;
    RETURN NULL;
END;
$$;
"""


def _row_function(table: str, name: str, groups: str) -> str:
    """The row ask `run_group_ask_<name>` for a written row that moved what it reads."""
    return f"""
CREATE FUNCTION run_group_ask_{name}() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    r {table}%ROWTYPE;
BEGIN
    r := NEW;
    INSERT INTO run_group_summary_asks (group_id)
    SELECT DISTINCT asked.group_id FROM ({groups}) AS asked(group_id);
    RETURN NULL;
END;
$$;
"""


def upgrade() -> None:
    """Add an insert, a delete and an update ask on each table in `ASK_TABLES`, and
    each row ask in `ROW_ASKS`."""
    for table, name, event, when, groups in ROW_ASKS:
        op.execute(_row_function(table, name, groups))
        op.execute(
            f"""CREATE TRIGGER run_group_ask_{name} AFTER {event} ON {table}
                FOR EACH ROW WHEN ({when}) EXECUTE FUNCTION run_group_ask_{name}()"""
        )
    for table, groups, rows, columns, key in ASK_TABLES:
        op.execute(_function(table, groups, rows, columns, key))
        for event, tables in (
            ("insert", "NEW TABLE AS ask_new_rows"),
            ("delete", "OLD TABLE AS ask_old_rows"),
            ("update", "OLD TABLE AS ask_old_rows NEW TABLE AS ask_new_rows"),
        ):
            op.execute(
                f"""CREATE TRIGGER run_group_ask_{event} AFTER {event.upper()}
                    ON {table} REFERENCING {tables}
                    FOR EACH STATEMENT EXECUTE FUNCTION run_group_ask_{table}()"""
            )


def downgrade() -> None:
    """Drop the asks; the stored list then moves only with the group's own writes."""
    for table, name, _event, _when, _groups in ROW_ASKS:
        op.execute(f"DROP TRIGGER run_group_ask_{name} ON {table}")
        op.execute(f"DROP FUNCTION run_group_ask_{name}()")
    for table, *_registry in ASK_TABLES:
        for event in ("update", "delete", "insert"):
            op.execute(f"DROP TRIGGER run_group_ask_{event} ON {table}")
        op.execute(f"DROP FUNCTION run_group_ask_{table}()")
