"""Search input writes and the revisions visible to the next reader."""

from __future__ import annotations

import importlib.util
import re
from decimal import Decimal
from io import StringIO
from unittest.mock import Mock

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.util import load_python_file
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.services.run_visibility import account_run_keys
from ge_api.services.task_run_times import TIMINGS
from ge_api.testing import API_ROOT


def _ddl(direction: str) -> str:
    """Render the migration with Alembic's offline PostgreSQL dialect."""
    folder = API_ROOT / "migrations/versions"
    filename = "20261229_search_v2_revisions.py"
    assert (folder / filename).is_file(), "missing search revision migration"
    migration = load_python_file(str(folder), filename)
    output = StringIO()
    context = MigrationContext.configure(
        dialect_name="postgresql", opts={"as_sql": True, "output_buffer": output}
    )
    with Operations.context(context):
        getattr(migration, direction)()
    return output.getvalue()


def test_share_revocation_wakes_access_without_requesting_a_build() -> None:
    """A deleted direct grant must wake readers even if the index stays unchanged."""
    ddl = _ddl("upgrade")
    trigger = re.search(
        r"AFTER DELETE ON task_shares\s+REFERENCING OLD TABLE AS (\w+)\s+"
        r"FOR EACH STATEMENT EXECUTE FUNCTION (\w+)\(\)",
        ddl,
    )
    assert trigger
    old_rows, handler = trigger.groups()
    body = ddl.split(f"CREATE FUNCTION {handler}()", 1)[1].split("$$;")[0]
    body = body.split("ELSIF TG_OP = 'DELETE' THEN")[1].split("END IF")[0]
    assert f"FROM {old_rows}" in body
    assert "search_v2_advance(false, true)" in body
    assert "pg_notify('search_v2_access_changed'," in ddl


def test_outcome_fingerprints_skip_the_search_trigger() -> None:
    """A score projection can refresh projected_at for an entire family."""
    ddl = _ddl("upgrade")
    trigger = re.search(
        r"AFTER UPDATE OF ([\w, ]+) ON trial_outcomes\s+"
        r"FOR EACH ROW WHEN \(\(([^)]+)\) IS DISTINCT FROM \(([^)]+)\)\)\s+"
        r"EXECUTE FUNCTION search_v2_trial_outcomes\(\)",
        ddl,
    )
    assert trigger
    watched, old, new = trigger.groups()
    fields = [
        "job_id",
        "root_trial_id",
        "task_org",
        "task_name",
        "authoritative",
        "outcome_class",
        "no_answer",
        "failure_class",
    ]
    assert sorted(watched.split(", ")) == sorted(fields)
    assert old.split(", ") == [f"OLD.{field}" for field in watched.split(", ")]
    assert new.split(", ") == [f"NEW.{field}" for field in watched.split(", ")]
    body = ddl.split("CREATE FUNCTION search_v2_trial_outcomes()", 1)[1].split("$$;")[0]
    update = body.split("IF TG_OP = 'UPDATE' THEN")[1].split("ELSIF")[0]
    assert "search_v2_advance(true, false)" in update
    assert "IS DISTINCT FROM pg_current_xact_id()::text" in update
    assert "set_config('ge.v2_outcome_xid', pg_current_xact_id()::text, true)" in update


def test_updates_cover_search_and_visibility_inputs() -> None:
    """Changes to visibility and content must advance their own revisions."""
    ddl = _ddl("upgrade")
    content = {
        "datasets": "dataset_id name org description version",
        "canonical_dataset_publications": (
            "dataset_id name version created_at is_current source_published_at "
            "source_published_at_kind source_published_at_source "
            "signed_in_scored_run_count public_scored_run_count"
        ),
        "canonical_dataset_tasks": "dataset_id task_id task_digest ordinal",
        "tasks": (
            "task_id digest org name title summary domain category difficulty tags "
            "app_slugs declared_agent_timeout_sec declared_mcp_servers "
            "superseded_by_task_id forked_from_digest visibility state generated_origin"
        ),
        "task_metadata_documents": "task_id digest document",
        "task_taxonomy_assignments": "task_id taxonomy_version axis term_key",
        "task_taxonomy_registry_terms": "taxonomy_version axis term_key label",
        "trial_metric_values": "trial_id metric_key complete value",
        "trials": "trial_id job_id task_id owner_only n_output_tokens harbor_payload",
        "job_submissions": "job_id status retry_of_job_id retry_of_trial_id purged_at",
        "run_group_attempt_executions": "job_id attempt_number predecessor_job_id",
        "run_group_attempt_current_executions": "job_id",
        "run_list_keys": "job_id key",
    }
    access = {
        "tasks": (
            "task_id visibility state generated_origin contributor_id organization_id"
        ),
        "task_shares": "task_id user_id can_edit",
        "custom_benchmarks": "benchmark_id visibility archived_at deletion_started_at",
        "custom_benchmark_tasks": "benchmark_id task_id",
        "custom_benchmark_shares": "benchmark_id user_id can_edit",
        "task_run_returns": "fork_task_id parent_task_id",
        "organizations": "organization_id kind",
        "organization_members": "organization_id user_id",
        "users": "user_id role is_active",
        "run_list_keys": "job_id key",
        "trials": "trial_id owner_only",
        "job_submissions": "job_id purged_at",
    }
    for table in ("custom_benchmarks", "custom_benchmark_tasks", "task_run_returns"):
        content[table] = access[table]

    for table in content.keys() | access.keys():
        body = ddl.split(f"CREATE FUNCTION search_v2_{table}()", 1)[1].split("$$;")[0]
        update = body.split("IF TG_OP = 'UPDATE' THEN")[1].split("ELSIF")[0]
        for flag, expected in (("content", content), ("access", access)):
            condition = update.split(f"{flag}_changed := ")[1].split(";")[0]
            if table not in expected:
                assert condition == "false"
                continue
            assert "EXCEPT ALL" in condition
            for source in ("old_rows", "new_rows"):
                columns = re.search(rf"SELECT (\w+(?:, \w+)*) FROM {source}", condition)
                assert columns, (table, condition)
                assert set(expected[table].split()) <= set(columns[1].split(", ")), (
                    table,
                    flag,
                    columns[1],
                )


def test_runtime_filters_match_the_median_reader() -> None:
    """Changing a stored timing or an audience key must still invalidate the median."""

    ddl = _ddl("upgrade")
    for column, values in (
        ("metric_key", TIMINGS.values()),
        ("key", account_run_keys()),
    ):
        predicates = re.findall(rf"WHERE {column} IN \(([^)]+)\)", ddl)
        assert predicates
        for predicate in predicates:
            assert set(re.findall(r"'([^']+)'", predicate)) == set(values)


def test_trigger_lifecycle_and_counter_locks() -> None:
    """An incomplete downgrade must not leave a hook writing to a removed counter."""
    upgrade, downgrade = _ddl("upgrade"), _ddl("downgrade")
    assert "FOR UPDATE SKIP LOCKED" in upgrade
    assert "content_generation +" in upgrade
    assert "access_generation +" in upgrade
    assert "DROP TABLE search_v2_revisions" in downgrade
    triggers = re.findall(
        r"CREATE TRIGGER (\w+) AFTER (\w+)(?: OF [\w, ]+)? ON (\w+)", upgrade
    )
    assert triggers
    for name, _, table in triggers:
        assert f"DROP TRIGGER {name} ON {table}" in downgrade
        assert f"DROP FUNCTION search_v2_{table}()" in downgrade
    for table in {table for _, _, table in triggers}:
        assert {op for _, op, target in triggers if target == table} == {
            "INSERT",
            "UPDATE",
            "DELETE",
            "TRUNCATE",
        }


@pytest.mark.asyncio
async def test_revision_reader_sums_both_generations_in_one_snapshot() -> None:
    """Taking the maximum across writers would hide commits to a smaller counter."""
    assert importlib.util.find_spec("ge_api.services.search_v2_revisions")
    from ge_api.services.search_v2_revisions import (
        ACCESS_CHANGED_CHANNEL,
        CONTENT_CHANGED_CHANNEL,
        read_search_v2_revisions,
    )

    session = Mock(spec=AsyncSession)
    result = Mock()
    result.one.return_value = Decimal(17), Decimal(3)
    session.execute.return_value = result
    revisions = await read_search_v2_revisions(session)
    assert revisions.content_generation == 17
    assert revisions.access_generation == 3
    assert type(revisions.content_generation) is int
    assert type(revisions.access_generation) is int
    session.execute.assert_awaited_once()
    query = session.execute.await_args.args[0]
    sql = str(query.compile(compile_kwargs={"literal_binds": True})).lower()
    assert re.findall(r"coalesce\(sum\(search_v2_revisions\.(\w+)\), 0\)", sql) == [
        "content_generation",
        "access_generation",
    ]
    assert "from search_v2_revisions" in sql
    assert "where" not in sql and "group by" not in sql
    ddl = _ddl("upgrade")
    assert ACCESS_CHANGED_CHANNEL != CONTENT_CHANGED_CHANNEL
    for channel in (ACCESS_CHANGED_CHANNEL, CONTENT_CHANGED_CHANNEL):
        assert f"pg_notify('{channel}', '')" in ddl
