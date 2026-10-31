"""Index what each task's bundle declares, so search can filter on it."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY

revision = "a93e6b1f2c07"
down_revision = "3b7e1c94d2a6"
branch_labels = None
depends_on = None

COLUMNS = (
    ("declared_agent_timeout_sec", sa.Float),
    ("declared_cpus", sa.Integer),
    ("declared_memory_mb", sa.Integer),
    ("declared_gpus", sa.Integer),
    ("declared_mcp_servers", sa.Integer),
    ("declared_env_names", ARRAY(sa.Text)),
    ("declared_instruction_bytes", sa.BigInteger),
)


def upgrade() -> None:
    """Add the nullable columns; the worker's runtime sweep fills them."""
    for name, kind in COLUMNS:
        op.add_column("tasks", sa.Column(name, kind))


def downgrade() -> None:
    """Remove the columns; every value is read again from the bundle."""
    for name, _ in reversed(COLUMNS):
        op.drop_column("tasks", name)
