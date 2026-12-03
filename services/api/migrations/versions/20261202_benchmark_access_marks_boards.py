"""A benchmark's reader access changing outside a run queues the families it opens or
closes, so the drain rewrites every board's totals. Revision ID: b459c0cfaf31."""

from pathlib import Path
from runpy import run_path

import sqlalchemy as sa
from alembic import op

revision = "b459c0cfaf31"
down_revision = "5d7c1f8a40e2"
branch_labels = None
depends_on = None

_HERE = Path(__file__)
#: The 20261126 publish revision: its trigger's SQL and columns, and the queue function.
_PUBLISH = run_path(str(_HERE.with_name("20261126_benchmark_publish_marks_boards.py")))
#: A share's members' families, as the share grant's trigger queues them.
SHARE_FAMILIES = run_path(
    str(_HERE.with_name("20261126_benchmark_share_marks_boards.py"))
)["FAMILIES"]


def _replaced(text: str, old: str, new: str) -> str:
    """*text* with *old* replaced by *new*; a function that drifted raises instead."""
    if old not in text:
        raise RuntimeError("queue_score_refresh() no longer matches its 20261126 text")
    return text.replace(old, new)


#: `queue_score_refresh()` as the 20261126 publish revision left it.
QUEUE = _PUBLISH["ADDED"]
#: The same function, except an optional fourth trigger argument sets `drain_only`.
DRAIN_ONLY_QUEUE = _replaced(
    _replaced(
        QUEUE,
        "job_id, queued_by_insert)\n"
        "   SELECT DISTINCT org, name, job_id, %L::boolean\n",
        "job_id, queued_by_insert, drain_only)\n"
        "   SELECT DISTINCT org, name, job_id, %L::boolean, %L::boolean\n",
    ),
    "COALESCE(TG_ARGV[2]::boolean, TG_OP = 'INSERT'));",
    "COALESCE(TG_ARGV[2]::boolean, TG_OP = 'INSERT'),\n"
    "  COALESCE(TG_ARGV[3]::boolean, false));",
)

#: `public_benchmark()` over one side of an update: published, not archived or deleting.
LIVE = (
    "({0}.visibility = 'public' AND {0}.archived_at IS NULL"
    " AND {0}.deletion_started_at IS NULL)"
)
#: Each member's family when the benchmark turns public and live or stops being so,
#: since `public_member()` opens or closes its members to every other owner.
PUBLIC_FLIPS = (
    "SELECT t.org, t.name, NULL::uuid FROM new_score_rows n"
    " JOIN old_score_rows o ON o.benchmark_id = n.benchmark_id"
    " JOIN custom_benchmark_tasks m ON m.benchmark_id = n.benchmark_id"
    " JOIN tasks t ON t.task_id = m.task_id"
    f" WHERE {LIVE.format('n')} IS DISTINCT FROM {LIVE.format('o')}"
)
PUBLIC_COLUMNS = "visibility, archived_at, deletion_started_at"
#: A member's family when its benchmark is published or shared, the readers it opens
#: or closes (`public_member`, `shared_task`); replaces `_append_members`' own rows.
MEMBERS = (
    "SELECT t.org, t.name, NULL::uuid FROM changed c"
    " JOIN custom_benchmarks b ON b.benchmark_id = c.benchmark_id"
    " JOIN tasks t ON t.task_id = c.task_id"
    " WHERE b.visibility = 'public' OR EXISTS (SELECT 1 FROM custom_benchmark_shares s"
    " WHERE s.benchmark_id = c.benchmark_id)"
)
MEMBER_COLUMNS = "benchmark_id, task_id"
#: The roles `Principal.is_admin` names (`ADMIN_ROLES`), as this revision ran.
ADMIN_ROLES = ("admin", "dev")
ADMIN = "({0}.role::text IN (" + ", ".join(f"'{role}'" for role in ADMIN_ROLES) + "))"
#: Every slot family of the owner's benchmarks when they enter or leave the admin
#: roles, which read every task version and every non-owner-only group.
ROLE_FLIPS = (
    "SELECT t.org, t.name, NULL::uuid FROM new_score_rows n"
    " JOIN old_score_rows o ON o.user_id = n.user_id"
    " JOIN custom_benchmarks b ON b.owner_id = n.user_id"
    " JOIN run_groups g ON g.custom_benchmark_id = b.benchmark_id"
    " JOIN run_group_tasks m ON m.group_id = g.group_id"
    " JOIN tasks t ON t.task_id = m.task_id"
    f" WHERE {ADMIN.format('n')} IS DISTINCT FROM {ADMIN.format('o')}"
)
ROLE_COLUMNS = "role"

NEW, OLD = "NEW TABLE AS new_score_rows", "OLD TABLE AS old_score_rows"
#: (table, event, transition tables, family SQL, compared columns) of each trigger.
TRIGGERS = (
    ("custom_benchmarks", "UPDATE", f"{OLD} {NEW}", PUBLIC_FLIPS, PUBLIC_COLUMNS),
    ("custom_benchmark_tasks", "INSERT", NEW, MEMBERS, MEMBER_COLUMNS),
    ("custom_benchmark_tasks", "UPDATE", f"{OLD} {NEW}", MEMBERS, MEMBER_COLUMNS),
    ("custom_benchmark_tasks", "DELETE", OLD, MEMBERS, MEMBER_COLUMNS),
    ("custom_benchmark_shares", "INSERT", NEW, SHARE_FAMILIES, "benchmark_id"),
    ("custom_benchmark_shares", "DELETE", OLD, SHARE_FAMILIES, "benchmark_id"),
    ("users", "UPDATE", f"{OLD} {NEW}", ROLE_FLIPS, ROLE_COLUMNS),
)
#: A hard delete's FK cascade takes a share and members with it, which no statement
#: trigger can join any more, so the row trigger queues them before the row goes.
DELETED = f"""
CREATE FUNCTION queue_deleted_benchmark() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 INSERT INTO score_refresh_queue(task_org, task_name, queued_by_insert, drain_only)
  SELECT DISTINCT t.org, t.name, true, true FROM custom_benchmark_tasks m
  JOIN tasks t ON t.task_id = m.task_id
  WHERE m.benchmark_id = OLD.benchmark_id AND ({LIVE.format("OLD")}
   OR EXISTS (SELECT 1 FROM custom_benchmark_shares s
    WHERE s.benchmark_id = OLD.benchmark_id));
 RETURN OLD;
END $$;
"""
DELETE_TRIGGER = (
    "CREATE TRIGGER score_refresh_delete BEFORE DELETE ON custom_benchmarks"
    " FOR EACH ROW EXECUTE FUNCTION queue_deleted_benchmark()"
)
#: Every family a custom benchmark holds or one of its groups names (a left family stays
#: in a slot), once: access changes before this revision queued nothing for the drain.
QUEUE_MEMBERS = (
    "INSERT INTO score_refresh_queue(task_org, task_name, queued_by_insert, drain_only)"
    " SELECT DISTINCT t.org, t.name, true, true FROM tasks t"
    " WHERE t.task_id IN (SELECT m.task_id FROM custom_benchmark_tasks m"
    " UNION SELECT r.task_id FROM run_group_tasks r"
    " JOIN run_groups g ON g.group_id = r.group_id"
    " WHERE g.custom_benchmark_id IS NOT NULL)"
)


def _create(
    table: str,
    event: str,
    transition: str,
    sql: str,
    columns: str,
    flags: tuple[str, ...] = ("true", "true"),
) -> str:
    """The trigger queuing *sql*'s families on *event*; *flags* are its optional
    `queued_by_insert` and `drain_only` arguments."""
    argument = sql.replace("'", "''")
    extra = "".join(f", '{flag}'" for flag in flags)
    return (
        f"CREATE TRIGGER score_refresh_{event.lower()} AFTER {event} ON {table}"
        f" REFERENCING {transition} FOR EACH STATEMENT"
        f" EXECUTE FUNCTION queue_score_refresh('{argument}', '{columns}'{extra})"
    )


def upgrade() -> None:
    """Queue the families each access change opens or closes as drain-only rows, and
    every benchmark's families once for the worker's drain."""
    op.add_column(
        "score_refresh_queue",
        sa.Column(
            "drain_only", sa.Boolean(), nullable=False, server_default=sa.text("false")
        ),
    )
    op.execute(DRAIN_ONLY_QUEUE)
    op.execute("DROP TRIGGER IF EXISTS score_refresh_update ON custom_benchmarks")
    op.execute("DROP TRIGGER IF EXISTS score_refresh_insert ON custom_benchmark_shares")
    for trigger in TRIGGERS:
        op.execute(_create(*trigger))
    op.execute(DELETED)
    op.execute(DELETE_TRIGGER)
    op.execute(QUEUE_MEMBERS)


def downgrade() -> None:
    """Restore the 20261126 publish and grant triggers and queue function."""
    op.execute("DROP TRIGGER IF EXISTS score_refresh_delete ON custom_benchmarks")
    op.execute("DROP FUNCTION IF EXISTS queue_deleted_benchmark()")
    for table, event, *_ in TRIGGERS:
        op.execute(f"DROP TRIGGER IF EXISTS score_refresh_{event.lower()} ON {table}")
    op.execute(
        _create(
            "custom_benchmarks",
            "UPDATE",
            f"{OLD} {NEW}",
            _PUBLISH["PUBLISHED"],
            _PUBLISH["COLUMNS"],
            ("true",),
        )
    )
    op.execute(
        _create(
            "custom_benchmark_shares", "INSERT", NEW, SHARE_FAMILIES, "benchmark_id", ()
        )
    )
    op.execute(QUEUE)
    op.drop_column("score_refresh_queue", "drain_only")
