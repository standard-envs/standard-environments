"""Give each live Community campaign the members added to its benchmark after it
started, as `follow_added_members` does from now on. Revision ID: 7d41c0e9a5b3."""

from alembic import op

revision = "7d41c0e9a5b3"
down_revision = "c3a9e4f1b726"
branch_labels = None
depends_on = None

LIVE = "status IN ('starting', 'filling', 'open') AND custom_benchmark_id IS NOT NULL"

#: Benchmarks, then campaigns, lock FOR UPDATE as member writers take them, so the
#: append's own fresh snapshot reads any version save that committed while it waited.
LOCKS = (
    f"""SELECT benchmark_id FROM custom_benchmarks WHERE benchmark_id IN (
        SELECT custom_benchmark_id FROM campaigns WHERE {LIVE}
    ) ORDER BY benchmark_id FOR UPDATE""",
    f"SELECT campaign_id FROM campaigns WHERE {LIVE} ORDER BY campaign_id FOR UPDATE",
)

#: Each untiled member (by org and name) goes after the last ordinal, in member order.
#: Review finding shown invalid: re-selecting live campaigns adds none LOCKS missed, as
#: one reserved since holds no tile until its `_pin` copies every member, so EXISTS
#: skips it or each family is already tiled; a locked campaign cannot leave `LIVE`.
APPEND = f"""
WITH live AS (
    SELECT campaign_id, custom_benchmark_id FROM campaigns WHERE {LIVE}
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
-- Review finding shown invalid: every live campaign's total equals its tile count
-- (read 2026-11-25), so adding the appended count matches `follow_added_members`.
UPDATE campaigns SET task_total = campaigns.task_total + grown.count,
    updated_at = now()
FROM (SELECT campaign_id, count(*) AS count FROM added GROUP BY campaign_id) grown
WHERE campaigns.campaign_id = grown.campaign_id
"""

BACKFILL = (*LOCKS, APPEND)


def upgrade() -> None:
    """Append the missing members to every live Community campaign once."""
    # Review finding answered: an add the old API commits before the deploy gets its
    # tile at that benchmark's next adding edit, which appends every missing family.
    for statement in BACKFILL:
        op.execute(statement)


def downgrade() -> None:
    """Keep the appended tiles: some may already be claimed, run or finished."""
