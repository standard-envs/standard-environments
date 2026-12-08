"""Prefetch, legacy names, trust, pending folders, copies and the hold."""

from __future__ import annotations

import asyncio
from typing import Any
from uuid import UUID

import httpx
import pytest
import sqlalchemy as sa
from custom_benchmarks_unit_support import Result, Scalars
from selected_reads_support import passes
from sqlalchemy.sql import operators
from sqlalchemy.sql.elements import BooleanClauseList

from ge_api.db.tables import (
    RepoBenchmark,
    RepoImport,
    RepoImportTask,
    RepoSource,
)
from ge_api.services import repo_imports
from ge_api.services.custom_benchmarks import CustomBenchmarkConflict
from ge_api.services.repo_blobs import CopiedBlob
from ge_api.services.repo_imports import (
    RepoImportRefused,
    _copy_blobs,
    _hold,
    _scan_pointed,
    _standing,
    pending_paths,
    prefetch_blobs,
    resolve_legacy,
    trust_folder,
)
from ge_api.services.repo_sources import ManifestReport
from ge_core.bundle import MAX_BUNDLE_DECOMPRESSED_BYTES
from ge_core.github_app import GithubInstallationGone, TreeEntry
from ge_core.models.review import ReviewState
from ge_core.ports.identity import Role
from ge_core.ports.storage import StoredObject
from ge_core.repo_manifest import DEFAULT_MANIFEST_PATH
from ge_core.repo_tasks import POINTER_SUFFIX, StorePointer

IMPORT_ID = UUID("00000000-0000-4000-8000-0000000000a1")
OTHER_IMPORT = UUID("00000000-0000-4000-8000-0000000000a2")
UNNAMED_IMPORT = UUID("00000000-0000-4000-8000-0000000000a3")
SOURCE_ID = UUID("00000000-0000-4000-8000-0000000000b1")
OTHER_SOURCE = UUID("00000000-0000-4000-8000-0000000000b2")
TASK_ID = UUID("00000000-0000-4000-8000-0000000000c1")
OTHER_TASK = UUID("00000000-0000-4000-8000-0000000000c2")
BENCHMARK_ID = UUID("00000000-0000-4000-8000-0000000000d1")
HELD_BENCHMARK = UUID("00000000-0000-4000-8000-0000000000d2")
COMMIT = "a" * 40
KEPT = "1" * 40
MISSING = "2" * 40
SLOW = "3" * 40
POINTER = "4" * 40
POINTED = "5" * 40


def _task(import_id: UUID, path: str, state: str = "pending") -> RepoImportTask:
    """One folder row of an import."""
    return RepoImportTask(import_id=import_id, path=path, tree_sha=COMMIT, state=state)


def _import(
    import_id: UUID,
    *,
    source_id: UUID = SOURCE_ID,
    state: str = "running",
    manifest_path: str | None = None,
) -> RepoImport:
    """One import row."""
    return RepoImport(
        import_id=import_id,
        source_id=source_id,
        commit_sha=COMMIT,
        state=state,
        manifest_path=manifest_path,
        gate_evidence="gate.json",
        allow_globs=[],
    )


def _source() -> RepoSource:
    """The repository a running import copies out of the session."""
    return RepoSource(
        source_id=SOURCE_ID,
        owner_id="owner",
        installation_id=7,
        github_repo_id=9,
        full_name="acme/evals",
        default_branch="main",
        github_user_id=11,
    )


def _blob(path: str, sha: str, *, kind: str = "blob", size: int = 4) -> TreeEntry:
    """One git tree entry."""
    mode = "160000" if kind == "commit" else "100644"
    return TreeEntry(path=path, mode=mode, kind=kind, sha=sha, size=size)


def _report(path: str, root: str) -> ManifestReport:
    """A readable eval set whose tasks sit under *root*."""
    return ManifestReport(
        status="found",
        path=path,
        tree=[],
        tasks_root_path=root,
        commit=COMMIT,
    )


def _conditions(statement: Any) -> list[Any]:
    """The AND-ed filters of *statement*, or its one filter."""
    where = statement.whereclause
    if isinstance(where, BooleanClauseList) and where.operator is operators.and_:
        return list(where.clauses)
    return [where]


def _passes(row: Any, statement: Any) -> bool:
    """Whether *row* passes *statement*, each condition through `passes`."""
    return all(
        passes(row, sa.select(type(row)).where(condition))
        for condition in _conditions(statement)
    )


def _joined_on_import(statement: Any) -> None:
    """Fail unless *statement* joins a folder to its import on import_id."""
    froms = statement.get_final_froms()
    onclause = getattr(froms[0], "onclause", None) if len(froms) == 1 else None
    assert onclause is not None and onclause.compare(
        RepoImport.import_id == RepoImportTask.import_id
    )


def _keeps(pair: tuple[RepoImportTask, RepoImport], statement: Any) -> bool:
    """Whether *pair* passes the join: each condition on the table that owns it."""
    for condition in _conditions(statement):
        entity = condition.left._annotations["parentmapper"].class_
        if entity is RepoImportTask:
            row = pair[0]
        else:
            assert entity is RepoImport
            row = pair[1]
        if not passes(row, sa.select(entity).where(condition)):
            return False
    return True


class Folders:
    """`pending_paths` answered by the rows its statement keeps, plus stored gets."""

    def __init__(
        self,
        pairs: list[tuple[RepoImportTask, RepoImport]],
        found: dict[tuple[type, Any], Any] | None = None,
    ) -> None:
        """Hold *pairs* for the pending-path read and *found* for get."""
        self.pairs = pairs
        self.found = found or {}
        self.calls: list[Any] = []
        self.log: list[str] = []

    async def scalars(self, statement: Any) -> Scalars:
        """Paths the statement keeps, in its path order, at its limit."""
        self.calls.append(statement)
        _joined_on_import(statement)
        kept = [pair for pair in self.pairs if _keeps(pair, statement)]
        clauses = statement._order_by_clauses
        if len(clauses) == 1 and getattr(clauses[0], "key", None) == "path":
            kept.sort(key=lambda pair: pair[0].path)
        cap = statement._limit_clause
        if cap is not None and cap.value is not None:
            kept = kept[: cap.value]
        return Scalars(task.path for task, _imported in kept)

    async def get(self, model: type, key: Any, **options: Any) -> Any:
        """The stored row, recording the lock options."""
        self.calls.append(("get", model, key, options))
        return self.found.get((model, key))

    async def get_one(self, model: type, key: Any, **options: Any) -> Any:
        """The stored row, which must be there."""
        self.calls.append(("get_one", model, key, options))
        return self.found[(model, key)]

    async def commit(self) -> None:
        """Record a commit."""
        self.log.append("commit")

    async def rollback(self) -> None:
        """Record a rollback."""
        self.log.append("rollback")

    async def flush(self) -> None:
        """Record a flush."""
        self.log.append("flush")

    async def execute(self, statement: Any, *_args: object) -> Result:
        """Record a write and return no rows."""
        self.calls.append(("execute", statement))
        return Result()

    async def scalar(self, statement: Any) -> Any:
        """No queued scalar."""
        self.calls.append(("scalar", statement))
        return None


class Legacy:
    """Imports, folder paths and links filtered by the statement that reads them."""

    def __init__(
        self,
        imports: list[RepoImport],
        tasks: list[RepoImportTask],
        links: list[RepoBenchmark],
    ) -> None:
        """Hold the rows `resolve_legacy` and `name_import` read."""
        self.imports = imports
        self.tasks = tasks
        self.links = links
        self.log: list[str] = []

    async def scalars(self, statement: Any) -> Scalars:
        """The imports, the paths, or the links the statement keeps."""
        selected = statement.column_descriptions[0]
        if selected["entity"] is RepoImport:
            rows = [row for row in self.imports if _passes(row, statement)]
        elif selected["entity"] is RepoImportTask:
            rows = [row.path for row in self.tasks if _passes(row, statement)]
        else:
            rows = [row for row in self.links if _passes(row, statement)]
        return Scalars(rows)

    async def scalar(self, statement: Any) -> Any:
        """The benchmark id of a link the statement keeps, or None."""
        held = [row for row in self.links if _passes(row, statement)]
        return held[0].benchmark_id if held else None

    async def get(self, model: type, key: Any, **_options: Any) -> Any:
        """The import *key* names."""
        assert model is RepoImport
        return next((row for row in self.imports if row.import_id == key), None)

    async def flush(self) -> None:
        """Record a flush."""
        self.log.append("flush")


class Github:
    """The installation token, the access check and the tree a prefetch asks for."""

    def __init__(self, entries: list[TreeEntry], *, read: bool = True) -> None:
        """Return *entries* from the tree, or refuse the owner when *read* is false."""
        self.entries = entries
        self.read = read
        self.calls: list[tuple[Any, ...]] = []
        self.error: Exception | None = None

    async def installation_token(self, installation_id: int, repo_id: int) -> str:
        """Record the token request."""
        self.calls.append(("token", installation_id, repo_id))
        return "token"

    async def can_read(self, token: str, full_name: str, user_id: int) -> bool:
        """Record the access check."""
        self.calls.append(("read", token, full_name, user_id))
        return self.read

    async def tree(self, token: str, full_name: str, sha: str) -> list[TreeEntry]:
        """Record the tree read, or raise the queued error."""
        self.calls.append(("tree", token, full_name, sha))
        if self.error is not None:
            raise self.error
        return self.entries


def _http(status: int) -> httpx.HTTPStatusError:
    """An HTTP error with *status* and a request attached."""
    request = httpx.Request("GET", "https://example.test/git")
    response = httpx.Response(status, request=request)
    return httpx.HTTPStatusError("github", request=request, response=response)


def _page() -> list[tuple[RepoImportTask, RepoImport]]:
    """The running import's three pending folders, plus the decoys a page must drop."""
    running = _import(IMPORT_ID)
    return [
        (_task(IMPORT_ID, "evals/z"), running),
        (_task(IMPORT_ID, "evals/n"), running),
        (_task(IMPORT_ID, "evals/p"), running),
        (_task(OTHER_IMPORT, "evals/q"), _import(OTHER_IMPORT)),
        (_task(IMPORT_ID, "evals/r"), _import(IMPORT_ID, state="done")),
        (_task(IMPORT_ID, "evals/a"), running),
        (_task(IMPORT_ID, "evals/s", state="done"), running),
    ]


@pytest.mark.asyncio
async def test_pending_paths_drops_another_import_a_stopped_one_and_the_cursor() -> (
    None
):
    """Paths after the cursor, at the limit. Another import, a stopped import, a
    finished folder and a path before the cursor stay out."""
    session = Folders(_page())

    found = await pending_paths(session, IMPORT_ID, after="evals/m", limit=2)

    assert found == ["evals/n", "evals/p"]
    assert session.calls[0]._limit_clause.value == 2


@pytest.mark.asyncio
async def test_pending_paths_without_a_cursor_returns_every_pending_folder() -> None:
    """No cursor and no limit returns every pending folder of the running import."""
    session = Folders(_page())

    found = await pending_paths(session, IMPORT_ID)

    assert found == ["evals/a", "evals/n", "evals/p", "evals/z"]


def test_keeps_rejects_a_condition_on_another_table() -> None:
    """A filter on a third table fails instead of being read on the import row."""
    statement = sa.select(RepoImportTask.path).where(RepoSource.source_id == SOURCE_ID)
    pair = (_task(IMPORT_ID, "evals/n"), _import(IMPORT_ID))

    with pytest.raises(AssertionError):
        _keeps(pair, statement)


@pytest.mark.asyncio
async def test_prefetch_of_no_paths_commits_without_a_token() -> None:
    """An empty page commits and does not ask GitHub for a token."""
    session = Folders([])
    github = Github([])

    await prefetch_blobs(session, object(), github, IMPORT_ID)

    assert session.log == ["commit"]
    assert github.calls == []


@pytest.mark.asyncio
async def test_prefetch_raises_a_retryable_tree_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 500 from the tree read is raised after the commit, and nothing is copied."""
    session = Folders([(_task(IMPORT_ID, "evals/n"), _import(IMPORT_ID))])
    session.found = {
        (RepoImport, IMPORT_ID): _import(IMPORT_ID),
        (RepoSource, SOURCE_ID): _source(),
    }
    github = Github([])
    github.error = _http(500)
    copied: list[Any] = []

    async def _copy(*_args: object, **_kwargs: object) -> dict[str, StoredObject]:
        """Record a copy that must not happen."""
        copied.append(_args)
        return {}

    monkeypatch.setattr(repo_imports, "_copy_blobs", _copy)

    with pytest.raises(httpx.HTTPStatusError):
        await prefetch_blobs(session, object(), github, IMPORT_ID)

    assert session.log == ["commit"]
    assert github.calls[0] == ("token", 7, 9)
    assert github.calls[2] == ("tree", "token", "acme/evals", COMMIT)
    assert copied == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    ["unread", "gone", "missing", "invalid"],
    ids=["unread", "gone", "missing", "invalid"],
)
async def test_prefetch_returns_when_the_tree_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """A refused owner, a lost installation, a 404 or a bad tree copies nothing."""
    session = Folders([(_task(IMPORT_ID, "evals/n"), _import(IMPORT_ID))])
    session.found = {
        (RepoImport, IMPORT_ID): _import(IMPORT_ID),
        (RepoSource, SOURCE_ID): _source(),
    }
    github = Github([], read=failure != "unread")
    github.error = {
        "gone": GithubInstallationGone("gone"),
        "missing": _http(404),
        "invalid": ValueError("truncated"),
        "unread": None,
    }[failure]
    copied: list[Any] = []

    async def _copy(*_args: object, **_kwargs: object) -> dict[str, StoredObject]:
        """Record a copy that must not happen."""
        copied.append(_args)
        return {}

    monkeypatch.setattr(repo_imports, "_copy_blobs", _copy)

    await prefetch_blobs(session, object(), github, IMPORT_ID)

    assert copied == []
    assert "commit" in session.log


@pytest.mark.asyncio
async def test_prefetch_copies_each_missing_blob_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A submodule is skipped, a kept sha is not copied, and a shared missing sha is
    copied once. A path outside the folders is not a blob of them."""
    running = _import(IMPORT_ID)
    session = Folders(
        [
            (_task(IMPORT_ID, "evals/ok"), running),
            (_task(IMPORT_ID, "evals/skip"), running),
            (_task(IMPORT_ID, "evals/task"), running),
        ],
        {
            (RepoImport, IMPORT_ID): running,
            (RepoSource, SOURCE_ID): _source(),
        },
    )
    entries = [
        _blob("evals/task/task.toml", MISSING),
        _blob("evals/task/copy.txt", MISSING),
        _blob("evals/ok/task.toml", KEPT),
        _blob("evals/skip/lib", COMMIT, kind="commit", size=0),
        _blob("other/README.md", "6" * 40),
    ]
    github = Github(entries)
    stored = StoredObject(digest="sha256:" + "a" * 64, size_bytes=4)
    copied: list[Any] = []
    scanned: list[Any] = []

    async def _kept(
        _session: object, source_id: UUID, shas: Any
    ) -> dict[str, StoredObject]:
        """The one sha this source already keeps."""
        assert source_id == SOURCE_ID
        assert set(shas) == {KEPT, MISSING}
        return {KEPT: stored}

    async def _copy(*args: Any, **kwargs: Any) -> dict[str, StoredObject]:
        """Record the blobs handed to the copy."""
        copied.append((args, kwargs))
        return {MISSING: stored}

    async def _scan(*args: Any, **_kwargs: Any) -> None:
        """Record the folders handed to the pointer scan."""
        scanned.append(args)

    monkeypatch.setattr(repo_imports, "kept_blobs", _kept)
    monkeypatch.setattr(repo_imports, "_copy_blobs", _copy)
    monkeypatch.setattr(repo_imports, "_scan_pointed", _scan)

    await prefetch_blobs(session, object(), github, IMPORT_ID)

    (args, kwargs) = copied[0]
    handed = args[5]
    assert [entry.sha for entry in handed] == [MISSING]
    assert kwargs["skip_refused"] is True
    assert MISSING in args[6]
    assert KEPT not in args[6]
    assert set(scanned[0][3]) == {"evals/ok", "evals/task"}
    assert scanned[0][2] == "owner"


def _pointer_listing() -> dict[str, tuple[TreeEntry, ...]]:
    """One folder whose pointer is kept, and the file beside it."""
    pointer = _blob(f"inputs{POINTER_SUFFIX}", POINTER)
    return {"evals/task": (_blob("task.toml", KEPT), pointer)}


@pytest.mark.asyncio
async def test_scan_skips_a_pointer_the_page_did_not_keep() -> None:
    """A pointer whose sha was not copied is not parsed, and nothing is committed."""
    session = Folders([])
    pointer = _blob(f"inputs{POINTER_SUFFIX}", POINTER)

    await _scan_pointed(
        session, object(), "owner", {"evals/task": (pointer,)}, {}, "ge-sk-"
    )

    assert session.log == []


@pytest.mark.asyncio
async def test_scan_skips_a_pointer_that_will_not_parse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pointer that does not parse is skipped, and nothing is committed."""
    session = Folders([])

    async def _parse(*_args: object, **_kwargs: object) -> list[Any]:
        """Refuse the pointer."""
        raise ValueError("bad pointer")

    monkeypatch.setattr(repo_imports, "parse_kept_pointers", _parse)

    await _scan_pointed(
        session,
        object(),
        "owner",
        _pointer_listing(),
        {POINTER: StoredObject(digest="sha256:" + "b" * 64, size_bytes=4)},
        "ge-sk-",
    )

    assert session.log == []


@pytest.mark.asyncio
async def test_scan_skips_a_folder_past_the_bundle_limits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A folder whose pointed files pass the entry cap is not scanned."""
    session = Folders([])
    seen: list[Any] = []

    async def _parse(*_args: object, **_kwargs: object) -> list[Any]:
        """One parsed pointer."""
        return [
            (
                _blob(f"inputs{POINTER_SUFFIX}", POINTER),
                StorePointer(manifest="sha256:" + "c" * 64),
            )
        ]

    async def _allowed(*_args: object, **_kwargs: object) -> set[str]:
        """Every manifest is allowed."""
        return {"sha256:" + "c" * 64}

    async def _expand(*_args: object, **_kwargs: object) -> dict[str, TreeEntry]:
        """A pointed file past the unpacked limit."""
        return {
            "data.bin": _blob(
                "data.bin", POINTED, size=MAX_BUNDLE_DECOMPRESSED_BYTES + 1
            )
        }

    async def _flagged(*args: object, **_kwargs: object) -> frozenset[str]:
        """Record a scan that must not happen."""
        seen.append(args)
        return frozenset()

    monkeypatch.setattr(repo_imports, "parse_kept_pointers", _parse)
    monkeypatch.setattr(repo_imports, "allowed_pointer_manifests", _allowed)
    monkeypatch.setattr(repo_imports, "expand_pointers", _expand)
    monkeypatch.setattr(repo_imports, "flagged_stored", _flagged)

    await _scan_pointed(
        session,
        object(),
        "owner",
        _pointer_listing(),
        {POINTER: StoredObject(digest="sha256:" + "b" * 64, size_bytes=4)},
        "ge-sk-",
    )

    assert seen == []
    assert session.log == ["commit"]


@pytest.mark.asyncio
async def test_scan_checks_the_pointed_file_that_is_not_an_archive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The scan sees the pointed file and not its archive, then the session commits."""
    session = Folders([])
    seen: list[Any] = []

    async def _parse(*_args: object, **_kwargs: object) -> list[Any]:
        """One parsed pointer."""
        return [
            (
                _blob(f"inputs{POINTER_SUFFIX}", POINTER),
                StorePointer(manifest="sha256:" + "c" * 64),
            )
        ]

    async def _allowed(
        session_arg: object, owner_id: str, manifests: set[str]
    ) -> set[str]:
        """Record the owner and allow the manifest."""
        seen.append(("allowed", owner_id, manifests))
        return set(manifests)

    async def _expand(*_args: object, **_kwargs: object) -> dict[str, TreeEntry]:
        """A file and an archive the pointer names."""
        return {
            "data.bin": _blob("data.bin", POINTED),
            "pack.zip": _blob("pack.zip", "7" * 40),
        }

    async def _flagged(
        _session: object, _storage: object, entries: list[Any], prefix: str
    ) -> frozenset[str]:
        """Record the paths and the key prefix handed to the scan."""
        seen.append(("flagged", [entry.path for entry in entries], prefix))
        return frozenset()

    monkeypatch.setattr(repo_imports, "parse_kept_pointers", _parse)
    monkeypatch.setattr(repo_imports, "allowed_pointer_manifests", _allowed)
    monkeypatch.setattr(repo_imports, "expand_pointers", _expand)
    monkeypatch.setattr(repo_imports, "flagged_stored", _flagged)

    await _scan_pointed(
        session,
        object(),
        "owner",
        _pointer_listing(),
        {POINTER: StoredObject(digest="sha256:" + "b" * 64, size_bytes=4)},
        "ge-sk-",
    )

    assert seen[0][1] == "owner"
    assert seen[1] == ("flagged", ["evals/task/data.bin"], "ge-sk-")
    assert session.log == ["commit", "commit"]


@pytest.mark.asyncio
async def test_scan_skips_a_pointed_file_the_store_lost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pointed file the store no longer holds skips the commit."""
    session = Folders([])

    async def _parse(*_args: object, **_kwargs: object) -> list[Any]:
        """One parsed pointer."""
        return [
            (
                _blob(f"inputs{POINTER_SUFFIX}", POINTER),
                StorePointer(manifest="sha256:" + "c" * 64),
            )
        ]

    async def _allowed(*_args: object, **_kwargs: object) -> set[str]:
        """Allow the manifest."""
        return {"sha256:" + "c" * 64}

    async def _expand(*_args: object, **_kwargs: object) -> dict[str, TreeEntry]:
        """One pointed file."""
        return {"data.bin": _blob("data.bin", POINTED)}

    async def _flagged(*_args: object, **_kwargs: object) -> frozenset[str]:
        """The store lost the file."""
        raise FileNotFoundError("lost")

    monkeypatch.setattr(repo_imports, "parse_kept_pointers", _parse)
    monkeypatch.setattr(repo_imports, "allowed_pointer_manifests", _allowed)
    monkeypatch.setattr(repo_imports, "expand_pointers", _expand)
    monkeypatch.setattr(repo_imports, "flagged_stored", _flagged)

    await _scan_pointed(
        session,
        object(),
        "owner",
        _pointer_listing(),
        {POINTER: StoredObject(digest="sha256:" + "b" * 64, size_bytes=4)},
        "ge-sk-",
    )

    assert session.log == ["commit"]


@pytest.mark.asyncio
async def test_resolve_legacy_returns_when_no_set_can_be_named() -> None:
    """A default-path read with no tree names nothing and reads no import."""
    session = Legacy([], [], [])
    report = ManifestReport(
        status="found", path=DEFAULT_MANIFEST_PATH, tree=None, commit=COMMIT
    )

    await resolve_legacy(session, SOURCE_ID, [report])

    assert session.log == []


@pytest.mark.asyncio
async def test_resolve_legacy_names_a_finished_import_and_its_link() -> None:
    """A finished import under one set is named, and the link that holds it takes
    that set. A running import, another source, and a link with no import do not."""
    finished = _import(IMPORT_ID, state="done")
    running = _import(OTHER_IMPORT, state="running")
    other = _import(UNNAMED_IMPORT, source_id=OTHER_SOURCE, state="done")
    named = _import(
        UUID("00000000-0000-4000-8000-0000000000a4"),
        state="done",
        manifest_path="kept.toml",
    )
    session = Legacy(
        [finished, running, other, named],
        [_task(IMPORT_ID, "evals/task", state="done")],
        [
            RepoBenchmark(
                benchmark_id=BENCHMARK_ID,
                source_id=SOURCE_ID,
                import_id=IMPORT_ID,
            ),
            RepoBenchmark(
                benchmark_id=HELD_BENCHMARK,
                source_id=SOURCE_ID,
                import_id=None,
            ),
        ],
    )

    await resolve_legacy(
        session,
        SOURCE_ID,
        [_report("se.toml", "evals"), _report("other/se.toml", "other")],
    )

    assert finished.manifest_path == "se.toml"
    assert running.manifest_path is None
    assert other.manifest_path is None
    assert named.manifest_path == "kept.toml"
    assert session.links[0].manifest_path == "se.toml"
    assert session.links[1].manifest_path is None
    assert session.log == ["flush", "flush"]


@pytest.mark.asyncio
async def test_resolve_legacy_leaves_a_link_whose_set_is_already_held() -> None:
    """A link does not take a set another link of the source already holds."""
    finished = _import(IMPORT_ID, state="done")
    link = RepoBenchmark(
        benchmark_id=BENCHMARK_ID, source_id=SOURCE_ID, import_id=IMPORT_ID
    )
    held = RepoBenchmark(
        benchmark_id=HELD_BENCHMARK,
        source_id=SOURCE_ID,
        import_id=None,
        manifest_path="se.toml",
    )
    session = Legacy(
        [finished],
        [_task(IMPORT_ID, "evals/task", state="done")],
        [link, held],
    )

    await resolve_legacy(session, SOURCE_ID, [_report("se.toml", "evals")])

    assert finished.manifest_path == "se.toml"
    assert link.manifest_path is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("state", "trusted", "reason", "receipt", "want_trusted", "want_reason"),
    [
        (
            ReviewState.ACCEPTED,
            False,
            None,
            False,
            True,
            "accepted after review, so it runs without a gate result",
        ),
        (
            ReviewState.REJECTED,
            False,
            None,
            True,
            True,
            "trusted by an earlier gate result",
        ),
        (
            ReviewState.REJECTED,
            False,
            "bad gate",
            True,
            True,
            "trusted by an earlier gate result; this commit's was refused: bad gate",
        ),
        (ReviewState.REJECTED, False, "bad gate", False, False, "bad gate"),
        (ReviewState.REJECTED, True, None, False, True, None),
    ],
    ids=[
        "accepted",
        "earlier-receipt",
        "refused-receipt",
        "own-refusal",
        "own-trust",
    ],
)
async def test_standing_follows_acceptance_and_an_earlier_receipt(
    state: ReviewState,
    trusted: bool,
    reason: str | None,
    receipt: bool,
    want_trusted: bool,
    want_reason: str | None,
) -> None:
    """Trust is the version's acceptance, else an earlier receipt, else this read."""
    session = Folders([])
    session.found[(type("Task", (), {}), TASK_ID)] = None
    task = type("TaskRow", (), {"state": state})()
    session.found_task = task
    session.found_receipt = object() if receipt else None

    async def get_one(_model: type, key: Any, **_options: Any) -> Any:
        """The task row."""
        assert key == TASK_ID
        return task

    async def get(_model: type, key: Any, **_options: Any) -> Any:
        """The earlier receipt, when this version has one."""
        assert key == TASK_ID
        return session.found_receipt

    session.get_one = get_one  # type: ignore[method-assign]
    session.get = get  # type: ignore[method-assign]

    assert await _standing(session, TASK_ID, trusted, reason) == (
        want_trusted,
        want_reason,
    )


@pytest.mark.asyncio
async def test_trust_folder_rolls_back_when_the_folder_is_not_pending() -> None:
    """A missing folder and one already done roll back, and neither commits."""
    missing = Folders([])
    done = Folders([])
    done.found[(RepoImportTask, (IMPORT_ID, "evals/n"))] = _task(
        IMPORT_ID, "evals/n", state="done"
    )

    await trust_folder(
        missing, object(), IMPORT_ID, "evals/n", _source(), TASK_ID, None
    )
    await trust_folder(done, object(), IMPORT_ID, "evals/n", _source(), TASK_ID, None)

    assert missing.log == ["rollback"]
    assert done.log == ["rollback"]
    assert missing.calls[0][3]["with_for_update"] is True
    assert done.calls[0][3]["with_for_update"] is True


@pytest.mark.asyncio
async def test_trust_folder_marks_a_pending_folder_done() -> None:
    """A pending folder is locked, marked done with this read's trust, and committed."""
    row = _task(IMPORT_ID, "evals/n")
    session = Folders([])
    session.found[(RepoImportTask, (IMPORT_ID, "evals/n"))] = row

    async def get_one(model: type, key: Any, **options: Any) -> Any:
        """The task whose trust this read records."""
        session.calls.append(("get_one", model, key, options))
        assert key == TASK_ID
        return type("TaskRow", (), {"state": ReviewState.REJECTED})()

    async def get(model: type, key: Any, **options: Any) -> Any:
        """No earlier receipt."""
        session.calls.append(("get", model, key, options))
        if model is RepoImportTask:
            return row
        return None

    session.get_one = get_one  # type: ignore[method-assign]
    session.get = get  # type: ignore[method-assign]

    await trust_folder(
        session, object(), IMPORT_ID, "evals/n", _source(), TASK_ID, "no gate file"
    )

    assert row.state == "done"
    assert row.task_id == TASK_ID
    assert row.trusted is False
    assert row.reason == "no gate file"
    assert session.log == ["commit"]
    lock = next(call for call in session.calls if call[0] == "get")
    assert lock[2] == (IMPORT_ID, "evals/n")
    assert lock[3]["with_for_update"] is True


@pytest.mark.asyncio
async def test_copy_drops_a_refused_blob_and_keeps_an_unverified_one(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A 404 is dropped. Bytes that do not hash to the sha are not recorded."""
    session = Folders([])
    stored = StoredObject(digest="sha256:" + "d" * 64, size_bytes=4)

    async def _copy(*_args: object, **_kwargs: object) -> CopiedBlob:
        """The second blob does not hash to its sha."""
        assert _args[3] == "acme/evals"
        entry = _args[4]
        if entry.sha == MISSING:
            raise _http(404)
        return CopiedBlob(stored=stored, verified=False, flagged=None)

    monkeypatch.setattr(repo_imports, "copy_blob", _copy)

    with caplog.at_level("WARNING"):
        found = await _copy_blobs(
            session,
            object(),
            object(),
            "token",
            _source(),
            [_blob("a.txt", MISSING), _blob("b.txt", KEPT)],
            {MISSING, KEPT},
            "ge-sk-",
            None,
            skip_refused=True,
        )

    assert found == {KEPT: stored}
    assert session.log == ["commit"]
    assert session.calls == []
    assert "other bytes" in caplog.text


@pytest.mark.asyncio
async def test_copy_raises_a_retryable_error_and_cancels_the_rest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 500 is raised, and a copy still waiting is cancelled."""
    cancelled = False

    async def _copy(*_args: object, **_kwargs: object) -> CopiedBlob:
        """The slow blob waits until the 500 cancels it."""
        nonlocal cancelled
        entry = _args[4]
        if entry.sha == SLOW:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled = True
                raise
        raise _http(500)

    monkeypatch.setattr(repo_imports, "copy_blob", _copy)

    with pytest.raises(httpx.HTTPStatusError):
        await asyncio.wait_for(
            _copy_blobs(
                Folders([]),
                object(),
                object(),
                "token",
                _source(),
                [_blob("slow.bin", SLOW), _blob("fail.bin", MISSING)],
                set(),
                "ge-sk-",
                None,
                skip_refused=True,
            ),
            timeout=0.5,
        )

    assert cancelled is True


@pytest.mark.asyncio
async def test_hold_replaces_the_owners_versions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The hold asks for this import's versions, once each, as the owner."""
    source = _source()
    imported = _import(IMPORT_ID, state="done")
    link = RepoBenchmark(benchmark_id=BENCHMARK_ID, source_id=SOURCE_ID, import_id=None)
    session = Folders([], {(RepoSource, SOURCE_ID): source})
    seen: list[Any] = []

    async def _replace(
        _session: object, principal: Any, benchmark_id: UUID, references: list[Any]
    ) -> None:
        """Record the versions the hold asks to install."""
        seen.append((principal.user_id, principal.role, benchmark_id, list(references)))

    async def _execute(_statement: object, *_args: object) -> Result:
        """Two copies of one version and a second version."""
        return Result(
            [
                (TASK_ID, "sha256:" + "e" * 64),
                (TASK_ID, "sha256:" + "e" * 64),
                (OTHER_TASK, "sha256:" + "f" * 64),
            ]
        )

    session.execute = _execute  # type: ignore[method-assign]
    monkeypatch.setattr(repo_imports, "replace_owned_tasks", _replace)

    await _hold(session, link, imported)

    assert seen == [
        (
            "owner",
            Role.CONTRIBUTOR,
            BENCHMARK_ID,
            [(TASK_ID, "sha256:" + "e" * 64), (OTHER_TASK, "sha256:" + "f" * 64)],
        )
    ]
    assert link.import_id == IMPORT_ID
    assert session.log == ["flush"]


@pytest.mark.asyncio
async def test_hold_turns_a_benchmark_conflict_into_a_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A conflict refuses the hold and leaves the link's import unset."""
    imported = _import(IMPORT_ID, state="done")
    link = RepoBenchmark(benchmark_id=BENCHMARK_ID, source_id=SOURCE_ID, import_id=None)
    session = Folders([], {(RepoSource, SOURCE_ID): _source()})

    async def _replace(*_args: object, **_kwargs: object) -> None:
        """The benchmark was archived."""
        raise CustomBenchmarkConflict("the benchmark was archived")

    async def _execute(_statement: object, *_args: object) -> Result:
        """One version."""
        return Result([(TASK_ID, "sha256:" + "e" * 64)])

    session.execute = _execute  # type: ignore[method-assign]
    monkeypatch.setattr(repo_imports, "replace_owned_tasks", _replace)

    with pytest.raises(RepoImportRefused, match="archived"):
        await _hold(session, link, imported)

    assert link.import_id is None
