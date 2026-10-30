"""One shared row per image build a deployment's jobs wait on."""

import sqlalchemy as sa
from alembic import op

revision = "7c3d9e2a1b58"
down_revision = "5e2b8c1f9a47"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create `preparation_builds`."""
    op.create_table(
        "preparation_builds",
        sa.Column("deployment", sa.Text, primary_key=True),
        sa.Column("workflow_id", sa.Text, primary_key=True),
        sa.Column("kind", sa.Text, nullable=False),
        sa.Column("environment", sa.Text, nullable=True),
        sa.Column("exemplar_job_id", sa.Uuid, nullable=True),
        sa.Column("run_id", sa.Text, nullable=True),
        sa.Column("state", sa.Text, nullable=False),
        sa.Column("digest", sa.Text, nullable=True),
        sa.Column("error", sa.Text, nullable=True),
        sa.Column(
            "started_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint(
            "kind IN ('runner_image', 'image_publish')", name="preparation_kind_known"
        ),
        sa.CheckConstraint(
            "state IN ('building', 'ready', 'failed')", name="preparation_state_known"
        ),
        sa.CheckConstraint(
            "state <> 'ready' OR kind <> 'runner_image' OR digest IS NOT NULL",
            name="ready_runner_image_has_digest",
        ),
    )


def downgrade() -> None:
    """Drop `preparation_builds`."""
    op.drop_table("preparation_builds")
