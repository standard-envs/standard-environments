"""Keep each eligible attempt and a creator's pool in the leaderboard totals (STA-136).

Revision ID: 22fbb6d84e19.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY, JSONB

revision: str = "22fbb6d84e19"
down_revision: str | Sequence[str] | None = "f3a7c9e24b61"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ARRAYS = (
    ("solved", sa.Boolean()),
    ("order_started_at", sa.DateTime(timezone=True)),
    ("root_agent_job_ids", sa.Uuid()),
    ("root_finished_at", sa.DateTime(timezone=True)),
    ("task_ids", sa.Uuid()),
    ("ran_task_ids", sa.Uuid()),
    ("task_orgs", sa.Text()),
    ("family_names", sa.Text()),
    ("executed_versions", sa.Integer()),
    ("task_digests", sa.Text()),
    ("task_names", sa.Text()),
    ("job_ids", sa.Uuid()),
)
_KEY = ("owner_kind", "owner_id", "round_pool", "config_digest", "task_key")


def upgrade() -> None:
    """Empty the table, which nothing reads yet, for the start pass to refill with every
    attempt; key it by creator too."""
    op.execute("DELETE FROM leaderboard_task_totals")
    # Review finding (#3118, look the key's name up) does not hold: `db/base.py` names
    # every primary key `pk_%(table_name)s`, so 20261130's `op.f` and `create_all` both
    # give this one.
    op.drop_constraint("pk_leaderboard_task_totals", "leaderboard_task_totals")
    op.add_column(
        "leaderboard_task_totals",
        sa.Column("creator", sa.Text(), server_default="", nullable=False),
    )
    op.create_primary_key(
        "pk_leaderboard_task_totals",
        "leaderboard_task_totals",
        [*_KEY[:2], "creator", *_KEY[2:]],
    )
    # Review finding (old drains between Migrate and Deploy) stands as designed: their
    # insert fails these NOT NULL columns, so each drain rolls back and keeps its queued
    # row for the new release's start pass; a default would let them store rows without
    # attempts, which that pass never refills.
    op.add_column(
        "leaderboard_task_totals", sa.Column("config", JSONB(), nullable=False)
    )
    for name, item in _ARRAYS:
        op.add_column(
            "leaderboard_task_totals", sa.Column(name, ARRAY(item), nullable=False)
        )


def downgrade() -> None:
    """Empty the table again, which the drain refills as families score, and drop the
    attempt columns and the creator key."""
    op.execute("DELETE FROM leaderboard_task_totals")
    for name, _item in reversed(_ARRAYS):
        op.drop_column("leaderboard_task_totals", name)
    op.drop_column("leaderboard_task_totals", "config")
    op.drop_constraint("pk_leaderboard_task_totals", "leaderboard_task_totals")
    op.drop_column("leaderboard_task_totals", "creator")
    op.create_primary_key(
        "pk_leaderboard_task_totals", "leaderboard_task_totals", list(_KEY)
    )
