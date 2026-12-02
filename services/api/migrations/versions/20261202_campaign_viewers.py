"""Store campaign viewer rows and the starter's may-end answer for Zero.

Revision ID: c4e8a1d6f2b9
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "c4e8a1d6f2b9"
down_revision: str | Sequence[str] | None = "c7b82a30e491"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: Every user a campaign's board can show: its starter, a run group's submitter, a tile's
#: claimer. The same people `_read` and `_alone_in` look at.
_BOARD_VIEWERS = """(
    SELECT campaign_id, started_by AS user_id FROM campaigns
    UNION
    SELECT campaign_id, submitted_by FROM run_groups WHERE campaign_id IS NOT NULL
    UNION
    SELECT campaign_id, contributor_user_id FROM campaign_tasks
        WHERE contributor_user_id IS NOT NULL
)"""

#: The per-viewer row REST's `_read` builds: the contributor hash, the viewer's run
#: groups in id order, and whether they started the campaign.
BACKFILL_VIEWERS = f"""
INSERT INTO campaign_viewers (campaign_id, user_id, contributor_ref, group_ids, is_starter)
SELECT c.campaign_id, v.user_id,
    left(encode(sha256(convert_to(c.campaign_id::text || ':' || v.user_id, 'UTF8')), 'hex'), 16),
    COALESCE((
        SELECT jsonb_agg(g.group_id::text ORDER BY g.group_id)
        FROM run_groups g
        WHERE g.campaign_id = c.campaign_id AND g.submitted_by = v.user_id
    ), '[]'::jsonb),
    v.user_id = c.started_by
FROM campaigns c
JOIN {_BOARD_VIEWERS} v ON v.campaign_id = c.campaign_id
ON CONFLICT (campaign_id, user_id) DO NOTHING
"""

#: `_may_end` for the starter: filling always, open only while no other group or claim
#: exists; every other status is not live, so it does not end.
BACKFILL_STARTER_MAY_END = """
UPDATE campaigns c SET starter_may_end =
    c.status = 'filling' OR (
        c.status = 'open'
        AND NOT EXISTS (
            SELECT 1 FROM run_groups g
            WHERE g.campaign_id = c.campaign_id AND g.submitted_by <> c.started_by
        )
        AND NOT EXISTS (
            SELECT 1 FROM campaign_tasks t
            WHERE t.campaign_id = c.campaign_id
                AND t.contributor_user_id IS NOT NULL
                AND t.contributor_user_id <> c.started_by
                AND NOT (t.state = 'finished' AND t.claimed_at IS NULL)
        )
    )
"""


def upgrade() -> None:
    """Add the starter answer and every viewer's board facts, seeded from REST's rule."""
    op.add_column(
        "campaigns",
        # No server default: a campaign the old API writes during the rolling deploy
        # keeps NULL, which the board reads as "not computed" and asks REST instead.
        sa.Column("starter_may_end", sa.Boolean(), nullable=True),
    )
    op.create_table(
        "campaign_viewers",
        sa.Column("campaign_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Text(), nullable=False),
        sa.Column("contributor_ref", sa.Text(), nullable=False),
        sa.Column(
            "group_ids",
            JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "is_starter", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
        sa.ForeignKeyConstraint(
            ["campaign_id"], ["campaigns.campaign_id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.user_id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("campaign_id", "user_id"),
    )
    op.create_index("ix_campaign_viewers_user", "campaign_viewers", ["user_id"])
    op.execute(BACKFILL_VIEWERS)
    op.execute(BACKFILL_STARTER_MAY_END)


def downgrade() -> None:
    """Drop the viewer rows and the starter answer."""
    op.drop_index("ix_campaign_viewers_user", table_name="campaign_viewers")
    op.drop_table("campaign_viewers")
    op.drop_column("campaigns", "starter_may_end")
