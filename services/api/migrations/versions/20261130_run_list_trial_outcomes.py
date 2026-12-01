"""Ask for a run when its stored trial outcomes change, and publish the outcomes each
run part carries. Revision ID: 5d81c3f9a2b7."""

from alembic import op

revision = "5d81c3f9a2b7"
down_revision = "d2f7a9c4e6b1"
branch_labels = None
depends_on = None

#: A frozen copy of the `trial_outcomes` row of `services/run_list_rows.py`'s
#: `ASK_TABLES`, held equal by `test_the_outcome_migration_installs_the_live_ask`.
ASK_TABLES = (
    (
        "trial_outcomes",
        "SELECT {r}.job_id",
        (
            "display_reward",
            "eligible",
            "evaluation_config_digest",
            "root_trial_id",
            "score_reward",
            "solved",
            "task_id",
        ),
    ),
)
FUNCTION = """CREATE FUNCTION run_list_ask_trial_outcomes() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        WITH RECURSIVE lineage(job_id) AS (
        SELECT seed.job_id FROM (SELECT asked.job_id FROM ask_new_rows r
        CROSS JOIN LATERAL (SELECT r.job_id) AS asked(job_id)) AS seed(job_id)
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
        CROSS JOIN LATERAL (SELECT r.job_id) AS asked(job_id)) AS seed(job_id)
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
        SELECT 1 FROM ask_new_rows twin WHERE twin.trial_id = o.trial_id
            AND ROW(twin.display_reward, twin.eligible, twin.evaluation_config_digest, twin.root_trial_id, twin.score_reward, twin.solved, twin.task_id) IS NOT DISTINCT FROM ROW(o.display_reward, o.eligible, o.evaluation_config_digest, o.root_trial_id, o.score_reward, o.solved, o.task_id))) r
        CROSS JOIN LATERAL (SELECT r.job_id) AS asked(job_id)
        UNION SELECT asked.job_id FROM (SELECT n.* FROM ask_new_rows n WHERE NOT EXISTS (
        SELECT 1 FROM ask_old_rows twin WHERE twin.trial_id = n.trial_id
            AND ROW(twin.display_reward, twin.eligible, twin.evaluation_config_digest, twin.root_trial_id, twin.score_reward, twin.solved, twin.task_id) IS NOT DISTINCT FROM ROW(n.display_reward, n.eligible, n.evaluation_config_digest, n.root_trial_id, n.score_reward, n.solved, n.task_id))) r
        CROSS JOIN LATERAL (SELECT r.job_id) AS asked(job_id)) AS seed(job_id)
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
#: The `trial_grades` ask after and before it watched `grading_job_id`, which the
#: outcome grades now read; held to the live generator by the grades-ask test.
GRADES_ASK = """CREATE OR REPLACE FUNCTION run_list_ask_trial_grades() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        WITH RECURSIVE lineage(job_id) AS (
        SELECT seed.job_id FROM (SELECT asked.job_id FROM ask_new_rows r
        CROSS JOIN LATERAL (SELECT t.job_id FROM trials t WHERE t.trial_id = r.grade_trial_id
        UNION ALL SELECT t.job_id FROM trials t WHERE t.trial_id = r.run_trial_id) AS asked(job_id)) AS seed(job_id)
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
        CROSS JOIN LATERAL (SELECT t.job_id FROM trials t WHERE t.trial_id = r.grade_trial_id
        UNION ALL SELECT t.job_id FROM trials t WHERE t.trial_id = r.run_trial_id) AS asked(job_id)) AS seed(job_id)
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
        SELECT 1 FROM ask_new_rows twin WHERE twin.grade_trial_id = o.grade_trial_id
            AND ROW(twin.grading_job_id, twin.run_trial_id) IS NOT DISTINCT FROM ROW(o.grading_job_id, o.run_trial_id))) r
        CROSS JOIN LATERAL (SELECT t.job_id FROM trials t WHERE t.trial_id = r.grade_trial_id
        UNION ALL SELECT t.job_id FROM trials t WHERE t.trial_id = r.run_trial_id) AS asked(job_id)
        UNION SELECT asked.job_id FROM (SELECT n.* FROM ask_new_rows n WHERE NOT EXISTS (
        SELECT 1 FROM ask_old_rows twin WHERE twin.grade_trial_id = n.grade_trial_id
            AND ROW(twin.grading_job_id, twin.run_trial_id) IS NOT DISTINCT FROM ROW(n.grading_job_id, n.run_trial_id))) r
        CROSS JOIN LATERAL (SELECT t.job_id FROM trials t WHERE t.trial_id = r.grade_trial_id
        UNION ALL SELECT t.job_id FROM trials t WHERE t.trial_id = r.run_trial_id) AS asked(job_id)) AS seed(job_id)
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
GRADES_ASK_BEFORE = """CREATE OR REPLACE FUNCTION run_list_ask_trial_grades() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        WITH RECURSIVE lineage(job_id) AS (
        SELECT seed.job_id FROM (SELECT asked.job_id FROM ask_new_rows r
        CROSS JOIN LATERAL (SELECT t.job_id FROM trials t WHERE t.trial_id = r.grade_trial_id
        UNION ALL SELECT t.job_id FROM trials t WHERE t.trial_id = r.run_trial_id) AS asked(job_id)) AS seed(job_id)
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
        CROSS JOIN LATERAL (SELECT t.job_id FROM trials t WHERE t.trial_id = r.grade_trial_id
        UNION ALL SELECT t.job_id FROM trials t WHERE t.trial_id = r.run_trial_id) AS asked(job_id)) AS seed(job_id)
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
        SELECT 1 FROM ask_new_rows twin WHERE twin.grade_trial_id = o.grade_trial_id
            AND ROW(twin.run_trial_id) IS NOT DISTINCT FROM ROW(o.run_trial_id))) r
        CROSS JOIN LATERAL (SELECT t.job_id FROM trials t WHERE t.trial_id = r.grade_trial_id
        UNION ALL SELECT t.job_id FROM trials t WHERE t.trial_id = r.run_trial_id) AS asked(job_id)
        UNION SELECT asked.job_id FROM (SELECT n.* FROM ask_new_rows n WHERE NOT EXISTS (
        SELECT 1 FROM ask_old_rows twin WHERE twin.grade_trial_id = n.grade_trial_id
            AND ROW(twin.run_trial_id) IS NOT DISTINCT FROM ROW(n.run_trial_id))) r
        CROSS JOIN LATERAL (SELECT t.job_id FROM trials t WHERE t.trial_id = r.grade_trial_id
        UNION ALL SELECT t.job_id FROM trials t WHERE t.trial_id = r.run_trial_id) AS asked(job_id)) AS seed(job_id)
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
    "CREATE TRIGGER run_list_ask_insert AFTER INSERT ON trial_outcomes\n    REFERENCING NEW TABLE AS ask_new_rows FOR EACH STATEMENT EXECUTE FUNCTION run_list_ask_trial_outcomes()",  # noqa: E501
    "CREATE TRIGGER run_list_ask_delete AFTER DELETE ON trial_outcomes\n    REFERENCING OLD TABLE AS ask_old_rows FOR EACH STATEMENT EXECUTE FUNCTION run_list_ask_trial_outcomes()",  # noqa: E501
    "CREATE TRIGGER run_list_ask_update AFTER UPDATE ON trial_outcomes\n    REFERENCING OLD TABLE AS ask_old_rows NEW TABLE AS ask_new_rows FOR EACH STATEMENT EXECUTE FUNCTION run_list_ask_trial_outcomes()",  # noqa: E501
)
_NAMES = ("run_list_ask_insert", "run_list_ask_delete", "run_list_ask_update")


def upgrade() -> None:
    """Install the ask and the grades ask with JIT off like every ask function, then
    derive and index the outcomes each run part carries."""
    op.execute(FUNCTION)
    op.execute("ALTER FUNCTION run_list_ask_trial_outcomes() SET jit = off")
    for statement in TRIGGERS:
        op.execute(statement)
    op.execute(GRADES_ASK)
    op.execute("ALTER FUNCTION run_list_ask_trial_grades() SET jit = off")
    # Rewrites run_list_parts under ACCESS EXCLUSIVE, as e91a76c4b2d8 did on
    # measurement (prod 42,038 parts / 125 MB, about 0.6 s at deploy).
    op.execute(
        "ALTER TABLE run_list_parts "
        "ADD COLUMN has_outcomes boolean GENERATED ALWAYS AS "
        "(body ? 'trial_outcomes') STORED NOT NULL, "
        "ADD COLUMN outcomes jsonb GENERATED ALWAYS AS "
        "(body -> 'trial_outcomes') STORED"
    )
    op.execute(
        "CREATE INDEX ix_run_list_parts_outcomes_key ON run_list_parts (key) "
        "WHERE has_outcomes IS TRUE"
    )


def downgrade() -> None:
    """Remove the outcomes projection and the ask, and restore the grades ask."""
    op.execute(GRADES_ASK_BEFORE)
    op.execute("ALTER FUNCTION run_list_ask_trial_grades() SET jit = off")
    op.drop_index("ix_run_list_parts_outcomes_key", table_name="run_list_parts")
    op.drop_column("run_list_parts", "outcomes")
    op.drop_column("run_list_parts", "has_outcomes")
    for name in _NAMES:
        op.execute(f"DROP TRIGGER {name} ON trial_outcomes")
    op.execute("DROP FUNCTION run_list_ask_trial_outcomes()")
