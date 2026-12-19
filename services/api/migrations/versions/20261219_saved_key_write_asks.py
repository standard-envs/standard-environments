"""Keep the name and gateway for each in-flight first-use saved-key write."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f471c0a9e28b"
down_revision: str | Sequence[str] | None = "c8e4f2a1b7d9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _kinds(expression: str) -> None:
    """Replace the gateway ask kind constraint."""
    op.drop_constraint(
        op.f("ck_gateway_sync_asks_kind"), "gateway_sync_asks", type_="check"
    )
    op.create_check_constraint(
        op.f("ck_gateway_sync_asks_kind"), "gateway_sync_asks", expression
    )


def upgrade() -> None:
    """Store each first-use write's recovery information."""
    op.add_column(
        "gateway_sync_asks", sa.Column("saved_key_name", sa.Text(), nullable=True)
    )
    op.add_column(
        "gateway_sync_asks",
        sa.Column("hold_deadline_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "gateway_sync_asks",
        sa.Column("write_settled_at", sa.DateTime(timezone=True), nullable=True),
    )
    _kinds("kind IN ('saved_key', 'saved_key_write', 'se_key', 'record_switch')")
    op.create_check_constraint(
        op.f("ck_gateway_sync_asks_saved_key_write_fields"),
        "gateway_sync_asks",
        "kind <> 'saved_key_write' OR (gateway_id IS NOT NULL AND "
        "saved_key_name IS NOT NULL AND hold_deadline_at IS NOT NULL)",
    )


def downgrade() -> None:
    """Remove write tracking after pending first-use asks are settled."""
    op.drop_constraint(
        op.f("ck_gateway_sync_asks_saved_key_write_fields"),
        "gateway_sync_asks",
        type_="check",
    )
    _kinds("kind IN ('saved_key', 'se_key', 'record_switch')")
    op.drop_column("gateway_sync_asks", "write_settled_at")
    op.drop_column("gateway_sync_asks", "hold_deadline_at")
    op.drop_column("gateway_sync_asks", "saved_key_name")
