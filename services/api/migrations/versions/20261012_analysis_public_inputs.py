"""Whether everything an analysis read is public: a round report that read a private
run is shown only to admins and its launcher."""

import sqlalchemy as sa
from alembic import op

revision = "b7d2e9f4c1a6"
down_revision = "a3f5c8e1d924"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add `analyses.public_inputs`; earlier round reports read only public runs."""
    op.add_column(
        "analyses",
        sa.Column(
            "public_inputs", sa.Boolean(), nullable=False, server_default=sa.true()
        ),
    )


def downgrade() -> None:
    """Drop `analyses.public_inputs`."""
    op.drop_column("analyses", "public_inputs")
