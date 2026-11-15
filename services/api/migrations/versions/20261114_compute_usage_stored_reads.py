"""Store each compute attempt's numbers and each month's lines, asked by the books."""

from typing import Any

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "c7d2e5a19f43"
down_revision = "7c4e1a9d2f60"
branch_labels = None
depends_on = None

#: The bill's day (`ge_core.metering.usage.BILL_DAY`), written out as of today.
_MONTH = "to_char({at} AT TIME ZONE 'America/Los_Angeles', 'YYYY-MM')"

#: The queues the worker drains; an insert on any of them wakes it.
ASK_TABLES = (
    "compute_usage_number_asks",
    "compute_usage_day_asks",
    "compute_usage_month_asks",
)
#: Per books table: what its new rows `r` ask. The books only ever insert.
ASKS: dict[str, str] = {
    # A new attempt has numbers (none yet), and its month needs lines to list.
    "compute_usage_attempts": f"""
        INSERT INTO compute_usage_number_asks (attempt_id)
        SELECT r.attempt_id FROM ask_new_rows r;
        INSERT INTO compute_usage_month_asks (month)
        SELECT DISTINCT m.month FROM ask_new_rows r
        CROSS JOIN LATERAL (SELECT {_MONTH.format(at="r.started_at")} AS month) m
        WHERE NOT EXISTS (
            SELECT 1 FROM compute_usage_month_lines l WHERE l.month = m.month);""",
    # An allocation run supersedes the day's earlier runs, so the day is asked and the
    # worker finds their attempts: `allocate_day` inserts one row per statement.
    "compute_usage_amounts": """
        INSERT INTO compute_usage_number_asks (attempt_id)
        SELECT DISTINCT r.attempt_id FROM ask_new_rows r;
        INSERT INTO compute_usage_day_asks (allocation_service, allocation_date)
        SELECT DISTINCT r.allocation_service, r.allocation_date FROM ask_new_rows r
        WHERE r.kind = 'allocated';
        -- Review note: a later run booked into a later month cannot change an earlier
        -- month's lines: `_latest_runs(month)` ranks only runs booked into that month,
        -- as on main. The day ask still rewrites the attempts' numbers, which rank all.
        -- Test: test_a_month_closed_between_two_runs_of_one_day_keeps_live_lines.
        INSERT INTO compute_usage_month_asks (month)
        SELECT DISTINCT r.booked_month FROM ask_new_rows r
        WHERE r.kind = 'allocated';""",
    # Lines sum by booked month; the Cloud Run pools by usage day.
    "compute_bill_lines": """
        INSERT INTO compute_usage_month_asks (month)
        SELECT r.booked_month FROM ask_new_rows r
        UNION SELECT to_char(r.usage_date, 'YYYY-MM') FROM ask_new_rows r;""",
}


def upgrade() -> None:
    """Add the stored tables, ask queues, the wake, and an ask trigger per table."""
    op.create_table(
        "compute_usage_attempt_numbers",
        sa.Column(
            "attempt_id",
            sa.Uuid(),
            sa.ForeignKey("compute_usage_attempts.attempt_id", ondelete="RESTRICT"),
            primary_key=True,
        ),
        sa.Column("estimate_cents", sa.BigInteger(), nullable=True),
        sa.Column("billed_cents", sa.BigInteger(), nullable=True),
        sa.Column("allocated_cents", sa.BigInteger(), nullable=True),
        sa.Column("parts", JSONB(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column(
            "computed_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    op.create_table(
        "compute_usage_month_lines",
        sa.Column("month", sa.Text(), primary_key=True),
        sa.Column("lines", JSONB(), nullable=False),
        sa.Column("latest_usage_date", sa.Date(), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column(
            "computed_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    queues: tuple[tuple[str, sa.Column[Any]], ...] = (
        (
            "compute_usage_number_asks",
            sa.Column("attempt_id", sa.Uuid(), nullable=False),
        ),
        ("compute_usage_month_asks", sa.Column("month", sa.Text(), nullable=False)),
    )
    op.create_table(
        "compute_usage_day_asks",
        sa.Column(
            "ask_id", sa.BigInteger(), sa.Identity(always=True), primary_key=True
        ),
        sa.Column("allocation_service", sa.Text(), nullable=False),
        sa.Column("allocation_date", sa.Date(), nullable=False),
    )
    for table, column in queues:
        op.create_table(
            table,
            sa.Column(
                "ask_id", sa.BigInteger(), sa.Identity(always=True), primary_key=True
            ),
            column,
        )
        op.create_index(f"ix_{table}_{column.name}", table, [column.name])
    # The worker finds the attempts of an asked day's earlier runs by service and day.
    op.create_index(
        "ix_compute_usage_amounts_allocation_day",
        "compute_usage_amounts",
        ["allocation_service", "allocation_date"],
        postgresql_where=sa.text("kind = 'allocated'"),
    )
    op.execute("""
        CREATE FUNCTION wake_compute_usage() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            PERFORM pg_notify('ge_live_changes', 'queue:compute-usage');
            RETURN NULL;
        END;
        $$;
    """)
    for table in ASK_TABLES:
        op.execute(f"""
            CREATE TRIGGER compute_usage_wake AFTER INSERT ON {table}
            FOR EACH STATEMENT EXECUTE FUNCTION wake_compute_usage()
        """)
    for table, asks in ASKS.items():
        op.execute(f"""
            CREATE FUNCTION compute_usage_ask_{table}() RETURNS trigger
            LANGUAGE plpgsql AS $$
            BEGIN
                {asks}
                RETURN NULL;
            END;
            $$;
        """)
        op.execute(f"""
            CREATE TRIGGER compute_usage_ask AFTER INSERT ON {table}
            REFERENCING NEW TABLE AS ask_new_rows
            FOR EACH STATEMENT EXECUTE FUNCTION compute_usage_ask_{table}()
        """)
    # Ask for every row the books already hold, so a month the worker has not stored
    # yet still lists from its ask.
    op.execute(
        "INSERT INTO compute_usage_number_asks (attempt_id) "
        "SELECT attempt_id FROM compute_usage_attempts"
    )
    op.execute(f"""
        INSERT INTO compute_usage_month_asks (month)
        SELECT booked_month FROM compute_bill_lines
        UNION SELECT to_char(usage_date, 'YYYY-MM') FROM compute_bill_lines
        UNION SELECT {_MONTH.format(at="started_at")} FROM compute_usage_attempts
    """)


def downgrade() -> None:
    """Drop the triggers and tables; reads calculate from the books until the next
    upgrade."""
    for table in ASKS:
        op.execute(f"DROP TRIGGER compute_usage_ask ON {table}")
        op.execute(f"DROP FUNCTION compute_usage_ask_{table}()")
    for table in ASK_TABLES:
        op.execute(f"DROP TRIGGER compute_usage_wake ON {table}")
    op.execute("DROP FUNCTION wake_compute_usage()")
    op.drop_index(
        "ix_compute_usage_amounts_allocation_day", table_name="compute_usage_amounts"
    )
    for table in (
        "compute_usage_day_asks",
        "compute_usage_month_asks",
        "compute_usage_number_asks",
        "compute_usage_month_lines",
        "compute_usage_attempt_numbers",
    ):
        op.drop_table(table)
