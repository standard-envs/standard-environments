"""Unit tests for canonical publication `is_current` maintenance (STA-222)."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import CanonicalDatasetPublication
from ge_api.services import harbor_dataset_publish

_MIGRATION_PATH = (
    Path(__file__).resolve().parents[1]
    / "migrations"
    / "versions"
    / "20261202_publication_is_current.py"
)


def _compile(stmt: object) -> str:
    """Compile a SQLAlchemy expression with PostgreSQL literal binds."""
    return str(
        stmt.compile(  # type: ignore[union-attr]
            dialect=postgresql.dialect(),
            compile_kwargs={"literal_binds": True},
        )
    )


def test_publication_declares_is_current_column_and_partial_index() -> None:
    """CanonicalDatasetPublication declares `is_current` and unique-current index."""
    col = CanonicalDatasetPublication.__table__.c.is_current
    assert col.nullable is False
    assert isinstance(col.type, sa.Boolean)
    indexes = {idx.name: idx for idx in CanonicalDatasetPublication.__table__.indexes}
    assert "uq_canonical_dataset_publications_current_name" in indexes
    idx = indexes["uq_canonical_dataset_publications_current_name"]
    assert idx.unique is True
    assert [c.name for c in idx.columns] == ["name"]
    where = idx.dialect_options["postgresql"]["where"]
    assert str(where) == "is_current"


@pytest.mark.asyncio
async def test_lock_publication_identities_locks_dataset_name_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Concurrent publishes of one suite serialize on `ge:dataset-name:<name>`."""
    calls: list[str] = []

    async def fake_advisory(_session: object, key: str) -> None:
        """Record an advisory lock acquisition."""
        calls.append(f"advisory:{key}")

    async def fake_lock_identity(
        _session: object, name: str, version: str, kind: str, value: str
    ) -> None:
        """Record a publication identity lock."""
        calls.append(f"identity:{name}:{version}:{kind}:{value}")

    async def fake_lock_tasks(_session: object, identities: object) -> None:
        """Record a task identity lock."""
        calls.append("tasks")

    monkeypatch.setattr(harbor_dataset_publish, "_advisory_lock", fake_advisory)
    monkeypatch.setattr(
        harbor_dataset_publish, "lock_publication_identity", fake_lock_identity
    )
    monkeypatch.setattr(harbor_dataset_publish, "lock_task_identities", fake_lock_tasks)
    monkeypatch.setattr(
        harbor_dataset_publish, "_legacy_content_hash", lambda _v: "hash123"
    )
    validated = SimpleNamespace(
        manifest=SimpleNamespace(
            dataset=SimpleNamespace(
                name="mercor/apex-agents",
                version="2.0",
                source_revision=SimpleNamespace(kind="release", value="v2.0"),
            )
        ),
        tasks=[SimpleNamespace(record=SimpleNamespace(harbor_name="mercor/task-1"))],
        components=[],
    )
    await harbor_dataset_publish._lock_publication_identities(
        Mock(),
        validated,  # type: ignore[arg-type]
    )
    assert calls[0] == "advisory:ge:dataset-name:mercor/apex-agents"
    assert calls[1] == "identity:mercor/apex-agents:2.0:release:v2.0"


@pytest.mark.asyncio
async def test_mark_publication_current_flips_old_rows_false_then_new_row_true() -> (
    None
):
    """Publish writer demotes prior current rows before marking the new row current."""
    dataset_id = uuid4()
    executed: list[str] = []

    async def fake_execute(stmt: object) -> None:
        """Record compiled SQL statements executed by the writer."""
        executed.append(_compile(stmt))

    session = SimpleNamespace(execute=AsyncMock(side_effect=fake_execute))
    await harbor_dataset_publish._mark_publication_current(
        session,
        "mercor/apex-agents",
        dataset_id,  # type: ignore[arg-type]
    )
    assert len(executed) == 2
    demote, promote = executed
    assert "UPDATE canonical_dataset_publications SET is_current=false" in demote
    assert "canonical_dataset_publications.name = 'mercor/apex-agents'" in demote
    assert "canonical_dataset_publications.is_current IS true" in demote
    assert f"canonical_dataset_publications.dataset_id != '{dataset_id}'" in demote
    assert "UPDATE canonical_dataset_publications SET is_current=true" in promote
    assert f"canonical_dataset_publications.dataset_id = '{dataset_id}'" in promote


@pytest.mark.asyncio
async def test_publish_locked_inserts_not_current_then_flips_after_count_seed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`_publish_locked` inserts `is_current=False` and flips after count seed."""
    from datetime import UTC, datetime

    from ge_api.db.tables import Dataset
    from ge_api.services import lock_order, publication_ranking

    dataset_id = uuid4()
    events: list[str] = []
    added: list[object] = []

    class _FakeSession:
        """Minimal async session capturing added ORM objects and flush/execute order."""

        def add(self, obj: object) -> None:
            """Record an added ORM row and populate `dataset_id` on Dataset."""
            added.append(obj)
            if isinstance(obj, Dataset):
                obj.dataset_id = dataset_id

        async def flush(self) -> None:
            """Record a session flush."""
            events.append("flush")

        async def execute(self, _stmt: object) -> None:
            """Record a session execute."""
            events.append("execute")

    task_obj = SimpleNamespace(org="mercor", name="task-1", task_id=uuid4())
    monkeypatch.setattr(
        harbor_dataset_publish,
        "index_prepared_bundles",
        AsyncMock(return_value=[SimpleNamespace(task=task_obj)]),
    )
    monkeypatch.setattr(
        harbor_dataset_publish, "_legacy_content_hash", lambda _v: "hash123"
    )
    monkeypatch.setattr(harbor_dataset_publish, "_write_private_apps", AsyncMock())
    monkeypatch.setattr(
        harbor_dataset_publish,
        "mark_dataset_round_registry",
        lambda _s, _id: events.append("mark_rounds"),
    )
    monkeypatch.setattr(
        harbor_dataset_publish,
        "project_then_mark",
        AsyncMock(side_effect=lambda *_a, **_k: events.append("project_then_mark")),
    )
    monkeypatch.setattr(
        harbor_dataset_publish,
        "refresh_listings",
        AsyncMock(side_effect=lambda *_a, **_k: events.append("refresh_listings")),
    )
    monkeypatch.setattr(
        lock_order,
        "lock_families",
        AsyncMock(side_effect=lambda *_a, **_k: events.append("lock_families")),
    )
    monkeypatch.setattr(
        publication_ranking,
        "returned_fork_families",
        AsyncMock(return_value=set()),
    )
    monkeypatch.setattr(
        publication_ranking,
        "refresh_publication_run_counts",
        AsyncMock(side_effect=lambda *_a, **_k: events.append("refresh_counts")),
    )

    async def fake_mark_current(_s: object, name: str, pub_id: object) -> None:
        """Record when `_mark_publication_current` runs."""
        events.append(f"mark_current:{name}:{pub_id}")

    monkeypatch.setattr(
        harbor_dataset_publish, "_mark_publication_current", fake_mark_current
    )

    publisher = object.__new__(harbor_dataset_publish.PostgresDatasetPublisher)
    publisher._principal = SimpleNamespace(user_id="admin-1")  # type: ignore[assignment]
    publisher._taxonomy_report = None
    publisher._taxonomy_report_digest = None

    ds_model = SimpleNamespace(
        name="mercor/apex-agents",
        version="2.0",
        description="Suite",
        source_revision=SimpleNamespace(kind="release", value="v2.0"),
        model_dump=lambda mode="json": {"name": "mercor/apex-agents"},
    )
    validated = SimpleNamespace(
        manifest=SimpleNamespace(
            dataset=ds_model,
            format_version="ge.harbor-dataset-manifest/v1",
            converter=SimpleNamespace(
                name="harbor-convert",
                version="0.4.0",
                source_commit=None,
                mapping_digest="sha256:" + "0" * 64,
            ),
            harbor=SimpleNamespace(version="0.2.1", source_commit=None),
            provenance=SimpleNamespace(
                upstream="https://example.com/apex",
                source_digest=None,
                source_published_at=datetime(2026, 6, 18, tzinfo=UTC),
                license_expression="Apache-2.0",
                license_source="https://example.com/LICENSE",
                notices=[],
            ),
        ),
        manifest_digest="sha256:" + "1" * 64,
        components=[],
        tasks=[
            SimpleNamespace(
                record=SimpleNamespace(
                    ordinal=0,
                    source_task_id="src-1",
                    harbor_name="mercor/task-1",
                    bundle_path="tasks/t1",
                    bundle_digest="sha256:" + "2" * 64,
                    bundle_manifest_digest="sha256:" + "3" * 64,
                    app_identities=[],
                    topology=SimpleNamespace(
                        step_count=1,
                        verifier_environment_mode="separate",
                        environment_type="docker",
                        criterion_count=1,
                        dimensions=["pass"],
                    ),
                )
            )
        ],
    )
    uploaded = SimpleNamespace(tasks=[], components=[])
    precheck = SimpleNamespace(components=[], private_apps=[])

    created_id = await publisher._publish_locked(
        _FakeSession(),  # type: ignore[arg-type]
        validated,  # type: ignore[arg-type]
        uploaded,  # type: ignore[arg-type]
        precheck,  # type: ignore[arg-type]
    )
    assert created_id == dataset_id
    pubs = [obj for obj in added if isinstance(obj, CanonicalDatasetPublication)]
    assert len(pubs) == 1
    assert pubs[0].is_current is False
    assert events.index("lock_families") < events.index("refresh_counts")
    assert events.index("refresh_counts") < events.index(
        f"mark_current:mercor/apex-agents:{dataset_id}"
    )


def test_publication_is_current_migration_backfills_newest_and_downgrades() -> None:
    """Migration backfills newest per name, adds partial index, and downgrades."""
    assert _MIGRATION_PATH.exists(), "migration file missing"
    spec = importlib.util.spec_from_file_location("mig_is_current", _MIGRATION_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.revision == "8c3e1a5d9f42"
    assert mod.down_revision == "4f8d2b7c9e11"

    ops: list[tuple[str, tuple[object, ...], dict[str, object]]] = []

    class _FakeOp:
        """Minimal Alembic op recorder for migration upgrade/downgrade checks."""

        def add_column(self, *args: object, **kwargs: object) -> None:
            """Record `op.add_column`."""
            ops.append(("add_column", args, kwargs))

        def execute(self, *args: object, **kwargs: object) -> None:
            """Record `op.execute`."""
            ops.append(("execute", args, kwargs))

        def create_index(self, *args: object, **kwargs: object) -> None:
            """Record `op.create_index`."""
            ops.append(("create_index", args, kwargs))

        def drop_index(self, *args: object, **kwargs: object) -> None:
            """Record `op.drop_index`."""
            ops.append(("drop_index", args, kwargs))

        def drop_column(self, *args: object, **kwargs: object) -> None:
            """Record `op.drop_column`."""
            ops.append(("drop_column", args, kwargs))

    mod.op = _FakeOp()
    mod.upgrade()
    names = [kind for kind, _, _ in ops]
    assert names == ["add_column", "execute", "create_index"]
    backfill_sql = str(ops[1][1][0])
    assert "DISTINCT ON (name)" in backfill_sql
    assert "ORDER BY name, created_at DESC, dataset_id DESC" in backfill_sql
    assert ops[2][1][0] == "uq_canonical_dataset_publications_current_name"
    assert ops[2][2]["unique"] is True

    ops.clear()
    mod.downgrade()
    assert [kind for kind, _, _ in ops] == ["drop_index", "drop_column"]
    assert ops[0][1][0] == "uq_canonical_dataset_publications_current_name"
    assert ops[1][1] == ("canonical_dataset_publications", "is_current")
