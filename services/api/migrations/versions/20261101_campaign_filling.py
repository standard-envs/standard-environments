"""Let a campaign fill before it runs: a `filling` status whose pledged jobs wait at
admission, and the time the last pledge fired them."""

import sqlalchemy as sa
from alembic import op

revision = "e4b7c2a91d36"
down_revision = "3e9b7c2d5a14"
branch_labels = None
depends_on = None

_BEFORE = "status IN ('starting', 'open', 'complete', 'ended')"
_AFTER = "status IN ('starting', 'filling', 'open', 'complete', 'ended')"
_CHECK = "ck_campaigns_status"
_SETUP = ["dataset_id", "harness", "harness_version", "provider", "model"]


def _setup_index(statuses: str) -> None:
    """Hold one live campaign per setup over the given statuses."""
    op.drop_index("uq_campaigns_open_setup", table_name="campaigns")
    op.create_index(
        "uq_campaigns_open_setup",
        "campaigns",
        _SETUP,
        unique=True,
        postgresql_where=sa.text(f"status IN ({statuses})"),
    )


def upgrade() -> None:
    """Add the status, widen the one-live-campaign index and add `fired_at`."""
    op.drop_constraint(op.f(_CHECK), "campaigns", type_="check")
    op.create_check_constraint(op.f(_CHECK), "campaigns", _AFTER)
    _setup_index("'starting', 'filling', 'open'")
    op.add_column(
        "campaigns", sa.Column("fired_at", sa.DateTime(timezone=True), nullable=True)
    )
    # Every campaign so far launched its first range as it started, so it fired then.
    op.execute(
        "UPDATE campaigns SET fired_at = created_at WHERE status <> 'starting'"
    )


def downgrade() -> None:
    """Earlier code holds no job back, so a filling campaign's pledges run as open."""
    op.execute("UPDATE campaigns SET status = 'open' WHERE status = 'filling'")
    op.drop_column("campaigns", "fired_at")
    _setup_index("'starting', 'open'")
    op.drop_constraint(op.f(_CHECK), "campaigns", type_="check")
    op.create_check_constraint(op.f(_CHECK), "campaigns", _BEFORE)
