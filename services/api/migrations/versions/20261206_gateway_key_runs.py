"""Store gateway call aggregates for saved-key runs."""

import sqlalchemy as sa
from alembic import op

revision = "de5987a61b42"
down_revision = "3d4d76e7d34b"
branch_labels = None
depends_on = None

_RUN_INDEX = "ix_gateway_call_records_user_se_key_run_summary"


def upgrade() -> None:
    """Add the run marker and aggregate table without changing existing rows."""
    op.add_column(
        "gateway_call_records",
        sa.Column("run_summary_id", sa.Text()),
        if_not_exists=True,
    )
    op.create_table(
        "gateway_key_runs",
        sa.Column("user_id", sa.Text(), nullable=False),
        sa.Column("se_key_prefix", sa.Text(), nullable=False),
        sa.Column("run_id", sa.Text(), nullable=False),
        sa.Column("has_session", sa.Boolean(), nullable=False),
        sa.Column("call_count", sa.BigInteger(), nullable=False),
        sa.Column("prompt_tokens", sa.BigInteger(), nullable=False),
        sa.Column("prompt_tokens_known", sa.BigInteger(), nullable=False),
        sa.Column("completion_tokens", sa.BigInteger(), nullable=False),
        sa.Column("completion_tokens_known", sa.BigInteger(), nullable=False),
        sa.Column("cache_read_tokens", sa.BigInteger(), nullable=False),
        sa.Column("cache_read_tokens_known", sa.BigInteger(), nullable=False),
        sa.Column("cache_write_tokens", sa.BigInteger(), nullable=False),
        sa.Column("cache_write_tokens_known", sa.BigInteger(), nullable=False),
        sa.Column("cost_usd", sa.Numeric(), nullable=False),
        sa.Column("cost_usd_known", sa.BigInteger(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True)),
        sa.Column("ended_at", sa.DateTime(timezone=True)),
        sa.PrimaryKeyConstraint("user_id", "se_key_prefix", "run_id"),
        if_not_exists=True,
    )
    op.create_index(
        "ix_gateway_key_runs_user_se_key_started_run",
        "gateway_key_runs",
        [
            "user_id",
            "se_key_prefix",
            sa.text("started_at DESC NULLS LAST"),
            sa.text("run_id DESC"),
        ],
        if_not_exists=True,
    )
    # Build on the populated call index concurrently, as in the trace-field migration.
    with op.get_context().autocommit_block():
        valid = (
            None
            if op.get_context().as_sql
            else op.get_bind()
            .execute(  # bounded: one catalog lookup by index name
                sa.text(
                    "SELECT indisvalid FROM pg_index "
                    "WHERE indexrelid = to_regclass(:name)"
                ),
                {"name": _RUN_INDEX},
            )
            .scalar()
        )
        if valid is False:
            op.drop_index(
                _RUN_INDEX,
                table_name="gateway_call_records",
                postgresql_concurrently=True,
            )
        op.create_index(
            _RUN_INDEX,
            "gateway_call_records",
            ["user_id", "se_key_prefix", "run_summary_id"],
            postgresql_where=sa.text("run_summary_id IS NOT NULL"),
            postgresql_concurrently=True,
            if_not_exists=True,
        )


def downgrade() -> None:
    """Remove the aggregate table and run marker."""
    op.drop_index(
        "ix_gateway_key_runs_user_se_key_started_run", table_name="gateway_key_runs"
    )
    op.drop_table("gateway_key_runs")
    op.drop_index(
        _RUN_INDEX,
        table_name="gateway_call_records",
        if_exists=True,
    )
    op.drop_column("gateway_call_records", "run_summary_id")
