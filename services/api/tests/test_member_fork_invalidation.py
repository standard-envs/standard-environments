"""Pin set-wise invalidation of the shared member fork facts at each writer."""

import pytest

from ge_api.services.member_fork_invalidation import (
    INVALIDATE_MEMBER_FORK_TARGETS,
    MEMBER_FORK_IDS,
    SEED_MEMBER_FORK_FACTS,
    drop_member_fork_sql,
    member_fork_replay_sql,
    member_fork_sql,
)

WRITERS = {
    "canonical_dataset_tasks": "dataset_id, task_id, task_digest",
    "canonical_dataset_publications": "dataset_id, name, created_at",
    "custom_benchmark_tasks": "benchmark_id, task_id, task_digest",
    "tasks": (
        "task_id, digest, org, name, version, forked_from_digest, "
        "contributor_id, visibility, state, generated_origin, superseded_by_task_id"
    ),
    "fork_catchups": "org, name, forked_from_digest, from_version, origin_digest",
    "task_shares": "task_id, user_id, can_edit",
    "custom_benchmarks": (
        "benchmark_id, owner_id, visibility, archived_at, deletion_started_at"
    ),
    "custom_benchmark_shares": "benchmark_id, user_id, can_edit",
    "task_run_returns": "fork_task_id, parent_task_id",
    "users": "user_id, role, is_active",
}


def _writer_sql(table: str) -> str:
    """Return the installed function for one source writer."""
    return next(
        s
        for s in member_fork_sql()
        if s.startswith(f"CREATE FUNCTION member_fork_{table}()")
    )


@pytest.mark.parametrize("table,columns", WRITERS.items())
def test_each_writer_invalidates_both_images(table: str, columns: str) -> None:
    """An insert, delete or relevant update has a statement-level invalidation."""
    installed = "\n".join(member_fork_sql())
    drop = "\n".join(drop_member_fork_sql())
    for event in ("INSERT", "UPDATE", "DELETE"):
        assert f"AFTER {event} ON {table}" in installed
        assert f"DROP TRIGGER member_fork_{event.lower()} ON {table}" in drop
    assert f"DROP FUNCTION member_fork_{table}()" in drop
    sql = _writer_sql(table)
    assert f"SELECT {columns} FROM member_fork_old_rows" in sql
    assert f"SELECT {columns} FROM member_fork_new_rows" in sql
    assert sql.count("EXCEPT SELECT") == 2
    assert "CROSS JOIN LATERAL" not in sql


def test_fork_eligibility_and_startup_seed_exact_rows() -> None:
    """Only exact member fork versions enter the startup pass; ready rows survive."""
    assert "f.forked_from_digest IS NOT NULL" in MEMBER_FORK_IDS
    for table in ("canonical_dataset_tasks", "custom_benchmark_tasks"):
        assert f"FROM {table} m" in MEMBER_FORK_IDS
    assert (
        MEMBER_FORK_IDS.count("m.task_id = f.task_id AND m.task_digest = f.digest") == 2
    )
    assert MEMBER_FORK_IDS in SEED_MEMBER_FORK_FACTS
    assert "INSERT INTO benchmark_member_fork_facts" in SEED_MEMBER_FORK_FACTS
    assert "ON CONFLICT DO NOTHING" in SEED_MEMBER_FORK_FACTS
    assert "NULL, false" in SEED_MEMBER_FORK_FACTS


@pytest.mark.parametrize("table", WRITERS)
def test_writer_only_enqueues_and_notifies(table: str) -> None:
    """Writers never query dependency tables or lock derived fact rows."""
    sql = _writer_sql(table)
    assert sql.count("INSERT INTO benchmark_member_fork_changes") == 3
    assert "pg_notify('ge_live_changes', 'queue:behind-forks')" in sql
    for fragment in (
        "FROM tasks",
        "JOIN tasks",
        "FROM canonical_dataset_tasks",
        "JOIN canonical_dataset_tasks",
        "FROM custom_benchmark_tasks",
        "JOIN custom_benchmark_tasks",
        "benchmark_member_fork_facts",
        "benchmark_member_fork_origins",
        "WITH RECURSIVE",
    ):
        assert fragment not in sql


def test_tasks_invalidate_descendants_origin_family_and_returned_forks() -> None:
    """A deleted middle digest or any origin version can change a member fork."""
    sql = member_fork_replay_sql("tasks")
    assert "SELECT r.task_id, r.digest, r.org, r.name FROM changed_rows r" in sql
    assert "FROM task_run_returns ret" in sql
    assert "r.task_id = ret.parent_task_id" in sql
    assert "lineage(task_id, digest) AS" in sql
    assert "SELECT digest FROM seeds" in sql
    assert "\n        UNION\n" in sql
    assert "child.forked_from_digest = lineage.digest" in sql
    assert "origin.org = s.org AND origin.name = s.name" in sql
    assert "f.forked_from_digest = origin.digest" in sql
    assert "c.origin_digest = origin.digest" in sql
    assert "c.from_version <= f.version" in sql


def test_catchup_invalidation_stays_on_fixed_line_and_covered_versions() -> None:
    """A catchup only covers members of that lineage at or above the changed version."""
    sql = member_fork_replay_sql("fork_catchups")
    for fragment in (
        "f.org = r.org AND f.name = r.name",
        "f.forked_from_digest = r.forked_from_digest",
        "r.from_version <= f.version",
    ):
        assert fragment in sql


def test_publication_changes_follow_every_publication_and_membership_image() -> None:
    """Names and publication ordering affect historical as well as current ancestry."""
    membership = member_fork_replay_sql("canonical_dataset_tasks")
    publication = member_fork_replay_sql("canonical_dataset_publications")
    assert "unnest(CAST(:task_ids AS uuid[]))" in membership
    assert "unnest(CAST(:task_digests AS text[]))" in membership
    assert "jsonb_populate_recordset" not in membership
    assert "m.dataset_id = r.dataset_id" in publication
    for sql in (membership, publication):
        assert "child.forked_from_digest = lineage.digest" in sql
        assert "is_current" not in sql


@pytest.mark.parametrize(
    "table,join",
    [
        ("task_shares", "t.task_id = r.task_id"),
        (
            "custom_benchmark_tasks",
            "t.task_id = r.task_id AND t.digest = r.task_digest",
        ),
        ("custom_benchmarks", "m.benchmark_id = r.benchmark_id"),
        ("custom_benchmark_shares", "m.benchmark_id = r.benchmark_id"),
        ("task_run_returns", "t.task_id = r.fork_task_id"),
    ],
)
def test_access_writes_reach_members_through_origin_family(
    table: str, join: str
) -> None:
    """A grant on a newer accepted task changes the older origin's runnable fact."""
    sql = member_fork_replay_sql(table)
    assert join in sql
    assert "origin.org = s.org AND origin.name = s.name" in sql
    assert "c.origin_digest = origin.digest" in sql


def test_user_change_includes_existing_and_new_member_facts() -> None:
    """User creation/deletion or role and activity changes invalidate the viewer set."""
    sql = member_fork_replay_sql("users")
    assert "EXISTS (SELECT 1 FROM changed_rows)" in sql
    assert MEMBER_FORK_IDS in sql
    assert "FROM benchmark_member_fork_facts" in sql


def test_a_membership_queues_as_a_change_to_its_account() -> None:
    """A join or removal queues its accounts as `users` rows, which replay already
    knows; queueing the membership itself would stop a worker of the release before."""
    sql = _writer_sql("organization_members")
    assert sql.count("SELECT 'users', jsonb_agg(to_jsonb(r)) FROM changed_rows r") == 3
    assert "'organization_members'" not in sql
    for rows in ("member_fork_old_rows", "member_fork_new_rows"):
        assert f"SELECT organization_id, user_id FROM {rows}" in sql
    assert "SELECT user_id, role, is_active FROM" in member_fork_replay_sql("users")
    installed = "\n".join(member_fork_sql())
    drop = drop_member_fork_sql()
    for event in ("INSERT", "UPDATE", "DELETE"):
        assert f"AFTER {event} ON organization_members" in installed
        assert (
            f"DROP TRIGGER member_fork_{event.lower()} ON organization_members" in drop
        )
    assert "DROP FUNCTION member_fork_organization_members()" in drop


@pytest.mark.parametrize(
    "table", [t for t in WRITERS if t != "canonical_dataset_tasks"]
)
def test_writer_queues_nonempty_seeds_even_without_candidates(table: str) -> None:
    """Each JSON seed depends only on nonempty old/new transition rows."""
    sql = _writer_sql(table)
    assert sql.count("INSERT INTO benchmark_member_fork_changes (source, rows)") == 3
    assert (
        sql.count(f"SELECT '{table}', jsonb_agg(to_jsonb(r)) FROM changed_rows r") == 3
    )
    assert sql.count("HAVING count(*) > 0") == 3
    assert "IF FOUND THEN" in sql


def test_canonical_writer_queues_deduplicated_typed_arrays() -> None:
    """No giant JSON object array or task scan is needed for canonical publication."""
    sql = _writer_sql("canonical_dataset_tasks")
    assert sql.count("(source, task_ids, task_digests)") == 3
    assert sql.count("array_agg(r.task_id)") == 3
    assert sql.count("array_agg(r.task_digest)") == 3
    assert sql.count("SELECT DISTINCT task_id, task_digest FROM changed_rows") == 3
    assert "jsonb_agg" not in sql
    assert sql.count("HAVING count(*) > 0") == 3


@pytest.mark.parametrize(
    "table,columns",
    [item for item in WRITERS.items() if item[0] != "canonical_dataset_tasks"],
)
def test_replay_uses_typed_rows(table: str, columns: str) -> None:
    """Replay uses old/new row keys and current committed membership."""
    sql = member_fork_replay_sql(table)
    assert (
        f"SELECT {columns} FROM jsonb_populate_recordset("
        f"NULL::{table}, CAST(:rows AS jsonb))" in sql
    )
    assert "INSERT INTO benchmark_member_fork_changes" not in sql
    assert "INSERT INTO benchmark_member_fork_facts" not in sql
    assert "pg_notify" not in sql


@pytest.mark.parametrize("table", WRITERS)
def test_replay_only_returns_eligible_or_existing_ids(table: str) -> None:
    """The worker receives only fork members and existing facts needing prune."""
    sql = member_fork_replay_sql(table)
    assert "eligible_or_existing AS MATERIALIZED" in sql
    assert "FROM benchmark_member_fork_facts" in sql
    assert MEMBER_FORK_IDS in sql
    assert "JOIN eligible_or_existing e ON e.task_id = c.task_id" in sql


@pytest.mark.parametrize(
    "table", ["canonical_dataset_tasks", "canonical_dataset_publications"]
)
def test_canonical_lineage_walk_only_forks_and_carries_task_id(table: str) -> None:
    """A bulk seed traverses a sparse fork relation, not the entire task catalog."""
    sql = member_fork_replay_sql(table)
    assert "forks AS MATERIALIZED" in sql
    assert "FROM tasks WHERE forked_from_digest IS NOT NULL" in sql
    assert "lineage(task_id, digest) AS" in sql
    assert "SELECT child.task_id, child.digest FROM forks child" in sql
    assert "SELECT task_id FROM lineage" in sql
    assert "JOIN lineage ON t.digest" not in sql


def test_replay_source_identifiers_are_whitelisted() -> None:
    """Only source table names from the writer registry can become identifiers."""
    with pytest.raises(ValueError, match="source"):
        member_fork_replay_sql("not_a_source")


def test_replay_invalidates_all_collected_targets_in_one_ordered_write() -> None:
    """Replay needs current membership eligibility only after merging all source IDs."""
    sql = INVALIDATE_MEMBER_FORK_TARGETS
    assert "unnest(CAST(:targets AS uuid[]))" in sql
    assert MEMBER_FORK_IDS in sql
    assert "FROM benchmark_member_fork_facts existing" in sql
    assert "WHERE eligible.task_id = c.task_id" in sql
    assert "ORDER BY task_id" in sql
    assert "SET ready = false, source_benchmark = NULL" in sql
    assert "INSERT INTO benchmark_member_fork_changes" not in sql
    assert "pg_notify" not in sql


def test_change_payload_schema_matches_source_registry() -> None:
    """Canonical asks take typed arrays; other sources take JSON rows."""
    from sqlalchemy.dialects.postgresql import dialect
    from sqlalchemy.schema import CreateTable

    from ge_api.db.tables import BenchmarkMemberForkChange

    sql = str(
        CreateTable(BenchmarkMemberForkChange.__table__).compile(dialect=dialect())
    )
    for column in ("rows JSONB", "task_ids UUID[]", "task_digests TEXT[]"):
        assert column in sql
        assert f"{column} NOT NULL" not in sql
    for source in WRITERS:
        assert f"'{source}'" in sql
    assert "source = 'canonical_dataset_tasks' AND rows IS NULL" in sql
    assert "task_ids IS NOT NULL AND cardinality(task_ids) > 0" in sql
    assert "task_digests IS NOT NULL AND cardinality(task_digests) > 0" in sql
    assert "task_ids IS NULL AND task_digests IS NULL AND rows IS NOT NULL" in sql
    assert "jsonb_typeof(rows) = 'array' AND rows <> '[]'::jsonb" in sql
