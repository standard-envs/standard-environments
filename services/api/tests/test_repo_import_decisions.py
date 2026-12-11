"""Decisions in `repo_imports` that a folder read makes before it writes SQL."""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest

from ge_api.db.tables.repo_sources import RepoImport, RepoImportTask, RepoSource
from ge_api.services.repo_imports import (
    RepoImportRefused,
    _archives_exist,
    _oversized_pointer,
    _running_source,
    _set_roots,
    _tree_refusal,
    _trust,
    abandon_import,
    fail_task,
    name_import,
    pick_set,
)
from ge_api.services.repo_sources import ManifestReport
from ge_cli_core.repo_manifest import (
    DEFAULT_MANIFEST_PATH,
    MAX_MANIFEST_BYTES,
    parse_manifest,
)
from ge_core.github_app import TreeEntry
from ge_core.ports.identity import Principal, Role
from ge_core.repo_tasks import POINTER_SUFFIX, FolderFiles

COMMIT = "a" * 40


def _report(path: str | None, status: str = "found", **fields) -> ManifestReport:
    """One eval-set report with the path a choice reads."""
    return ManifestReport(status, path=path, **fields)


def _file(path: str, size: int = 1) -> TreeEntry:
    """A regular blob the tree checks by path and declared size."""
    return TreeEntry(path, "100644", "blob", "b" * 40, size)


def test_an_unreadable_repository_is_refused() -> None:
    """A report with no path is the repository, and its reason is the refusal."""
    with pytest.raises(RepoImportRefused, match="the app is gone"):
        pick_set([_report(None, "disconnected", reason="the app is gone")], None)


def test_an_unreadable_repository_without_a_reason_names_its_status() -> None:
    """When the report has no reason, the refusal is its status."""
    with pytest.raises(RepoImportRefused, match="no-access"):
        pick_set([_report(None, "no-access")], "se.toml")


def test_the_only_set_is_chosen_when_no_path_is_named() -> None:
    """One readable set is the choice when the caller names no path."""
    report = _report("se.toml")
    assert pick_set([report], None) is report


def test_several_sets_require_a_path() -> None:
    """Several sets are refused, and the refusal names each path."""
    reports = [_report("alpha/se.toml"), _report("beta/se.toml")]
    with pytest.raises(RepoImportRefused, match="alpha/se.toml"):
        pick_set(reports, None)


def test_a_named_set_is_the_one_at_that_path() -> None:
    """The path the caller names is the set, not the first report."""
    chosen = _report("beta/se.toml")
    assert pick_set([_report("alpha/se.toml"), chosen], "beta/se.toml") is chosen


def test_a_missing_set_names_the_sets_the_repository_has() -> None:
    """A path that is not a set is refused with the paths that are."""
    with pytest.raises(RepoImportRefused, match="alpha/se.toml"):
        pick_set([_report("alpha/se.toml")], "missing/se.toml")


def test_a_default_read_with_no_tree_hides_the_other_sets() -> None:
    """A default-path report with no tree means the listing cannot name any set."""
    reports = [
        _report(DEFAULT_MANIFEST_PATH, "missing", tree=None),
        _report("other/se.toml"),
    ]
    assert _set_roots(reports) == {}


def test_set_roots_skip_an_invalid_manifest() -> None:
    """An invalid set is not a folder tasks are read from."""
    reports = [
        _report("se.toml", "invalid", tree=[]),
        _report("other/se.toml", commit=COMMIT, tree=[]),
    ]
    assert _set_roots(reports) == {"other/se.toml": "evals"}


class _Paths:
    """A session whose only answer is the folder paths an import read."""

    def __init__(self, paths: list[str]) -> None:
        """Keep the paths `name_import` asks for."""
        self.paths = paths

    async def scalars(self, statement: object) -> list[str]:
        """Return the folders, whatever statement asked."""
        del statement
        return self.paths


async def test_one_covering_set_names_the_import() -> None:
    """The one set whose folder holds every read folder becomes the import's path."""
    other = parse_manifest(
        b"""
schema = 1
[generate]
command = ["echo"]
output = "other"
[pipeline]
digest_command = ["echo"]
"""
    )
    imported = RepoImport(source_id=uuid4(), commit_sha=COMMIT, manifest_path=None)
    await name_import(
        _Paths(["evals/one"]),
        imported,
        [
            _report("se.toml", tree=[]),
            _report("other/se.toml", manifest=other, tree=[]),
        ],
    )
    assert imported.manifest_path == "se.toml"


async def test_several_covering_sets_leave_the_import_unnamed() -> None:
    """Two sets that both hold the folders do not pick one."""
    imported = RepoImport(source_id=uuid4(), commit_sha=COMMIT, manifest_path=None)
    await name_import(
        _Paths(["evals/one"]),
        imported,
        [_report("se.toml", tree=[]), _report("pkg/se.toml", tree=[])],
    )
    assert imported.manifest_path is None


def test_links_and_submodules_refuse_the_folder() -> None:
    """A skipped link is the refusal, before any size check."""
    listing = FolderFiles(files=(), evidence=None, skipped=("vendor",))
    assert _tree_refusal(listing) == "links and submodules cannot be imported: vendor"


def test_an_oversized_pointer_refuses_the_folder_before_its_bytes() -> None:
    """A pointer past the manifest cap is the refusal."""
    listing = FolderFiles(
        files=(_file(f"inputs{POINTER_SUFFIX}", MAX_MANIFEST_BYTES + 1),),
        evidence=None,
    )
    refusal = _tree_refusal(listing)
    assert refusal is not None
    assert f"inputs{POINTER_SUFFIX}" in refusal


def test_a_pointer_at_the_manifest_cap_is_not_refused_for_its_size() -> None:
    """The cap is exclusive: a pointer of exactly that many bytes is still read."""
    files = (_file(f"inputs{POINTER_SUFFIX}", MAX_MANIFEST_BYTES),)
    assert _oversized_pointer(files) is None


def test_too_many_files_refuse_the_folder(monkeypatch: pytest.MonkeyPatch) -> None:
    """The bundle entry cap refuses the folder as text, before a blob is copied."""
    monkeypatch.setattr("ge_api.services.repo_imports.MAX_BUNDLE_ENTRIES", 1)
    listing = FolderFiles(files=(_file("a.txt"), _file("b.txt")), evidence=None)
    refusal = _tree_refusal(listing)
    assert refusal == "bundle has more than 1 entries"


def test_a_tree_inside_the_limits_is_not_refused() -> None:
    """A regular file under the caps has no tree refusal."""
    assert _tree_refusal(FolderFiles(files=(_file("a.txt"),), evidence=None)) is None


class _Store:
    """Whether a digest is still in the content store."""

    def __init__(self, present: set[str]) -> None:
        """Digests `exists` answers yes for."""
        self.present = present

    async def exists(self, digest: str) -> bool:
        """Whether *digest* was kept."""
        return digest in self.present


def _pointed(path: str, digest: str) -> TreeEntry:
    """A file a pointer expanded, whose sha is its content-store digest."""
    return TreeEntry(path, "100644", "blob", digest, 4)


async def test_a_missing_pointed_archive_is_refused() -> None:
    """An archive the store lost is refused by path and sha."""
    entry = _pointed("bundle.tar", "sha256:" + "ab" * 32)
    with pytest.raises(ValueError, match="bundle.tar"):
        await _archives_exist(_Store(set()), {entry.path: entry})


async def test_a_present_archive_and_a_regular_file_are_kept() -> None:
    """A regular file is not an archive check, and a stored archive passes."""
    archive = _pointed("bundle.tar", "sha256:" + "ab" * 32)
    regular = _pointed("readme.txt", "sha256:" + "cd" * 32)
    await _archives_exist(
        _Store({archive.sha}), {archive.path: archive, regular.path: regular}
    )


async def test_a_gate_that_is_not_a_document_is_not_trusted() -> None:
    """A string gate is the reason, and trust is not asked."""
    source = SimpleNamespace(owner_id="owner")
    trusted, why = await _trust(None, None, source, None, "schema failed")
    assert (trusted, why) == (False, "schema failed")


async def test_someone_elses_task_is_not_trusted() -> None:
    """Trust refuses an author who is not the repository owner."""
    source = SimpleNamespace(owner_id="owner")
    task = SimpleNamespace(contributor_id="someone-else")
    trusted, why = await _trust(None, None, source, task, {"passed": True})
    assert trusted is False
    assert why is not None
    assert "author" in why


async def test_a_gate_trust_accepts_is_trusted(monkeypatch: pytest.MonkeyPatch) -> None:
    """When trust records the gate, the folder is trusted with no reason."""

    chosen: list[object] = []

    async def accept(*args: object, **kwargs: object) -> None:
        """Keep the principal `_trust` decided to record."""
        del kwargs
        chosen.append(args[3])

    monkeypatch.setattr("ge_api.services.repo_imports.trust_task", accept)
    source = SimpleNamespace(owner_id="owner")
    trusted, why = await _trust(None, None, source, None, {"passed": True})
    assert (trusted, why) == (True, None)
    principal = chosen[0]
    assert isinstance(principal, Principal)
    assert principal.user_id == "owner"
    assert principal.role is Role.CONTRIBUTOR


class _Refresh:
    """A session that can reload a row and ignore the close that follows."""

    async def refresh(self, imported: RepoImport, **kwargs: object) -> None:
        """The row is already the one the test holds."""
        del imported, kwargs

    async def execute(self, statement: object) -> None:
        """The unread-folder update has no row to show."""
        # Review note (github-actions, PR 3453): this UPDATE is the SQL replay the
        # epic refuses. The running-import test owns the row's failed state and
        # the reason `abandon_import` returns.
        del statement

    async def flush(self) -> None:
        """The import row already holds the failure."""


async def test_a_finished_import_is_not_abandoned() -> None:
    """An import that already left `running` stays as it is."""
    imported = RepoImport(source_id=uuid4(), commit_sha=COMMIT, state="done")
    assert await abandon_import(_Refresh(), imported) is None
    assert imported.state == "done"
    assert imported.finished_at is None


async def test_a_running_import_that_never_starts_fails() -> None:
    """A running import that could not start is failed, and that reason is returned."""
    imported = RepoImport(source_id=uuid4(), commit_sha=COMMIT, state="running")
    reason = await abandon_import(_Refresh(), imported)
    assert reason == "the import could not be started"
    assert imported.state == "failed"
    assert imported.reason == reason
    assert imported.finished_at is not None


class _Task:
    """A session that returns one import task."""

    def __init__(self, row: RepoImportTask | None) -> None:
        """The row `get` answers, or None when the folder is gone."""
        self.row = row
        self.flushed = False

    async def get(self, model: object, ident: object, **kwargs: object) -> object:
        """Return the task the test staged."""
        del model, ident, kwargs
        return self.row

    async def flush(self) -> None:
        """Record that the state change was written."""
        self.flushed = True


async def test_a_pending_folder_is_failed_with_the_reason() -> None:
    """A pending task records the reason and leaves `pending`."""
    row = RepoImportTask(
        import_id=uuid4(), path="evals/one", tree_sha=COMMIT, state="pending"
    )
    await fail_task(_Task(row), row.import_id, row.path, "the tree was truncated")
    assert row.state == "failed"
    assert row.reason == "the tree was truncated"


async def test_a_finished_folder_is_not_failed_again() -> None:
    """A task that is not pending keeps its state."""
    row = RepoImportTask(
        import_id=uuid4(),
        path="evals/one",
        tree_sha=COMMIT,
        state="done",
        task_id=uuid4(),
    )
    await fail_task(_Task(row), row.import_id, row.path, "late")
    assert row.state == "done"
    assert row.reason is None


async def test_a_missing_folder_is_not_failed() -> None:
    """No task row means there is nothing to fail, and the session is not written."""
    session = _Task(None)
    await fail_task(session, uuid4(), "evals/one", "gone")
    assert session.flushed is False


class _Import:
    """A session that returns the import and then its repository."""

    def __init__(self, imported: RepoImport, source: RepoSource) -> None:
        """The two rows `_running_source` loads."""
        self.imported = imported
        self.source = source

    async def get_one(self, model: object, ident: object, **kwargs: object) -> object:
        """The import first, then the source."""
        del ident, kwargs
        if model is RepoImport:
            return self.imported
        return self.source


async def test_an_import_that_is_not_running_has_no_source() -> None:
    """A finished import does not hand out its repository."""
    imported = RepoImport(
        source_id=uuid4(), commit_sha=COMMIT, state="failed", allow_globs=[]
    )
    source = RepoSource(
        owner_id="owner",
        installation_id=1,
        github_repo_id=2,
        full_name="example/repo",
        default_branch="main",
        github_user_id=3,
    )
    assert await _running_source(_Import(imported, source), imported.import_id) is None


async def test_a_running_import_names_its_repository() -> None:
    """A running import copies the repository the folder read needs."""
    source = RepoSource(
        owner_id="owner",
        installation_id=7,
        github_repo_id=8,
        full_name="example/repo",
        default_branch="main",
        github_user_id=9,
    )
    imported = RepoImport(
        source_id=source.source_id,
        commit_sha=COMMIT,
        state="running",
        allow_globs=[],
    )
    found = await _running_source(_Import(imported, source), imported.import_id)
    assert found is not None
    assert found.owner_id == "owner"
    assert found.full_name == "example/repo"
    assert found.commit_sha == COMMIT
