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
    """Add nullable VM transfer byte columns and Stripe transfer delivery source.

    Every DDL step is idempotent so an interrupted rerun after the autocommit
    boundary safely finishes remaining `VALIDATE CONSTRAINT` calls. Every CHECK
    on an existing table is added `NOT VALID` and validated in an autocommit
    block so reads and attempt-close writes are never blocked by a full-table
    scan under `ACCESS EXCLUSIVE`.
    """
    for col in _MEASUREMENT_BYTE_COLUMNS:
        check_name = f"ck_compute_usage_measurements_{col}_non_negative"
        op.add_column(
            "compute_usage_measurements",
            sa.Column(col, sa.BigInteger(), nullable=True),
            if_not_exists=True,
        )
        op.execute(
            "ALTER TABLE compute_usage_measurements "
            f"DROP CONSTRAINT IF EXISTS {check_name}"
        )
        op.create_check_constraint(
            op.f(check_name),
            "compute_usage_measurements",
            f"{col} IS NULL OR {col} >= 0",
            postgresql_not_valid=True,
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
        if_not_exists=True,
    )
    xor_check = "ck_stripe_usage_deliveries_exactly_one_source"
    op.execute(
        f"ALTER TABLE stripe_usage_deliveries DROP CONSTRAINT IF EXISTS {xor_check}"
    )
    op.create_check_constraint(
        op.f(xor_check),
        "stripe_usage_deliveries",
        "(attempt_id IS NOT NULL) <> (transfer_event_id IS NOT NULL)",
        postgresql_not_valid=True,
    )

    uq_name = "uq_stripe_usage_deliveries_transfer_event_id"
    # The column/NOT VALID adds' exclusive locks end at this commit. Build the
    # unique index concurrently (no table lock blocking reads/writes), attach it
    # as the constraint using metadata-only USING INDEX, and validate all CHECK
    # constraints under SHARE UPDATE EXCLUSIVE.
    with op.get_context().autocommit_block():
        valid = (
            None
            if op.get_context().as_sql
            else op.get_bind()
            .execute(  # bounded: single-row pg_index catalog lookup by index name
                sa.text(
                    "SELECT indisvalid FROM pg_index "
                    "WHERE indexrelid = to_regclass(:name)"
                ),
                {"name": uq_name},
            )
            .scalar()
        )
        if valid is False:
            op.drop_index(
                uq_name,
                table_name="stripe_usage_deliveries",
                postgresql_concurrently=True,
            )
        op.execute(
            f"CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS {uq_name} "
            "ON stripe_usage_deliveries (transfer_event_id)"
        )
        # bounded: catalog lookup for one constraint name so reruns stay idempotent.
        op.execute(
            f"""
            DO $$ BEGIN
              IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname = '{uq_name}'
                  AND conrelid = 'stripe_usage_deliveries'::regclass
              ) THEN
                ALTER TABLE stripe_usage_deliveries
                  ADD CONSTRAINT {uq_name} UNIQUE USING INDEX {uq_name};
              END IF;
            END $$
            """
        )
        for col in _MEASUREMENT_BYTE_COLUMNS:
            check_name = f"ck_compute_usage_measurements_{col}_non_negative"
            op.execute(
                "ALTER TABLE compute_usage_measurements "
                f"VALIDATE CONSTRAINT {check_name}"
            )
        op.execute(
            f"ALTER TABLE stripe_usage_deliveries VALIDATE CONSTRAINT {xor_check}"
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
    op.execute("DROP INDEX IF EXISTS uq_stripe_usage_deliveries_transfer_event_id")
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
