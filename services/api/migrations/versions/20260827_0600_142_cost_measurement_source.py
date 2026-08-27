"""142: record which retained artifact measured trial cost.

Revision ID: 142a1b2c3d4e
Revises: 136a1b2c3d4e
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "142a1b2c3d4e"
down_revision: str | None = "136a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_SOURCE = sa.Enum(
    "harbor_context",
    "atif_final_metrics",
    "model_gateway_snapshot",
    name="cost_measurement_source",
)
_TABLES = ("trials", "cost_attribution")


def upgrade() -> None:
    _SOURCE.create(op.get_bind(), checkfirst=True)
    for table in _TABLES:
        op.add_column(table, sa.Column("cost_measurement_source", _SOURCE))
        op.execute(
            f"UPDATE {table} SET cost_measurement_source = 'harbor_context' "
            "WHERE cost_usd IS NOT NULL"
        )
        # 110 installed a deferred AFTER UPDATE guard on trials. PostgreSQL
        # will not ALTER a table while that trigger still has queued events,
        # so validate the backfill before adding the shape constraint. This is
        # the same populated-upgrade barrier used by migration 103.
        op.execute("SET CONSTRAINTS ALL IMMEDIATE")
        op.create_check_constraint(
            op.f(f"ck_{table}_cost_measurement_source_shape"),
            table,
            "(cost_usd IS NULL) = (cost_measurement_source IS NULL)",
        )


def downgrade() -> None:
    for table in reversed(_TABLES):
        op.drop_constraint(
            op.f(f"ck_{table}_cost_measurement_source_shape"),
            table,
            type_="check",
        )
        op.drop_column(table, "cost_measurement_source")
    _SOURCE.drop(op.get_bind(), checkfirst=True)
