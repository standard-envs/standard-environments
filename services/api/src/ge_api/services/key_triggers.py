"""The statement triggers that keep stored keys current in the writer's own transaction,
shared by the account lists (`user_permissions`) and the task keys (`task_keys`)."""

from __future__ import annotations


def trigger_sql(
    prefix: str, column: str, table: str, named: str, columns: tuple[str, ...]
) -> tuple[str, ...]:
    """The table's refresh function and triggers, per statement: an insert or delete
    names ids from its rows, an update from each row whose *columns* changed."""
    old, new = f"{prefix}_old_rows", f"{prefix}_new_rows"
    # Postgres refuses `UPDATE OF` with transition tables, so an update compares them.
    listed = ", ".join(columns)
    moved = f"""(
                (SELECT {listed} FROM {old}
                    EXCEPT SELECT {listed} FROM {new})
                UNION ALL
                (SELECT {listed} FROM {new}
                    EXCEPT SELECT {listed} FROM {old})
            )"""

    def refresh(rows: str) -> str:
        """Refresh every id *rows* name."""
        return f"""PERFORM refresh_{prefix}(ARRAY(
            SELECT DISTINCT named.{column} FROM {rows} r
            CROSS JOIN LATERAL ({named}) AS named({column})))"""

    events = (
        ("INSERT", f"NEW TABLE AS {new}"),
        ("DELETE", f"OLD TABLE AS {old}"),
        ("UPDATE", f"OLD TABLE AS {old}\n    NEW TABLE AS {new}"),
    )
    return (
        f"""CREATE FUNCTION {prefix}_{table}() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        {refresh(new)};
    ELSIF TG_OP = 'DELETE' THEN
        {refresh(old)};
    ELSE
        {refresh(moved)};
    END IF;
    RETURN NULL;
END;
$$""",
        *(
            f"""CREATE TRIGGER {prefix}_{event.lower()} AFTER {event} ON {table}
    REFERENCING {rows}
    FOR EACH STATEMENT EXECUTE FUNCTION {prefix}_{table}()"""
            for event, rows in events
        ),
    )
