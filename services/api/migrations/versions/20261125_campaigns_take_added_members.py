"""Give each live Community campaign the members added to its benchmark after it
started, as `follow_added_members` does from now on. Revision ID: 7d41c0e9a5b3."""

from alembic import op

revision = "7d41c0e9a5b3"
down_revision = "c3a9e4f1b726"
branch_labels = None
depends_on = None

#: One statement: lock the live campaigns in id order, append each member whose task
#: (org, name) has no tile after the last ordinal in member order, and count them; a
#: start not yet pinned is skipped, since its `_pin` copies every member.
BACKFILL = """
WITH live AS (
    SELECT campaign_id, custom_benchmark_id FROM campaigns
    WHERE custom_benchmark_id IS NOT NULL
      AND status IN ('starting', 'filling', 'open')
    ORDER BY campaign_id
    FOR UPDATE
), added AS (
    INSERT INTO campaign_tasks (campaign_id, task_id, ordinal, task_name, state)
    SELECT live.campaign_id, member.task_id,
        (SELECT coalesce(max(last.ordinal), -1) FROM campaign_tasks last
         WHERE last.campaign_id = live.campaign_id)
        + row_number() OVER (PARTITION BY live.campaign_id ORDER BY member.ordinal),
        task.name, 'open'
    FROM live
    JOIN custom_benchmark_tasks member
      ON member.benchmark_id = live.custom_benchmark_id
    JOIN tasks task
      ON task.task_id = member.task_id AND task.digest = member.task_digest
    WHERE EXISTS (
        SELECT 1 FROM campaign_tasks pinned WHERE pinned.campaign_id = live.campaign_id
    ) AND NOT EXISTS (
        SELECT 1 FROM campaign_tasks tile
        JOIN tasks tiled ON tiled.task_id = tile.task_id
        WHERE tile.campaign_id = live.campaign_id
          AND tiled.org = task.org AND tiled.name = task.name
    )
    RETURNING campaign_id
)
UPDATE campaigns SET task_total = campaigns.task_total + grown.count,
    updated_at = now()
FROM (SELECT campaign_id, count(*) AS count FROM added GROUP BY campaign_id) grown
WHERE campaigns.campaign_id = grown.campaign_id
"""


def upgrade() -> None:
    """Append the missing members to every live Community campaign once."""
    op.execute(BACKFILL)


def downgrade() -> None:
    """Keep the appended tiles: some may already be claimed, run or finished."""
