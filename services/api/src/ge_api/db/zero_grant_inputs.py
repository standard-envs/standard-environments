"""The tables Zero's read rules read, and the subjects a write to each queues for the
grant projector; `test_zero_read_grants` fails when a rule reads a table not here."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

#: The part name of a board's mark (`analyze_parts.MARK`), kept literal for migrations.
MARK_PART = '["stale"]'
#: A stored page's coverage columns and whether it holds a page at all.
STORED_PAGE = (
    "page_id",
    "named_run_group_ids",
    "task_ids",
    "page_trial_ids",
    "({row}.page IS NULL)",
)


@dataclass(frozen=True)
class GrantInput:
    """One table whose insert or delete (when *writes*), or change of *columns* (any
    column when None; `{row}` marks an expression), queues *subjects* over row `r`."""

    name: str
    table: str
    columns: tuple[str, ...] | None
    subjects: str
    writes: bool = True


GRANT_INPUTS: tuple[GrantInput, ...] = (
    # A new account's role needs no regrant: `user:` decides its rows.
    GrantInput(
        "users_role", "users", ("role",), "ARRAY['role:' || r.user_id]", writes=False
    ),
    GrantInput("users", "users", ("is_active",), "ARRAY['user:' || r.user_id]"),
    # A rule may branch on a capability in Python, where no statement shows it.
    GrantInput(
        "user_capabilities",
        "user_capabilities",
        ("user_id", "capability"),
        "ARRAY['user:' || r.user_id]",
    ),
    GrantInput(
        "identities",
        "identities",
        ("provider", "subject", "user_id"),
        "ARRAY['user:' || r.user_id]",
    ),
    GrantInput(
        "identity_deletions",
        "identity_deletions",
        ("provider", "subject"),
        "ARRAY(SELECT 'user:' || i.user_id FROM identities i "
        "WHERE i.provider = r.provider AND i.subject = r.subject)",
    ),
    GrantInput(
        "tasks",
        "tasks",
        ("visibility", "state", "contributor_id", "digest"),
        "ARRAY['task:' || r.task_id]",
    ),
    GrantInput(
        "task_shares",
        "task_shares",
        ("task_id", "user_id"),
        "ARRAY['task:' || r.task_id]",
    ),
    GrantInput(
        "task_run_returns",
        "task_run_returns",
        ("fork_task_id", "parent_task_id"),
        "ARRAY['task:' || r.fork_task_id, 'task:' || r.parent_task_id]",
    ),
    GrantInput(
        "skill2env_task_origins",
        "skill2env_task_origins",
        ("task_id", "security_approved_at"),
        "ARRAY['task:' || r.task_id]",
    ),
    GrantInput(
        "custom_benchmarks",
        "custom_benchmarks",
        ("owner_id", "visibility", "archived_at", "deletion_started_at"),
        "ARRAY['benchmark:' || r.benchmark_id]",
    ),
    GrantInput(
        "custom_benchmark_shares",
        "custom_benchmark_shares",
        ("benchmark_id", "user_id"),
        "ARRAY['benchmark:' || r.benchmark_id]",
    ),
    GrantInput(
        "custom_benchmark_tasks",
        "custom_benchmark_tasks",
        ("benchmark_id", "task_id"),
        "ARRAY['benchmark:' || r.benchmark_id, 'task:' || r.task_id]",
    ),
    GrantInput(
        "job_submissions",
        "job_submissions",
        (
            "task_id",
            "submitted_by",
            "harbor_job_config",
            "grading_purpose",
            "retry_of_trial_id",
            "status",
            "purged_at",
        ),
        "ARRAY['job:' || r.job_id]",
    ),
    GrantInput(
        "trials",
        "trials",
        ("job_id", "task_id", "owner_only", "submitted_by"),
        "ARRAY['trial:' || r.trial_id, 'job:' || r.job_id]",
    ),
    GrantInput(
        "run_groups",
        "run_groups",
        ("submitted_by", "owner_only", "custom_benchmark_id", "dataset_id"),
        "ARRAY['group:' || r.group_id]",
    ),
    GrantInput(
        "run_group_jobs",
        "run_group_jobs",
        ("group_id", "job_id"),
        "ARRAY['group:' || r.group_id, 'job:' || r.job_id]",
    ),
    GrantInput(
        "run_group_attempt_executions",
        "run_group_attempt_executions",
        ("group_id", "job_id"),
        "ARRAY['group:' || r.group_id, 'job:' || r.job_id]",
    ),
    GrantInput(
        "run_group_tasks",
        "run_group_tasks",
        ("group_id", "task_id"),
        "ARRAY['group:' || r.group_id, 'task:' || r.task_id]",
    ),
    GrantInput(
        "run_group_task_revisions",
        "run_group_task_revisions",
        ("group_id", "task_id"),
        "ARRAY['group:' || r.group_id, 'task:' || r.task_id]",
    ),
    GrantInput(
        "draft_revision_runs",
        "draft_revision_runs",
        ("job_id",),
        "ARRAY['job:' || r.job_id]",
    ),
    GrantInput(
        "campaigns",
        "campaigns",
        ("status", "dataset_id", "custom_benchmark_id"),
        "ARRAY['campaign:' || r.campaign_id]",
    ),
    GrantInput(
        "canonical_dataset_tasks",
        "canonical_dataset_tasks",
        ("dataset_id", "task_id", "task_digest"),
        "ARRAY['dataset:' || r.dataset_id, 'task:' || r.task_id]",
    ),
    # Review finding (any analyses column queues a regrant) stands: the rule loads the
    # whole row and Python reads its attributes, so no test could hold a column list,
    # and a missed column is a stale allow; each write regrants only its analysis.
    GrantInput("analyses", "analyses", None, "ARRAY['analysis:' || r.analysis_id]"),
    GrantInput(
        "analysis_jobs", "analysis_jobs", None, "ARRAY['analysis:' || r.analysis_id]"
    ),
    GrantInput(
        "analysis_trials",
        "analysis_trials",
        None,
        "ARRAY['analysis:' || r.analysis_id]",
    ),
    GrantInput(
        "analysis_files",
        "analysis_files",
        ("analysis_id",),
        "ARRAY['analysis:' || r.analysis_id]",
    ),
    GrantInput(
        "improvement_issues",
        "improvement_issues",
        ("origin_analysis_id",),
        "ARRAY['issue:' || r.issue_id]",
    ),
    GrantInput(
        "analysis_sources",
        "analysis_sources",
        ("analysis_id", "source_analysis_id"),
        "ARRAY['analysis:' || r.analysis_id]",
    ),
    GrantInput(
        "skill_refinements",
        "skill_refinements",
        ("analysis_id", "candidate_overlay_id", "session_id", "context"),
        "ARRAY['analysis:' || r.analysis_id] || ARRAY(SELECT 'analysis:' || "
        "a.analysis_id FROM analyses a WHERE a.skill_overlay_id = "
        "r.candidate_overlay_id)",
    ),
    GrantInput(
        "task_qa_sessions",
        "task_qa_sessions",
        ("owner_id", "benchmark_id"),
        "ARRAY(SELECT 'analysis:' || a.analysis_id FROM skill_refinements s "
        "JOIN analyses a ON a.analysis_id = s.analysis_id "
        "OR a.skill_overlay_id = s.candidate_overlay_id "
        "WHERE s.session_id = r.session_id)",
    ),
    *(
        GrantInput(
            table,
            table,
            (owner, "board_id", "trial_ids", "run_group_ids", *columns),
            "ARRAY['board:' || r.board_id"
            + (", 'page:' || r.page_id]" if "page_id" in columns else "]"),
        )
        for table, owner, columns in (
            ("analyze_judge_stats", "benchmark_id", ()),
            ("analyze_dataset_judge_stats", "dataset_id", ()),
            *(
                (table, owner, (*key, *STORED_PAGE))
                for table, owner, key in (
                    ("analyze_group_stats", "benchmark_id", ("group_id",)),
                    ("analyze_dataset_stats", "dataset_id", ("group_id",)),
                    ("analyze_model_stats", "benchmark_id", ("settings_id",)),
                    ("analyze_dataset_model_stats", "dataset_id", ("settings_id",)),
                )
            ),
        )
    ),
    # Only a mark decides a read: a definition mark withholds the stored page.
    GrantInput(
        "analyze_board_parts",
        "analyze_board_parts",
        ("part", "value"),
        f"CASE WHEN r.part = '{MARK_PART}' THEN ARRAY['board:' || r.board_id] "
        "ELSE ARRAY[]::text[] END",
    ),
    *(
        GrantInput(
            table,
            table,
            ("kind", "created_by", "custom_benchmark_id", "dataset_id"),
            "ARRAY['benchmark:' || r.custom_benchmark_id, 'dataset:' || r.dataset_id]",
        )
        for table in ("leaderboard_groups", "leaderboard_model_settings")
    ),
    GrantInput(
        "canonical_dataset_publications",
        "canonical_dataset_publications",
        ("dataset_id",),
        "ARRAY['dataset:' || r.dataset_id]",
    ),
)


def _on(column: str, row: str) -> str:
    """*column* read from the trigger's OLD or NEW row."""
    return column.format(row=row) if "{row}" in column else f"{row}.{column}"


def _different(columns: tuple[str, ...]) -> str:
    """The WHEN clause for an update that changes one of *columns*."""
    old = ", ".join(_on(name, "OLD") for name in columns)
    new = ", ".join(_on(name, "NEW") for name in columns)
    return f"ROW({old}) IS DISTINCT FROM ROW({new})"


def install(op: Any, inputs: tuple[GrantInput, ...] = GRANT_INPUTS) -> None:
    """Create or replace each input's queueing trigger, so a write and its grant
    subjects commit together."""
    for row in inputs:
        when = f"WHEN ({_different(row.columns)}) " if row.columns else ""
        write = (
            f"CREATE TRIGGER zero_grant_{row.name}_write AFTER INSERT OR DELETE ON "
            f"{row.table}\nFOR EACH ROW EXECUTE FUNCTION zero_grant_{row.name}();\n"
            if row.writes
            else ""
        )
        op.execute(f"""
CREATE OR REPLACE FUNCTION zero_grant_{row.name}()
RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    r {row.table}%ROWTYPE;
    subjects text[];
BEGIN
    IF TG_OP = 'DELETE' THEN r := OLD; ELSE r := NEW; END IF;
    subjects := {row.subjects};
    IF TG_OP = 'UPDATE' THEN
        r := OLD;
        subjects := subjects || {row.subjects};
    END IF;
    INSERT INTO zero_grant_dirty (subject)
    SELECT DISTINCT s FROM unnest(subjects) AS s WHERE s IS NOT NULL;
    RETURN NULL;
END; $$;
DROP TRIGGER IF EXISTS zero_grant_{row.name}_write ON {row.table};
DROP TRIGGER IF EXISTS zero_grant_{row.name}_update ON {row.table};
{write}CREATE TRIGGER zero_grant_{row.name}_update AFTER UPDATE ON {row.table}
FOR EACH ROW {when}EXECUTE FUNCTION zero_grant_{row.name}();
""")


def uninstall(op: Any, inputs: tuple[GrantInput, ...] = GRANT_INPUTS) -> None:
    """Drop each input's queueing trigger and its function."""
    for row in inputs:
        op.execute(f"DROP TRIGGER IF EXISTS zero_grant_{row.name}_write ON {row.table}")
        op.execute(
            f"DROP TRIGGER IF EXISTS zero_grant_{row.name}_update ON {row.table}"
        )
        op.execute(f"DROP FUNCTION IF EXISTS zero_grant_{row.name}()")
