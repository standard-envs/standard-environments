"""Track whether each compute_prices row came from bill_export or catalog."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "b8c3e1a47d52"
down_revision: str | Sequence[str] | None = "f4b9c2e71a83"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ENUM = "compute_price_source"
_LABELS = ("bill_export", "catalog")


def upgrade() -> None:
    """Add compute_price_source enum, compute_prices.source column and source index."""
    # Review note (PR 3164): migration DB tests are barred by Tests rule 9 (no test DBs
    # or migration runs in tests); server_default="bill_export" tags all existing rows.
    bind = op.get_bind()
    postgresql.ENUM(*_LABELS, name=_ENUM).create(bind, checkfirst=False)
    op.add_column(
        "compute_prices",
        sa.Column(
            "source",
            postgresql.ENUM(*_LABELS, name=_ENUM, create_type=False),
            nullable=False,
            server_default="bill_export",
        ),
    )
    op.create_index(
        "ix_compute_prices_source_sku",
        "compute_prices",
        ["source", "sku", "region", "effective_from"],
    )
    op.create_check_constraint(
        op.f("ck_compute_usage_attempts_charge_requires_cost"),
        "compute_usage_attempts",
        "charge_micros_per_second IS NULL OR cost_micros_per_second IS NOT NULL",
    )


def downgrade() -> None:
    """Drop compute_prices.source, its index, enum, and charge_requires_cost check."""
    op.drop_constraint(
        op.f("ck_compute_usage_attempts_charge_requires_cost"),
        "compute_usage_attempts",
        type_="check",
    )
    op.drop_index("ix_compute_prices_source_sku", table_name="compute_prices")
    op.drop_column("compute_prices", "source")
    postgresql.ENUM(name=_ENUM).drop(op.get_bind(), checkfirst=False)
