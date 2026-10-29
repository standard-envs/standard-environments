"""Store whether each trial and job is solved apart from its score, filled as
`score >= 1` (today's rule) until a family is re-projected through the reward map."""

import sqlalchemy as sa
from alembic import op

revision = "7c1d4e9a52b3"
down_revision = "e7a3c58d1b94"
branch_labels = None
depends_on = None

# Every family a harbor run touched, by the task it ran or a trial it recorded.
QUEUE_EVERY_FAMILY = (
    "INSERT INTO score_refresh_queue(task_org, task_name) "
    "SELECT t.org, t.name FROM tasks t JOIN job_submissions j "
    "ON j.task_id = t.task_id WHERE j.kind = 'harbor_run' "
    "UNION SELECT t.org, t.name FROM tasks t "
    "JOIN trials r ON r.task_id = t.task_id "
    "JOIN job_submissions j ON j.job_id = r.job_id WHERE j.kind = 'harbor_run'"
)

#: Membership and pipeline links decide a task's reward map row (`reward_rules`), so a
#: change re-projects the trials of each member task and of every fork made from it.
MEMBER_TRIALS = (
    "WITH RECURSIVE members(task_id) AS ({members}),"
    " tree(task_id, digest) AS (SELECT t.task_id, t.digest FROM members m"
    " JOIN tasks t ON t.task_id = m.task_id UNION SELECT f.task_id, f.digest"
    " FROM tree JOIN tasks f ON f.forked_from_digest = tree.digest)"
    " SELECT DISTINCT t.org, t.name, r.job_id FROM tree"
    " JOIN tasks t ON t.task_id = tree.task_id JOIN trials r ON r.task_id = t.task_id"
)
#: Per table `reward_keys` reads: its members query and the columns a change must touch.
MEMBERSHIP_SOURCES = {
    "canonical_dataset_tasks": (
        "SELECT c.task_id FROM changed c",
        "dataset_id, task_id",
    ),
    "dataset_pipeline_runs": (
        "SELECT m.task_id FROM changed c JOIN canonical_dataset_tasks m"
        " ON m.dataset_id = c.publication_dataset_id",
        "definition_id, publication_dataset_id",
    ),
    "dataset_pipeline_definitions": (
        "SELECT m.task_id FROM changed c JOIN dataset_pipeline_runs r"
        " ON r.definition_id = c.definition_id JOIN canonical_dataset_tasks m"
        " ON m.dataset_id = r.publication_dataset_id",
        "definition_id, catalog_dataset_id, family",
    ),
}
TRANSITIONS = {
    "INSERT": "NEW TABLE AS new_score_rows",
    "UPDATE": "OLD TABLE AS old_score_rows NEW TABLE AS new_score_rows",
    "DELETE": "OLD TABLE AS old_score_rows",
}


def _drop_membership_triggers() -> None:
    """Drop the score queue triggers on the reward map's membership tables."""
    for table in MEMBERSHIP_SOURCES:
        for event in TRANSITIONS:
            op.execute(
                f"DROP TRIGGER IF EXISTS score_refresh_{event.lower()} ON {table}"
            )


def upgrade() -> None:
    """Add `solved`, fill it from today's score, queue a member's trials when its
    dataset links change, and queue every family for the start-up pass."""
    op.add_column("trial_outcomes", sa.Column("solved", sa.Boolean(), nullable=True))
    op.execute(
        "UPDATE trial_outcomes SET solved = score_reward >= 1"
        " WHERE score_reward IS NOT NULL"
    )
    op.add_column("job_outcomes", sa.Column("solved", sa.Boolean(), nullable=True))
    op.execute(
        "UPDATE job_outcomes SET solved = best_display_reward >= 1"
        " WHERE best_display_reward IS NOT NULL"
    )
    _drop_membership_triggers()
    for table, (members, columns) in MEMBERSHIP_SOURCES.items():
        argument = MEMBER_TRIALS.format(members=members).replace("'", "''")
        for event, transition in TRANSITIONS.items():
            op.execute(
                f"CREATE TRIGGER score_refresh_{event.lower()} AFTER {event} ON {table}"
                f" REFERENCING {transition} FOR EACH STATEMENT"
                f" EXECUTE FUNCTION queue_score_refresh('{argument}', '{columns}')"
            )
    op.execute(QUEUE_EVERY_FAMILY)


def downgrade() -> None:
    """Drop the membership triggers and both `solved` columns; the earlier release's
    rule rebuilds the scores."""
    _drop_membership_triggers()
    op.drop_column("job_outcomes", "solved")
    op.drop_column("trial_outcomes", "solved")
    op.execute(QUEUE_EVERY_FAMILY)
