"""Reserve retained harness capacity before shared CAS writes."""

import sqlalchemy as sa
from alembic import op

revision = "b79d42e8a016"
down_revision = "f36b7a91c204"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Keep pending save charges durable across disconnects and worker restarts."""
    op.create_table(
        "harness_reservations",
        sa.Column("reservation_id", sa.Uuid(), primary_key=True),
        sa.Column(
            "owner_id", sa.Text(), sa.ForeignKey("users.user_id"), nullable=False
        ),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("digest", sa.Text(), nullable=False),
        sa.Column("provenance", sa.Text(), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
        sa.UniqueConstraint("owner_id", "name", "digest", "provenance"),
        sa.CheckConstraint("digest ~ '^sha256:[a-f0-9]{64}$'", name="digest_format"),
    )
    op.create_index(
        "ix_harness_reservations_owner", "harness_reservations", ["owner_id"]
    )


def downgrade() -> None:
    """Refuse to discard charges for potentially retained but unindexed archives."""
    if (
        op.get_bind()
        .execute(sa.text("SELECT 1 FROM harness_reservations LIMIT 1"))
        .first()
    ):
        raise RuntimeError("Cannot discard pending harness storage reservations")
    op.drop_table("harness_reservations")
