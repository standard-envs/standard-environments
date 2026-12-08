"""Unit tests for custom benchmark header Zero state, stored keys, counts,
migration parity, and bundled taxonomy (kept under 1s each without DB flows)."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from runpy import run_path
from uuid import uuid4

from ge_api.db.tables import (
    CustomBenchmark,
    CustomBenchmarkKey,
    CustomBenchmarkUnapprovedCount,
    Task,
)
from ge_api.services import custom_benchmark_keys, visibility
from ge_api.services.custom_benchmark_reads import benchmark_read
from ge_api.services.custom_benchmarks import OwnedBenchmark
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role
from ge_core.task_taxonomy import BENCHMARK_TAXONOMY_REGISTRY

MIGRATION_PATH = (
    Path(__file__).parents[1]
    / "migrations"
    / "versions"
    / "20261130_custom_benchmark_header_zero.py"
)
MEMBER_KEYS_PATH = MIGRATION_PATH.with_name("20261208_member_access_keys.py")
ZERO_PUBLICATION = Path(__file__).parents[2] / "zero" / "publication.json"
BUNDLED_TAXONOMY = (
    Path(__file__).parents[3] / "web" / "src" / "data" / "taxonomy-registry.json"
)


def _load_migration():
    """Import the header Zero Alembic revision directly to verify SQL parity."""
    spec = importlib.util.spec_from_file_location(
        "migration_custom_benchmark_header_zero", MIGRATION_PATH
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _make_benchmark(
    *, owner_id: str = "owner-1", visibility: str = "private"
) -> CustomBenchmark:
    """Build an unsaved CustomBenchmark model for flag unit tests."""
    now = datetime.now(UTC)
    return CustomBenchmark(
        benchmark_id=uuid4(),
        owner_id=owner_id,
        name="Benchmark",
        description="desc",
        visibility=visibility,
        published_at=now if visibility == "public" else None,
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        environment_keys=[],
        taxonomy_version="v1",
        tags=[],
        approved_task_count=0,
        has_prompts=False,
        archived_at=None,
        deletion_started_at=None,
        created_at=now,
        updated_at=now,
    )


def test_taxonomy_bundle_exists_and_matches_registry() -> None:
    """The bundled web taxonomy exists at its canonical path and matches ge-core."""
    assert BUNDLED_TAXONOMY.exists()
    data = json.loads(BUNDLED_TAXONOMY.read_text())
    assert data == BENCHMARK_TAXONOMY_REGISTRY.to_document()


def test_publication_lists_custom_benchmark_header_tables() -> None:
    """Zero publishes only the scoped header tables and omits deferred ones."""
    committed = json.loads(ZERO_PUBLICATION.read_text())
    by_table = {entry["table"]: entry["columns"] for entry in committed["tables"]}
    assert "task_count" not in by_table["custom_benchmarks"]
    assert "approved_task_count" in by_table["custom_benchmarks"]
    assert "has_prompts" in by_table["custom_benchmarks"]
    assert by_table["custom_benchmark_keys"] == ["benchmark_id", "key"]
    assert by_table["custom_benchmark_shares"] == [
        "benchmark_id",
        "can_edit",
        "user_id",
    ]
    assert by_table["custom_benchmark_unapproved_counts"] == [
        "benchmark_id",
        "key",
        "task_count",
    ]
    assert by_table["public_benchmarks"] == [
        "benchmark_id",
        "listed_at",
        "listing_id",
        "refreshed_at",
    ]
    assert by_table["custom_benchmark_behind_forks"] == [
        "benchmark_id",
        "has_updates",
        "owner_id",
    ]
    assert "custom_benchmark_tasks" not in by_table
    assert "behind_fork_asks" not in by_table
    assert by_table["datasets"] == [
        "dataset_id",
        "description",
        "name",
        "org",
        "task_count",
    ]
    assert by_table["canonical_dataset_publications"] == [
        "converter_name",
        "converter_version",
        "created_at",
        "dataset_id",
        "harbor_version",
        "is_current",
        "license_expression",
        "license_source",
        "name",
        "notices",
        "signed_in_scored_run_count",
        "source_digest",
        "source_published_at",
        "source_revision_kind",
        "source_revision_value",
        "source_upstream",
        "version",
    ]
    assert "canonical_dataset_tasks" not in by_table
    assert "canonical_dataset_components" not in by_table


def _norm(sql: str) -> str:
    """Collapse formatting whitespace so SQL parity checks token-level equality."""
    return re.sub(r"\s*([(),])\s*", r"\1", " ".join(sql.split()))


def test_custom_benchmark_header_models_and_migration_parity() -> None:
    """ORM columns, SQL installers, and migration triggers/functions match."""
    assert not hasattr(CustomBenchmark, "task_count")
    assert hasattr(CustomBenchmark, "approved_task_count")
    assert hasattr(CustomBenchmark, "has_prompts")
    assert hasattr(CustomBenchmarkKey, "key")
    assert hasattr(CustomBenchmarkUnapprovedCount, "task_count")

    assert not CustomBenchmarkUnapprovedCount.__table__.foreign_keys

    migration = _load_migration()
    assert migration.KEY_SOURCES == custom_benchmark_keys.SOURCES
    assert (
        migration.APPROVED_COUNT_SOURCES == custom_benchmark_keys.APPROVED_COUNT_SOURCES
    )
    assert migration.COUNT_SOURCES == custom_benchmark_keys.COUNT_SOURCES
    assert migration.PROMPT_SOURCES == custom_benchmark_keys.PROMPT_SOURCES
    # `test_member_access_keys_migration` pins `KEY_ROWS` to the service's; the
    # backfill ran before it added the members' key.
    members = run_path(str(MEMBER_KEYS_PATH))["BENCHMARK_MEMBERS"]
    assert members in custom_benchmark_keys.BACKFILL
    assert _norm(migration.REFRESH_KEYS) == _norm(custom_benchmark_keys._REFRESH)
    assert _norm(migration.BACKFILL_KEYS) == _norm(
        custom_benchmark_keys.BACKFILL.replace(members, "")
    )
    assert _norm(custom_benchmark_keys._count_rows_sql()) == _norm(
        migration.UNAPPROVED_COUNT_ROWS
    )
    assert _norm(migration.REFRESH_APPROVED) == _norm(
        custom_benchmark_keys._REFRESH_APPROVED
    )
    assert _norm(migration.REFRESH_COUNTS) == _norm(
        custom_benchmark_keys._REFRESH_COUNTS
    )
    assert _norm(migration.PRUNE_UNAPPROVED_FN) == _norm(
        custom_benchmark_keys._PRUNE_UNAPPROVED[0]
    )
    assert _norm(migration.PRUNE_UNAPPROVED_TRIGGER) == _norm(
        custom_benchmark_keys._PRUNE_UNAPPROVED[1]
    )
    assert _norm(migration.BACKFILL_UNAPPROVED_COUNTS) == _norm(
        custom_benchmark_keys.BACKFILL_UNAPPROVED_COUNTS
    )
    assert _norm(migration.REFRESH_HAS_PROMPTS) == _norm(
        custom_benchmark_keys._REFRESH_HAS_PROMPTS
    )
    assert _norm(migration.BACKFILL_HAS_PROMPTS) == _norm(
        custom_benchmark_keys.BACKFILL_HAS_PROMPTS
    )

    key_stmts = "\n".join(custom_benchmark_keys.custom_benchmark_key_sql())
    assert _norm(migration.REFRESH_KEYS) in _norm(key_stmts)
    assert (
        "CREATE TRIGGER custom_benchmark_keys_insert"
        " AFTER INSERT ON custom_benchmarks" in key_stmts
    )
    count_stmts = "\n".join(custom_benchmark_keys.custom_benchmark_task_count_sql())
    assert "WHERE x.parent_task_id = r.task_id" in count_stmts
    assert "custom_benchmark_unapproved_counts_delete" in count_stmts
    assert "FOR NO KEY UPDATE" not in custom_benchmark_keys._REFRESH_COUNTS
    assert "FOR NO KEY UPDATE" in custom_benchmark_keys._REFRESH_APPROVED
    assert "state" not in str(custom_benchmark_keys.APPROVED_COUNT_SOURCES)
    assert "visibility" not in str(custom_benchmark_keys.APPROVED_COUNT_SOURCES)
    prompt_stmts = "\n".join(custom_benchmark_keys.custom_benchmark_has_prompts_sql())
    assert (
        "CREATE TRIGGER custom_benchmark_has_prompts_insert"
        " AFTER INSERT ON repo_benchmarks" in prompt_stmts
    )


def test_benchmark_read_flags_match_ts_specification() -> None:
    """Python `benchmark_read` flags align with TypeScript `benchmarkFlags` cases."""
    live_private = _make_benchmark(owner_id="u1", visibility="private")
    owner_flags = benchmark_read(
        OwnedBenchmark(benchmark=live_private, task_count=0, owner_name="U1"),
        Principal(user_id="u1", role=Role.CONTRIBUTOR),
    )
    assert (
        owner_flags.can_edit,
        owner_flags.can_share,
        owner_flags.can_launch,
        owner_flags.can_publish,
        owner_flags.locked,
    ) == (True, True, True, False, False)

    member_flags = benchmark_read(
        OwnedBenchmark(
            benchmark=live_private, task_count=0, owner_name="U1", member=True
        ),
        Principal(user_id="u3", role=Role.CONTRIBUTOR),
    )
    assert (
        member_flags.can_edit,
        member_flags.can_share,
        member_flags.can_launch,
        member_flags.can_publish,
        member_flags.locked,
    ) == (False, False, True, False, False)

    live_public = _make_benchmark(owner_id="u1", visibility="public")
    lab_sharee_flags = benchmark_read(
        OwnedBenchmark(
            benchmark=live_public, task_count=0, owner_name="U1", edit_granted=True
        ),
        Principal(user_id="u2", role=Role.LAB),
    )
    assert (
        lab_sharee_flags.can_edit,
        lab_sharee_flags.can_share,
        lab_sharee_flags.can_launch,
        lab_sharee_flags.can_publish,
        lab_sharee_flags.locked,
    ) == (False, False, True, False, True)

    archived_public = _make_benchmark(owner_id="u1", visibility="public")
    archived_public.archived_at = datetime.now(UTC)
    dev_flags = benchmark_read(
        OwnedBenchmark(benchmark=archived_public, task_count=0, owner_name="U1"),
        Principal(user_id="admin-1", role=Role.DEV),
    )
    assert (
        dev_flags.can_edit,
        dev_flags.can_share,
        dev_flags.can_launch,
        dev_flags.can_publish,
        dev_flags.locked,
    ) == (False, True, False, True, False)


class _RecordingResult:
    """Minimal execute result stub for share SQL statements."""

    rowcount = 1

    def all(self) -> list[object]:
        """Return no rows for helper queries executed during revoke."""
        return []


class _TaskOnlyLockSession:
    """AsyncSession stub recording lock statements during visibility/share mutations."""

    def __init__(self, task: Task) -> None:
        """Initialize the lock-event recorder for the target task."""
        self.task = task
        self.events: list[str] = []
        self.info: dict[str, object] = {}

    def get_nested_transaction(self):
        """Return no nested savepoint for lock-order tracking."""
        return None

    def get_transaction(self):
        """Return a root transaction marker for lock-order tracking."""
        return None

    async def execute(self, statement):
        """Record SQL statements run during share updates."""
        self.events.append(f"sql:{statement}")
        return _RecordingResult()

    async def scalar(self, statement):
        """Record scalar SQL statements and return the target task for row locks."""
        rendered = str(statement)
        self.events.append(f"scalar:{rendered}")
        return self.task if "FOR UPDATE" in rendered else False

    async def get(self, *_args, **_kwargs):
        """Return no pre-existing TaskShare row."""
        return None

    def add(self, _row) -> None:
        """Accept flushed ORM additions."""

    async def flush(self) -> None:
        """Record when changes flush to PostgreSQL statement triggers."""
        self.events.append("flush")


def test_visibility_review_and_append_paths_avoid_benchmark_trigger_locks() -> None:
    """Visibility, share, and review writes never lock `custom_benchmarks` directly or
    via triggers, preventing deadlocks with `task_deletion` and `_append_owned`."""
    assert not CustomBenchmarkUnapprovedCount.__table__.foreign_keys
    assert "custom_benchmarks" not in custom_benchmark_keys._REFRESH_COUNTS.lower()
    assert dict(
        (t, cols) for t, _, cols in custom_benchmark_keys.APPROVED_COUNT_SOURCES
    )["tasks"] == ("task_id", "generated_origin")

    task = Task(
        task_id=uuid4(),
        org="acme",
        name="bench-task",
        version=1,
        digest="sha256:" + "a" * 64,
        archive_digest="sha256:" + "b" * 64,
        contributor_id="u1",
        title="Task",
        visibility=TaskVisibility.PRIVATE,
    )
    principal = Principal(user_id="u1", role=Role.CONTRIBUTOR)

    async def _set_private(session: object) -> None:
        """Reset visibility cleanly without acquiring a custom_benchmarks lock."""
        await visibility.set_visibility(
            session,  # type: ignore[arg-type]
            task,
            principal,
            TaskVisibility.PRIVATE,
        )

    async def _grant_share(session: object) -> None:
        """Grant a share cleanly without acquiring a custom_benchmarks lock."""
        await visibility.grant_share(
            session,  # type: ignore[arg-type]
            task,
            principal,
            "u2",
        )

    async def _revoke_share(session: object) -> None:
        """Revoke a share cleanly without acquiring a custom_benchmarks lock."""
        await visibility.revoke_share(
            session,  # type: ignore[arg-type]
            task,
            principal,
            "u2",
        )

    for name, op in (
        ("set_visibility", _set_private),
        ("grant_share", _grant_share),
        ("revoke_share", _revoke_share),
    ):
        session = _TaskOnlyLockSession(task)
        asyncio.run(op(session))
        assert any("FROM tasks" in e and "FOR UPDATE" in e for e in session.events), (
            name
        )
        assert not any("custom_benchmarks" in e for e in session.events), (
            name,
            session.events,
        )
