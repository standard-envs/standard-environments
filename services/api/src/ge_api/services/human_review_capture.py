"""Declarative trigger registry and DDL renderer for pending human review capture
(STA-859B, ADR-0055). No deferred settlement triggers or cross-table joins."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class RowTriggerSpec:
    """One row-level trigger rendered to PL/pgSQL DDL with `SET jit = off`."""

    function_name: str
    trigger_name: str
    table: str
    timing: str
    event: str
    update_of: tuple[str, ...]
    when: str
    body: str


@dataclass(frozen=True)
class StatementCaptureSpec:
    """One source table's statement-level capture function and event triggers."""

    table: str
    pk_columns: tuple[str, ...]
    watched_columns: tuple[str, ...]
    events: tuple[str, ...]
    insert_sql: str | None = None
    update_sql: str | None = None
    delete_sql: str | None = None

    @property
    def function_name(self) -> str:
        """PL/pgSQL trigger function name for this source table."""
        return f"hr_cap_{self.table}"

    def trigger_name(self, event: str) -> str:
        """PostgreSQL trigger name for *event* on this source table."""
        return f"hr_cap_{self.table}_{event.lower()}"


#: Rotate a job's private route token on each actual deployment move (A -> B -> A).
ROUTE_TOKEN_TRIGGER = RowTriggerSpec(
    function_name="hr_cap_job_route_token",
    trigger_name="hr_cap_job_route_token_before_update",
    table="job_submissions",
    timing="BEFORE",
    event="UPDATE",
    update_of=(),
    when="OLD.deployment IS DISTINCT FROM NEW.deployment",
    body="NEW.review_route_token := gen_random_uuid();\n    RETURN NEW;",
)

#: Watched-column UPDATE capture on `job_submissions` (skips unrelated updates in C).
JOB_UPDATE_TRIGGER = RowTriggerSpec(
    function_name="hr_cap_job_submissions_update",
    trigger_name="hr_cap_job_submissions_update",
    table="job_submissions",
    timing="AFTER",
    event="UPDATE",
    update_of=("finished_at", "deployment", "job_id"),
    when=(
        "(NEW.finished_at IS NOT NULL AND NEW.finished_at IS DISTINCT FROM "
        "OLD.finished_at) OR OLD.deployment IS DISTINCT FROM NEW.deployment "
        "OR OLD.job_id IS DISTINCT FROM NEW.job_id"
    ),
    body="""IF OLD.job_id IS DISTINCT FROM NEW.job_id THEN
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
    RETURN NULL;""",
)

#: Watched-column contract/identity UPDATE capture on `run_group_tasks`.
TASK_UPDATE_TRIGGER = RowTriggerSpec(
    function_name="hr_cap_run_group_tasks_update",
    trigger_name="hr_cap_run_group_tasks_update",
    table="run_group_tasks",
    timing="AFTER",
    event="UPDATE",
    update_of=("group_id", "ordinal", "task_id", "task_digest", "review_snapshot"),
    when=(
        "(NEW.review_snapshot IS NOT NULL OR OLD.review_snapshot IS NOT NULL) AND ("
        "NEW.review_snapshot IS DISTINCT FROM OLD.review_snapshot OR "
        "NEW.task_id IS DISTINCT FROM OLD.task_id OR "
        "NEW.task_digest IS DISTINCT FROM OLD.task_digest OR "
        "NEW.group_id IS DISTINCT FROM OLD.group_id OR "
        "NEW.ordinal IS DISTINCT FROM OLD.ordinal)"
    ),
    body="""IF (OLD.group_id, OLD.ordinal)
       IS DISTINCT FROM (NEW.group_id, NEW.ordinal) THEN
        IF OLD.review_snapshot IS NOT NULL THEN
            INSERT INTO human_review_requests (
                source_table, reason, group_id, task_id
            ) VALUES ('run_group_tasks', 'owner_removed', OLD.group_id, OLD.task_id);
        END IF;
        IF NEW.review_snapshot IS NOT NULL THEN
            INSERT INTO human_review_requests (
                source_table, reason, group_id, task_id
            ) VALUES ('run_group_tasks', 'owner_created', NEW.group_id, NEW.task_id);
        END IF;
    ELSE
        INSERT INTO human_review_requests (
            source_table, reason, group_id, task_id, payload
        ) VALUES (
            'run_group_tasks', 'owner_contract_changed', NEW.group_id, NEW.task_id,
            jsonb_build_object(
                'old_task_id', OLD.task_id,
                'had_review_snapshot', OLD.review_snapshot IS NOT NULL,
                'has_review_snapshot', NEW.review_snapshot IS NOT NULL
            )
        );
    END IF;
    RETURN NULL;""",
)

#: Capture legacy `review_prepared_at = NULL` resets even when already NULL.
DUE_RESET_TRIGGER = RowTriggerSpec(
    function_name="hr_cap_run_group_tasks_due_reset",
    trigger_name="hr_cap_run_group_tasks_due_reset",
    table="run_group_tasks",
    timing="AFTER",
    event="UPDATE",
    update_of=("review_prepared_at",),
    when="NEW.review_snapshot IS NOT NULL AND NEW.review_prepared_at IS NULL",
    body=(
        "INSERT INTO human_review_requests (source_table, reason, group_id, task_id)\n"
        "    VALUES (\n"
        "        'run_group_tasks', 'owner_due_reset', NEW.group_id, NEW.task_id\n"
        "    );\n"
        "    RETURN NULL;"
    ),
)

#: Watched-column UPDATE capture on `human_review_collections` (skips coverage writes).
COLLECTION_UPDATE_TRIGGER = RowTriggerSpec(
    function_name="hr_cap_human_review_collections_update",
    trigger_name="hr_cap_human_review_collections_update",
    table="human_review_collections",
    timing="AFTER",
    event="UPDATE",
    update_of=(
        "collection_id",
        "artifacts_pending",
        "scope_key",
        "task_org",
        "task_name",
        "task_id",
    ),
    when=(
        "(NEW.collection_id, NEW.artifacts_pending, NEW.scope_key, NEW.task_org, "
        "NEW.task_name, NEW.task_id) IS DISTINCT FROM (OLD.collection_id, "
        "OLD.artifacts_pending, OLD.scope_key, OLD.task_org, OLD.task_name, "
        "OLD.task_id)"
    ),
    body="""IF OLD.collection_id IS DISTINCT FROM NEW.collection_id THEN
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
    RETURN NULL;""",
)

ROW_TRIGGERS: tuple[RowTriggerSpec, ...] = (
    ROUTE_TOKEN_TRIGGER,
    JOB_UPDATE_TRIGGER,
    TASK_UPDATE_TRIGGER,
    DUE_RESET_TRIGGER,
    COLLECTION_UPDATE_TRIGGER,
)

#: Declarative single-table capture rules for all nine pending-review source tables.
CAPTURE_REGISTRY: tuple[StatementCaptureSpec, ...] = (
    StatementCaptureSpec(
        table="job_submissions",
        pk_columns=("job_id",),
        watched_columns=("finished_at", "deployment"),
        events=("INSERT", "DELETE"),
        insert_sql="""INSERT INTO human_review_requests (
            source_table, reason, job_id, new_deployment, new_route_token
        )
        SELECT 'job_submissions', 'job_finished', n.job_id,
               n.deployment, n.review_route_token
        FROM new_rows n
        WHERE n.finished_at IS NOT NULL""",
        delete_sql="""INSERT INTO human_review_requests (
            source_table, reason, job_id, old_deployment, old_route_token
        )
        SELECT 'job_submissions', 'job_removed', o.job_id,
               o.deployment, o.review_route_token
        FROM old_rows o""",
    ),
    StatementCaptureSpec(
        table="run_group_attempt_executions",
        pk_columns=("slot_id", "attempt_number"),
        watched_columns=(
            "group_id",
            "task_id",
            "job_id",
            "slot_id",
            "attempt_number",
            "automatic_retry_evaluated_at",
            "automatic_retry_decision",
        ),
        events=("INSERT", "UPDATE", "DELETE"),
        insert_sql="""INSERT INTO human_review_requests (
            source_table, reason, group_id, task_id, job_id, slot_id, attempt_number
        )
        SELECT 'run_group_attempt_executions', 'execution_linked',
               n.group_id, n.task_id, n.job_id, n.slot_id, n.attempt_number
        FROM new_rows n
        UNION ALL
        SELECT 'run_group_attempt_executions', 'retry_evaluated',
               n.group_id, n.task_id, n.job_id, n.slot_id, n.attempt_number
        FROM new_rows n
        WHERE n.automatic_retry_evaluated_at IS NOT NULL
           OR n.automatic_retry_decision IS NOT NULL""",
        update_sql="""INSERT INTO human_review_requests (
            source_table, reason, group_id, task_id, job_id,
            slot_id, attempt_number, payload
        )
        SELECT 'run_group_attempt_executions', 'execution_removed',
               o.group_id, o.task_id, o.job_id, o.slot_id, o.attempt_number, NULL::jsonb
        FROM old_rows o
        LEFT JOIN new_rows n
          ON n.slot_id = o.slot_id AND n.attempt_number = o.attempt_number
        WHERE n.slot_id IS NULL
        UNION ALL
        SELECT 'run_group_attempt_executions', 'execution_linked',
               n.group_id, n.task_id, n.job_id, n.slot_id, n.attempt_number, NULL::jsonb
        FROM new_rows n
        LEFT JOIN old_rows o
          ON o.slot_id = n.slot_id AND o.attempt_number = n.attempt_number
        WHERE o.slot_id IS NULL
        UNION ALL
        SELECT 'run_group_attempt_executions', 'retry_evaluated',
               n.group_id, n.task_id, n.job_id, n.slot_id, n.attempt_number, NULL::jsonb
        FROM new_rows n
        LEFT JOIN old_rows o
          ON o.slot_id = n.slot_id AND o.attempt_number = n.attempt_number
        WHERE (
            o.slot_id IS NULL
            AND (
                n.automatic_retry_evaluated_at IS NOT NULL
                OR n.automatic_retry_decision IS NOT NULL
            )
        ) OR (
            o.slot_id IS NOT NULL
            AND (
                n.automatic_retry_evaluated_at
                IS DISTINCT FROM o.automatic_retry_evaluated_at
                OR n.automatic_retry_decision
                IS DISTINCT FROM o.automatic_retry_decision
            )
        )
        UNION ALL
        SELECT 'run_group_attempt_executions', 'execution_moved',
               n.group_id, n.task_id, n.job_id, n.slot_id, n.attempt_number,
               jsonb_build_object(
                   'old_group_id', o.group_id,
                   'old_task_id', o.task_id,
                   'old_job_id', o.job_id
               )
        FROM new_rows n
        JOIN old_rows o
          ON o.slot_id = n.slot_id AND o.attempt_number = n.attempt_number
        WHERE (n.group_id, n.task_id, n.job_id)
              IS DISTINCT FROM (o.group_id, o.task_id, o.job_id)""",
        delete_sql="""INSERT INTO human_review_requests (
            source_table, reason, group_id, task_id, job_id, slot_id, attempt_number
        )
        SELECT 'run_group_attempt_executions', 'execution_removed',
               o.group_id, o.task_id, o.job_id, o.slot_id, o.attempt_number
        FROM old_rows o""",
    ),
    StatementCaptureSpec(
        table="run_group_jobs",
        pk_columns=("job_id",),
        watched_columns=("group_id", "task_id", "job_id"),
        events=("INSERT", "UPDATE", "DELETE"),
        insert_sql="""INSERT INTO human_review_requests (
            source_table, reason, group_id, task_id, job_id
        )
        SELECT 'run_group_jobs', 'group_job_linked', n.group_id, n.task_id, n.job_id
        FROM new_rows n""",
        update_sql="""INSERT INTO human_review_requests (
            source_table, reason, group_id, task_id, job_id, payload
        )
        SELECT 'run_group_jobs', 'group_job_removed',
               o.group_id, o.task_id, o.job_id, NULL::jsonb
        FROM old_rows o
        LEFT JOIN new_rows n ON n.job_id = o.job_id
        WHERE n.job_id IS NULL
        UNION ALL
        SELECT 'run_group_jobs', 'group_job_linked',
               n.group_id, n.task_id, n.job_id, NULL::jsonb
        FROM new_rows n
        LEFT JOIN old_rows o ON o.job_id = n.job_id
        WHERE o.job_id IS NULL
        UNION ALL
        SELECT 'run_group_jobs', 'group_job_moved',
               n.group_id, n.task_id, n.job_id,
               jsonb_build_object('old_group_id', o.group_id, 'old_task_id', o.task_id)
        FROM new_rows n
        JOIN old_rows o ON o.job_id = n.job_id
        WHERE (n.group_id, n.task_id) IS DISTINCT FROM (o.group_id, o.task_id)""",
        delete_sql="""INSERT INTO human_review_requests (
            source_table, reason, group_id, task_id, job_id
        )
        SELECT 'run_group_jobs', 'group_job_removed', o.group_id, o.task_id, o.job_id
        FROM old_rows o""",
    ),
    StatementCaptureSpec(
        table="run_group_attempt_current_executions",
        pk_columns=("slot_id",),
        watched_columns=("attempt_number", "job_id"),
        events=("INSERT", "UPDATE", "DELETE"),
        insert_sql="""INSERT INTO human_review_requests (
            source_table, reason, slot_id, job_id, attempt_number
        )
        SELECT 'run_group_attempt_current_executions', 'current_execution_changed',
               n.slot_id, n.job_id, n.attempt_number
        FROM new_rows n""",
        update_sql="""INSERT INTO human_review_requests (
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
              IS DISTINCT FROM (o.attempt_number, o.job_id)""",
        delete_sql="""INSERT INTO human_review_requests (
            source_table, reason, slot_id, job_id, attempt_number
        )
        SELECT 'run_group_attempt_current_executions', 'current_execution_removed',
               o.slot_id, o.job_id, o.attempt_number
        FROM old_rows o""",
    ),
    StatementCaptureSpec(
        table="run_group_tasks",
        pk_columns=("group_id", "ordinal"),
        watched_columns=("group_id", "task_id", "task_digest", "review_snapshot"),
        events=("INSERT", "DELETE"),
        insert_sql="""INSERT INTO human_review_requests (
            source_table, reason, group_id, task_id
        )
        SELECT 'run_group_tasks', 'owner_created', n.group_id, n.task_id
        FROM new_rows n
        WHERE n.review_snapshot IS NOT NULL""",
        delete_sql="""INSERT INTO human_review_requests (
            source_table, reason, group_id, task_id
        )
        SELECT 'run_group_tasks', 'owner_removed', o.group_id, o.task_id
        FROM old_rows o
        WHERE o.review_snapshot IS NOT NULL""",
    ),
    StatementCaptureSpec(
        table="run_groups",
        pk_columns=("group_id",),
        watched_columns=(
            "custom_benchmark_id",
            "submitted_by",
            "owner_only",
            "deployment",
        ),
        events=("UPDATE", "DELETE"),
        update_sql="""INSERT INTO human_review_requests (
            source_table, reason, group_id, custom_benchmark_id,
            submitted_by, owner_only, launch_deployment, payload
        )
        SELECT 'run_groups', 'group_removed', o.group_id, o.custom_benchmark_id,
               o.submitted_by, o.owner_only, o.deployment, NULL::jsonb
        FROM old_rows o
        LEFT JOIN new_rows n ON n.group_id = o.group_id
        WHERE n.group_id IS NULL
        UNION ALL
        SELECT 'run_groups', 'group_scope_changed', n.group_id, n.custom_benchmark_id,
               n.submitted_by, n.owner_only, n.deployment, NULL::jsonb
        FROM new_rows n
        LEFT JOIN old_rows o ON o.group_id = n.group_id
        WHERE o.group_id IS NULL
        UNION ALL
        SELECT 'run_groups', 'group_scope_changed', n.group_id, n.custom_benchmark_id,
               n.submitted_by, n.owner_only, n.deployment,
               jsonb_build_object(
                   'old_custom_benchmark_id', o.custom_benchmark_id,
                   'old_submitted_by', o.submitted_by,
                   'old_owner_only', o.owner_only,
                   'old_launch_deployment', o.deployment
               )
        FROM new_rows n
        JOIN old_rows o ON o.group_id = n.group_id
        WHERE (n.custom_benchmark_id, n.submitted_by, n.owner_only, n.deployment)
              IS DISTINCT FROM (
                  o.custom_benchmark_id, o.submitted_by, o.owner_only, o.deployment
              )""",
        delete_sql="""INSERT INTO human_review_requests (
            source_table, reason, group_id, custom_benchmark_id,
            submitted_by, owner_only, launch_deployment
        )
        SELECT 'run_groups', 'group_removed', o.group_id, o.custom_benchmark_id,
               o.submitted_by, o.owner_only, o.deployment
        FROM old_rows o""",
    ),
    StatementCaptureSpec(
        table="run_group_task_revisions",
        pk_columns=("group_id", "task_id"),
        watched_columns=("group_id", "task_id", "revision_id", "revision_digest"),
        events=("INSERT", "UPDATE", "DELETE"),
        insert_sql="""INSERT INTO human_review_requests (
            source_table, reason, group_id, task_id
        )
        SELECT 'run_group_task_revisions', 'pin_added', n.group_id, n.task_id
        FROM new_rows n""",
        update_sql="""INSERT INTO human_review_requests (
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
              IS DISTINCT FROM (o.revision_id, o.revision_digest)""",
        delete_sql="""INSERT INTO human_review_requests (
            source_table, reason, group_id, task_id
        )
        SELECT 'run_group_task_revisions', 'pin_removed', o.group_id, o.task_id
        FROM old_rows o""",
    ),
    StatementCaptureSpec(
        table="human_review_collections",
        pk_columns=("collection_id",),
        watched_columns=(
            "artifacts_pending",
            "scope_key",
            "task_org",
            "task_name",
            "task_id",
        ),
        events=("INSERT", "DELETE"),
        insert_sql="""INSERT INTO human_review_requests (
            source_table, reason, collection_id, custom_benchmark_id,
            submitted_by, scope_key, task_org, task_name, task_id, artifacts_pending
        )
        SELECT 'human_review_collections', 'round_created',
               n.collection_id, n.custom_benchmark_id, n.owner_id, n.scope_key,
               n.task_org, n.task_name, n.task_id, n.artifacts_pending
        FROM new_rows n""",
        delete_sql="""INSERT INTO human_review_requests (
            source_table, reason, collection_id, custom_benchmark_id,
            submitted_by, scope_key, task_org, task_name, task_id, artifacts_pending
        )
        SELECT 'human_review_collections', 'round_removed',
               o.collection_id, o.custom_benchmark_id, o.owner_id, o.scope_key,
               o.task_org, o.task_name, o.task_id, o.artifacts_pending
        FROM old_rows o""",
    ),
    StatementCaptureSpec(
        table="tasks",
        pk_columns=("task_id",),
        watched_columns=("org", "name"),
        events=("UPDATE", "DELETE"),
        update_sql="""INSERT INTO human_review_requests (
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
        WHERE (n.org, n.name) IS DISTINCT FROM (o.org, o.name)""",
        delete_sql="""INSERT INTO human_review_requests (
            source_table, reason, task_id, task_org, task_name
        )
        SELECT 'tasks', 'task_removed', o.task_id, o.org, o.name
        FROM old_rows o""",
    ),
)


def _render_row_trigger(spec: RowTriggerSpec) -> tuple[str, ...]:
    """Render one row trigger's function, JIT setting, and trigger DDL."""
    cols = f" OF {', '.join(spec.update_of)}" if spec.update_of else ""
    return (
        f"CREATE FUNCTION {spec.function_name}() RETURNS trigger\n"
        f"LANGUAGE plpgsql AS $$\n"
        f"BEGIN\n"
        f"    {spec.body}\n"
        f"END;\n"
        f"$$",
        f"ALTER FUNCTION {spec.function_name}() SET jit = off",
        f"CREATE TRIGGER {spec.trigger_name}\n"
        f"    {spec.timing} {spec.event}{cols} ON {spec.table}\n"
        f"    FOR EACH ROW\n"
        f"    WHEN ({spec.when})\n"
        f"    EXECUTE FUNCTION {spec.function_name}()",
    )


def _render_statement_capture(spec: StatementCaptureSpec) -> tuple[str, ...]:
    """Render one table's statement capture function, JIT setting, and triggers."""
    branches: list[str] = []
    event_sql = {
        "INSERT": spec.insert_sql,
        "UPDATE": spec.update_sql,
        "DELETE": spec.delete_sql,
    }
    for index, event in enumerate(spec.events):
        body = event_sql[event]
        if body is None:
            raise ValueError(f"{spec.table} declares {event} with no SQL body")
        keyword = "IF" if index == 0 else "ELSIF"
        branches.append(f"    {keyword} TG_OP = '{event}' THEN\n        {body};")
    fn_body = "\n".join(branches) + "\n    END IF;\n    RETURN NULL;"
    referencing = {
        "INSERT": "NEW TABLE AS new_rows",
        "DELETE": "OLD TABLE AS old_rows",
        "UPDATE": "OLD TABLE AS old_rows NEW TABLE AS new_rows",
    }
    return (
        f"CREATE FUNCTION {spec.function_name}() RETURNS trigger\n"
        f"LANGUAGE plpgsql AS $$\n"
        f"BEGIN\n"
        f"{fn_body}\n"
        f"END;\n"
        f"$$",
        f"ALTER FUNCTION {spec.function_name}() SET jit = off",
        *(
            f"CREATE TRIGGER {spec.trigger_name(event)}\n"
            f"    AFTER {event} ON {spec.table}\n"
            f"    REFERENCING {referencing[event]}\n"
            f"    FOR EACH STATEMENT\n"
            f"    EXECUTE FUNCTION {spec.function_name}()"
            for event in spec.events
        ),
    )


def capture_sql() -> tuple[str, ...]:
    """Return every CREATE FUNCTION, ALTER FUNCTION, and CREATE TRIGGER statement."""
    statements: list[str] = []
    for row_spec in ROW_TRIGGERS:
        statements.extend(_render_row_trigger(row_spec))
    for stmt_spec in CAPTURE_REGISTRY:
        statements.extend(_render_statement_capture(stmt_spec))
    return tuple(statements)


def capture_downgrade_sql() -> tuple[str, ...]:
    """Return exact inverse DROP TRIGGER and DROP FUNCTION statements."""
    statements: list[str] = []
    for stmt_spec in reversed(CAPTURE_REGISTRY):
        for event in reversed(stmt_spec.events):
            statements.append(
                f"DROP TRIGGER IF EXISTS {stmt_spec.trigger_name(event)} "
                f"ON {stmt_spec.table}"
            )
        statements.append(f"DROP FUNCTION IF EXISTS {stmt_spec.function_name}()")
    for row_spec in reversed(ROW_TRIGGERS):
        statements.append(
            f"DROP TRIGGER IF EXISTS {row_spec.trigger_name} ON {row_spec.table}"
        )
        statements.append(f"DROP FUNCTION IF EXISTS {row_spec.function_name}()")
    return tuple(statements)
