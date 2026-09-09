"""Index the immutable task source-build policy (GE-265)."""

from alembic import op
import sqlalchemy as sa

revision = "265a1b2c3d4e"
down_revision = "a5b4c3d2e105"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("tasks", sa.Column("runtime_image_policy", sa.Text(), nullable=True))
    op.create_check_constraint(
        "runtime_image_policy", "tasks",
        "runtime_image_policy IS NULL OR runtime_image_policy = 'on_demand'",
    )


def downgrade() -> None:
    op.drop_constraint("runtime_image_policy", "tasks", type_="check")
    op.drop_column("tasks", "runtime_image_policy")
