"""Unit tests for canonical publication `is_current` maintenance (STA-222)."""

from __future__ import annotations

import importlib.util
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import CanonicalDatasetPublication, Dataset
from ge_api.services import harbor_dataset_publish, lock_order, publication_ranking

_MIGRATION_PATH = (
    Path(__file__).resolve().parents[1]
    / "migrations"
    / "versions"
    / "20261202_publication_is_current.py"
)


def _compile(stmt: sa.ClauseElement) -> str:
    """Compile a SQLAlchemy expression with PostgreSQL literal binds."""
    return str(
        stmt.compile(
            dialect=postgresql.dialect(),
            compile_kwargs={"literal_binds": True},
        )
    )


class _PublishFakeSession:
    """Minimal async session capturing added ORM objects and flush/execute order."""

    def __init__(self, dataset_id: UUID) -> None:
        """Bind the *dataset_id* assigned when the legacy `Dataset` row is added."""
        self.dataset_id = dataset_id
        self.events: list[str] = []
        self.added: list[object] = []

    def add(self, obj: object) -> None:
        """Record an added ORM row and populate `dataset_id` on Dataset."""
        self.added.append(obj)
        if isinstance(obj, Dataset):
            obj.dataset_id = self.dataset_id

    async def flush(self) -> None:
        """Record a session flush."""
        self.events.append("flush")

    async def execute(self, _stmt: object) -> None:
        """Record a session execute."""
        self.events.append("execute")


def _make_validated_import(name: str = "mercor/apex-agents") -> SimpleNamespace:
    """Build a minimal validated-import stub accepted by `_publish_locked`."""
    ds_model = SimpleNamespace(
        name=name,
        version="2.0",
        description="Suite",
        source_revision=SimpleNamespace(kind="release", value="v2.0"),
        model_dump=lambda mode="json": {"name": name},
    )
    return SimpleNamespace(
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
                source_published_at_source=None,
                source_published_at_kind=None,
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


def _patch_publish_dependencies(
    monkeypatch: pytest.MonkeyPatch,
    events: list[str],
    locked_families: list[set[tuple[str, str]]],
) -> None:
    """Patch sibling services called by `_publish_locked` to record event order."""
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

    async def fake_lock_families(_s: object, families: set[tuple[str, str]]) -> None:
        """Record the exact family set locked before projection."""
        locked_families.append(set(families))
        events.append("lock_families")

    monkeypatch.setattr(lock_order, "lock_families", fake_lock_families)
    monkeypatch.setattr(
        "ge_api.services.canonical_task_counts.publication_trial_families",
        AsyncMock(return_value=(set(), set())),
    )
    monkeypatch.setattr(
        publication_ranking,
        "publication_families_for_name",
        AsyncMock(return_value={("mercor", "prior-task")}),
        raising=False,
    )
    monkeypatch.setattr(
        publication_ranking,
        "returned_fork_families",
        AsyncMock(return_value={("fork-owner", "prior-fork")}),
    )
    monkeypatch.setattr(
        publication_ranking,
        "refresh_publication_run_counts",
        AsyncMock(side_effect=lambda *_a, **_k: events.append("refresh_counts")),
    )
    monkeypatch.setattr(
        "ge_api.services.canonical_task_counts.lock_canonical_members",
        AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(
        "ge_api.services.canonical_task_counts.refresh_canonical_task_counts",
        AsyncMock(side_effect=lambda *_a, **_k: events.append("refresh_task_counts")),
    )


def test_publication_declares_is_current_column_and_partial_index() -> None:
    """CanonicalDatasetPublication declares `is_current` and unique-current index."""
    table = CanonicalDatasetPublication.__table__
    assert isinstance(table, sa.Table)
    col = table.c.is_current
    assert col.nullable is False
    assert isinstance(col.type, sa.Boolean)
    indexes = {str(idx.name): idx for idx in table.indexes}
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
    validated = _make_validated_import()
    await harbor_dataset_publish._lock_publication_identities(
        Mock(),
        validated,  # type: ignore[arg-type]
    )
    assert calls[0] == "advisory:ge:dataset-name:mercor/apex-agents"
    assert calls[1] == "identity:mercor/apex-agents:2.0:release:v2.0"


@pytest.mark.asyncio
async def test_mark_publication_current_selects_winner_by_created_at_desc() -> None:
    """Writer picks the winner with REST's `created_at DESC, dataset_id DESC` rule."""
    winner_id = uuid4()
    selected: list[str] = []
    executed: list[str] = []

    async def fake_scalar(stmt: sa.ClauseElement) -> UUID:
        """Record the winner-selector SQL and return the winning publication UUID."""
        selected.append(_compile(stmt))
        return winner_id

    async def fake_execute(stmt: sa.ClauseElement) -> None:
        """Record compiled UPDATE statements executed by the writer."""
        executed.append(_compile(stmt))

    session = SimpleNamespace(
        scalar=AsyncMock(side_effect=fake_scalar),
        execute=AsyncMock(side_effect=fake_execute),
    )
    await harbor_dataset_publish._mark_publication_current(
        session,  # type: ignore[arg-type]
        "mercor/apex-agents",
    )
    assert len(selected) == 1
    assert "canonical_dataset_publications.name = 'mercor/apex-agents'" in selected[0]
    assert (
        "ORDER BY canonical_dataset_publications.created_at DESC, "
        "canonical_dataset_publications.dataset_id DESC" in selected[0]
    )
    assert "LIMIT 1" in selected[0]
    assert len(executed) == 2
    demote, promote = executed
    assert "UPDATE canonical_dataset_publications SET is_current=false" in demote
    assert "canonical_dataset_publications.name = 'mercor/apex-agents'" in demote
    assert "canonical_dataset_publications.is_current IS true" in demote
    assert f"canonical_dataset_publications.dataset_id != '{winner_id}'" in demote
    assert "UPDATE canonical_dataset_publications SET is_current=true" in promote
    assert f"canonical_dataset_publications.dataset_id = '{winner_id}'" in promote
    assert "canonical_dataset_publications.is_current IS false" in promote


@pytest.mark.asyncio
async def test_mark_publication_current_noops_when_name_has_no_rows() -> None:
    """No updates run when the selector finds no publications for *name*."""
    session = SimpleNamespace(
        scalar=AsyncMock(return_value=None),
        execute=AsyncMock(),
    )
    await harbor_dataset_publish._mark_publication_current(
        session,  # type: ignore[arg-type]
        "mercor/missing",
    )
    session.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_publish_locked_inserts_not_current_then_flips_after_count_seed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`_publish_locked` inserts `is_current=False` and flips after count seed."""
    dataset_id = uuid4()
    session = _PublishFakeSession(dataset_id)
    locked_families: list[set[tuple[str, str]]] = []
    _patch_publish_dependencies(monkeypatch, session.events, locked_families)

    async def fake_mark_current(_s: object, name: str) -> None:
        """Record when `_mark_publication_current` runs."""
        session.events.append(f"mark_current:{name}")

    monkeypatch.setattr(
        harbor_dataset_publish, "_mark_publication_current", fake_mark_current
    )
    publisher = object.__new__(harbor_dataset_publish.PostgresDatasetPublisher)
    publisher._principal = SimpleNamespace(user_id="admin-1")  # type: ignore[assignment]
    publisher._taxonomy_report = None
    publisher._taxonomy_report_digest = None

    created_id = await publisher._publish_locked(
        session,  # type: ignore[arg-type]
        _make_validated_import(),  # type: ignore[arg-type]
        # As uploaded: each task's metadata names the family its ingest writes.
        SimpleNamespace(
            tasks=[
                SimpleNamespace(
                    metadata=SimpleNamespace(org="mercor", name="task-1"),
                    digest="sha256:" + "2" * 64,
                )
            ],
            components=[],
        ),
        SimpleNamespace(components=[], private_apps=[]),  # type: ignore[arg-type]
    )
    assert created_id == dataset_id
    pubs = [
        obj for obj in session.added if isinstance(obj, CanonicalDatasetPublication)
    ]
    assert len(pubs) == 1
    assert pubs[0].is_current is False
    assert locked_families == [
        {
            ("mercor", "task-1"),
            ("mercor", "prior-task"),
            ("fork-owner", "prior-fork"),
        }
    ]
    assert session.events.index("lock_families") < session.events.index(
        "project_then_mark"
    )
    assert session.events.index("lock_families") < session.events.index(
        "refresh_counts"
    )
    assert session.events.index("refresh_counts") < session.events.index(
        "mark_current:mercor/apex-agents"
    )


@pytest.mark.asyncio
async def test_publish_locked_defers_taxonomy_board_marks_until_project_then_mark(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`_publish_locked` disables inline board marking in `persist_controlled_taxonomy`
    and merges relabeled taxonomy owners into `project_then_mark` after families."""
    from ge_api.services import analyze_rebuild, analyze_stats

    dataset_id = uuid4()
    other_owner = uuid4()
    session = _PublishFakeSession(dataset_id)
    session.info = {}  # type: ignore[attr-defined]
    locked_families: list[set[tuple[str, str]]] = []
    _patch_publish_dependencies(monkeypatch, session.events, locked_families)
    monkeypatch.setattr(
        harbor_dataset_publish, "_mark_publication_current", AsyncMock()
    )

    async def fake_persist(
        _s: object,
        *,
        mark_boards: bool = True,
        changed_families: set[tuple[str, str]] | None = None,
        **_kw: object,
    ) -> dict[object, object]:
        """Record `mark_boards` flag and emit a relabeled family."""
        session.events.append(f"persist:mark_boards={mark_boards}")
        assert mark_boards is False
        assert changed_families is not None
        changed_families.add(("mercor", "task-1"))
        return {}

    monkeypatch.setattr(
        harbor_dataset_publish, "persist_controlled_taxonomy", fake_persist
    )
    monkeypatch.setattr(
        analyze_stats,
        "with_returned_parents",
        AsyncMock(return_value={("mercor", "task-1")}),
    )
    monkeypatch.setattr(
        analyze_stats,
        "family_owners",
        AsyncMock(return_value={("benchmark", other_owner)}),
    )
    planned_owners: list[set[object]] = []

    async def fake_project_then_mark(
        _s: object, mark_fn: object, owners: object = ()
    ) -> None:
        """Record planned owners and execute the mark callback."""
        planned_owners.append(set(owners))  # type: ignore[arg-type]
        session.events.append("project_then_mark:begin")
        await mark_fn()  # type: ignore[misc]
        session.events.append("project_then_mark:end")

    monkeypatch.setattr(
        harbor_dataset_publish, "project_then_mark", fake_project_then_mark
    )

    async def fake_lock_family_owners(s: object, fams: object) -> None:
        """Record `PLAN_OWNERS` and families passed into `lock_family_owners`."""
        planned = sorted(getattr(s, "info", {}).get(lock_order.PLAN_OWNERS, ()))
        session.events.append(f"lock_family_owners:{planned}:{sorted(fams)}")  # type: ignore[arg-type]

    monkeypatch.setattr(analyze_stats, "lock_family_owners", fake_lock_family_owners)
    monkeypatch.setattr(lock_order, "lock_owners", AsyncMock())
    monkeypatch.setattr(
        harbor_dataset_publish,
        "mark_dataset_boards",
        AsyncMock(
            side_effect=lambda _s, did: session.events.append(
                f"mark_dataset_boards:{did}"
            )
        ),
    )
    monkeypatch.setattr(
        analyze_stats,
        "mark_family_boards",
        AsyncMock(
            side_effect=lambda _s, fams: (
                session.events.append(f"mark_family_boards:{sorted(fams)}")
                or {("benchmark", other_owner): set(fams)}
            )
        ),
    )
    rebuilds: list[tuple[set[object], object]] = []
    monkeypatch.setattr(
        analyze_rebuild,
        "request_rebuilds",
        lambda _s, owners, *, cause=None, **_kw: rebuilds.append((set(owners), cause)),
    )

    publisher = object.__new__(harbor_dataset_publish.PostgresDatasetPublisher)
    publisher._principal = SimpleNamespace(user_id="admin-1")  # type: ignore[assignment]
    publisher._taxonomy_report = {"tasks": []}
    publisher._taxonomy_report_digest = "digest-1"

    await publisher._publish_locked(
        session,  # type: ignore[arg-type]
        _make_validated_import(),  # type: ignore[arg-type]
        SimpleNamespace(
            tasks=[
                SimpleNamespace(
                    metadata=SimpleNamespace(org="mercor", name="task-1"),
                    digest="sha256:" + "2" * 64,
                )
            ],
            components=[],
        ),
        SimpleNamespace(components=[], private_apps=[]),  # type: ignore[arg-type]
    )
    assert planned_owners == [{dataset_id, other_owner}]
    assert session.events.index("persist:mark_boards=False") < session.events.index(
        "lock_families"
    )
    lock_event = f"lock_family_owners:{[dataset_id]}:[('mercor', 'task-1')]"
    assert session.events.index("lock_families") < session.events.index(lock_event)
    assert session.events.index(lock_event) < session.events.index(
        f"mark_dataset_boards:{dataset_id}"
    )
    assert session.events.index(
        f"mark_dataset_boards:{dataset_id}"
    ) < session.events.index("mark_family_boards:[('mercor', 'task-1')]")
    assert lock_order.PLAN_OWNERS not in session.info
    assert rebuilds == [({("benchmark", other_owner)}, "taxonomy")]


@pytest.mark.asyncio
async def test_reconcile_publication_current_flags_repairs_drifted_names_at_startup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Startup reconciler repairs rollout-drifted `is_current` rows one name per tx."""

    class _Rows:
        """Minimal SQLAlchemy result wrapper for mocked scalar rows."""

        def __init__(self, items: list[object]) -> None:
            """Store mocked result rows."""
            self._items = items

        def all(self) -> list[object]:
            """Return all mocked rows."""
            return list(self._items)

    lock_conn = Mock()
    lock_conn.scalar = AsyncMock(return_value=True)
    lock_conn.scalars = AsyncMock(return_value=_Rows(["gair/agency", "mercor/apex"]))
    lock_conn.execute = AsyncMock()
    lock_conn.rollback = AsyncMock()
    lock_conn.commit = AsyncMock()

    repaired: list[str] = []
    locked_sets: list[set[tuple[str, str]]] = []
    tx_execs: list[tuple[object, dict[str, object]]] = []

    async def fake_families(
        _session: object, name: str, *, current_only: bool = True
    ) -> set[tuple[str, str]]:
        """Return mocked task families for *name*."""
        assert current_only is False
        return {("org", f"{name}-task")}

    async def fake_forks(
        _session: object, families: set[tuple[str, str]]
    ) -> set[tuple[str, str]]:
        """Return one mocked fork family per call."""
        return {("fork", "f1")} if families else set()

    async def fake_lock_families(
        _session: object, families: set[tuple[str, str]]
    ) -> None:
        """Capture families locked before flipping `is_current`."""
        locked_sets.append(set(families))

    async def fake_reconcile_name(_session: object, name: str) -> int:
        """Record reconciled suite name."""
        repaired.append(name)
        return 1

    monkeypatch.setattr(
        publication_ranking,
        "publication_families_for_name",
        fake_families,
        raising=False,
    )
    monkeypatch.setattr(publication_ranking, "returned_fork_families", fake_forks)
    monkeypatch.setattr(lock_order, "lock_families", fake_lock_families)
    monkeypatch.setattr(
        publication_ranking,
        "reconcile_publication_current_for_name",
        fake_reconcile_name,
        raising=False,
    )

    @asynccontextmanager
    async def connect():
        """Yield the pinned lock connection."""
        yield lock_conn

    tx_sessions: list[Mock] = []

    class _SessionMaker:
        """Bound sessionmaker yielding per-name write sessions."""

        kw = {"bind": SimpleNamespace(connect=connect)}

        @asynccontextmanager
        async def __call__(self, *, bind: object = None):
            """Yield a mocked session bound to *bind*."""
            assert bind is lock_conn
            session = Mock()

            async def fake_exec(
                stmt: object, params: dict[str, object] | None = None
            ) -> None:
                """Record per-name advisory lock statements."""
                tx_execs.append((stmt, dict(params or {})))

            session.execute = AsyncMock(side_effect=fake_exec)
            session.commit = AsyncMock()
            tx_sessions.append(session)
            yield session

    updated = await publication_ranking.reconcile_publication_current_flags(
        _SessionMaker()  # type: ignore[arg-type]
    )
    assert updated == 2
    assert repaired == ["gair/agency", "mercor/apex"]
    assert len(tx_sessions) == 2
    assert all(s.commit.await_count == 1 for s in tx_sessions)
    assert lock_conn.rollback.await_count == 2
    assert lock_conn.commit.await_count == 1
    assert [p["identity"] for _, p in tx_execs] == [
        "ge:dataset-name:gair/agency",
        "ge:dataset-name:mercor/apex",
    ]
    assert locked_sets == [
        {("org", "gair/agency-task"), ("fork", "f1")},
        {("org", "mercor/apex-task"), ("fork", "f1")},
    ]
    drift_sql = _compile(lock_conn.scalars.await_args.args[0])
    assert "DISTINCT ON (canonical_dataset_publications.name)" in drift_sql
    assert (
        "canonical_dataset_publications.dataset_id = "
        "expected_current_publications.dataset_id "
        "AND canonical_dataset_publications.is_current IS false" in drift_sql
    )
    assert (
        "canonical_dataset_publications.dataset_id != "
        "expected_current_publications.dataset_id "
        "AND canonical_dataset_publications.is_current IS true" in drift_sql
    )
    assert "pg_try_advisory_lock" in _compile(lock_conn.scalar.await_args.args[0])
    assert "pg_advisory_unlock" in _compile(lock_conn.execute.await_args.args[0])

    # When another worker already holds the startup lock, skip immediately.
    busy_conn = Mock()
    busy_conn.scalar = AsyncMock(return_value=False)
    busy_conn.scalars = AsyncMock()
    busy_conn.rollback = AsyncMock()

    @asynccontextmanager
    async def busy_connect():
        """Yield a connection whose non-blocking advisory lock returns False."""
        yield busy_conn

    class _BusySessionMaker:
        """Bound sessionmaker returning the busy connection."""

        kw = {"bind": SimpleNamespace(connect=busy_connect)}

    assert (
        await publication_ranking.reconcile_publication_current_flags(
            _BusySessionMaker()  # type: ignore[arg-type]
        )
        == 0
    )
    busy_conn.scalars.assert_not_awaited()


@pytest.mark.asyncio
async def test_publication_families_for_name_filters_by_name_and_current_only() -> None:
    """Verify `publication_families_for_name` joins tasks and scopes `is_current`."""

    class _Rows:
        """Minimal SQLAlchemy result wrapper for mocked family tuples."""

        def all(self) -> list[tuple[str, str]]:
            """Return one mocked task family."""
            return [("mercor", "task-1")]

    executed: list[str] = []

    async def fake_execute(stmt: sa.ClauseElement) -> _Rows:
        """Record compiled query SQL and return a mocked family row."""
        executed.append(_compile(stmt))
        return _Rows()

    session = SimpleNamespace(execute=AsyncMock(side_effect=fake_execute))
    assert await publication_ranking.publication_families_for_name(
        session,  # type: ignore[arg-type]
        "mercor/apex-agents",
        current_only=True,
    ) == {("mercor", "task-1")}
    assert await publication_ranking.publication_families_for_name(
        session,  # type: ignore[arg-type]
        "mercor/apex-agents",
        current_only=False,
    ) == {("mercor", "task-1")}
    current_sql, all_sql = executed
    for sql in (current_sql, all_sql):
        assert "JOIN canonical_dataset_tasks" in sql
        assert "JOIN canonical_dataset_publications" in sql
        assert "canonical_dataset_publications.name = 'mercor/apex-agents'" in sql
    assert "canonical_dataset_publications.is_current IS true" in current_sql
    assert "is_current" not in all_sql


def test_publication_is_current_migration_backfills_newest_and_downgrades() -> None:
    """Migration backfills newest per name, adds partial index, and downgrades."""
    # Review note (Tests rules 5 & 9, STA-107): unit tests mock Alembic ops instead of
    # spinning up a Postgres fixture; real-Postgres backfill, partial unique index
    # enforcement (23505), and roundtrip upgrade/downgrade were verified locally.
    assert _MIGRATION_PATH.exists(), "migration file missing"
    spec = importlib.util.spec_from_file_location("mig_is_current", _MIGRATION_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.revision == "8c3e1a5d9f42"
    assert mod.down_revision == "81f3b7c92d64"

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

    mod.op = _FakeOp()  # type: ignore[attr-defined]
    mod.upgrade()
    names = [kind for kind, _, _ in ops]
    assert names == ["add_column", "execute", "create_index"]
    assert ops[0][1][0] == "canonical_dataset_publications"
    added_col = ops[0][1][1]
    assert isinstance(added_col, sa.Column)
    assert added_col.name == "is_current"
    assert added_col.nullable is False
    assert isinstance(added_col.server_default, sa.DefaultClause)
    assert str(added_col.server_default.arg) == "false"
    backfill_sql = str(ops[1][1][0])
    assert "DISTINCT ON (name)" in backfill_sql
    assert "ORDER BY name, created_at DESC, dataset_id DESC" in backfill_sql
    assert ops[2][1] == (
        "uq_canonical_dataset_publications_current_name",
        "canonical_dataset_publications",
        ["name"],
    )
    assert ops[2][2]["unique"] is True
    assert str(ops[2][2]["postgresql_where"]) == "is_current"

    ops.clear()
    mod.downgrade()
    assert [kind for kind, _, _ in ops] == ["drop_index", "drop_column"]
    assert ops[0][1][0] == "uq_canonical_dataset_publications_current_name"
    assert ops[1][1] == ("canonical_dataset_publications", "is_current")
