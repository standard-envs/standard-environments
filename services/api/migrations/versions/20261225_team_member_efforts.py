"""Keep the effort each of a team's agents ran at, and ask for its run when an agent's
row changes (STA-1591). Revision ID: c4a7e19d35f2."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c4a7e19d35f2"
down_revision: str | None = "e2a64c0b97f3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "trial_team_members"
#: The `trial_team_members` ask of `services/run_list_rows.py`, frozen as installed.
FUNCTION = """CREATE FUNCTION run_list_ask_trial_team_members() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        WITH RECURSIVE lineage(job_id) AS (
        SELECT seed.job_id FROM (SELECT asked.job_id FROM ask_new_rows r
        CROSS JOIN LATERAL (SELECT t.job_id FROM trials t WHERE t.trial_id = r.trial_id) AS asked(job_id)) AS seed(job_id)
        UNION
        SELECT step.job_id FROM lineage walked
        CROSS JOIN LATERAL (
    SELECT s.retry_of_job_id FROM job_submissions s WHERE s.job_id = walked.job_id
    UNION ALL SELECT s.source_agent_job_id FROM job_submissions s
        WHERE s.job_id = walked.job_id
    UNION ALL SELECT t.job_id FROM job_submissions s
        JOIN trials t ON t.trial_id = s.retry_of_trial_id WHERE s.job_id = walked.job_id
    UNION ALL SELECT s.job_id FROM job_submissions s
        WHERE s.retry_of_job_id = walked.job_id
    UNION ALL SELECT s.job_id FROM job_submissions s
        WHERE s.source_agent_job_id = walked.job_id
    UNION ALL SELECT s.job_id FROM trials t
        JOIN job_submissions s ON s.retry_of_trial_id = t.trial_id
        WHERE t.job_id = walked.job_id
    UNION ALL SELECT a.predecessor_job_id FROM run_group_attempt_executions a
        WHERE a.job_id = walked.job_id
    UNION ALL SELECT peer.job_id FROM run_group_attempt_executions a
        JOIN run_group_attempt_executions peer ON peer.slot_id = a.slot_id
        WHERE a.job_id = walked.job_id) AS step(job_id)
        WHERE step.job_id IS NOT NULL
    )
    INSERT INTO run_list_asks (job_id)
    SELECT job_id FROM lineage WHERE job_id IS NOT NULL
    ON CONFLICT (job_id, asked_in) DO NOTHING;
    ELSIF TG_OP = 'DELETE' THEN
        WITH RECURSIVE lineage(job_id) AS (
        SELECT seed.job_id FROM (SELECT asked.job_id FROM ask_old_rows r
        CROSS JOIN LATERAL (SELECT t.job_id FROM trials t WHERE t.trial_id = r.trial_id) AS asked(job_id)) AS seed(job_id)
        UNION
        SELECT step.job_id FROM lineage walked
        CROSS JOIN LATERAL (
    SELECT s.retry_of_job_id FROM job_submissions s WHERE s.job_id = walked.job_id
    UNION ALL SELECT s.source_agent_job_id FROM job_submissions s
        WHERE s.job_id = walked.job_id
    UNION ALL SELECT t.job_id FROM job_submissions s
        JOIN trials t ON t.trial_id = s.retry_of_trial_id WHERE s.job_id = walked.job_id
    UNION ALL SELECT s.job_id FROM job_submissions s
        WHERE s.retry_of_job_id = walked.job_id
    UNION ALL SELECT s.job_id FROM job_submissions s
        WHERE s.source_agent_job_id = walked.job_id
    UNION ALL SELECT s.job_id FROM trials t
        JOIN job_submissions s ON s.retry_of_trial_id = t.trial_id
        WHERE t.job_id = walked.job_id
    UNION ALL SELECT a.predecessor_job_id FROM run_group_attempt_executions a
        WHERE a.job_id = walked.job_id
    UNION ALL SELECT peer.job_id FROM run_group_attempt_executions a
        JOIN run_group_attempt_executions peer ON peer.slot_id = a.slot_id
        WHERE a.job_id = walked.job_id) AS step(job_id)
        WHERE step.job_id IS NOT NULL
    )
    INSERT INTO run_list_asks (job_id)
    SELECT job_id FROM lineage WHERE job_id IS NOT NULL
    ON CONFLICT (job_id, asked_in) DO NOTHING;
    ELSE
        WITH RECURSIVE lineage(job_id) AS (
        SELECT seed.job_id FROM (SELECT asked.job_id FROM (SELECT o.* FROM ask_old_rows o WHERE NOT EXISTS (
        SELECT 1 FROM ask_new_rows twin WHERE twin.trial_id = o.trial_id AND twin.seat_name = o.seat_name
            AND ROW(twin.observed_reasoning, twin.planned_cli, twin.planned_reasoning) IS NOT DISTINCT FROM ROW(o.observed_reasoning, o.planned_cli, o.planned_reasoning))) r
        CROSS JOIN LATERAL (SELECT t.job_id FROM trials t WHERE t.trial_id = r.trial_id) AS asked(job_id)
        UNION SELECT asked.job_id FROM (SELECT n.* FROM ask_new_rows n WHERE NOT EXISTS (
        SELECT 1 FROM ask_old_rows twin WHERE twin.trial_id = n.trial_id AND twin.seat_name = n.seat_name
            AND ROW(twin.observed_reasoning, twin.planned_cli, twin.planned_reasoning) IS NOT DISTINCT FROM ROW(n.observed_reasoning, n.planned_cli, n.planned_reasoning))) r
        CROSS JOIN LATERAL (SELECT t.job_id FROM trials t WHERE t.trial_id = r.trial_id) AS asked(job_id)) AS seed(job_id)
        UNION
        SELECT step.job_id FROM lineage walked
        CROSS JOIN LATERAL (
    SELECT s.retry_of_job_id FROM job_submissions s WHERE s.job_id = walked.job_id
    UNION ALL SELECT s.source_agent_job_id FROM job_submissions s
        WHERE s.job_id = walked.job_id
    UNION ALL SELECT t.job_id FROM job_submissions s
        JOIN trials t ON t.trial_id = s.retry_of_trial_id WHERE s.job_id = walked.job_id
    UNION ALL SELECT s.job_id FROM job_submissions s
        WHERE s.retry_of_job_id = walked.job_id
    UNION ALL SELECT s.job_id FROM job_submissions s
        WHERE s.source_agent_job_id = walked.job_id
    UNION ALL SELECT s.job_id FROM trials t
        JOIN job_submissions s ON s.retry_of_trial_id = t.trial_id
        WHERE t.job_id = walked.job_id
    UNION ALL SELECT a.predecessor_job_id FROM run_group_attempt_executions a
        WHERE a.job_id = walked.job_id
    UNION ALL SELECT peer.job_id FROM run_group_attempt_executions a
        JOIN run_group_attempt_executions peer ON peer.slot_id = a.slot_id
        WHERE a.job_id = walked.job_id) AS step(job_id)
        WHERE step.job_id IS NOT NULL
    )
    INSERT INTO run_list_asks (job_id)
    SELECT job_id FROM lineage WHERE job_id IS NOT NULL
    ON CONFLICT (job_id, asked_in) DO NOTHING;
    END IF;
    RETURN NULL;
END;
$$"""  # noqa: E501
TRIGGERS = (
    "CREATE TRIGGER run_list_ask_insert AFTER INSERT ON trial_team_members\n    REFERENCING NEW TABLE AS ask_new_rows FOR EACH STATEMENT EXECUTE FUNCTION run_list_ask_trial_team_members()",  # noqa: E501
    "CREATE TRIGGER run_list_ask_delete AFTER DELETE ON trial_team_members\n    REFERENCING OLD TABLE AS ask_old_rows FOR EACH STATEMENT EXECUTE FUNCTION run_list_ask_trial_team_members()",  # noqa: E501
    "CREATE TRIGGER run_list_ask_update AFTER UPDATE ON trial_team_members\n    REFERENCING OLD TABLE AS ask_old_rows NEW TABLE AS ask_new_rows FOR EACH STATEMENT EXECUTE FUNCTION run_list_ask_trial_team_members()",  # noqa: E501
)
_NAMES = ("run_list_ask_insert", "run_list_ask_delete", "run_list_ask_update")


def upgrade() -> None:
    """Add the empty column, then the ask, with JIT off like every ask function."""
    # bounded: sets session-local lock_timeout matching MIGRATION_LOCK_TIMEOUT_SECONDS.
    op.execute("SET LOCAL lock_timeout = '2s'")
    op.add_column(_TABLE, sa.Column("observed_reasoning", sa.Text(), nullable=True))
    op.execute(FUNCTION)
    op.execute("ALTER FUNCTION run_list_ask_trial_team_members() SET jit = off")
    for statement in TRIGGERS:
        op.execute(statement)


def downgrade() -> None:
    """Remove the ask and the column."""
    # bounded: sets session-local lock_timeout matching MIGRATION_LOCK_TIMEOUT_SECONDS.
    op.execute("SET LOCAL lock_timeout = '2s'")
    for name in _NAMES:
        op.execute(f"DROP TRIGGER {name} ON {_TABLE}")
    op.execute("DROP FUNCTION run_list_ask_trial_team_members()")
    op.drop_column(_TABLE, "observed_reasoning")
