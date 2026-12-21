"""Keep observed Batch transfer bytes in attempt measurements."""

import sqlalchemy as sa
from alembic import op

revision = "be97a4d685c1"
down_revision = "1ae50c8d0c40"
branch_labels = None
depends_on = None

_COLUMNS = ("cas_read_bytes", "registry_pull_bytes", "net_rx_bytes", "net_tx_bytes")


def upgrade() -> None:
    """Add nullable byte counts and validate their nonnegative checks."""
    for column in _COLUMNS:
        name = f"ck_compute_usage_measurements_{column}_non_negative"
        op.add_column(
            "compute_usage_measurements",
            sa.Column(column, sa.BigInteger(), nullable=True),
            if_not_exists=True,
        )
        op.execute(
            f"ALTER TABLE compute_usage_measurements DROP CONSTRAINT IF EXISTS {name}"
        )
        op.create_check_constraint(
            op.f(name),
            "compute_usage_measurements",
            f"{column} IS NULL OR {column} >= 0",
            postgresql_not_valid=True,
        )
    with op.get_context().autocommit_block():
        for column in _COLUMNS:
            op.execute(
                "ALTER TABLE compute_usage_measurements VALIDATE CONSTRAINT "
                f"ck_compute_usage_measurements_{column}_non_negative"
            )


def downgrade() -> None:
    """Refuse to discard recorded byte counts, then remove empty columns."""
    op.execute("LOCK TABLE compute_usage_measurements IN ACCESS EXCLUSIVE MODE")
    # bounded: read-only EXISTS stops at first populated row; may scan the table.
    op.execute(
        """DO $$ BEGIN
          IF EXISTS (SELECT 1 FROM compute_usage_measurements
                     WHERE cas_read_bytes IS NOT NULL OR registry_pull_bytes IS NOT NULL
                        OR net_rx_bytes IS NOT NULL OR net_tx_bytes IS NOT NULL) THEN
            RAISE EXCEPTION 'cannot discard VM transfer measurements';
          END IF;
        END $$"""
    )
    for column in reversed(_COLUMNS):
        op.drop_constraint(
            op.f(f"ck_compute_usage_measurements_{column}_non_negative"),
            "compute_usage_measurements",
            type_="check",
        )
        op.drop_column("compute_usage_measurements", column)
