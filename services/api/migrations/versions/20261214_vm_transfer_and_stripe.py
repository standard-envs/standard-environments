"""Add VM transfer byte columns to `compute_usage_measurements` and extend
`stripe_usage_deliveries` for `transfer_charge` ledger entries (ADR-0047, ADR-0048)."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "e6a4f1b2c908"
down_revision = "200c049c7344"
branch_labels = None
depends_on = None

_MEASUREMENT_BYTE_COLUMNS = (
    "cas_read_bytes",
    "registry_pull_bytes",
    "net_rx_bytes",
    "net_tx_bytes",
)


def upgrade() -> None:
    """Add nullable VM transfer byte columns and Stripe transfer delivery source."""
    for col in _MEASUREMENT_BYTE_COLUMNS:
        op.add_column(
            "compute_usage_measurements",
            sa.Column(col, sa.BigInteger(), nullable=True),
        )
        op.create_check_constraint(
            op.f(f"ck_compute_usage_measurements_{col}_non_negative"),
            "compute_usage_measurements",
            f"{col} IS NULL OR {col} >= 0",
        )

    op.alter_column(
        "stripe_usage_deliveries",
        "attempt_id",
        existing_type=sa.Uuid(),
        nullable=True,
    )
    op.add_column(
        "stripe_usage_deliveries",
        sa.Column("transfer_event_id", sa.Uuid(), nullable=True),
    )
    op.create_unique_constraint(
        op.f("uq_stripe_usage_deliveries_transfer_event_id"),
        "stripe_usage_deliveries",
        ["transfer_event_id"],
    )
    op.create_check_constraint(
        op.f("ck_stripe_usage_deliveries_exactly_one_source"),
        "stripe_usage_deliveries",
        "(attempt_id IS NOT NULL) <> (transfer_event_id IS NOT NULL)",
    )


def downgrade() -> None:
    """Drop VM transfer byte columns and Stripe transfer source when unpopulated."""
    op.execute(
        "LOCK TABLE compute_usage_measurements, stripe_usage_deliveries "
        "IN ACCESS EXCLUSIVE MODE"
    )
    # bounded: two read-only EXISTS probes stopping at the first populated row.
    op.execute(
        """
        DO $$ BEGIN
          IF EXISTS (
            SELECT 1 FROM compute_usage_measurements
            WHERE cas_read_bytes IS NOT NULL
               OR registry_pull_bytes IS NOT NULL
               OR net_rx_bytes IS NOT NULL
               OR net_tx_bytes IS NOT NULL
          ) OR EXISTS (
            SELECT 1 FROM stripe_usage_deliveries
            WHERE transfer_event_id IS NOT NULL
          ) THEN
            RAISE EXCEPTION
              'cannot discard VM transfer measurements or Stripe transfer deliveries';
          END IF;
        END $$
        """
    )

    op.drop_constraint(
        op.f("ck_stripe_usage_deliveries_exactly_one_source"),
        "stripe_usage_deliveries",
        type_="check",
    )
    op.drop_constraint(
        op.f("uq_stripe_usage_deliveries_transfer_event_id"),
        "stripe_usage_deliveries",
        type_="unique",
    )
    op.drop_column("stripe_usage_deliveries", "transfer_event_id")
    op.alter_column(
        "stripe_usage_deliveries",
        "attempt_id",
        existing_type=sa.Uuid(),
        nullable=False,
    )

    for col in reversed(_MEASUREMENT_BYTE_COLUMNS):
        op.drop_constraint(
            op.f(f"ck_compute_usage_measurements_{col}_non_negative"),
            "compute_usage_measurements",
            type_="check",
        )
        op.drop_column("compute_usage_measurements", col)
