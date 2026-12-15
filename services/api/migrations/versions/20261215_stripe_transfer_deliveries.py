"""Extend `stripe_usage_deliveries` for `transfer_charge` ledger entries (ADR-0047)."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "c4e8a91b2d70"
down_revision = "a17ce025b84d"
branch_labels = None
depends_on = None

_XOR_CHECK = "ck_stripe_usage_deliveries_exactly_one_source"
_UQ_TRANSFER = "uq_stripe_usage_deliveries_transfer_event_id"


def upgrade() -> None:
    """Add nullable `transfer_event_id` with online unique index and XOR validation."""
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
    op.execute(
        f"ALTER TABLE stripe_usage_deliveries DROP CONSTRAINT IF EXISTS {_XOR_CHECK}"
    )
    op.create_check_constraint(
        op.f(_XOR_CHECK),
        "stripe_usage_deliveries",
        "(attempt_id IS NOT NULL) <> (transfer_event_id IS NOT NULL)",
        postgresql_not_valid=True,
    )

    # Commit short metadata locks, then build unique index and validate online.
    with op.get_context().autocommit_block():
        valid = (
            None
            if op.get_context().as_sql
            else op.get_bind()
            .execute(  # bounded: single-row pg_index lookup by index name
                sa.text(
                    "SELECT indisvalid FROM pg_index "
                    "WHERE indexrelid = to_regclass(:name)"
                ),
                {"name": _UQ_TRANSFER},
            )
            .scalar()
        )
        if valid is False:
            op.drop_index(
                _UQ_TRANSFER,
                table_name="stripe_usage_deliveries",
                postgresql_concurrently=True,
            )
        op.execute(
            f"CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS {_UQ_TRANSFER} "
            "ON stripe_usage_deliveries (transfer_event_id)"
        )
        # bounded: catalog lookup for one constraint name so reruns stay idempotent.
        op.execute(
            f"""
            DO $$ BEGIN
              IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname = '{_UQ_TRANSFER}'
                  AND conrelid = 'stripe_usage_deliveries'::regclass
              ) THEN
                ALTER TABLE stripe_usage_deliveries
                  ADD CONSTRAINT {_UQ_TRANSFER} UNIQUE USING INDEX {_UQ_TRANSFER};
              END IF;
            END $$
            """
        )
        op.execute(
            f"ALTER TABLE stripe_usage_deliveries VALIDATE CONSTRAINT {_XOR_CHECK}"
        )


def downgrade() -> None:
    """Drop Stripe transfer source columns and constraints when unpopulated."""
    op.execute("LOCK TABLE stripe_usage_deliveries IN ACCESS EXCLUSIVE MODE")
    # bounded: single read-only EXISTS probe stopping at the first populated row.
    op.execute(
        """
        DO $$ BEGIN
          IF EXISTS (
            SELECT 1 FROM stripe_usage_deliveries
            WHERE transfer_event_id IS NOT NULL OR attempt_id IS NULL
          ) THEN
            RAISE EXCEPTION 'cannot discard Stripe transfer deliveries';
          END IF;
        END $$
        """
    )

    op.drop_constraint(
        op.f(_XOR_CHECK),
        "stripe_usage_deliveries",
        type_="check",
    )
    op.drop_constraint(
        op.f(_UQ_TRANSFER),
        "stripe_usage_deliveries",
        type_="unique",
    )
    op.execute(f"DROP INDEX IF EXISTS {_UQ_TRANSFER}")
    op.drop_column("stripe_usage_deliveries", "transfer_event_id")
    op.alter_column(
        "stripe_usage_deliveries",
        "attempt_id",
        existing_type=sa.Uuid(),
        nullable=False,
    )
