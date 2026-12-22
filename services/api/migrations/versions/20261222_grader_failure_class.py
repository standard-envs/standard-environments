"""A failed trial's class may be `grader`: its grading failed, not its agent."""

from alembic import op

revision = "c41d7e0f9a26"
down_revision = "a7c4e91f2b38"
branch_labels = None
depends_on = None

TABLE = "trial_outcomes"
NAME = "ck_trial_outcomes_failure_class"


def upgrade() -> None:
    """Widen the CHECK, validated after the swap's lock is released; the start-up pass
    `queue_failure_classes` re-projects the rows stored under the old rule."""
    op.execute(f"ALTER TABLE {TABLE} DROP CONSTRAINT IF EXISTS {NAME}")
    op.create_check_constraint(
        op.f(NAME),
        TABLE,
        "failure_class IN ('system','agent','grader')",
        postgresql_not_valid=True,
    )
    with op.get_context().autocommit_block():
        op.execute(f"ALTER TABLE {TABLE} VALIDATE CONSTRAINT {NAME}")


def downgrade() -> None:
    """Call grading failures the agent's again, as the older projector stores them."""
    op.drop_constraint(op.f(NAME), TABLE, type_="check")
    # bounded: failed grading rows only, 804 on production (2026-12-22)
    op.execute(
        f"UPDATE {TABLE} SET failure_class = 'agent' WHERE failure_class = 'grader'"
    )
    # Every row meets it after the update, and a downgrade never commits part way to
    # validate outside the lock (`test_no_downgrade_commits_part_way`).
    op.create_check_constraint(
        op.f(NAME),
        TABLE,
        "failure_class IN ('system','agent')",
        postgresql_not_valid=True,
    )
