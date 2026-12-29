"""Advance the Search v2 content and access revisions with their input writes."""

from typing import NamedTuple

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "a2f7c4e91d68"
down_revision = "c4e81f6a27d9"
branch_labels = None
depends_on = None


class _Input(NamedTuple):
    """Columns projected into each revision and an optional runtime input filter."""

    content: str = ""
    access: str = ""
    where: str = ""
    row_update: bool = False


_TASK_SCOPE = "task_id visibility state generated_origin"
_COMMUNITY = "benchmark_id visibility archived_at deletion_started_at"
_MEMBERS = "benchmark_id task_id"
_RETURNS = "fork_task_id parent_task_id"
_RUN_KEYS = "job_id key"

_INPUTS = {
    "datasets": _Input(content="dataset_id name org description version"),
    "canonical_dataset_publications": _Input(
        content=(
            "dataset_id name version created_at is_current source_published_at "
            "source_published_at_kind source_published_at_source "
            "signed_in_scored_run_count public_scored_run_count"
        )
    ),
    "canonical_dataset_tasks": _Input(content="dataset_id task_id task_digest ordinal"),
    "tasks": _Input(
        content=(
            f"{_TASK_SCOPE} digest org name version title summary domain category "
            "difficulty tags app_slugs declared_agent_timeout_sec declared_mcp_servers "
            "superseded_by_task_id forked_from_digest"
        ),
        access=f"{_TASK_SCOPE} contributor_id organization_id",
    ),
    "task_metadata_documents": _Input(content="task_id digest document"),
    "task_taxonomy_assignments": _Input(
        content="task_id taxonomy_version axis term_key is_primary"
    ),
    "task_taxonomy_registry_terms": _Input(
        content="taxonomy_version axis term_key label definition sort_order"
    ),
    "task_shares": _Input(access="task_id user_id can_edit"),
    "custom_benchmark_shares": _Input(access="benchmark_id user_id can_edit"),
    "custom_benchmarks": _Input(_COMMUNITY, _COMMUNITY),
    "custom_benchmark_tasks": _Input(_MEMBERS, _MEMBERS),
    "task_run_returns": _Input(_RETURNS, _RETURNS),
    "organizations": _Input(access="organization_id kind"),
    "organization_members": _Input(access="organization_id user_id"),
    "users": _Input(access="user_id role is_active"),
    # task_run_times pools root trials over fork lineages and excludes replaced jobs.
    "trials": _Input(
        content="trial_id job_id task_id owner_only n_output_tokens harbor_payload",
        access="trial_id owner_only",
    ),
    "trial_outcomes": _Input(
        content=(
            "job_id root_trial_id task_org task_name authoritative outcome_class "
            "no_answer failure_class"
        ),
        # ADR-0056 §9: no BEFORE trigger sets these columns. Skip projected_at writes.
        row_update=True,
    ),
    "job_submissions": _Input(
        content="job_id status retry_of_job_id retry_of_trial_id purged_at",
        access="job_id purged_at",
    ),
    "run_group_attempt_executions": _Input(
        content="job_id attempt_number predecessor_job_id"
    ),
    "run_group_attempt_current_executions": _Input(content="job_id"),
    "trial_metric_values": _Input(
        content="trial_id metric_key complete value",
        where=" WHERE metric_key IN ('agent_execution_seconds', 'wall_seconds')",
    ),
    "run_list_keys": _Input(
        _RUN_KEYS,
        _RUN_KEYS,
        " WHERE key IN ('audience:public', 'audience:signed_in', 'bench:open')",
    ),
}

# A busy writer keeps its own row until commit. The next writer takes a free one
# or starts another, so even transactions committing out of order change the sum.
_ADVANCE = """
CREATE FUNCTION search_v2_advance(content boolean, access boolean) RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
    UPDATE search_v2_revisions
    SET content_generation = content_generation + content::integer,
        access_generation = access_generation + access::integer
    WHERE id = (
        SELECT id FROM search_v2_revisions
        ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED
    );
    IF NOT FOUND THEN
        INSERT INTO search_v2_revisions (content_generation, access_generation)
        VALUES (content::integer, access::integer);
    END IF;
    IF content THEN
        PERFORM pg_notify('search_v2_content_changed', '');
    END IF;
    IF access THEN
        PERFORM pg_notify('search_v2_access_changed', '');
    END IF;
END;
$$
"""

_EVENTS = {
    "INSERT": "REFERENCING NEW TABLE AS new_rows",
    "DELETE": "REFERENCING OLD TABLE AS old_rows",
    "UPDATE": "REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows",
    "TRUNCATE": "",
}
_quote = postgresql.dialect().identifier_preparer.quote


def _changed(fields: str, where: str) -> str:
    """Compare projected multisets, including moves into or out of a runtime filter."""
    if not fields:
        return "false"
    columns = ", ".join(_quote(field) for field in fields.split())
    old = f"SELECT {columns} FROM old_rows{where}"
    new = f"SELECT {columns} FROM new_rows{where}"
    removed = f"EXISTS ({old} EXCEPT ALL {new})"
    # UPDATE has equally many old and new rows unless the filter removes some.
    if not where:
        return removed
    return f"{removed} OR EXISTS ({new} EXCEPT ALL {old})"


def _update(inputs: _Input) -> str:
    """Coalesce outcome updates per transaction and compare other inputs in bulk."""
    if inputs.row_update:
        return """
        IF current_setting('ge.v2_outcome_xid', true)
                IS DISTINCT FROM pg_current_xact_id()::text THEN
            PERFORM search_v2_advance(true, false);
            PERFORM set_config('ge.v2_outcome_xid', pg_current_xact_id()::text, true);
        END IF;"""
    return f"""
        content_changed := {_changed(inputs.content, inputs.where)};
        access_changed := {_changed(inputs.access, inputs.where)};
        IF content_changed OR access_changed THEN
            PERFORM search_v2_advance(content_changed, access_changed);
        END IF;"""


def _handler(table: str, inputs: _Input) -> str:
    """Render one trigger function for the table's four events."""
    content = str(bool(inputs.content)).lower()
    access = str(bool(inputs.access)).lower()
    return f"""
CREATE FUNCTION {_quote("search_v2_" + table)}() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    content_changed boolean;
    access_changed boolean;
BEGIN
    IF TG_OP = 'UPDATE' THEN
{_update(inputs)}
    ELSIF TG_OP = 'INSERT' THEN
        IF EXISTS (SELECT 1 FROM new_rows{inputs.where}) THEN
            PERFORM search_v2_advance({content}, {access});
        END IF;
    ELSIF TG_OP = 'DELETE' THEN
        IF EXISTS (SELECT 1 FROM old_rows{inputs.where}) THEN
            PERFORM search_v2_advance({content}, {access});
        END IF;
    ELSE
        PERFORM search_v2_advance({content}, {access});
    END IF;
    RETURN NULL;
END;
$$
"""


def upgrade() -> None:
    """Install the counters and input triggers without scanning existing records."""
    op.create_table(
        "search_v2_revisions",
        sa.Column("id", sa.BigInteger, sa.Identity(), primary_key=True),
        sa.Column("content_generation", sa.BigInteger, nullable=False),
        sa.Column("access_generation", sa.BigInteger, nullable=False),
    )
    op.execute(_ADVANCE)
    for table, inputs in _INPUTS.items():
        # bounded: create one function per input table
        op.execute(_handler(table, inputs))
        for event, transition in _EVENTS.items():
            verb = event
            scope = f"{transition} FOR EACH STATEMENT"
            if event == "UPDATE" and inputs.row_update:
                fields = [_quote(field) for field in inputs.content.split()]
                verb = f"UPDATE OF {', '.join(fields)}"
                old = ", ".join(f"OLD.{field}" for field in fields)
                new = ", ".join(f"NEW.{field}" for field in fields)
                scope = f"FOR EACH ROW WHEN (({old}) IS DISTINCT FROM ({new}))"
            # bounded: create one trigger per input table and event
            op.execute(
                f"CREATE TRIGGER search_v2_{event.lower()} AFTER {verb} "
                f"ON {_quote(table)} {scope} "
                f"EXECUTE FUNCTION {_quote('search_v2_' + table)}()"
            )


def downgrade() -> None:
    """Remove the input triggers before dropping the counters they write."""
    for table in _INPUTS:
        for event in _EVENTS:
            # bounded: drop the trigger for this table and event
            op.execute(f"DROP TRIGGER search_v2_{event.lower()} ON {_quote(table)}")
        # bounded: drop the function for this input table
        op.execute(f"DROP FUNCTION {_quote('search_v2_' + table)}()")
    op.execute("DROP FUNCTION search_v2_advance(boolean, boolean)")
    op.drop_table("search_v2_revisions")
