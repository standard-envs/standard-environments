"""Persist AWS rejection codes and enforce one live acquisition per job+phase.

Ticket 229 (PR 248 review, deferred). A raw UNIQUE(job_id, phase) rejects the
AWS region-fallback retry, which deliberately keeps the superseded slot row
for audit and reconciliation. `active` marks the current row; the partial
index enforces uniqueness only among active rows. The newest-wins backfill
below resolves any fallback history already in the table before the index is
added, and refuses with a clear message rather than failing mid-ALTER if it
ever cannot.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "a5b4c3d2e106"
down_revision = "a5b4c3d2e105"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "aws_allocations",
        sa.Column(
            "errors", postgresql.ARRAY(sa.Text()), nullable=False, server_default="{}"
        ),
    )
    op.add_column(
        "aws_allocation_slots",
        sa.Column("active", sa.Boolean(), nullable=False, server_default=sa.true()),
    )
    bind = op.get_bind()
    bind.execute(
        sa.text(
            "UPDATE aws_allocation_slots AS slot "
            "SET active = (ranked.rank = 1) "
            "FROM ("
            "  SELECT slot.job_id, slot.allocation_id, "
            "    row_number() OVER ("
            "      PARTITION BY slot.job_id, slot.phase "
            "      ORDER BY alloc.created_at DESC, slot.allocation_id DESC"
            "    ) AS rank "
            "  FROM aws_allocation_slots AS slot "
            "  JOIN aws_allocations AS alloc "
            "    ON alloc.allocation_id = slot.allocation_id"
            ") AS ranked "
            "WHERE slot.job_id = ranked.job_id "
            "AND slot.allocation_id = ranked.allocation_id"
        )
    )
    duplicates = bind.execute(
        sa.text(
            "SELECT count(*) FROM ("
            "  SELECT job_id, phase FROM aws_allocation_slots "
            "  WHERE active GROUP BY job_id, phase HAVING count(*) > 1"
            ") AS ambiguous"
        )
    ).scalar_one()
    if duplicates:
        raise RuntimeError(
            f"{duplicates} (job_id, phase) pairs still have more than one "
            "active allocation slot after the newest-wins backfill. Inspect "
            "aws_allocation_slots joined to aws_allocations for those pairs, "
            "decide which allocation is current, and manually UPDATE "
            "aws_allocation_slots SET active = false on the others before "
            "re-running this migration. Refusing rather than failing "
            "mid-ALTER on the new index."
        )
    op.create_index(
        "ix_aws_allocation_slots_active_job_phase",
        "aws_allocation_slots",
        ["job_id", "phase"],
        unique=True,
        postgresql_where=sa.text("active"),
    )


def downgrade() -> None:
    op.drop_index(
        "ix_aws_allocation_slots_active_job_phase", table_name="aws_allocation_slots"
    )
    op.drop_column("aws_allocation_slots", "active")
    op.drop_column("aws_allocations", "errors")
