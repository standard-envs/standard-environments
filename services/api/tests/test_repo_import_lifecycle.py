"""Mocked decisions across the lifetime of a repository import."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
import sqlalchemy as sa
from custom_benchmarks_unit_support import OWNER, Result, Scalars, Session, task
from human_reviews_support import DESCRIPTOR

from ge_api.db.tables import RepoBenchmark, RepoImport, RepoImportTask, RepoSource, Task
from ge_api.services import repo_imports as imports
from ge_api.services.human_review_bindings import ReviewBinding, review_binding
from ge_api.services.repo_sources import ManifestReport
from ge_cli_core.repo_manifest import DEFAULT_GATE_EVIDENCE, RepoManifest
from ge_core.github_app import GithubFileMissing, TreeEntry

NOW = datetime(2026, 12, 8, 9, tzinfo=UTC)
COMMIT = "a" * 40
TREE = "b" * 40
PATH = "evals/alpha"
MANIFEST = "se.toml"


class LifecycleSession(Session):
    """Answer only the exact expected SQL expressions; record writes and lock intent."""

    def __init__(self, **kwargs):
        """Keep statement/result pairs and one sequence of calls."""
        super().__init__(**kwargs)
        self.queries = []
        self.log = []

    def answer(self, statement, rows):
        """Register rows under a specific statement, not a read's position."""
        self.queries.append((statement, rows))

    def selected(self, statement):
        """Match SQL structure and bound values, including order and lock flags."""
        for expected, rows in self.queries:
            if statement.compare(expected):
                return rows
        pytest.fail(f"Unexpected statement: {statement}")

    async def execute(self, statement):
        """Read matching tuples."""
        self.log.append("execute")
        return Result(self.selected(statement))

    async def scalars(self, statement):
        """Read matching entities."""
        self.log.append("scalars")
        return Scalars(self.selected(statement))

    async def scalar(self, statement):
        """Read the first matching entity, if any."""
        self.log.append("scalar")
        rows = self.selected(statement)
        return rows[0] if rows else None

    async def get(self, model, key, *, with_for_update=False):
        """Read by identity, recording the requested row lock."""
        self.log.append(("get", model, key, with_for_update))
        return await super().get(model, key)

    async def get_one(self, model, key):
        """Read an existing row by identity."""
        self.log.append(("get_one", model, key))
        return await super().get_one(model, key)

    @asynccontextmanager
    async def begin_nested(self):
        """Record the savepoint used for the running slot insert."""
        self.log.append("begin_nested")
        async with super().begin_nested():
            yield
        self.log.append("end_nested")

    def add(self, row):
        """Keep a newly written row and its position relative to the lock calls."""
        self.log.append(("add", type(row)))
        super().add(row)

    async def flush(self):
        """Assign generated keys as the base fake does and record the flush."""
        self.log.append("flush")
        await super().flush()


@pytest.fixture
def source():
    """A connected repository with independently chosen identity fields."""
    return RepoSource(
        source_id=uuid4(),
        owner_id=OWNER.user_id,
        installation_id=14,
        github_repo_id=25,
        full_name="example/evals",
        default_branch="main",
        github_user_id=36,
        manifest_path=MANIFEST,
    )


@pytest.fixture
def clock(monkeypatch):
    """Make expiration and finish timestamps deterministic."""
    fake = Mock(wraps=datetime)
    fake.now.return_value = NOW
    monkeypatch.setattr(imports, "datetime", fake)
    return fake


def imported_row(source, **fields):
    """An import shaped like the row written by start_import."""
    return RepoImport(
        **(
            dict(
                import_id=uuid4(),
                source_id=source.source_id,
                commit_sha=COMMIT,
                manifest_path=MANIFEST,
                gate_evidence=DEFAULT_GATE_EVIDENCE,
                allow_globs=[],
                state="running",
                created_at=NOW,
            )
            | fields
        )
    )


def folder(imported, path=PATH, **fields):
    """One persisted folder, pending unless explicitly finished."""
    return RepoImportTask(
        **(
            dict(
                import_id=imported.import_id,
                path=path,
                tree_sha=TREE,
                state="pending",
                trusted=False,
            )
            | fields
        )
    )


def tree(path=PATH, sha=TREE):
    """A commit tree containing a task folder."""
    return [
        TreeEntry(path, "040000", "tree", sha, 0),
        TreeEntry(f"{path}/task.toml", "100644", "blob", "c" * 40, 20),
    ]


def package(path, sha):
    """One team package in a commit tree: a launcher beside its nested task."""
    return [
        TreeEntry(path, "040000", "tree", sha, 0),
        TreeEntry(f"{path}/start.sh", "100755", "blob", "c" * 40, 5),
        TreeEntry(f"{path}/task", "040000", "tree", "f" * 40, 0),
        TreeEntry(f"{path}/task/task.toml", "100644", "blob", "c" * 40, 20),
    ]


def folders_query(imported, *, ordered=False):
    """The folder rows of one import, optionally ordered for display."""
    statement = sa.select(RepoImportTask).where(
        RepoImportTask.import_id == imported.import_id
    )
    return statement.order_by(RepoImportTask.path) if ordered else statement


def link_query(imported):
    """The locked benchmark of this repository and eval set."""
    return (
        sa.select(RepoBenchmark)
        .where(
            RepoBenchmark.source_id == imported.source_id,
            RepoBenchmark.manifest_path.is_not_distinct_from(imported.manifest_path),
        )
        .with_for_update()
    )


def reuse_query(source, evidence=DEFAULT_GATE_EVIDENCE, allow=None, digest=None):
    """The reusable rows must describe the same source and captured settings."""
    return (
        sa.select(RepoImportTask, Task)
        .join(RepoImport, RepoImport.import_id == RepoImportTask.import_id)
        .join(Task, Task.task_id == RepoImportTask.task_id)
        .where(
            RepoImport.source_id == source.source_id,
            *([RepoImport.manifest_digest == digest] if digest else []),
            RepoImport.gate_evidence == evidence,
            RepoImport.allow_globs == ([] if allow is None else allow),
            RepoImportTask.state == "done",
            Task.review_metadata.is_not(None),
        )
        .order_by(RepoImport.created_at)
    )


@pytest.fixture
def start(monkeypatch, source):
    """Mock external reads and helper boundaries, preserving their arguments."""
    session = LifecycleSession()
    report = ManifestReport("missing", commit=COMMIT, path=MANIFEST)
    github = SimpleNamespace(installation_token=AsyncMock(return_value="fake-token"))
    seams = SimpleNamespace(
        load_repo_source=AsyncMock(return_value=source),
        chosen_set=AsyncMock(return_value=report),
        commit_tree=AsyncMock(return_value=tree()),
        _supersede_stale=AsyncMock(),
        review_binding=Mock(return_value=ReviewBinding(None, "task_score")),
        _schema_reason=AsyncMock(return_value=None),
        _standing=AsyncMock(return_value=(True, "accepted since the read")),
    )
    for name, mock in vars(seams).items():
        monkeypatch.setattr(imports, name, mock)

    async def supersede(actual_session, source_id):
        """Record the stale sweep before the running slot is inserted."""
        assert (actual_session, source_id) == (session, source.source_id)
        session.log.append("supersede")

    seams._supersede_stale.side_effect = supersede
    return SimpleNamespace(
        session=session,
        report=report,
        github=github,
        seams=seams,
        source=source,
    )


async def begin(start):
    """Start an import using the selected set and source."""
    return await imports.start_import(
        start.session, OWNER, start.source.source_id, start.github, MANIFEST
    )


@pytest.mark.parametrize(
    ("status", "commit", "reason", "message"),
    [
        ("invalid", COMMIT, "bad manifest", "bad manifest"),
        ("invalid", COMMIT, None, "invalid"),
        ("missing", None, None, "has no commit to import"),
    ],
)
async def test_invalid_report_never_reads_tree(start, status, commit, reason, message):
    """A report that cannot identify an importable commit writes nothing."""
    start.seams.chosen_set.return_value = ManifestReport(
        status, commit=commit, reason=reason, path=MANIFEST
    )
    with pytest.raises(imports.RepoImportRefused, match=message):
        await begin(start)
    start.github.installation_token.assert_not_awaited()
    start.seams.commit_tree.assert_not_awaited()
    assert start.session.added == []


@pytest.mark.parametrize(
    "error", [GithubFileMissing("missing tree"), ValueError("bad tree")]
)
async def test_tree_read_refuses_missing_or_invalid_tree(start, error):
    """Translate a missing or invalid tree into an import refusal."""
    start.seams.commit_tree.side_effect = error
    with pytest.raises(imports.RepoImportRefused, match=str(error)):
        await begin(start)
    assert start.session.added == []


@pytest.mark.parametrize("reason", [None, "no manifest found"])
async def test_empty_tree_names_root_commit_and_reason(start, reason):
    """An empty task root cannot occupy a running slot."""
    start.seams.chosen_set.return_value = ManifestReport(
        "missing", commit=COMMIT, reason=reason, path=MANIFEST
    )
    start.seams.commit_tree.return_value = []
    with pytest.raises(imports.RepoImportRefused) as caught:
        await begin(start)
    assert str(caught.value) == (
        f"no folder under evals/ holds a task.toml at {COMMIT[:7]}"
        + (f" ({reason})" if reason else "")
    )
    assert start.session.added == []


def assert_new_folder(row, imported, path=PATH, sha=TREE):
    """A newly discovered folder awaits its read, with no reused version."""
    assert (row.import_id, row.path, row.tree_sha) == (imported.import_id, path, sha)
    assert (row.state, row.task_id, row.trusted, row.reason) == (
        "pending",
        None,
        False,
        None,
    )
    assert (row.review_snapshot, row.machine_result_role) == (None, "task_score")


async def test_start_records_default_import_and_sweeps_before_insert(start, clock):
    """Persist the commit and every folder after clearing expired running slots."""
    start.session.answer(reuse_query(start.source), [])
    imported = await begin(start)
    assert start.session.added[0] is imported
    assert imported.source_id == start.source.source_id
    assert (imported.commit_sha, imported.manifest_path, imported.created_at) == (
        COMMIT,
        MANIFEST,
        NOW,
    )
    assert (imported.gate_evidence, imported.allow_globs) == (DEFAULT_GATE_EVIDENCE, [])
    assert imported.review_settings is None
    assert imported.import_id is not None
    assert_new_folder(start.session.added[1], imported)
    assert start.session.log == [
        "execute",
        "supersede",
        "begin_nested",
        ("add", RepoImport),
        "flush",
        "end_nested",
        ("add", RepoImportTask),
        "flush",
    ]
    start.seams.load_repo_source.assert_awaited_once_with(
        start.session, OWNER, start.source.source_id
    )
    start.seams.chosen_set.assert_awaited_once_with(
        start.session, start.source, start.github, MANIFEST
    )
    start.github.installation_token.assert_awaited_once_with(14, 25)
    start.seams.commit_tree.assert_awaited_once_with(
        start.report, start.github, "fake-token", start.source.full_name
    )


async def test_start_keeps_manifest_context_and_qualifying_prior_version(start):
    """Reuse the newest qualifying folder, with newly captured review and standing."""
    settings = {
        "version": 1,
        "renderer": "html_revision",
        "defaults": DESCRIPTOR,
        "machine_result_role": "execution_integrity",
    }
    manifest = RepoManifest.model_validate(
        {
            "schema": 1,
            "generate": {"command": ["generate"], "output": "checks"},
            "pipeline": {"digest_command": ["digest"]},
            "gate": {"evidence": "result.json"},
            "scan": {"allow": ["fixture.txt"]},
            "review": settings,
        }
    )
    path = "checks/alpha"
    digest = "sha256:" + "d" * 64
    start.seams.chosen_set.return_value = ManifestReport(
        "found",
        commit=COMMIT,
        manifest=manifest,
        path="checks/se.toml",
        manifest_digest=digest,
    )
    start.seams.commit_tree.return_value = tree(path) + tree("checks/beta", "e" * 40)
    prior_import = imported_row(
        start.source,
        state="done",
        gate_evidence="result.json",
        allow_globs=["fixture.txt"],
        created_at=NOW - timedelta(days=1),
    )
    older_import = imported_row(
        start.source,
        state="done",
        gate_evidence="result.json",
        allow_globs=["fixture.txt"],
        created_at=NOW - timedelta(days=2),
    )
    older = task("alpha", review_metadata={})
    current = task("alpha", review_metadata={"metadata": {}})
    mismatched = task("beta", review_metadata={})
    rows = [
        (folder(older_import, path, state="done", task_id=older.task_id), older),
        (
            folder(
                prior_import,
                path,
                state="done",
                task_id=current.task_id,
                reason="no result.json in the folder",
            ),
            current,
        ),
        (
            folder(
                prior_import, "checks/beta", state="done", task_id=mismatched.task_id
            ),
            mismatched,
        ),
    ]
    start.session.answer(
        reuse_query(start.source, "result.json", ["fixture.txt"]), rows
    )
    start.seams.review_binding.side_effect = review_binding
    start.seams._schema_reason.return_value = "schema check failed"
    imported = await begin(start)
    assert (imported.manifest_path, imported.manifest_digest) == (
        "checks/se.toml",
        digest,
    )
    assert (imported.gate_evidence, imported.allow_globs) == (
        "result.json",
        ["fixture.txt"],
    )
    reused, fresh = start.session.added[1:]
    assert (reused.import_id, reused.path, reused.tree_sha) == (
        imported.import_id,
        path,
        TREE,
    )
    assert (reused.state, reused.task_id) == ("done", current.task_id)
    assert (reused.trusted, reused.reason) == (True, "accepted since the read")
    assert imported.review_settings == settings
    assert reused.review_snapshot is not None
    assert reused.review_snapshot["executed_task_digest"] == current.digest
    assert reused.review_snapshot["import_id"] == str(imported.import_id)
    assert reused.review_snapshot["manifest_digest"] == digest
    assert reused.review_snapshot["source_commit"] == COMMIT
    assert reused.machine_result_role == "execution_integrity"
    assert_new_folder(fresh, imported, "checks/beta", "e" * 40)
    start.seams.review_binding.assert_called_once_with(
        current.review_metadata, current.digest, imported
    )
    start.seams._schema_reason.assert_awaited_once_with(start.session, current.task_id)
    start.seams._standing.assert_awaited_once_with(
        start.session, current.task_id, False, "schema check failed"
    )


async def test_start_records_both_nested_packages_of_one_repository(start):
    """Each package is one folder, not the task/ folder nested inside it."""
    manifest = RepoManifest.model_validate(
        {"schema": 1, "tasks": {"root": "evals", "kind": "team-package"}}
    )
    digest = "sha256:" + "d" * 64
    start.seams.chosen_set.return_value = ManifestReport(
        "found",
        commit=COMMIT,
        manifest=manifest,
        path=MANIFEST,
        manifest_digest=digest,
    )
    start.seams.commit_tree.return_value = package("evals/alpha", TREE) + package(
        "evals/beta", "e" * 40
    )
    start.session.answer(reuse_query(start.source, digest=digest), [])
    imported = await begin(start)
    rows = [r for r in start.session.added if isinstance(r, RepoImportTask)]
    assert [r.path for r in rows] == ["evals/alpha", "evals/beta"]
    assert_new_folder(rows[0], imported, "evals/alpha", TREE)
    assert_new_folder(rows[1], imported, "evals/beta", "e" * 40)


@pytest.mark.parametrize("binding_fails", [True, False])
async def test_prior_binding_fallback_or_preserved_reason(start, binding_fails):
    """A lost review binding triggers reread; otherwise keep the earlier reason."""
    prior = imported_row(start.source, state="done")
    version = task("alpha", review_metadata={})
    row = folder(
        prior,
        state="done",
        task_id=version.task_id,
        trusted=True,
        reason="gate refused",
    )
    start.session.answer(reuse_query(start.source), [(row, version)])
    if binding_fails:
        start.seams.review_binding.side_effect = ValueError("missing defaults")
    imported = await begin(start)
    added = start.session.added[1]
    if binding_fails:
        assert_new_folder(added, imported)
        start.seams._standing.assert_not_awaited()
    else:
        assert added.task_id == version.task_id
        assert added.state == "done"
        start.seams._standing.assert_awaited_once_with(
            start.session, version.task_id, True, "gate refused"
        )
        start.seams._schema_reason.assert_not_awaited()


async def test_running_slot_conflict_refuses_before_adding_folders(start):
    """The savepoint integrity failure is translated to the running-set refusal."""
    start.session.answer(reuse_query(start.source), [])
    start.session.flush_error = sa.exc.IntegrityError(
        "insert", {}, Exception("duplicate")
    )
    with pytest.raises(imports.RepoImportRefused, match="already running"):
        await begin(start)
    assert len(start.session.added) == 1
    assert start.session.log == [
        "execute",
        "supersede",
        "begin_nested",
        ("add", RepoImport),
        "flush",
    ]


async def test_supersede_selects_expired_running_imports_across_sets(
    source, clock, monkeypatch
):
    """Fail only the expired running imports and close their unread rows."""
    old = imported_row(source, created_at=NOW - timedelta(hours=2))
    other = imported_row(
        source, manifest_path="more/se.toml", created_at=NOW - timedelta(hours=3)
    )
    session = LifecycleSession()
    session.answer(
        sa.select(RepoImport)
        .where(
            RepoImport.source_id == source.source_id,
            RepoImport.state == "running",
            RepoImport.created_at < NOW - timedelta(hours=1),
        )
        .with_for_update(),
        [old, other],
    )
    closed = []

    async def close(actual_session, import_id):
        """Observe the row after terminal state and timestamp are assigned."""
        assert actual_session is session
        row = {old.import_id: old, other.import_id: other}[import_id]
        assert row.state == "failed"
        assert row.finished_at == NOW
        closed.append(import_id)

    monkeypatch.setattr(imports, "_close_unread", close)
    await imports._supersede_stale(session, source.source_id)
    assert closed == [old.import_id, other.import_id]
    for row in (old, other):
        assert row.reason == "superseded: it was still running an hour after it started"


@pytest.fixture
def finishing(source, monkeypatch, clock):
    """Set up a running import with a selectable benchmark and recorded hold."""
    imported = imported_row(source)
    session = LifecycleSession(gets={(RepoImport, imported.import_id): imported})
    link = RepoBenchmark(
        benchmark_id=uuid4(), source_id=source.source_id, manifest_path=MANIFEST
    )
    lock = AsyncMock()
    hold = AsyncMock()

    async def lock_source(actual_session, source_id):
        """The source lock is requested before the import's terminal write."""
        assert (actual_session, source_id) == (session, source.source_id)
        assert imported.state == "running"
        session.log.append("source_lock")

    lock.side_effect = lock_source
    monkeypatch.setattr(imports, "_lock_source", lock)
    monkeypatch.setattr(imports, "_hold", hold)
    return SimpleNamespace(
        imported=imported, session=session, link=link, lock=lock, hold=hold
    )


@pytest.mark.parametrize("state", [None, "done", "failed"])
async def test_finish_ignores_missing_or_closed_import(finishing, state):
    """A late finish cannot move a completed or absent import."""
    f = finishing
    if state is None:
        f.session.gets.clear()
    else:
        f.imported.state = state
    await imports.finish_import(f.session, f.imported.import_id)
    assert f.session.log == [("get", RepoImport, f.imported.import_id, True)]
    f.lock.assert_not_awaited()
    f.hold.assert_not_awaited()


async def test_finish_counts_unread_and_failed_folders_without_moving_benchmark(
    finishing,
):
    """Unread folders become failed, and a partial import never takes the benchmark."""
    f = finishing
    pending = folder(f.imported)
    failed = folder(f.imported, "evals/beta", state="failed", reason="read failed")
    done = folder(f.imported, "evals/gamma", state="done", task_id=uuid4())
    f.session.answer(folders_query(f.imported), [pending, failed, done])
    await imports.finish_import(f.session, f.imported.import_id)
    assert (pending.state, pending.reason) == ("failed", imports.UNREAD)
    assert (failed.state, failed.reason) == ("failed", "read failed")
    assert done.state == "done"
    assert (f.imported.state, f.imported.reason, f.imported.finished_at) == (
        "failed",
        "2 of 3 task folders failed",
        NOW,
    )
    assert f.session.log == [
        ("get", RepoImport, f.imported.import_id, True),
        "scalars",
        "source_lock",
        "flush",
    ]
    f.hold.assert_not_awaited()


@pytest.mark.parametrize("hold_result", ["no-link", "moved", "refused"])
async def test_finish_success_moves_only_matching_benchmark(finishing, hold_result):
    """Successful imports finish even when the benchmark cannot move."""
    f = finishing
    f.session.answer(
        folders_query(f.imported), [folder(f.imported, state="done", task_id=uuid4())]
    )
    f.session.answer(
        link_query(f.imported), [] if hold_result == "no-link" else [f.link]
    )

    async def hold(actual_session, actual_link, actual_import):
        """Record the hold after flush of the import's done state."""
        assert (actual_session, actual_link, actual_import) == (
            f.session,
            f.link,
            f.imported,
        )
        assert (actual_import.state, actual_import.finished_at) == ("done", NOW)
        f.session.log.append("hold")
        if hold_result == "refused":
            raise imports.RepoImportRefused("benchmark archived")

    f.hold.side_effect = hold
    await imports.finish_import(f.session, f.imported.import_id)
    assert (f.imported.state, f.imported.finished_at) == ("done", NOW)
    assert f.imported.reason == (
        "the benchmark was not moved: benchmark archived"
        if hold_result == "refused"
        else None
    )
    expected = [
        ("get", RepoImport, f.imported.import_id, True),
        "scalars",
        "source_lock",
        "flush",
        "scalar",
    ]
    if hold_result != "no-link":
        expected.append("hold")
    if hold_result == "refused":
        expected.append("flush")
    assert f.session.log == expected


@pytest.mark.parametrize(
    ("case", "error", "message"),
    [
        ("missing", imports.RepoImportNotFound, "no import"),
        ("foreign", imports.RepoImportNotFound, "no import"),
        ("running", imports.RepoImportRefused, "only a finished import"),
        ("failed", imports.RepoImportRefused, "only a finished import"),
        ("no-link", imports.RepoImportRefused, "this eval set has no benchmark"),
        ("done", None, None),
    ],
)
async def test_make_current_checks_import_and_link(
    finishing, source, monkeypatch, case, error, message
):
    """Only a completed import of this repository can move its eval-set benchmark."""
    f = finishing
    load = AsyncMock(return_value=source)
    monkeypatch.setattr(imports, "load_repo_source", load)
    f.imported.state = case if case in {"running", "failed"} else "done"
    if case == "missing":
        f.session.gets.clear()
    elif case == "foreign":
        f.imported.source_id = uuid4()
    elif case in {"no-link", "done"}:
        f.session.answer(link_query(f.imported), [f.link] if case == "done" else [])
    args = (f.session, OWNER, source.source_id, f.imported.import_id)
    if error:
        with pytest.raises(error, match=message):
            await imports.make_current(*args)
        f.hold.assert_not_awaited()
    else:
        assert await imports.make_current(*args) is f.link
        f.hold.assert_awaited_once_with(f.session, f.link, f.imported)
    load.assert_awaited_once_with(f.session, OWNER, source.source_id)
    assert f.session.log[0] == ("get", RepoImport, f.imported.import_id, False)


async def test_import_with_tasks_reads_exact_import_and_ordered_folders(source):
    """The detail read returns only the requested import and its folders by path."""
    imported = imported_row(source)
    session = LifecycleSession(gets={(RepoImport, imported.import_id): imported})
    rows = [folder(imported), folder(imported, "evals/zeta")]
    session.answer(folders_query(imported, ordered=True), rows)
    actual_import, actual_rows = await imports.import_with_tasks(
        session, imported.import_id
    )
    assert actual_import is imported
    assert actual_rows == rows
    assert session.log == [("get_one", RepoImport, imported.import_id), "scalars"]


@pytest.mark.parametrize("found", ["skip-read", "skip-index", "indexed"])
async def test_import_task_reads_indexes_then_records_gate(monkeypatch, found):
    """Pass the folder read to indexing and trust only when a version was written."""
    session, storage, github = object(), object(), object()
    import_id, task_id = uuid4(), uuid4()
    source = object()
    read = imports.FolderRead(object(), {"passed": True})
    reads = asyncio.Semaphore(2)
    calls = []

    async def read_folder(*args, **kwargs):
        """Capture the exact read target and read-concurrency argument."""
        calls.append(("read", args, kwargs))
        return None if found == "skip-read" else (source, read)

    async def index_folder(*args):
        """Capture the folder passed to the index phase."""
        calls.append(("index", args))
        return None if found == "skip-index" else task_id

    async def trust_folder(*args):
        """Capture the version and gate passed to the trust phase."""
        calls.append(("trust", args))

    monkeypatch.setattr(imports, "read_folder", read_folder)
    monkeypatch.setattr(imports, "index_folder", index_folder)
    monkeypatch.setattr(imports, "trust_folder", trust_folder)
    await imports.import_task(
        session, storage, github, import_id, PATH, "test-prefix", reads=reads
    )
    expected = [
        (
            "read",
            (session, storage, github, import_id, PATH, "test-prefix"),
            {"reads": reads},
        )
    ]
    if found != "skip-read":
        expected.append(("index", (session, import_id, PATH, source, read)))
    if found == "indexed":
        expected.append(
            ("trust", (session, storage, import_id, PATH, source, task_id, read.gate))
        )
    assert calls == expected


class GateBlob:
    """A synthetic blob stream indexed by its requested token, repository and SHA."""

    def __init__(self, evidence, chunks=(), error=None):
        """Keep the sole address and stream payload, plus close observations."""
        self.address = ("fake-token", "example/evals", evidence.sha)
        self.chunks = chunks
        self.error = error
        self.calls = []
        self.closed = False

    async def blob(self, token, repo, sha):
        """Yield chunks only for the requested address; close even on early return."""
        self.calls.append((token, repo, sha))
        assert self.calls[-1] == self.address
        try:
            if self.error:
                raise self.error
            for chunk in self.chunks:
                yield chunk
        finally:
            self.closed = True


@pytest.mark.parametrize(
    ("size", "chunks", "expected", "reads"),
    [
        (None, [], None, False),
        (imports.MAX_EVIDENCE_BYTES + 1, [], "gate.json is over 65536 bytes", False),
        (8, [b'{"ok":', b"true}"], {"ok": True}, True),
        (
            8,
            [b"x" * imports.MAX_EVIDENCE_BYTES, b"x"],
            "gate.json is over 65536 bytes",
            True,
        ),
        (4, [b"not JSON"], "gate.json is not JSON", True),
        (2, [b"[]"], "gate.json is not a gate result object", True),
    ],
)
async def test_gate_document_reads_and_closes_only_the_requested_blob(
    size, chunks, expected, reads
):
    """Missing evidence, size limits and parse outcomes need no real GitHub access."""
    evidence = TreeEntry("gate.json", "100644", "blob", "f" * 40, size or 0)
    github = GateBlob(evidence, chunks)
    result = await imports._gate_document(
        github,
        "fake-token",
        SimpleNamespace(full_name="example/evals"),
        evidence if size is not None else None,
    )
    assert result == expected
    assert github.calls == ([github.address] if reads else [])
    assert github.closed is reads


@pytest.mark.parametrize("status", [None, 404, 429, 503])
async def test_gate_document_distinguishes_refusal_from_retry(status):
    """A missing blob or nonretryable error explains refusal; outages propagate."""
    evidence = TreeEntry("gate.json", "100644", "blob", "f" * 40, 4)
    error = (
        GithubFileMissing("missing gate blob")
        if status is None
        else httpx.HTTPStatusError(
            "read failed",
            request=httpx.Request("GET", "https://example.invalid"),
            response=httpx.Response(status),
        )
    )
    github = GateBlob(evidence, error=error)
    args = (github, "fake-token", SimpleNamespace(full_name="example/evals"), evidence)
    if status in (429, 503):
        with pytest.raises(httpx.HTTPStatusError) as caught:
            await imports._gate_document(*args)
        assert caught.value is error
    else:
        assert await imports._gate_document(*args) == (
            "missing gate blob"
            if status is None
            else "GitHub answered 404 for gate.json"
        )
    assert github.calls == [github.address]
    assert github.closed


async def test_package_import_pins_mapping_for_the_worker(start):
    """Changing only the local overlay invalidates reuse of the same git tree."""
    digest = "sha256:" + "a" * 64
    tasks = {"kind": "team-package", "root": "evals", "launcher_files": ["tests/local"]}
    start.seams.chosen_set.return_value = ManifestReport(
        "found",
        commit=COMMIT,
        path=MANIFEST,
        manifest_digest=digest,
        manifest=RepoManifest.model_validate({"schema": 1, "tasks": tasks}),
    )
    files = [
        TreeEntry("start.sh", "100755", "blob", "d" * 40, 12),
        TreeEntry("task/task.toml", "100644", "blob", "e" * 40, 14),
    ]
    start.seams.commit_tree.return_value = [
        tree()[0],
        TreeEntry("unrelated/source.py", "100644", "blob", "f" * 40, 20),
        *(TreeEntry(f"{PATH}/{f.path}", f.mode, f.kind, f.sha, f.size) for f in files),
    ]
    start.session.answer(reuse_query(start.source, digest=digest), [])
    imported = await begin(start)
    _, snapshot, row = start.session.added
    assert_new_folder(row, imported)
    assert snapshot.import_id == imported.import_id
    assert snapshot.manifest["tasks"] == tasks
    assert snapshot.tree == []
    table = imports.RepoImportTree
    start.session.answer(
        sa.select(table.manifest["tasks"]).where(table.import_id == imported.import_id),
        [snapshot.manifest["tasks"]],
    )
    config = await imports._package(start.session, imported.import_id, files)
    assert config.package_path("task/tests/local") == "team/launcher/task/tests/local"


async def test_superseded_folder_rolls_back_unreported_attempts(monkeypatch):
    """A folder that left pending during the history read no longer owns the write."""
    from ge_api.services import task_history
    from ge_core.layer_manifest import LayerEntry

    session = AsyncMock()
    session.execute.return_value = Mock(scalar_one_or_none=Mock(return_value=None))
    source = SimpleNamespace(owner_id="contributor", commit_sha=COMMIT)
    read = imports.FolderRead(
        object(), None, (LayerEntry("jobs/j/t/result.json", "sha256:" + "a" * 64, 2),)
    )
    monkeypatch.setattr(imports, "read_folder", AsyncMock(return_value=(source, read)))
    monkeypatch.setattr(imports, "index_folder", AsyncMock(return_value=uuid4()))
    monkeypatch.setattr(
        task_history, "import_history", AsyncMock(return_value={"imported": 1})
    )
    trust = AsyncMock()
    monkeypatch.setattr(imports, "trust_folder", trust)
    await imports.import_task(session, object(), object(), uuid4(), PATH)
    session.rollback.assert_awaited_once()
    session.commit.assert_not_awaited()
    trust.assert_not_awaited()
