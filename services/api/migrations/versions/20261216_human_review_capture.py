"""Add private FK-free human review capture tables, route/claim tokens, and
source triggers (STA-859B, ADR-0055). Revision ID: 859b4c2e1f0a.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "859b4c2e1f0a"
down_revision: str | Sequence[str] | None = "1b6d2fb52966"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Frozen literal copy of `ge_api.services.human_review_capture.capture_sql()` and
# `capture_downgrade_sql()`, held equal by
# `test_migration_upgrade_and_downgrade_are_exact_inverses` in
# `services/api/tests/test_human_review_capture.py`.
_UPGRADE_DDL: tuple[str, ...] = (
    """CREATE FUNCTION hr_cap_job_route_token() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    NEW.review_route_token := gen_random_uuid();
    RETURN NEW;
END;
$$""",
    "ALTER FUNCTION hr_cap_job_route_token() SET jit = off",
    """CREATE TRIGGER hr_cap_job_route_token_before_update
    BEFORE UPDATE ON job_submissions
    FOR EACH ROW
    WHEN (OLD.deployment IS DISTINCT FROM NEW.deployment)
    EXECUTE FUNCTION hr_cap_job_route_token()""",
    """CREATE FUNCTION hr_cap_job_submissions_update() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.job_id IS DISTINCT FROM NEW.job_id THEN
        INSERT INTO human_review_requests (
            source_table, reason, job_id, old_deployment, old_route_token
        ) VALUES (
            'job_submissions', 'job_removed', OLD.job_id,
            OLD.deployment, OLD.review_route_token
        );
        IF NEW.finished_at IS NOT NULL THEN
            INSERT INTO human_review_requests (
                source_table, reason, job_id, new_deployment, new_route_token
            ) VALUES (
                'job_submissions', 'job_finished', NEW.job_id,
                NEW.deployment, NEW.review_route_token
            );
        END IF;
    ELSE
        IF NEW.finished_at IS NOT NULL
           AND NEW.finished_at IS DISTINCT FROM OLD.finished_at THEN
            INSERT INTO human_review_requests (
                source_table, reason, job_id, new_deployment, new_route_token
            ) VALUES (
                'job_submissions', 'job_finished', NEW.job_id,
                NEW.deployment, NEW.review_route_token
            );
        END IF;
        IF NEW.deployment IS DISTINCT FROM OLD.deployment THEN
            INSERT INTO human_review_requests (
                source_table, reason, job_id, old_deployment, new_deployment,
                old_route_token, new_route_token
            ) VALUES (
                'job_submissions', 'job_retagged', NEW.job_id,
                OLD.deployment, NEW.deployment,
                OLD.review_route_token, NEW.review_route_token
            );
        END IF;
    END IF;
    RETURN NULL;
END;
$$""",
    "ALTER FUNCTION hr_cap_job_submissions_update() SET jit = off",
    (
        "CREATE TRIGGER hr_cap_job_submissions_update\n"
        "    AFTER UPDATE OF finished_at, deployment, job_id ON job_submissions\n"
        "    FOR EACH ROW\n"
        "    WHEN ((NEW.finished_at IS NOT NULL AND NEW.finished_at IS DISTINCT FROM "
        "OLD.finished_at) OR OLD.deployment IS DISTINCT FROM NEW.deployment OR "
        "OLD.job_id IS DISTINCT FROM NEW.job_id)\n"
        "    EXECUTE FUNCTION hr_cap_job_submissions_update()"
    ),
    (
        "CREATE FUNCTION hr_cap_run_group_tasks_update() RETURNS trigger\n"
        "LANGUAGE plpgsql AS $$\nBEGIN\n    IF (OLD.group_id, OLD.ordinal)\n"
        "       IS DISTINCT FROM (NEW.group_id, NEW.ordinal) THEN\n"
        "        IF OLD.review_snapshot IS NOT NULL THEN\n"
        "            INSERT INTO human_review_requests (\n"
        "                source_table, reason, group_id, task_id\n"
        "            ) VALUES ('run_group_tasks', 'owner_removed', OLD.group_id, "
        "OLD.task_id);\n        END IF;\n"
        "        IF NEW.review_snapshot IS NOT NULL THEN\n"
        "            INSERT INTO human_review_requests (\n"
        "                source_table, reason, group_id, task_id\n"
        "            ) VALUES ('run_group_tasks', 'owner_created', NEW.group_id, "
        "NEW.task_id);\n        END IF;\n    ELSE\n"
        "        INSERT INTO human_review_requests (\n"
        "            source_table, reason, group_id, task_id, payload\n"
        "        ) VALUES (\n"
        "            'run_group_tasks', 'owner_contract_changed', NEW.group_id, "
        "NEW.task_id,\n            jsonb_build_object(\n"
        "                'old_task_id', OLD.task_id,\n"
        "                'had_review_snapshot', OLD.review_snapshot IS NOT NULL,\n"
        "                'has_review_snapshot', NEW.review_snapshot IS NOT NULL\n"
        "            )\n        );\n    END IF;\n    RETURN NULL;\nEND;\n$$"
    ),
    "ALTER FUNCTION hr_cap_run_group_tasks_update() SET jit = off",
    (
        "CREATE TRIGGER hr_cap_run_group_tasks_update\n"
        "    AFTER UPDATE OF group_id, ordinal, task_id, task_digest, "
        "review_snapshot ON run_group_tasks\n    FOR EACH ROW\n"
        "    WHEN ((NEW.review_snapshot IS NOT NULL OR OLD.review_snapshot IS NOT "
        "NULL) AND (NEW.review_snapshot IS DISTINCT FROM OLD.review_snapshot OR "
        "NEW.task_id IS DISTINCT FROM OLD.task_id OR NEW.task_digest IS DISTINCT "
        "FROM OLD.task_digest OR NEW.group_id IS DISTINCT FROM OLD.group_id OR "
        "NEW.ordinal IS DISTINCT FROM OLD.ordinal))\n"
        "    EXECUTE FUNCTION hr_cap_run_group_tasks_update()"
    ),
    """CREATE FUNCTION hr_cap_run_group_tasks_due_reset() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO human_review_requests (source_table, reason, group_id, task_id)
    VALUES (
        'run_group_tasks', 'owner_due_reset', NEW.group_id, NEW.task_id
    );
    RETURN NULL;
END;
$$""",
    "ALTER FUNCTION hr_cap_run_group_tasks_due_reset() SET jit = off",
    """CREATE TRIGGER hr_cap_run_group_tasks_due_reset
    AFTER UPDATE OF review_prepared_at ON run_group_tasks
    FOR EACH ROW
    WHEN (NEW.review_snapshot IS NOT NULL AND NEW.review_prepared_at IS NULL)
    EXECUTE FUNCTION hr_cap_run_group_tasks_due_reset()""",
    """CREATE FUNCTION hr_cap_human_review_collections_update() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.collection_id IS DISTINCT FROM NEW.collection_id THEN
        INSERT INTO human_review_requests (
            source_table, reason, collection_id, custom_benchmark_id,
            submitted_by, scope_key, task_org, task_name, task_id, artifacts_pending
        ) VALUES (
            'human_review_collections', 'round_removed',
            OLD.collection_id, OLD.custom_benchmark_id, OLD.owner_id, OLD.scope_key,
            OLD.task_org, OLD.task_name, OLD.task_id, OLD.artifacts_pending
        );
        INSERT INTO human_review_requests (
            source_table, reason, collection_id, custom_benchmark_id,
            submitted_by, scope_key, task_org, task_name, task_id, artifacts_pending
        ) VALUES (
            'human_review_collections', 'round_created',
            NEW.collection_id, NEW.custom_benchmark_id, NEW.owner_id, NEW.scope_key,
            NEW.task_org, NEW.task_name, NEW.task_id, NEW.artifacts_pending
        );
    ELSE
        INSERT INTO human_review_requests (
            source_table, reason, collection_id, custom_benchmark_id,
            submitted_by, scope_key, task_org, task_name,
            task_id, artifacts_pending, payload
        ) VALUES (
            'human_review_collections', 'round_changed',
            NEW.collection_id, NEW.custom_benchmark_id, NEW.owner_id, NEW.scope_key,
            NEW.task_org, NEW.task_name, NEW.task_id, NEW.artifacts_pending,
            jsonb_build_object(
                'old_scope_key', OLD.scope_key,
                'old_task_org', OLD.task_org,
                'old_task_name', OLD.task_name,
                'old_task_id', OLD.task_id,
                'old_artifacts_pending', OLD.artifacts_pending
            )
        );
    END IF;
    RETURN NULL;
END;
$$""",
    "ALTER FUNCTION hr_cap_human_review_collections_update() SET jit = off",
    (
        "CREATE TRIGGER hr_cap_human_review_collections_update\n"
        "    AFTER UPDATE OF collection_id, artifacts_pending, scope_key, task_org, "
        "task_name, task_id ON human_review_collections\n    FOR EACH ROW\n"
        "    WHEN ((NEW.collection_id, NEW.artifacts_pending, NEW.scope_key, "
        "NEW.task_org, NEW.task_name, NEW.task_id) IS DISTINCT FROM "
        "(OLD.collection_id, OLD.artifacts_pending, OLD.scope_key, OLD.task_org, "
        "OLD.task_name, OLD.task_id))\n"
        "    EXECUTE FUNCTION hr_cap_human_review_collections_update()"
    ),
    """CREATE FUNCTION hr_cap_job_submissions() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        INSERT INTO human_review_requests (
            source_table, reason, job_id, new_deployment, new_route_token
        )
        SELECT 'job_submissions', 'job_finished', n.job_id,
               n.deployment, n.review_route_token
        FROM new_rows n
        WHERE n.finished_at IS NOT NULL;
    ELSIF TG_OP = 'DELETE' THEN
        INSERT INTO human_review_requests (
            source_table, reason, job_id, old_deployment, old_route_token
        )
        SELECT 'job_submissions', 'job_removed', o.job_id,
               o.deployment, o.review_route_token
        FROM old_rows o;
    END IF;
    RETURN NULL;
END;
$$""",
    "ALTER FUNCTION hr_cap_job_submissions() SET jit = off",
    """CREATE TRIGGER hr_cap_job_submissions_insert
    AFTER INSERT ON job_submissions
    REFERENCING NEW TABLE AS new_rows
    FOR EACH STATEMENT
    EXECUTE FUNCTION hr_cap_job_submissions()""",
    """CREATE TRIGGER hr_cap_job_submissions_delete
    AFTER DELETE ON job_submissions
    REFERENCING OLD TABLE AS old_rows
    FOR EACH STATEMENT
    EXECUTE FUNCTION hr_cap_job_submissions()""",
    (
        "CREATE FUNCTION hr_cap_run_group_attempt_executions() RETURNS trigger\n"
        "LANGUAGE plpgsql AS $$\nBEGIN\n    IF TG_OP = 'INSERT' THEN\n"
        "        INSERT INTO human_review_requests (\n"
        "            source_table, reason, group_id, task_id, job_id, slot_id, "
        "attempt_number\n        )\n"
        "        SELECT 'run_group_attempt_executions', 'execution_linked',\n"
        "               n.group_id, n.task_id, n.job_id, n.slot_id, "
        "n.attempt_number\n        FROM new_rows n\n        UNION ALL\n"
        "        SELECT 'run_group_attempt_executions', 'retry_evaluated',\n"
        "               n.group_id, n.task_id, n.job_id, n.slot_id, "
        "n.attempt_number\n        FROM new_rows n\n"
        "        WHERE n.automatic_retry_evaluated_at IS NOT NULL\n"
        "           OR n.automatic_retry_decision IS NOT NULL;\n"
        "    ELSIF TG_OP = 'UPDATE' THEN\n"
        "        INSERT INTO human_review_requests (\n"
        "            source_table, reason, group_id, task_id, job_id,\n"
        "            slot_id, attempt_number, payload\n        )\n"
        "        SELECT 'run_group_attempt_executions', 'execution_removed',\n"
        "               o.group_id, o.task_id, o.job_id, o.slot_id, "
        "o.attempt_number, NULL::jsonb\n        FROM old_rows o\n"
        "        LEFT JOIN new_rows n\n"
        "          ON n.slot_id = o.slot_id AND n.attempt_number = o.attempt_number\n"
        "        WHERE n.slot_id IS NULL\n        UNION ALL\n"
        "        SELECT 'run_group_attempt_executions', 'execution_linked',\n"
        "               n.group_id, n.task_id, n.job_id, n.slot_id, "
        "n.attempt_number, NULL::jsonb\n        FROM new_rows n\n"
        "        LEFT JOIN old_rows o\n"
        "          ON o.slot_id = n.slot_id AND o.attempt_number = n.attempt_number\n"
        "        WHERE o.slot_id IS NULL\n        UNION ALL\n"
        "        SELECT 'run_group_attempt_executions', 'retry_evaluated',\n"
        "               n.group_id, n.task_id, n.job_id, n.slot_id, "
        "n.attempt_number, NULL::jsonb\n        FROM new_rows n\n"
        "        LEFT JOIN old_rows o\n"
        "          ON o.slot_id = n.slot_id AND o.attempt_number = n.attempt_number\n"
        "        WHERE (\n            o.slot_id IS NULL\n            AND (\n"
        "                n.automatic_retry_evaluated_at IS NOT NULL\n"
        "                OR n.automatic_retry_decision IS NOT NULL\n            )\n"
        "        ) OR (\n            o.slot_id IS NOT NULL\n            AND (\n"
        "                n.automatic_retry_evaluated_at\n"
        "                IS DISTINCT FROM o.automatic_retry_evaluated_at\n"
        "                OR n.automatic_retry_decision\n"
        "                IS DISTINCT FROM o.automatic_retry_decision\n            )\n"
        "        )\n        UNION ALL\n"
        "        SELECT 'run_group_attempt_executions', 'execution_moved',\n"
        "               n.group_id, n.task_id, n.job_id, n.slot_id, "
        "n.attempt_number,\n               jsonb_build_object(\n"
        "                   'old_group_id', o.group_id,\n"
        "                   'old_task_id', o.task_id,\n"
        "                   'old_job_id', o.job_id\n               )\n"
        "        FROM new_rows n\n        JOIN old_rows o\n"
        "          ON o.slot_id = n.slot_id AND o.attempt_number = n.attempt_number\n"
        "        WHERE (n.group_id, n.task_id, n.job_id)\n"
        "              IS DISTINCT FROM (o.group_id, o.task_id, o.job_id);\n"
        "    ELSIF TG_OP = 'DELETE' THEN\n"
        "        INSERT INTO human_review_requests (\n"
        "            source_table, reason, group_id, task_id, job_id, slot_id, "
        "attempt_number\n        )\n"
        "        SELECT 'run_group_attempt_executions', 'execution_removed',\n"
        "               o.group_id, o.task_id, o.job_id, o.slot_id, "
        "o.attempt_number\n        FROM old_rows o;\n    END IF;\n    RETURN NULL;\n"
        "END;\n$$"
    ),
    "ALTER FUNCTION hr_cap_run_group_attempt_executions() SET jit = off",
    """CREATE TRIGGER hr_cap_run_group_attempt_executions_insert
    AFTER INSERT ON run_group_attempt_executions
    REFERENCING NEW TABLE AS new_rows
    FOR EACH STATEMENT
    EXECUTE FUNCTION hr_cap_run_group_attempt_executions()""",
    """CREATE TRIGGER hr_cap_run_group_attempt_executions_update
    AFTER UPDATE ON run_group_attempt_executions
    REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows
    FOR EACH STATEMENT
    EXECUTE FUNCTION hr_cap_run_group_attempt_executions()""",
    """CREATE TRIGGER hr_cap_run_group_attempt_executions_delete
    AFTER DELETE ON run_group_attempt_executions
    REFERENCING OLD TABLE AS old_rows
    FOR EACH STATEMENT
    EXECUTE FUNCTION hr_cap_run_group_attempt_executions()""",
    (
        "CREATE FUNCTION hr_cap_run_group_jobs() RETURNS trigger\n"
        "LANGUAGE plpgsql AS $$\nBEGIN\n    IF TG_OP = 'INSERT' THEN\n"
        "        INSERT INTO human_review_requests (\n"
        "            source_table, reason, group_id, task_id, job_id\n        )\n"
        "        SELECT 'run_group_jobs', 'group_job_linked', n.group_id, n.task_id, "
        "n.job_id\n        FROM new_rows n;\n    ELSIF TG_OP = 'UPDATE' THEN\n"
        "        INSERT INTO human_review_requests (\n"
        "            source_table, reason, group_id, task_id, job_id, payload\n"
        "        )\n        SELECT 'run_group_jobs', 'group_job_removed',\n"
        "               o.group_id, o.task_id, o.job_id, NULL::jsonb\n"
        "        FROM old_rows o\n"
        "        LEFT JOIN new_rows n ON n.job_id = o.job_id\n"
        "        WHERE n.job_id IS NULL\n        UNION ALL\n"
        "        SELECT 'run_group_jobs', 'group_job_linked',\n"
        "               n.group_id, n.task_id, n.job_id, NULL::jsonb\n"
        "        FROM new_rows n\n"
        "        LEFT JOIN old_rows o ON o.job_id = n.job_id\n"
        "        WHERE o.job_id IS NULL\n        UNION ALL\n"
        "        SELECT 'run_group_jobs', 'group_job_moved',\n"
        "               n.group_id, n.task_id, n.job_id,\n"
        "               jsonb_build_object('old_group_id', o.group_id, "
        "'old_task_id', o.task_id)\n        FROM new_rows n\n"
        "        JOIN old_rows o ON o.job_id = n.job_id\n"
        "        WHERE (n.group_id, n.task_id) IS DISTINCT FROM (o.group_id, "
        "o.task_id);\n    ELSIF TG_OP = 'DELETE' THEN\n"
        "        INSERT INTO human_review_requests (\n"
        "            source_table, reason, group_id, task_id, job_id\n        )\n"
        "        SELECT 'run_group_jobs', 'group_job_removed', o.group_id, "
        "o.task_id, o.job_id\n        FROM old_rows o;\n    END IF;\n"
        "    RETURN NULL;\nEND;\n$$"
    ),
    "ALTER FUNCTION hr_cap_run_group_jobs() SET jit = off",
    """CREATE TRIGGER hr_cap_run_group_jobs_insert
    AFTER INSERT ON run_group_jobs
    REFERENCING NEW TABLE AS new_rows
    FOR EACH STATEMENT
    EXECUTE FUNCTION hr_cap_run_group_jobs()""",
    """CREATE TRIGGER hr_cap_run_group_jobs_update
    AFTER UPDATE ON run_group_jobs
    REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows
    FOR EACH STATEMENT
    EXECUTE FUNCTION hr_cap_run_group_jobs()""",
    """CREATE TRIGGER hr_cap_run_group_jobs_delete
    AFTER DELETE ON run_group_jobs
    REFERENCING OLD TABLE AS old_rows
    FOR EACH STATEMENT
    EXECUTE FUNCTION hr_cap_run_group_jobs()""",
    """CREATE FUNCTION hr_cap_run_group_attempt_current_executions() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        INSERT INTO human_review_requests (
            source_table, reason, slot_id, job_id, attempt_number
        )
        SELECT 'run_group_attempt_current_executions', 'current_execution_changed',
               n.slot_id, n.job_id, n.attempt_number
        FROM new_rows n;
    ELSIF TG_OP = 'UPDATE' THEN
        INSERT INTO human_review_requests (
            source_table, reason, slot_id, job_id, attempt_number, payload
        )
        SELECT 'run_group_attempt_current_executions', 'current_execution_removed',
               o.slot_id, o.job_id, o.attempt_number, NULL::jsonb
        FROM old_rows o
        LEFT JOIN new_rows n ON n.slot_id = o.slot_id
        WHERE n.slot_id IS NULL
        UNION ALL
        SELECT 'run_group_attempt_current_executions', 'current_execution_changed',
               n.slot_id, n.job_id, n.attempt_number, NULL::jsonb
        FROM new_rows n
        LEFT JOIN old_rows o ON o.slot_id = n.slot_id
        WHERE o.slot_id IS NULL
        UNION ALL
        SELECT 'run_group_attempt_current_executions', 'current_execution_changed',
               n.slot_id, n.job_id, n.attempt_number,
               jsonb_build_object(
                   'old_job_id', o.job_id,
                   'old_attempt_number', o.attempt_number
               )
        FROM new_rows n
        JOIN old_rows o ON o.slot_id = n.slot_id
        WHERE (n.attempt_number, n.job_id)
              IS DISTINCT FROM (o.attempt_number, o.job_id);
    ELSIF TG_OP = 'DELETE' THEN
        INSERT INTO human_review_requests (
            source_table, reason, slot_id, job_id, attempt_number
        )
        SELECT 'run_group_attempt_current_executions', 'current_execution_removed',
               o.slot_id, o.job_id, o.attempt_number
        FROM old_rows o;
    END IF;
    RETURN NULL;
END;
$$""",
    "ALTER FUNCTION hr_cap_run_group_attempt_current_executions() SET jit = off",
    """CREATE TRIGGER hr_cap_run_group_attempt_current_executions_insert
    AFTER INSERT ON run_group_attempt_current_executions
    REFERENCING NEW TABLE AS new_rows
    FOR EACH STATEMENT
    EXECUTE FUNCTION hr_cap_run_group_attempt_current_executions()""",
    """CREATE TRIGGER hr_cap_run_group_attempt_current_executions_update
    AFTER UPDATE ON run_group_attempt_current_executions
    REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows
    FOR EACH STATEMENT
    EXECUTE FUNCTION hr_cap_run_group_attempt_current_executions()""",
    """CREATE TRIGGER hr_cap_run_group_attempt_current_executions_delete
    AFTER DELETE ON run_group_attempt_current_executions
    REFERENCING OLD TABLE AS old_rows
    FOR EACH STATEMENT
    EXECUTE FUNCTION hr_cap_run_group_attempt_current_executions()""",
    """CREATE FUNCTION hr_cap_run_group_tasks() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        INSERT INTO human_review_requests (
            source_table, reason, group_id, task_id
        )
        SELECT 'run_group_tasks', 'owner_created', n.group_id, n.task_id
        FROM new_rows n
        WHERE n.review_snapshot IS NOT NULL;
    ELSIF TG_OP = 'DELETE' THEN
        INSERT INTO human_review_requests (
            source_table, reason, group_id, task_id
        )
        SELECT 'run_group_tasks', 'owner_removed', o.group_id, o.task_id
        FROM old_rows o
        WHERE o.review_snapshot IS NOT NULL;
    END IF;
    RETURN NULL;
END;
$$""",
    "ALTER FUNCTION hr_cap_run_group_tasks() SET jit = off",
    """CREATE TRIGGER hr_cap_run_group_tasks_insert
    AFTER INSERT ON run_group_tasks
    REFERENCING NEW TABLE AS new_rows
    FOR EACH STATEMENT
    EXECUTE FUNCTION hr_cap_run_group_tasks()""",
    """CREATE TRIGGER hr_cap_run_group_tasks_delete
    AFTER DELETE ON run_group_tasks
    REFERENCING OLD TABLE AS old_rows
    FOR EACH STATEMENT
    EXECUTE FUNCTION hr_cap_run_group_tasks()""",
    (
        "CREATE FUNCTION hr_cap_run_groups() RETURNS trigger\n"
        "LANGUAGE plpgsql AS $$\nBEGIN\n    IF TG_OP = 'UPDATE' THEN\n"
        "        INSERT INTO human_review_requests (\n"
        "            source_table, reason, group_id, custom_benchmark_id,\n"
        "            submitted_by, owner_only, launch_deployment, payload\n"
        "        )\n"
        "        SELECT 'run_groups', 'group_removed', o.group_id, "
        "o.custom_benchmark_id,\n"
        "               o.submitted_by, o.owner_only, o.deployment, NULL::jsonb\n"
        "        FROM old_rows o\n"
        "        LEFT JOIN new_rows n ON n.group_id = o.group_id\n"
        "        WHERE n.group_id IS NULL\n        UNION ALL\n"
        "        SELECT 'run_groups', 'group_scope_changed', n.group_id, "
        "n.custom_benchmark_id,\n"
        "               n.submitted_by, n.owner_only, n.deployment, NULL::jsonb\n"
        "        FROM new_rows n\n"
        "        LEFT JOIN old_rows o ON o.group_id = n.group_id\n"
        "        WHERE o.group_id IS NULL\n        UNION ALL\n"
        "        SELECT 'run_groups', 'group_scope_changed', n.group_id, "
        "n.custom_benchmark_id,\n"
        "               n.submitted_by, n.owner_only, n.deployment,\n"
        "               jsonb_build_object(\n"
        "                   'old_custom_benchmark_id', o.custom_benchmark_id,\n"
        "                   'old_submitted_by', o.submitted_by,\n"
        "                   'old_owner_only', o.owner_only,\n"
        "                   'old_launch_deployment', o.deployment\n               )\n"
        "        FROM new_rows n\n"
        "        JOIN old_rows o ON o.group_id = n.group_id\n"
        "        WHERE (n.custom_benchmark_id, n.submitted_by, n.owner_only, "
        "n.deployment)\n              IS DISTINCT FROM (\n"
        "                  o.custom_benchmark_id, o.submitted_by, o.owner_only, "
        "o.deployment\n              );\n    ELSIF TG_OP = 'DELETE' THEN\n"
        "        INSERT INTO human_review_requests (\n"
        "            source_table, reason, group_id, custom_benchmark_id,\n"
        "            submitted_by, owner_only, launch_deployment\n        )\n"
        "        SELECT 'run_groups', 'group_removed', o.group_id, "
        "o.custom_benchmark_id,\n"
        "               o.submitted_by, o.owner_only, o.deployment\n"
        "        FROM old_rows o;\n    END IF;\n    RETURN NULL;\nEND;\n$$"
    ),
    "ALTER FUNCTION hr_cap_run_groups() SET jit = off",
    """CREATE TRIGGER hr_cap_run_groups_update
    AFTER UPDATE ON run_groups
    REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows
    FOR EACH STATEMENT
    EXECUTE FUNCTION hr_cap_run_groups()""",
    """CREATE TRIGGER hr_cap_run_groups_delete
    AFTER DELETE ON run_groups
    REFERENCING OLD TABLE AS old_rows
    FOR EACH STATEMENT
    EXECUTE FUNCTION hr_cap_run_groups()""",
    """CREATE FUNCTION hr_cap_run_group_task_revisions() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        INSERT INTO human_review_requests (
            source_table, reason, group_id, task_id
        )
        SELECT 'run_group_task_revisions', 'pin_added', n.group_id, n.task_id
        FROM new_rows n;
    ELSIF TG_OP = 'UPDATE' THEN
        INSERT INTO human_review_requests (
            source_table, reason, group_id, task_id
        )
        SELECT 'run_group_task_revisions', 'pin_removed', o.group_id, o.task_id
        FROM old_rows o
        LEFT JOIN new_rows n ON n.group_id = o.group_id AND n.task_id = o.task_id
        WHERE n.group_id IS NULL
        UNION ALL
        SELECT 'run_group_task_revisions', 'pin_added', n.group_id, n.task_id
        FROM new_rows n
        LEFT JOIN old_rows o ON o.group_id = n.group_id AND o.task_id = n.task_id
        WHERE o.group_id IS NULL
        UNION ALL
        SELECT 'run_group_task_revisions', 'pin_changed', n.group_id, n.task_id
        FROM new_rows n
        JOIN old_rows o ON o.group_id = n.group_id AND o.task_id = n.task_id
        WHERE (n.revision_id, n.revision_digest)
              IS DISTINCT FROM (o.revision_id, o.revision_digest);
    ELSIF TG_OP = 'DELETE' THEN
        INSERT INTO human_review_requests (
            source_table, reason, group_id, task_id
        )
        SELECT 'run_group_task_revisions', 'pin_removed', o.group_id, o.task_id
        FROM old_rows o;
    END IF;
    RETURN NULL;
END;
$$""",
    "ALTER FUNCTION hr_cap_run_group_task_revisions() SET jit = off",
    """CREATE TRIGGER hr_cap_run_group_task_revisions_insert
    AFTER INSERT ON run_group_task_revisions
    REFERENCING NEW TABLE AS new_rows
    FOR EACH STATEMENT
    EXECUTE FUNCTION hr_cap_run_group_task_revisions()""",
    """CREATE TRIGGER hr_cap_run_group_task_revisions_update
    AFTER UPDATE ON run_group_task_revisions
    REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows
    FOR EACH STATEMENT
    EXECUTE FUNCTION hr_cap_run_group_task_revisions()""",
    """CREATE TRIGGER hr_cap_run_group_task_revisions_delete
    AFTER DELETE ON run_group_task_revisions
    REFERENCING OLD TABLE AS old_rows
    FOR EACH STATEMENT
    EXECUTE FUNCTION hr_cap_run_group_task_revisions()""",
    """CREATE FUNCTION hr_cap_human_review_collections() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        INSERT INTO human_review_requests (
            source_table, reason, collection_id, custom_benchmark_id,
            submitted_by, scope_key, task_org, task_name, task_id, artifacts_pending
        )
        SELECT 'human_review_collections', 'round_created',
               n.collection_id, n.custom_benchmark_id, n.owner_id, n.scope_key,
               n.task_org, n.task_name, n.task_id, n.artifacts_pending
        FROM new_rows n;
    ELSIF TG_OP = 'DELETE' THEN
        INSERT INTO human_review_requests (
            source_table, reason, collection_id, custom_benchmark_id,
            submitted_by, scope_key, task_org, task_name, task_id, artifacts_pending
        )
        SELECT 'human_review_collections', 'round_removed',
               o.collection_id, o.custom_benchmark_id, o.owner_id, o.scope_key,
               o.task_org, o.task_name, o.task_id, o.artifacts_pending
        FROM old_rows o;
    END IF;
    RETURN NULL;
END;
$$""",
    "ALTER FUNCTION hr_cap_human_review_collections() SET jit = off",
    """CREATE TRIGGER hr_cap_human_review_collections_insert
    AFTER INSERT ON human_review_collections
    REFERENCING NEW TABLE AS new_rows
    FOR EACH STATEMENT
    EXECUTE FUNCTION hr_cap_human_review_collections()""",
    """CREATE TRIGGER hr_cap_human_review_collections_delete
    AFTER DELETE ON human_review_collections
    REFERENCING OLD TABLE AS old_rows
    FOR EACH STATEMENT
    EXECUTE FUNCTION hr_cap_human_review_collections()""",
    """CREATE FUNCTION hr_cap_tasks() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'UPDATE' THEN
        INSERT INTO human_review_requests (
            source_table, reason, task_id, task_org, task_name, payload
        )
        SELECT 'tasks', 'task_removed', o.task_id, o.org, o.name, NULL::jsonb
        FROM old_rows o
        LEFT JOIN new_rows n ON n.task_id = o.task_id
        WHERE n.task_id IS NULL
        UNION ALL
        SELECT 'tasks', 'task_family_changed', n.task_id, n.org, n.name, NULL::jsonb
        FROM new_rows n
        LEFT JOIN old_rows o ON o.task_id = n.task_id
        WHERE o.task_id IS NULL
        UNION ALL
        SELECT 'tasks', 'task_family_changed', n.task_id, n.org, n.name,
               jsonb_build_object('old_task_org', o.org, 'old_task_name', o.name)
        FROM new_rows n
        JOIN old_rows o ON o.task_id = n.task_id
        WHERE (n.org, n.name) IS DISTINCT FROM (o.org, o.name);
    ELSIF TG_OP = 'DELETE' THEN
        INSERT INTO human_review_requests (
            source_table, reason, task_id, task_org, task_name
        )
        SELECT 'tasks', 'task_removed', o.task_id, o.org, o.name
        FROM old_rows o;
    END IF;
    RETURN NULL;
END;
$$""",
    "ALTER FUNCTION hr_cap_tasks() SET jit = off",
    """CREATE TRIGGER hr_cap_tasks_update
    AFTER UPDATE ON tasks
    REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows
    FOR EACH STATEMENT
    EXECUTE FUNCTION hr_cap_tasks()""",
    """CREATE TRIGGER hr_cap_tasks_delete
    AFTER DELETE ON tasks
    REFERENCING OLD TABLE AS old_rows
    FOR EACH STATEMENT
    EXECUTE FUNCTION hr_cap_tasks()""",
)

_DOWNGRADE_DDL: tuple[str, ...] = (
    "DROP TRIGGER IF EXISTS hr_cap_tasks_delete ON tasks",
    "DROP TRIGGER IF EXISTS hr_cap_tasks_update ON tasks",
    "DROP FUNCTION IF EXISTS hr_cap_tasks()",
    (
        "DROP TRIGGER IF EXISTS hr_cap_human_review_collections_delete ON "
        "human_review_collections"
    ),
    (
        "DROP TRIGGER IF EXISTS hr_cap_human_review_collections_insert ON "
        "human_review_collections"
    ),
    "DROP FUNCTION IF EXISTS hr_cap_human_review_collections()",
    (
        "DROP TRIGGER IF EXISTS hr_cap_run_group_task_revisions_delete ON "
        "run_group_task_revisions"
    ),
    (
        "DROP TRIGGER IF EXISTS hr_cap_run_group_task_revisions_update ON "
        "run_group_task_revisions"
    ),
    (
        "DROP TRIGGER IF EXISTS hr_cap_run_group_task_revisions_insert ON "
        "run_group_task_revisions"
    ),
    "DROP FUNCTION IF EXISTS hr_cap_run_group_task_revisions()",
    "DROP TRIGGER IF EXISTS hr_cap_run_groups_delete ON run_groups",
    "DROP TRIGGER IF EXISTS hr_cap_run_groups_update ON run_groups",
    "DROP FUNCTION IF EXISTS hr_cap_run_groups()",
    "DROP TRIGGER IF EXISTS hr_cap_run_group_tasks_delete ON run_group_tasks",
    "DROP TRIGGER IF EXISTS hr_cap_run_group_tasks_insert ON run_group_tasks",
    "DROP FUNCTION IF EXISTS hr_cap_run_group_tasks()",
    (
        "DROP TRIGGER IF EXISTS hr_cap_run_group_attempt_current_executions_delete "
        "ON run_group_attempt_current_executions"
    ),
    (
        "DROP TRIGGER IF EXISTS hr_cap_run_group_attempt_current_executions_update "
        "ON run_group_attempt_current_executions"
    ),
    (
        "DROP TRIGGER IF EXISTS hr_cap_run_group_attempt_current_executions_insert "
        "ON run_group_attempt_current_executions"
    ),
    "DROP FUNCTION IF EXISTS hr_cap_run_group_attempt_current_executions()",
    "DROP TRIGGER IF EXISTS hr_cap_run_group_jobs_delete ON run_group_jobs",
    "DROP TRIGGER IF EXISTS hr_cap_run_group_jobs_update ON run_group_jobs",
    "DROP TRIGGER IF EXISTS hr_cap_run_group_jobs_insert ON run_group_jobs",
    "DROP FUNCTION IF EXISTS hr_cap_run_group_jobs()",
    (
        "DROP TRIGGER IF EXISTS hr_cap_run_group_attempt_executions_delete ON "
        "run_group_attempt_executions"
    ),
    (
        "DROP TRIGGER IF EXISTS hr_cap_run_group_attempt_executions_update ON "
        "run_group_attempt_executions"
    ),
    (
        "DROP TRIGGER IF EXISTS hr_cap_run_group_attempt_executions_insert ON "
        "run_group_attempt_executions"
    ),
    "DROP FUNCTION IF EXISTS hr_cap_run_group_attempt_executions()",
    "DROP TRIGGER IF EXISTS hr_cap_job_submissions_delete ON job_submissions",
    "DROP TRIGGER IF EXISTS hr_cap_job_submissions_insert ON job_submissions",
    "DROP FUNCTION IF EXISTS hr_cap_job_submissions()",
    (
        "DROP TRIGGER IF EXISTS hr_cap_human_review_collections_update ON "
        "human_review_collections"
    ),
    "DROP FUNCTION IF EXISTS hr_cap_human_review_collections_update()",
    "DROP TRIGGER IF EXISTS hr_cap_run_group_tasks_due_reset ON run_group_tasks",
    "DROP FUNCTION IF EXISTS hr_cap_run_group_tasks_due_reset()",
    "DROP TRIGGER IF EXISTS hr_cap_run_group_tasks_update ON run_group_tasks",
    "DROP FUNCTION IF EXISTS hr_cap_run_group_tasks_update()",
    "DROP TRIGGER IF EXISTS hr_cap_job_submissions_update ON job_submissions",
    "DROP FUNCTION IF EXISTS hr_cap_job_submissions_update()",
    ("DROP TRIGGER IF EXISTS hr_cap_job_route_token_before_update ON job_submissions"),
    "DROP FUNCTION IF EXISTS hr_cap_job_route_token()",
)


def upgrade() -> None:
    """Add nullable tokens, private FK-free capture tables, and capture triggers."""
    op.execute("SET LOCAL lock_timeout = '2s'")
    op.add_column(
        "job_submissions", sa.Column("review_route_token", sa.Uuid(), nullable=True)
    )
    op.add_column(
        "run_group_tasks", sa.Column("review_claim_token", sa.Uuid(), nullable=True)
    )
    op.create_table(
        "human_review_requests",
        sa.Column(
            "request_id",
            sa.BigInteger(),
            sa.Identity(always=True),
            primary_key=True,
        ),
        sa.Column("source_table", sa.Text(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("job_id", sa.Uuid(), nullable=True),
        sa.Column("group_id", sa.Uuid(), nullable=True),
        sa.Column("task_id", sa.Uuid(), nullable=True),
        sa.Column("slot_id", sa.Uuid(), nullable=True),
        sa.Column("collection_id", sa.Uuid(), nullable=True),
        sa.Column("custom_benchmark_id", sa.Uuid(), nullable=True),
        sa.Column("submitted_by", sa.Text(), nullable=True),
        sa.Column("owner_only", sa.Boolean(), nullable=True),
        sa.Column("launch_deployment", sa.Text(), nullable=True),
        sa.Column("scope_key", sa.Text(), nullable=True),
        sa.Column("task_org", sa.Text(), nullable=True),
        sa.Column("task_name", sa.Text(), nullable=True),
        sa.Column("old_deployment", sa.Text(), nullable=True),
        sa.Column("new_deployment", sa.Text(), nullable=True),
        sa.Column("old_route_token", sa.Uuid(), nullable=True),
        sa.Column("new_route_token", sa.Uuid(), nullable=True),
        sa.Column("attempt_number", sa.Integer(), nullable=True),
        sa.Column("artifacts_pending", sa.Boolean(), nullable=True),
        sa.Column("payload", JSONB(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("last_attempted_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_human_review_requests_attempt_order",
        "human_review_requests",
        [sa.text("last_attempted_at NULLS FIRST"), "request_id"],
    )
    op.create_index(
        "ix_human_review_requests_new_deployment",
        "human_review_requests",
        ["new_deployment", "request_id"],
        postgresql_where=sa.text("new_deployment IS NOT NULL"),
    )
    op.create_index(
        "ix_human_review_requests_old_deployment",
        "human_review_requests",
        ["old_deployment", "request_id"],
        postgresql_where=sa.text("old_deployment IS NOT NULL"),
    )
    op.create_index(
        "ix_human_review_requests_unrouted",
        "human_review_requests",
        ["request_id"],
        postgresql_where=sa.text("new_deployment IS NULL AND old_deployment IS NULL"),
    )
    op.create_table(
        "human_review_recipients",
        sa.Column(
            "recipient_id",
            sa.BigInteger(),
            sa.Identity(always=True),
            primary_key=True,
        ),
        sa.Column("source_request_id", sa.BigInteger(), nullable=True),
        sa.Column("group_id", sa.Uuid(), nullable=False),
        sa.Column("task_id", sa.Uuid(), nullable=False),
        sa.Column("scope_key", sa.Text(), nullable=False),
        sa.Column("task_org", sa.Text(), nullable=False),
        sa.Column("task_name", sa.Text(), nullable=False),
        sa.Column("deployment", sa.Text(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("source_job_id", sa.Uuid(), nullable=True),
        sa.Column("source_route_token", sa.Uuid(), nullable=True),
        sa.Column("source_collection_id", sa.Uuid(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    op.create_index(
        "ix_human_review_recipients_deployment_owner",
        "human_review_recipients",
        ["deployment", "group_id", "task_id", "recipient_id"],
    )
    op.create_index(
        "ix_human_review_recipients_scope_family",
        "human_review_recipients",
        ["deployment", "scope_key", "task_org", "task_name", "recipient_id"],
    )
    op.create_index(
        "ix_human_review_recipients_source_job",
        "human_review_recipients",
        ["source_job_id"],
        postgresql_where=sa.text("source_job_id IS NOT NULL"),
    )
    op.create_table(
        "human_review_capture_state",
        sa.Column("id", sa.Boolean(), primary_key=True, server_default=sa.true()),
        sa.Column("seed_cursor_group_id", sa.Uuid(), nullable=True),
        sa.Column("seed_cursor_task_id", sa.Uuid(), nullable=True),
        sa.Column("seed_completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint("id", name="ck_human_review_capture_state_one_row"),
    )
    for statement in _UPGRADE_DDL:
        op.execute(statement)  # bounded: static frozen DDL functions and triggers


def downgrade() -> None:
    """Drop capture triggers, functions, private tables, and token columns."""
    op.execute("SET LOCAL lock_timeout = '2s'")
    for statement in _DOWNGRADE_DDL:
        op.execute(statement)  # bounded: static frozen DDL trigger and function drops
    op.drop_table("human_review_capture_state")
    op.drop_table("human_review_recipients")
    op.drop_table("human_review_requests")
    op.drop_column("run_group_tasks", "review_claim_token")
    op.drop_column("job_submissions", "review_route_token")
