"""Mocked repository import indexing, benchmark links and history."""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
import sqlalchemy as sa
from custom_benchmarks_unit_support import OWNER, Scalars, benchmark, task
from human_reviews_support import DESCRIPTOR
from selected_reads_support import passes
from sqlalchemy.sql import operators
from sqlalchemy.sql.elements import BooleanClauseList, Grouping
from test_repo_import_lifecycle import NOW, PATH, folder, imported_row
from test_repo_import_lifecycle import source as _source_fixture

from ge_api.db.tables import (
    CustomBenchmark,
    RepoBenchmark,
    RepoImport,
    RepoImportTask,
    RepoSource,
)
from ge_api.services import repo_imports as imports
from ge_core.github_app import TreeEntry
from ge_core.models.task import TaskVisibility

source = _source_fixture


def matches(rows, condition):
    """Apply predicates to selected or joined entities, including null equality."""
    if condition is None:
        return True
    if isinstance(condition, Grouping):
        return matches(rows, condition.element)
    if isinstance(condition, BooleanClauseList):
        combine = all if condition.operator is operators.and_ else any
        return combine(matches(rows, part) for part in condition.clauses)
    row = next(row for row in rows if type(row).__table__.compare(condition.left.table))
    if condition.operator is operators.is_not_distinct_from:
        assert isinstance(
            condition.right, (sa.sql.elements.BindParameter, sa.sql.elements.Null)
        )
        value = (
            condition.right.value
            if isinstance(condition.right, sa.sql.elements.BindParameter)
            else None
        )
        condition = (
            condition.left.is_(None) if value is None else condition.left == value
        )
    return passes(row, sa.select(type(row)).where(condition))


class ImportRows:
    """Model identity reads, ordered projections and recorded transaction calls."""

    def __init__(self, *rows):
        """Keep synthetic rows by table and record transaction intent."""
        self.rows = list(rows)
        self.log = []
        self.added = []
        self.deleted = []

    async def get(self, model, key, *, with_for_update=False, populate_existing=False):
        """Select the row with its mapped primary key, recording both flags."""
        self.log.append(("get", model, key, with_for_update, populate_existing))
        for row in self.rows:
            if type(row) is model:
                keys = tuple(
                    getattr(row, col.key) for col in sa.inspect(model).primary_key
                )
                if key == (keys[0] if len(keys) == 1 else keys):
                    return row
        return None

    async def get_one(self, model, key, *, populate_existing=False):
        """Require an existing identity."""
        row = await self.get(model, key, populate_existing=populate_existing)
        if row is None:
            raise sa.exc.NoResultFound()
        return row

    def selected(self, statement):
        """Filter actual rows, then apply join, ordering, limit and projection."""
        (column,) = statement.column_descriptions
        model = column["entity"]
        records = [(row,) for row in self.rows if type(row) is model]
        (table,) = statement.get_final_froms()
        if isinstance(table, sa.sql.Join):
            assert table.left is RepoBenchmark.__table__ and table.right.compare(
                CustomBenchmark.__table__
            )
            assert not table.isouter and not table.full
            assert table.onclause.compare(
                RepoBenchmark.benchmark_id == CustomBenchmark.benchmark_id
            )
            records = [
                (link, bench)
                for (link,) in records
                for bench in self.rows
                if isinstance(bench, CustomBenchmark)
                and bench.benchmark_id == link.benchmark_id
            ]
        records = [
            record for record in records if matches(record, statement.whereclause)
        ]
        for order in reversed(statement._order_by_clauses):
            modifier = getattr(order, "modifier", None)
            field = order.element if modifier is not None else order
            assert modifier in (
                None,
                operators.desc_op,
                operators.asc_op,
                operators.nulls_first_op,
            )
            records.sort(
                key=lambda record: (
                    getattr(record[0], field.key) is None
                    if modifier is not operators.nulls_first_op
                    else getattr(record[0], field.key) is not None,
                    getattr(record[0], field.key),
                ),
                reverse=modifier is operators.desc_op,
            )
        if statement._limit_clause is not None:
            records = records[: statement._limit_clause.value]
        return [
            record[0]
            if column["expr"] is model
            else getattr(record[0], column["expr"].key)
            for record in records
        ]

    async def scalars(self, statement):
        """Return all selected values."""
        self.log.append("select")
        return Scalars(self.selected(statement))

    async def scalar(self, statement):
        """Return the first projected value or None."""
        values = await self.scalars(statement)
        return values[0] if values else None

    def add(self, row):
        """Keep the inserted row."""
        self.log.append("add")
        self.added.append(row)
        self.rows.append(row)

    async def delete(self, row):
        """Remove the deleted row from subsequent selections."""
        self.log.append("delete")
        self.deleted.append(row)
        self.rows.remove(row)

    async def flush(self):
        """Record writes reaching the transaction."""
        self.log.append("flush")

    async def commit(self):
        """Record transaction completion."""
        self.log.append("commit")

    async def rollback(self):
        """Record abandoning the transaction."""
        self.log.append("rollback")


def link(source, bench, path="se.toml"):
    """A repository link with independently selected set and benchmark IDs."""
    return RepoBenchmark(
        source_id=source.source_id, benchmark_id=bench.benchmark_id, manifest_path=path
    )


@pytest.fixture
def link_setup(monkeypatch, source):
    """Record the source load, source lock, benchmark load and hold calls."""
    bench = benchmark()
    session = ImportRows(source, bench)

    async def load_source(db, principal, identity):
        """Record and read the requested repository by identity."""
        session.log.append(("source", principal, identity))
        return await db.get_one(RepoSource, identity)

    async def lock_source(db, identity):
        """Record the requested source lock."""
        session.log.append(("lock", db, identity))

    async def load_bench(db, principal, identity, *, for_update=False):
        """Record the requested benchmark and row lock."""
        session.log.append(("benchmark", db, principal, identity, for_update))
        return await db.get_one(CustomBenchmark, identity)

    async def hold(db, row, imported):
        """Record the selected import and link, as holding it would do."""
        session.log.append(("hold", db, row, imported))
        row.import_id = imported.import_id

    for name, fn in (
        ("load_repo_source", load_source),
        ("_lock_source", lock_source),
        ("load_owned", load_bench),
        ("_hold", hold),
    ):
        monkeypatch.setattr(imports, name, fn)
    return SimpleNamespace(source=source, bench=bench, db=session)


async def attach(setup, path="se.toml"):
    """Exercise the link and assert the lock order from the calls."""
    result = await imports.link_benchmark(
        setup.db, OWNER, setup.source.source_id, setup.bench.benchmark_id, path
    )
    assert setup.db.log[:5] == [
        ("source", OWNER, setup.source.source_id),
        ("get", RepoSource, setup.source.source_id, False, False),
        ("lock", setup.db, setup.source.source_id),
        ("benchmark", setup.db, OWNER, setup.bench.benchmark_id, True),
        ("get", CustomBenchmark, setup.bench.benchmark_id, False, False),
    ]
    return result


@pytest.mark.parametrize("path", ["se.toml", None], ids=["named", "legacy"])
async def test_link_uses_latest_finished_set(link_setup, path):
    """Archived links are replaced; only the latest done import of this set is held."""
    setup = link_setup
    archived = benchmark(archived_at=NOW)
    previous = link(setup.source, archived, path)
    winner = imported_row(
        setup.source,
        manifest_path=path,
        state="done",
        created_at=NOW - timedelta(days=1),
    )
    older = imported_row(
        setup.source,
        manifest_path=path,
        state="done",
        created_at=NOW - timedelta(days=2),
    )
    other = imported_row(setup.source, manifest_path="other/se.toml", state="done")
    running = imported_row(setup.source, manifest_path=path)
    foreign = imported_row(
        setup.source, source_id=uuid4(), manifest_path=path, state="done"
    )
    unrelated_bench = benchmark()
    unrelated = link(setup.source, unrelated_bench, "unrelated/se.toml")
    setup.db.rows.extend(
        [
            archived,
            previous,
            older,
            winner,
            other,
            running,
            foreign,
            unrelated_bench,
            unrelated,
        ]
    )
    result = await attach(setup, path)
    assert setup.db.deleted == [previous]
    assert setup.db.added == [result]
    assert (
        result.source_id,
        result.benchmark_id,
        result.manifest_path,
        result.import_id,
    ) == (setup.source.source_id, setup.bench.benchmark_id, path, winner.import_id)
    assert setup.db.log[-3:] == ["flush", "select", ("hold", setup.db, result, winner)]


async def test_link_without_finished_import(link_setup):
    """A new link waits for an import when none has finished."""
    setup = link_setup
    setup.db.rows.append(imported_row(setup.source))
    result = await attach(setup)
    assert setup.db.added == [result]
    assert result.import_id is None
    assert setup.db.log[-1] == "select"


async def test_same_pair_is_idempotent(link_setup):
    """An identical live link is returned rather than inserted again."""
    setup = link_setup
    existing = link(setup.source, setup.bench)
    setup.db.rows.append(existing)
    assert await attach(setup) is existing
    assert not setup.db.added and not setup.db.deleted


@pytest.mark.parametrize(
    "side", ["set", "benchmark"], ids=["set-already-linked", "benchmark-already-linked"]
)
async def test_other_live_pair_is_refused(link_setup, side):
    """Either half of a conflicting live pair prevents a replacement."""
    setup = link_setup
    other = benchmark() if side == "set" else setup.bench
    existing = link(
        setup.source, other, "se.toml" if side == "set" else "other/se.toml"
    )
    setup.db.rows.extend([other, existing] if other is not setup.bench else [existing])
    with pytest.raises(imports.RepoImportRefused, match="already belongs"):
        await attach(setup)
    assert not setup.db.added and not setup.db.deleted


async def test_link_rejects_mismatched_owners(link_setup):
    """Different owners cannot form a repository benchmark pair."""
    setup = link_setup
    setup.bench.owner_id = "other-owner"
    with pytest.raises(imports.RepoImportRefused, match="other owners"):
        await attach(setup)
    assert not setup.db.added and not setup.db.deleted
    assert "select" not in setup.db.log


@pytest.fixture
def index_setup(monkeypatch, source):
    """A prepared in-memory folder and synthetic indexing seam."""
    imported = imported_row(source)
    row = folder(imported)
    db = ImportRows(source, imported, row)
    captured = imports._Source(
        source.source_id,
        source.owner_id,
        source.installation_id,
        source.github_repo_id,
        source.full_name,
        source.github_user_id,
        imported.commit_sha,
        imported.gate_evidence,
    )
    version = task("alpha", visibility=TaskVisibility.BENCHMARK)
    prepared = SimpleNamespace(metadata=SimpleNamespace(review_metadata={}))
    read = imports.FolderRead(prepared, None)
    index = AsyncMock(return_value=SimpleNamespace(task=version, created=True))
    visibility = AsyncMock()
    follow = AsyncMock()
    monkeypatch.setattr(imports, "index_prepared_bundle", index)
    monkeypatch.setattr(imports, "set_visibility", visibility)
    monkeypatch.setattr(imports, "follow_pushed_version", follow)
    return SimpleNamespace(
        db=db,
        imported=imported,
        row=row,
        source=captured,
        read=read,
        version=version,
        index=index,
        visibility=visibility,
        follow=follow,
    )


async def index_one(setup):
    """Index the selected folder and assert its refreshed lock and import read."""
    try:
        return await imports.index_folder(
            setup.db, setup.imported.import_id, PATH, setup.source, setup.read
        )
    finally:
        assert setup.db.log[:2] == [
            ("get", RepoImportTask, (setup.imported.import_id, PATH), True, True),
            ("get", RepoImport, setup.imported.import_id, False, True),
        ]


@pytest.mark.parametrize(
    "state",
    ["missing", "folder-done", "import-done"],
    ids=["missing", "folder-done", "import-done"],
)
async def test_index_skips_moved_folder(index_setup, state):
    """A missing or completed row does not trigger another index."""
    setup = index_setup
    if state == "missing":
        setup.db.rows.remove(setup.row)
    elif state == "folder-done":
        setup.row.state = "done"
    else:
        setup.imported.state = "done"
    assert await index_one(setup) is None
    assert setup.db.log[-1] == "rollback"
    setup.index.assert_not_awaited()


async def test_index_refusal(index_setup):
    """A preclassified bundle refusal becomes a folder refusal."""
    setup = index_setup
    error = ValueError("invalid task metadata")
    setup.index.side_effect = error
    with pytest.raises(imports.TaskImportRefused, match="invalid task metadata") as exc:
        await index_one(setup)
    assert exc.value.__cause__ is error
    assert "commit" not in setup.db.log
    setup.follow.assert_not_awaited()


async def test_index_other_contributor(index_setup):
    """A version belonging to another contributor is not followed."""
    setup = index_setup
    setup.version.contributor_id = "other-owner"
    with pytest.raises(imports.TaskImportRefused, match="another user"):
        await index_one(setup)
    setup.visibility.assert_not_awaited()
    setup.follow.assert_not_awaited()
    assert "commit" not in setup.db.log


@pytest.mark.parametrize(
    "mode",
    ["public-linked", "private-unlinked", "reused"],
    ids=["new-public", "new-private", "reused"],
)
async def test_index_version_decisions(index_setup, mode):
    """Follow new versions while preserving the repository's own link."""
    setup = index_setup
    setup.imported.review_settings = {
        "version": 1,
        "renderer": "html_revision",
        "defaults": DESCRIPTOR,
        "machine_result_role": "execution_integrity",
    }
    setup.imported.manifest_digest = "sha256:" + "d" * 64
    setup.read.prepared.metadata.review_metadata = {"human_review": {"enabled": True}}
    setup.row.review_snapshot = {"stale": True}
    setup.row.machine_result_role = "task_score"
    own = RepoBenchmark(
        source_id=setup.source.source_id,
        benchmark_id=uuid4(),
        manifest_path=setup.imported.manifest_path,
    )
    setup.db.rows.extend(
        [
            RepoBenchmark(
                source_id=uuid4(),
                benchmark_id=uuid4(),
                manifest_path=setup.imported.manifest_path,
            ),
            RepoBenchmark(
                source_id=setup.source.source_id,
                benchmark_id=uuid4(),
                manifest_path="other/se.toml",
            ),
        ]
    )
    if mode == "public-linked":
        setup.db.rows.append(own)
    elif mode == "private-unlinked":
        setup.version.visibility = TaskVisibility.PRIVATE
    else:
        setup.index.return_value.created = False
    assert await index_one(setup) == setup.version.task_id
    setup.index.assert_awaited_once_with(setup.db, OWNER, setup.read.prepared)
    if mode == "public-linked":
        setup.visibility.assert_awaited_once_with(
            setup.db, setup.version, OWNER, TaskVisibility.PRIVATE
        )
    else:
        setup.visibility.assert_not_awaited()
    if mode == "reused":
        setup.follow.assert_not_awaited()
    else:
        setup.follow.assert_awaited_once_with(
            setup.db,
            OWNER,
            setup.version,
            keep=(own.benchmark_id,) if mode == "public-linked" else (),
        )
    assert setup.row.review_snapshot["executed_task_digest"] == setup.version.digest
    assert setup.row.review_snapshot["import_id"] == str(setup.imported.import_id)
    assert (
        setup.row.review_snapshot["manifest_digest"] == setup.imported.manifest_digest
    )
    assert setup.row.machine_result_role == "execution_integrity"
    assert setup.db.log[-1] == "commit"


@pytest.mark.parametrize(
    "state",
    ["missing", "folder-done", "import-done"],
    ids=["missing", "folder-done", "import-done"],
)
async def test_read_skips_moved_folder(index_setup, state):
    """Close the read transaction and skip external reads."""
    setup = index_setup
    if state == "missing":
        setup.db.rows.remove(setup.row)
    elif state == "folder-done":
        setup.row.state = "done"
    else:
        setup.imported.state = "done"
    github = AsyncMock()
    assert (
        await imports.read_folder(
            setup.db, object(), github, setup.imported.import_id, PATH
        )
        is None
    )
    assert setup.db.log[0] == (
        "get",
        RepoImportTask,
        (setup.imported.import_id, PATH),
        False,
        True,
    )
    assert setup.db.log[-1] == "commit"
    assert not github.mock_calls


@pytest.mark.parametrize("status", [404, 503], ids=["missing", "service-unavailable"])
async def test_read_http_outcome(index_setup, monkeypatch, status):
    """Distinguish a permanent external read failure from a retryable one."""
    setup = index_setup
    request = httpx.Request("GET", "https://example.invalid/tree")
    error = httpx.HTTPStatusError(
        "read failed", request=request, response=httpx.Response(status, request=request)
    )

    async def token(github, captured):
        """Fail at the external boundary after the transaction was closed."""
        assert setup.db.log[-1] == "commit"
        assert captured == setup.source
        raise error

    monkeypatch.setattr(imports, "_readable_token", token)
    expected = imports.TaskImportRefused if status == 404 else httpx.HTTPStatusError
    with pytest.raises(expected) as exc:
        await imports.read_folder(
            setup.db, object(), object(), setup.imported.import_id, PATH
        )
    if status == 404:
        assert str(exc.value) == f"GitHub answered 404 for {PATH}"
        assert exc.value.__cause__ is error
    else:
        assert exc.value is error


async def test_read_tree_refusal_stops_before_blobs(index_setup, monkeypatch):
    """A refused tree does not start reading the folder's blobs."""
    setup = index_setup
    entries = [TreeEntry("task.toml", "100644", "blob", "c" * 40, 20)]
    github = SimpleNamespace(tree=AsyncMock(return_value=entries))
    token = AsyncMock(return_value="synthetic")
    kept = AsyncMock()
    monkeypatch.setattr(imports, "_readable_token", token)

    def refuse(listing):
        """Inject a classified refusal for this exact folder listing."""
        assert listing.files == tuple(entries)
        assert listing.evidence is None
        return "folder refused"

    monkeypatch.setattr(imports, "_tree_refusal", refuse)
    monkeypatch.setattr(imports, "kept_blobs", kept)
    with pytest.raises(imports.TaskImportRefused, match="folder refused"):
        await imports.read_folder(
            setup.db, object(), github, setup.imported.import_id, PATH
        )
    token.assert_awaited_once_with(github, setup.source)
    github.tree.assert_awaited_once_with(
        "synthetic", setup.source.full_name, setup.row.tree_sha
    )
    kept.assert_not_awaited()
    assert setup.db.log[-1] == "commit"


@pytest.mark.parametrize("path", ["se.toml", None], ids=["named", "all"])
async def test_history_filters_orders_and_groups(link_setup, path):
    """History limits the ordered set before gathering its ordered folders."""
    setup = link_setup
    old = imported_row(setup.source, created_at=NOW - timedelta(days=1))
    low = imported_row(setup.source, import_id=UUID(int=1))
    high = imported_row(setup.source, import_id=UUID(int=2))
    other = imported_row(
        setup.source, manifest_path="other/se.toml", created_at=NOW + timedelta(days=1)
    )
    foreign = imported_row(
        setup.source, source_id=uuid4(), created_at=NOW + timedelta(days=2)
    )
    z, a = folder(high, "z"), folder(high, "a")
    setup.db.rows.extend(
        [old, low, other, foreign, high, z, folder(old), folder(foreign), a]
    )
    result = await imports.list_imports(
        setup.db, OWNER, setup.source.source_id, 2, path
    )
    assert result == (
        [(high, [a, z]), (low, [])] if path else [(other, []), (high, [a, z])]
    )


async def test_benchmark_links_only_live_requested_sources(source):
    """Group live links by requested source with unnamed sets first."""
    second = uuid4()
    benches = [benchmark() for _ in range(5)]
    benches[3].archived_at = NOW
    named = link(source, benches[0], "z/se.toml")
    unnamed = link(source, benches[1], None)
    second_link = RepoBenchmark(
        source_id=second, benchmark_id=benches[2].benchmark_id, manifest_path="se.toml"
    )
    archived = link(source, benches[3])
    foreign = RepoBenchmark(source_id=uuid4(), benchmark_id=benches[4].benchmark_id)
    db = ImportRows(*benches, named, archived, second_link, foreign, unnamed)
    assert await imports.benchmark_links(db, [source.source_id, second]) == {
        source.source_id: [unnamed, named],
        second: [second_link],
    }
    assert await imports.benchmark_links(db, []) == {}
