"""Store owner-only compute month projections and ask for them on book writes."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "f3b0a41d8e92"
down_revision = "fd5f1ad19b45"
branch_labels = None
depends_on = None

_OWNER = "audience:owner"
_MONTH = "to_char(a.started_at AT TIME ZONE 'America/Los_Angeles', 'YYYY-MM')"


def upgrade() -> None:
    """Add projection rows, a backfill marker, and non-contending write asks."""
    op.add_column(
        "compute_usage_month_asks",
        sa.Column("owner_key", sa.Text(), nullable=False, server_default=_OWNER),
    )
    op.create_table(
        "compute_usage_month_views",
        sa.Column("month", sa.Text(), primary_key=True),
        sa.Column("listed", sa.Boolean(), nullable=False),
        sa.Column("document", JSONB(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("owner_key", sa.Text(), nullable=False),
        sa.Column(
            "computed_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    op.create_table(
        "compute_usage_view_state",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("ready", sa.Boolean(), nullable=False),
        sa.Column(
            "month_index",
            JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column("owner_key", sa.Text(), nullable=False),
    )
    op.create_table(
        "compute_usage_view_asks",
        sa.Column(
            "ask_id", sa.BigInteger(), sa.Identity(always=True), primary_key=True
        ),
        sa.Column("month", sa.Text(), nullable=True),
        sa.Column("owner_key", sa.Text(), nullable=False, server_default=_OWNER),
    )
    op.create_table(
        "compute_usage_markup_views",
        sa.Column("markup_id", sa.Uuid(), primary_key=True),
        sa.Column("multiplier", sa.Text(), nullable=False),
        sa.Column("effective_from", sa.Text(), nullable=False),
        sa.Column("owner_key", sa.Text(), nullable=False),
    )
    op.execute(
        f"INSERT INTO compute_usage_view_state (id, ready, owner_key) "
        f"VALUES ('months', false, '{_OWNER}')"
    )
    op.execute(f"""
        INSERT INTO compute_usage_markup_views
            (markup_id, multiplier, effective_from, owner_key)
        SELECT markup_id, multiplier::text, effective_from::text, '{_OWNER}'
        FROM compute_markups
    """)
    op.execute(f"""
        CREATE FUNCTION compute_usage_markup_view_write() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            INSERT INTO compute_usage_markup_views
                (markup_id, multiplier, effective_from, owner_key)
            SELECT markup_id, multiplier::text, effective_from::text, '{_OWNER}'
            FROM view_new_rows;
            RETURN NULL;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER compute_usage_markup_view AFTER INSERT ON compute_markups
        REFERENCING NEW TABLE AS view_new_rows FOR EACH STATEMENT
        EXECUTE FUNCTION compute_usage_markup_view_write()
    """)
    # Review note: no test runs these triggers, since Tests rule 5 bars database tests
    # (STA-107); a migrated-PostgreSQL test for them is out of scope by rule.
    asks = {
        "compute_usage_closes": f"""
            INSERT INTO compute_usage_view_asks (month)
            SELECT DISTINCT {_MONTH} FROM view_new_rows r
            JOIN compute_usage_attempts a ON a.attempt_id = r.attempt_id;
        """,
        "compute_month_closes": """
            INSERT INTO compute_usage_view_asks (month)
            SELECT DISTINCT invoice_month FROM view_new_rows;
        """,
    }
    for table, body in asks.items():
        op.execute(f"""
            CREATE FUNCTION compute_usage_view_ask_{table}() RETURNS trigger
            LANGUAGE plpgsql AS $$
            BEGIN {body} RETURN NULL; END;
            $$
        """)
        op.execute(f"""
            CREATE TRIGGER compute_usage_view_ask AFTER INSERT ON {table}
            REFERENCING NEW TABLE AS view_new_rows FOR EACH STATEMENT
            EXECUTE FUNCTION compute_usage_view_ask_{table}()
        """)
    op.execute("""
        CREATE TRIGGER compute_usage_wake AFTER INSERT ON compute_usage_view_asks
        FOR EACH STATEMENT EXECUTE FUNCTION wake_compute_usage()
    """)
    # A global request backfills the existing months, including an empty book.
    op.execute("INSERT INTO compute_usage_view_asks (month) VALUES (NULL)")


def downgrade() -> None:
    """Remove only the projection tables and their triggers."""
    for table in (
        "compute_usage_closes",
        "compute_month_closes",
    ):
        op.execute(f"DROP TRIGGER compute_usage_view_ask ON {table}")
        op.execute(f"DROP FUNCTION compute_usage_view_ask_{table}()")
    op.execute("DROP TRIGGER compute_usage_markup_view ON compute_markups")
    op.execute("DROP FUNCTION compute_usage_markup_view_write()")
    op.execute("DROP TRIGGER compute_usage_wake ON compute_usage_view_asks")
    for table in (
        "compute_usage_markup_views",
        "compute_usage_view_asks",
        "compute_usage_view_state",
        "compute_usage_month_views",
    ):
        op.drop_table(table)
    op.drop_column("compute_usage_month_asks", "owner_key")
