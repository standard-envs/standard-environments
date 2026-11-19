"""Index SE key prefix, trace ids, timings, cache counts and error code on
gateway_call_records. Revision ID: 9a3c7e51d2f4."""

import sqlalchemy as sa
from alembic import op

revision = "9a3c7e51d2f4"
down_revision = "1c7f0a59e8b4"
branch_labels = None
depends_on = None

_INDEX = "ix_gateway_call_records_user_se_key_started"
_COLUMNS = (
    ("se_key_prefix", sa.Text()),
    ("trace_id", sa.Text()),
    ("traceparent", sa.Text()),
    ("error_code", sa.Text()),
    ("first_token_at", sa.DateTime(timezone=True)),
    ("ended_at", sa.DateTime(timezone=True)),
    ("cache_read_tokens", sa.BigInteger()),
    ("cache_write_tokens", sa.BigInteger()),
)


def upgrade() -> None:
    """Add nullable trace columns and build the partial SE-key index concurrently;
    pre-rollout notices keep nulls until the updated callback ships."""
    for name, column_type in _COLUMNS:
        op.add_column(
            "gateway_call_records",
            sa.Column(name, column_type, nullable=True),
            if_not_exists=True,
        )
    with op.get_context().autocommit_block():
        valid = (
            None
            if op.get_context().as_sql
            else op.get_bind()
            .execute(
                sa.text(
                    "SELECT indisvalid FROM pg_index "
                    "WHERE indexrelid = to_regclass(:name)"
                ),
                {"name": _INDEX},
            )
            .scalar()
        )
        if valid is False:
            op.drop_index(
                _INDEX,
                table_name="gateway_call_records",
                postgresql_concurrently=True,
            )
        op.create_index(
            _INDEX,
            "gateway_call_records",
            ["user_id", "se_key_prefix", "started_at"],
            postgresql_where=sa.text("se_key_prefix IS NOT NULL"),
            postgresql_concurrently=True,
            if_not_exists=True,
        )


def downgrade() -> None:
    """Drop the partial SE-key index and nullable trace columns transactionally."""
    op.drop_index(
        _INDEX,
        table_name="gateway_call_records",
        postgresql_where=sa.text("se_key_prefix IS NOT NULL"),
        if_exists=True,
    )
    for name, _ in reversed(_COLUMNS):
        op.drop_column("gateway_call_records", name)
