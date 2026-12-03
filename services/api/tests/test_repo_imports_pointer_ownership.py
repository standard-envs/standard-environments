"""Mocked tests for STA-79: owner and fork-parent checks on *.cas.toml pointers."""

from __future__ import annotations

import hashlib
import re
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import RepoImport, RepoImportTask, RepoSource
from ge_api.services import repo_import_pointers, repo_imports
from ge_api.services.repo_imports import TaskImportRefused, _scan_pointed, read_folder
from ge_api.testing import write_bundle
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.github_app import TreeEntry
from ge_core.layer_manifest import LayerEntry, encode_layer_manifest
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Role
from ge_core.ports.storage import StoredObject

OWNER = "user-owner"
STRANGER = "user-stranger"


def _task_files(root: Path, extra: Mapping[str, bytes]) -> dict[str, bytes]:
    """Build a valid Harbor task folder's files plus *extra* entries."""
    folder = root / "task"
    write_bundle(folder, name="acme/demo", canary=False)
    files = {
        item.relative_to(folder).as_posix(): item.read_bytes()
        for item in sorted(folder.rglob("*"))
        if item.is_file()
    }
    files.update(extra)
    return files


@dataclass(frozen=True)
class _TaskRow:
    """In-memory task row matching `tasks` columns used by pointer checks."""

    contributor_id: str
    digest: str
    archive_digest: str | None
    visibility: TaskVisibility = TaskVisibility.PRIVATE
    state: ReviewState = ReviewState.DRAFT
    forked_from_digest: str | None = None
    shared_with: frozenset[str] = frozenset()


@dataclass(frozen=True)
class _DraftRow:
    """In-memory draft row matching `task_drafts` columns used by pointer checks."""

    draft_id: UUID
    contributor_id: str
    forked_from_digest: str | None = None


@dataclass(frozen=True)
class _DraftRevisionRow:
    """In-memory draft revision row matching `draft_revisions` columns."""

    draft_id: UUID
    manifest_digest: str


def _git_blob_sha(data: bytes) -> str:
    """Compute Git's blob object SHA-1 for *data*."""
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def _entry(path: str, data: bytes, mode: str = "100644") -> TreeEntry:
    """Build a GitHub tree entry for a committed file."""
    return TreeEntry(
        path=path, mode=mode, kind="blob", sha=_git_blob_sha(data), size=len(data)
    )


class _SpyStorage(LocalFileStorage):
    """Local content store that records prefix and existence probes by digest."""

    def __init__(self, root: Path) -> None:
        """Initialize the local store and empty probe logs."""
        super().__init__(root)
        self.prefix_reads: list[str] = []
        self.exists_checks: list[str] = []

    async def get_prefix(self, digest: str, max_bytes: int) -> bytes:
        """Record the read digest and delegate to `LocalFileStorage`."""
        self.prefix_reads.append(digest)
        return await super().get_prefix(digest, max_bytes)

    async def exists(self, digest: str) -> bool:
        """Record the checked digest and delegate to `LocalFileStorage`."""
        self.exists_checks.append(digest)
        return await super().exists(digest)


class _FakeGithub:
    """Minimal GitHub App fake serving one folder tree and its blob bytes."""

    def __init__(self, files: Mapping[str, bytes]) -> None:
        """Index *files* by path and by Git blob sha."""
        self._entries = [_entry(path, data) for path, data in sorted(files.items())]
        self._by_sha = {_git_blob_sha(data): data for data in files.values()}
        self.blob_reads: list[str] = []

    async def installation_token(
        self, installation_id: int, github_repo_id: int
    ) -> str:
        """Return a deterministic installation token."""
        return f"tok-{installation_id}-{github_repo_id}"

    async def can_read(self, token: str, full_name: str, github_user_id: int) -> bool:
        """Always allow the repository owner to read the fake repo."""
        return True

    async def tree(self, token: str, full_name: str, tree_sha: str) -> list[TreeEntry]:
        """Return the folder's tree listing."""
        return list(self._entries)

    async def blob(self, token: str, full_name: str, sha: str) -> AsyncIterator[bytes]:
        """Yield *sha*'s raw bytes in one chunk and record the read."""
        self.blob_reads.append(sha)
        yield self._by_sha[sha]


def _compile_pg(stmt: Any) -> tuple[str, dict[str, Any]]:
    """Compile a SQLAlchemy statement for PostgreSQL and return (sql, params)."""
    compiled = stmt.compile(dialect=postgresql.dialect())
    return str(compiled), dict(compiled.params)


def _bound_values(sql: str, params: Mapping[str, Any], column_pattern: str) -> set[str]:
    """Extract digest values bound to `<column_pattern> = ANY (%(p)s)` or `IN (...)`."""
    match = re.search(
        rf"{column_pattern}\s*=\s*any\s*\(\s*%\(([^)]+)\)s(?:::[^)]+)?\s*\)",
        sql,
        re.IGNORECASE,
    )
    if match:
        val = params.get(match.group(1))
        return set(val) if isinstance(val, (list, tuple, set)) else set()
    match = re.search(rf"{column_pattern}\s+in\s*\(([^)]+)\)", sql, re.IGNORECASE)
    if match:
        out: set[str] = set()
        for name in re.findall(r"%\(([^)]+)\)s", match.group(1)):
            val = params.get(name)
            if isinstance(val, str):
                out.add(val)
        return out
    return set()


def _bound_scalar(
    sql: str, params: Mapping[str, Any], column_pattern: str
) -> Any | None:
    """Extract a scalar value bound to `<column_pattern> = %(p)s`."""
    match = re.search(rf"{column_pattern}\s*=\s*%\(([^)]+)\)s", sql, re.IGNORECASE)
    return params.get(match.group(1)) if match else None


def _eval_union_branch(
    sql_raw: str,
    params: Mapping[str, Any],
    *,
    tasks: Sequence[_TaskRow],
    drafts: Sequence[_DraftRow],
    revisions: Sequence[_DraftRevisionRow],
) -> set[str]:
    """Evaluate one compiled UNION branch against in-memory task and draft fixtures."""
    sql = " ".join(sql_raw.lower().split())
    if "from draft_revisions join task_drafts" in sql:
        wanted = _bound_values(sql, params, r"draft_revisions\.manifest_digest")
        owner = _bound_scalar(sql, params, r"task_drafts\.contributor_id")
        draft_by_id = {d.draft_id: d for d in drafts}
        out: set[str] = set()
        for rev in revisions:
            draft = draft_by_id.get(rev.draft_id)
            if draft is None or rev.manifest_digest not in wanted:
                continue
            if owner is not None and draft.contributor_id != owner:
                continue
            out.add(rev.manifest_digest)
        return out
    if "join tasks as " in sql and "forked_from_digest = tasks.digest" in sql:
        wanted = _bound_values(sql, params, r"tasks\.archive_digest")
        alias_match = re.search(r"join tasks as ([a-z0-9_]+)", sql)
        alias = alias_match.group(1) if alias_match else "tasks_1"
        owner = _bound_scalar(sql, params, rf"{alias}\.contributor_id")
        forked_parents = {
            t.forked_from_digest
            for t in tasks
            if t.forked_from_digest is not None
            and (owner is None or t.contributor_id == owner)
        }
        return {
            t.archive_digest
            for t in tasks
            if t.digest in forked_parents
            and t.archive_digest is not None
            and t.archive_digest in wanted
        }
    if (
        "from tasks join task_drafts" in sql
        and "task_drafts.forked_from_digest = tasks.digest" in sql
    ):
        wanted = _bound_values(sql, params, r"tasks\.archive_digest")
        owner = _bound_scalar(sql, params, r"task_drafts\.contributor_id")
        forked_parents = {
            d.forked_from_digest
            for d in drafts
            if d.forked_from_digest is not None
            and (owner is None or d.contributor_id == owner)
        }
        return {
            t.archive_digest
            for t in tasks
            if t.digest in forked_parents
            and t.archive_digest is not None
            and t.archive_digest in wanted
        }
    if "from tasks" in sql and "tasks.archive_digest" in sql:
        wanted = _bound_values(sql, params, r"tasks\.archive_digest")
        owner = _bound_scalar(sql, params, r"tasks\.contributor_id")
        vis_values = {
            params.get(name)
            for name in re.findall(r"tasks\.visibility\s*=\s*%\(([^)]+)\)s", sql)
        }
        state_values = {
            params.get(name)
            for name in re.findall(r"tasks\.state\s*=\s*%\(([^)]+)\)s", sql)
        }
        allows_benchmark = (
            TaskVisibility.BENCHMARK in vis_values or "benchmark" in vis_values
        )
        allows_listed_accepted = (
            TaskVisibility.LISTED in vis_values or "listed" in vis_values
        ) and (ReviewState.ACCEPTED in state_values or "accepted" in state_values)
        share_user = _bound_scalar(sql, params, r"task_shares\.user_id")
        allows_shared = "from task_shares" in sql and share_user is not None
        has_access_filter = bool(
            owner is not None
            or allows_benchmark
            or allows_listed_accepted
            or allows_shared
        )
        out = set()
        for t in tasks:
            if t.archive_digest is None or t.archive_digest not in wanted:
                continue
            if not has_access_filter:
                out.add(t.archive_digest)
                continue
            is_own = owner is not None and t.contributor_id == owner
            is_benchmark = allows_benchmark and t.visibility is TaskVisibility.BENCHMARK
            is_listed = (
                allows_listed_accepted
                and t.visibility is TaskVisibility.LISTED
                and t.state is ReviewState.ACCEPTED
            )
            is_shared = (
                allows_shared
                and t.visibility
                in (
                    TaskVisibility.SHARED,
                    TaskVisibility.COLLABORATIVE,
                    TaskVisibility.RFQ_SUBMITTED,
                )
                and share_user in t.shared_with
            )
            if is_own or is_benchmark or is_listed or is_shared:
                out.add(t.archive_digest)
        return out
    return set()


class _FakeSession:
    """Mocked AsyncSession serving repo-import reads and evaluating ownership SQL."""

    def __init__(
        self,
        *,
        import_id: UUID,
        source_id: UUID,
        owner_id: str = OWNER,
        owner_role: Role = Role.CONTRIBUTOR,
        path: str = "evals/demo",
        tasks: Sequence[_TaskRow] = (),
        drafts: Sequence[_DraftRow] = (),
        revisions: Sequence[_DraftRevisionRow] = (),
        kept_rows: Sequence[Any] = (),
    ) -> None:
        """Bind fixtures for one repo-import folder read."""
        self._import_id = import_id
        self._source_id = source_id
        self._owner_role = owner_role
        self._path = path
        self._task_row = RepoImportTask(
            import_id=import_id, path=path, tree_sha="tree-sha", state="pending"
        )
        self._import_row = RepoImport(
            import_id=import_id,
            source_id=source_id,
            commit_sha="0" * 40,
            state="running",
            gate_evidence="gate.json",
            review_settings=None,
            allow_globs=[],
        )
        self._source_row = RepoSource(
            source_id=source_id,
            owner_id=owner_id,
            installation_id=7,
            github_repo_id=9,
            full_name="acme/evals",
            github_user_id=11,
        )
        self.tasks = list(tasks)
        self.drafts = list(drafts)
        self.revisions = list(revisions)
        self.kept_rows = list(kept_rows)
        self.compiled_queries: list[str] = []
        self.commits = 0

    async def get(self, model: Any, ident: Any, **kwargs: Any) -> Any:
        """Return the pending `RepoImportTask` row."""
        if model is RepoImportTask and ident == (self._import_id, self._path):
            return self._task_row
        return None

    async def get_one(self, model: Any, ident: Any, **kwargs: Any) -> Any:
        """Return the running `RepoImport` or `RepoSource` row."""
        if model is RepoImport and ident == self._import_id:
            return self._import_row
        if model is RepoSource and ident == self._source_id:
            return self._source_row
        raise LookupError((model, ident))

    async def scalar(self, stmt: Any) -> Any:
        """Serve the source owner's real role from `users.role`."""
        sql, _ = _compile_pg(stmt)
        if "from users" in sql.lower():
            return self._owner_role
        return None

    async def scalars(self, stmt: Any) -> list[Any]:
        """Evaluate ownership queries from compiled SQL and return mocked rows."""
        compiled_sql, compiled_params = _compile_pg(stmt)
        self.compiled_queries.append(compiled_sql)
        lowered = compiled_sql.lower()
        if "from repo_blob_objects" in lowered:
            return list(self.kept_rows)
        if "from content_scans" in lowered:
            return []
        if isinstance(stmt, sa.CompoundSelect):
            found: set[str] = set()
            for branch in stmt.selects:
                branch_sql, branch_params = _compile_pg(branch)
                found |= _eval_union_branch(
                    branch_sql,
                    branch_params,
                    tasks=self.tasks,
                    drafts=self.drafts,
                    revisions=self.revisions,
                )
            return sorted(found)
        return sorted(
            _eval_union_branch(
                compiled_sql,
                compiled_params,
                tasks=self.tasks,
                drafts=self.drafts,
                revisions=self.revisions,
            )
        )

    async def execute(self, stmt: Any) -> Any:
        """Accept verdict/blob upserts cleanly."""
        return _FakeResult()

    async def connection(self) -> Any:
        """Return a minimal connection double for Core verdict lookups."""
        return self

    async def commit(self) -> None:
        """Count transaction commits."""
        self.commits += 1


class _FakeResult:
    """Minimal Core result double returning no prior content-scan verdicts."""

    def tuples(self) -> list[tuple[Any, ...]]:
        """Return an empty tuple sequence."""
        return []


async def _stage_manifest(
    storage: LocalFileStorage, files: Mapping[str, bytes]
) -> tuple[str, bytes]:
    """Store *files* and their layer manifest in *storage*; return (digest, raw)."""
    entries: list[LayerEntry] = []
    for path, content in sorted(files.items()):
        stored = await storage.put_bytes(content)
        entries.append(LayerEntry(path, stored.digest, stored.size_bytes, mode=0o644))
    raw = encode_layer_manifest(entries)
    manifest = await storage.put_bytes(raw)
    return manifest.digest, raw


def _pointer_toml(manifest_digest: str, prefix: str = "") -> bytes:
    """Render a valid `*.cas.toml` pointer file."""
    lines = [f'manifest = "{manifest_digest}"']
    if prefix:
        lines.append(f'prefix = "{prefix}"')
    return ("\n".join(lines) + "\n").encode("utf-8")


@pytest.mark.asyncio
async def test_stranger_private_manifest_is_refused_before_copy_blobs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stranger's private task manifest is refused before `_copy_blobs` runs."""
    storage = _SpyStorage(tmp_path / "cas")
    secret_manifest, _ = await _stage_manifest(
        storage, {"data/secret.txt": b"stranger secret payload\n"}
    )
    session = _FakeSession(
        import_id=uuid4(),
        source_id=uuid4(),
        tasks=[
            _TaskRow(
                contributor_id=STRANGER,
                digest="sha256:" + "1" * 64,
                archive_digest=secret_manifest,
                visibility=TaskVisibility.PRIVATE,
            )
        ],
    )
    github = _FakeGithub(
        _task_files(tmp_path, {"inputs.cas.toml": _pointer_toml(secret_manifest)})
    )
    copy_called = False
    original_copy = repo_imports._copy_blobs

    async def spy_copy(*args: Any, **kwargs: Any) -> dict[str, StoredObject]:
        nonlocal copy_called
        copy_called = True
        return await original_copy(*args, **kwargs)

    monkeypatch.setattr(repo_imports, "_copy_blobs", spy_copy)

    with pytest.raises(
        TaskImportRefused,
        match=re.escape(
            f"inputs.cas.toml: {secret_manifest} is not in the content store"
        ),
    ):
        await read_folder(
            session,  # type: ignore[arg-type]
            storage,
            github,  # type: ignore[arg-type]
            session._import_id,
            session._path,
        )

    assert not copy_called
    assert secret_manifest not in storage.prefix_reads
    assert not storage.exists_checks


@pytest.mark.asyncio
async def test_self_staged_manifest_is_refused_before_copy_blobs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A committed fake layer-manifest JSON file cannot be named by a pointer."""
    storage = _SpyStorage(tmp_path / "cas")
    victim = await storage.put_bytes(b"victim private blob\n")
    fake_manifest_raw = encode_layer_manifest(
        [LayerEntry("leak.txt", victim.digest, victim.size_bytes, mode=0o644)]
    )
    fake_manifest_digest = f"sha256:{hashlib.sha256(fake_manifest_raw).hexdigest()}"
    session = _FakeSession(import_id=uuid4(), source_id=uuid4())
    github = _FakeGithub(
        _task_files(
            tmp_path,
            {
                "staged.json": fake_manifest_raw,
                "inputs.cas.toml": _pointer_toml(fake_manifest_digest),
            },
        )
    )
    copy_called = False
    original_copy = repo_imports._copy_blobs

    async def spy_copy(*args: Any, **kwargs: Any) -> dict[str, StoredObject]:
        nonlocal copy_called
        copy_called = True
        return await original_copy(*args, **kwargs)

    monkeypatch.setattr(repo_imports, "_copy_blobs", spy_copy)

    # First attempt: self-staged manifest not yet in CAS.
    with pytest.raises(
        TaskImportRefused,
        match=re.escape(
            f"inputs.cas.toml: {fake_manifest_digest} is not in the content store"
        ),
    ):
        await read_folder(
            session,  # type: ignore[arg-type]
            storage,
            github,  # type: ignore[arg-type]
            session._import_id,
            session._path,
        )
    assert not copy_called
    assert fake_manifest_digest not in storage.prefix_reads

    # Second attempt: even if prefetch already copied the fake manifest blob to CAS.
    await storage.put_bytes(fake_manifest_raw)
    with pytest.raises(
        TaskImportRefused,
        match=re.escape(
            f"inputs.cas.toml: {fake_manifest_digest} is not in the content store"
        ),
    ):
        await read_folder(
            session,  # type: ignore[arg-type]
            storage,
            github,  # type: ignore[arg-type]
            session._import_id,
            session._path,
        )
    assert not copy_called
    assert fake_manifest_digest not in storage.prefix_reads


@pytest.mark.asyncio
async def test_existence_oracle_matches_missing_manifest_refusal(
    tmp_path: Path,
) -> None:
    """An unowned existing manifest and a missing digest give the exact same refusal."""
    storage = _SpyStorage(tmp_path / "cas")
    stranger_manifest, _ = await _stage_manifest(
        storage, {"archive.tar.gz": b"not-a-real-tar"}
    )
    missing_digest = "sha256:" + "f" * 64
    tasks = [
        _TaskRow(
            contributor_id=STRANGER,
            digest="sha256:" + "2" * 64,
            archive_digest=stranger_manifest,
            visibility=TaskVisibility.PRIVATE,
        )
    ]

    async def run_for(digest: str) -> str:
        session = _FakeSession(import_id=uuid4(), source_id=uuid4(), tasks=tasks)
        github = _FakeGithub(
            _task_files(tmp_path, {"inputs.cas.toml": _pointer_toml(digest)})
        )
        with pytest.raises(TaskImportRefused) as exc_info:
            await read_folder(
                session,  # type: ignore[arg-type]
                storage,
                github,  # type: ignore[arg-type]
                session._import_id,
                session._path,
            )
        return str(exc_info.value)

    stranger_error = await run_for(stranger_manifest)
    missing_error = await run_for(missing_digest)

    assert (
        stranger_error
        == f"inputs.cas.toml: {stranger_manifest} is not in the content store"
    )
    assert (
        missing_error
        == f"inputs.cas.toml: {missing_digest} is not in the content store"
    )
    assert stranger_error.replace(stranger_manifest, "<D>") == missing_error.replace(
        missing_digest, "<D>"
    )
    assert stranger_manifest not in storage.prefix_reads
    assert missing_digest not in storage.prefix_reads
    assert not storage.exists_checks


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "own_task",
        "own_draft",
        "own_fork",
        "fork_parent_from_task",
        "fork_parent_from_draft",
        "public_benchmark_task",
        "public_listed_accepted_task",
        "shared_task_with_grant",
    ],
)
async def test_allowed_manifests_import(tmp_path: Path, case: str) -> None:
    """Own task, own draft, own fork, fork parent, and public manifests import."""
    storage = _SpyStorage(tmp_path / "cas")
    manifest, _ = await _stage_manifest(storage, {"payload.txt": b"hello world\n"})
    parent_digest = "sha256:" + "a" * 64
    tasks: list[_TaskRow] = []
    drafts: list[_DraftRow] = []
    revisions: list[_DraftRevisionRow] = []

    if case == "own_task":
        tasks.append(
            _TaskRow(
                contributor_id=OWNER,
                digest="sha256:" + "b" * 64,
                archive_digest=manifest,
                visibility=TaskVisibility.PRIVATE,
            )
        )
    elif case == "own_draft":
        draft_id = uuid4()
        drafts.append(_DraftRow(draft_id=draft_id, contributor_id=OWNER))
        revisions.append(_DraftRevisionRow(draft_id=draft_id, manifest_digest=manifest))
    elif case == "own_fork":
        tasks.append(
            _TaskRow(
                contributor_id=OWNER,
                digest="sha256:" + "c" * 64,
                archive_digest=manifest,
                visibility=TaskVisibility.PRIVATE,
                forked_from_digest=parent_digest,
            )
        )
    elif case == "fork_parent_from_task":
        tasks.extend(
            [
                _TaskRow(
                    contributor_id=STRANGER,
                    digest=parent_digest,
                    archive_digest=manifest,
                    visibility=TaskVisibility.PRIVATE,
                ),
                _TaskRow(
                    contributor_id=OWNER,
                    digest="sha256:" + "d" * 64,
                    archive_digest="sha256:" + "e" * 64,
                    visibility=TaskVisibility.PRIVATE,
                    forked_from_digest=parent_digest,
                ),
            ]
        )
    elif case == "fork_parent_from_draft":
        draft_id = uuid4()
        tasks.append(
            _TaskRow(
                contributor_id=STRANGER,
                digest=parent_digest,
                archive_digest=manifest,
                visibility=TaskVisibility.PRIVATE,
            )
        )
        drafts.append(
            _DraftRow(
                draft_id=draft_id,
                contributor_id=OWNER,
                forked_from_digest=parent_digest,
            )
        )
    elif case == "public_benchmark_task":
        tasks.append(
            _TaskRow(
                contributor_id=STRANGER,
                digest="sha256:" + "3" * 64,
                archive_digest=manifest,
                visibility=TaskVisibility.BENCHMARK,
            )
        )
    elif case == "public_listed_accepted_task":
        tasks.append(
            _TaskRow(
                contributor_id=STRANGER,
                digest="sha256:" + "4" * 64,
                archive_digest=manifest,
                visibility=TaskVisibility.LISTED,
                state=ReviewState.ACCEPTED,
            )
        )
    elif case == "shared_task_with_grant":
        tasks.append(
            _TaskRow(
                contributor_id=STRANGER,
                digest="sha256:" + "5" * 64,
                archive_digest=manifest,
                visibility=TaskVisibility.SHARED,
                shared_with=frozenset({OWNER}),
            )
        )

    session = _FakeSession(
        import_id=uuid4(),
        source_id=uuid4(),
        tasks=tasks,
        drafts=drafts,
        revisions=revisions,
    )
    github = _FakeGithub(
        _task_files(tmp_path, {"inputs.cas.toml": _pointer_toml(manifest)})
    )

    result = await read_folder(
        session,  # type: ignore[arg-type]
        storage,
        github,  # type: ignore[arg-type]
        session._import_id,
        session._path,
    )

    assert result is not None
    _, read = result
    assert read.prepared.stored.digest.startswith("sha256:")
    assert manifest in storage.prefix_reads


@pytest.mark.asyncio
async def test_prefetch_scan_pointed_skips_unowned_manifest_without_reading_storage(
    tmp_path: Path,
) -> None:
    """`_scan_pointed` enforces ownership and never reads unowned manifests."""
    storage = _SpyStorage(tmp_path / "cas")
    stranger_manifest, _ = await _stage_manifest(
        storage, {"secret.txt": b"stranger secret\n"}
    )
    pointer_raw = _pointer_toml(stranger_manifest)
    stored_pointer = await storage.put_bytes(pointer_raw)
    pointer_entry = _entry("inputs.cas.toml", pointer_raw)
    session = _FakeSession(
        import_id=uuid4(),
        source_id=uuid4(),
        tasks=[
            _TaskRow(
                contributor_id=STRANGER,
                digest="sha256:" + "5" * 64,
                archive_digest=stranger_manifest,
                visibility=TaskVisibility.PRIVATE,
            )
        ],
    )

    await _scan_pointed(
        session,  # type: ignore[arg-type]
        storage,
        OWNER,
        Role.CONTRIBUTOR,
        {
            "evals/demo-a": (pointer_entry,),
            "evals/demo-b": (pointer_entry,),
        },
        {pointer_entry.sha: stored_pointer},
        "ge-sk-",
    )

    assert stranger_manifest not in storage.prefix_reads
    assert len(session.compiled_queries) == 1
    # Each folder reads its kept pointer once, never a second time inside `_pointed`.
    assert storage.prefix_reads.count(stored_pointer.digest) == 2


def test_allowed_pointer_manifests_sql_covers_visible_drafts_and_fork_parents() -> None:
    """The ownership SQL unites visible tasks, own drafts, and fork parents."""
    stmt = repo_import_pointers.allowed_pointer_manifests_query(
        OWNER, Role.CONTRIBUTOR, {"sha256:" + "a" * 64}
    )
    sql, params = _compile_pg(stmt)
    lowered = sql.lower()
    assert "= any (" in lowered
    assert "from task_shares" in lowered
    assert "from draft_revisions join task_drafts" in lowered
    assert "forked_from_digest = tasks.digest" in lowered
    assert "task_drafts.forked_from_digest = tasks.digest" in lowered
    assert OWNER in params.values()
    assert TaskVisibility.BENCHMARK in params.values()
    assert TaskVisibility.LISTED in params.values()
    assert ReviewState.ACCEPTED in params.values()


def test_allowed_pointer_manifests_query_binds_large_digest_set_as_array() -> None:
    """9,000 distinct digests bind via `ANY` without asyncpg parameter overflow."""
    digests = {f"sha256:{i:064x}" for i in range(9_000)}
    stmt = repo_import_pointers.allowed_pointer_manifests_query(
        OWNER, Role.CONTRIBUTOR, digests
    )
    sql, params = _compile_pg(stmt)
    assert "= any (" in sql.lower()
    assert len(params) < 20


@pytest.mark.asyncio
@pytest.mark.parametrize("role", [Role.ADMIN, Role.DEV])
async def test_admin_owned_source_imports_unindexed_staged_manifest(
    tmp_path: Path, role: Role
) -> None:
    """An admin-owned source may point at an unindexed raw-staged manifest."""
    storage = _SpyStorage(tmp_path / "cas")
    staged_manifest, _ = await _stage_manifest(
        storage, {"snapshot/catalog.sqlite": b"eval snapshot\n"}
    )
    session = _FakeSession(
        import_id=uuid4(),
        source_id=uuid4(),
        owner_role=role,
    )
    github = _FakeGithub(
        _task_files(tmp_path, {"snapshot.cas.toml": _pointer_toml(staged_manifest)})
    )

    result = await read_folder(
        session,  # type: ignore[arg-type]
        storage,
        github,  # type: ignore[arg-type]
        session._import_id,
        session._path,
    )

    assert result is not None
    assert staged_manifest in storage.prefix_reads


@pytest.mark.asyncio
async def test_contributor_owned_source_refuses_unindexed_staged_manifest(
    tmp_path: Path,
) -> None:
    """A contributor-owned source pointing at an unindexed manifest is refused."""
    storage = _SpyStorage(tmp_path / "cas")
    staged_manifest, _ = await _stage_manifest(
        storage, {"snapshot/catalog.sqlite": b"eval snapshot\n"}
    )
    session = _FakeSession(
        import_id=uuid4(),
        source_id=uuid4(),
        owner_role=Role.CONTRIBUTOR,
    )
    github = _FakeGithub(
        _task_files(tmp_path, {"snapshot.cas.toml": _pointer_toml(staged_manifest)})
    )

    with pytest.raises(
        TaskImportRefused,
        match=re.escape(
            f"snapshot.cas.toml: {staged_manifest} is not in the content store"
        ),
    ):
        await read_folder(
            session,  # type: ignore[arg-type]
            storage,
            github,  # type: ignore[arg-type]
            session._import_id,
            session._path,
        )

    assert staged_manifest not in storage.prefix_reads


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "stranger_draft",
        "unaccepted_listed_task",
        "unforked_sibling_version",
        "unshared_shared_task",
    ],
)
async def test_other_unowned_private_manifests_are_refused(
    tmp_path: Path, case: str
) -> None:
    """Stranger drafts, unaccepted listed tasks, and unforked siblings are refused."""
    storage = _SpyStorage(tmp_path / "cas")
    target_manifest, _ = await _stage_manifest(storage, {"secret.txt": b"private\n"})
    tasks: list[_TaskRow] = []
    drafts: list[_DraftRow] = []
    revisions: list[_DraftRevisionRow] = []

    if case == "stranger_draft":
        draft_id = uuid4()
        drafts.append(_DraftRow(draft_id=draft_id, contributor_id=STRANGER))
        revisions.append(
            _DraftRevisionRow(draft_id=draft_id, manifest_digest=target_manifest)
        )
    elif case == "unaccepted_listed_task":
        tasks.append(
            _TaskRow(
                contributor_id=STRANGER,
                digest="sha256:" + "6" * 64,
                archive_digest=target_manifest,
                visibility=TaskVisibility.LISTED,
                state=ReviewState.DRAFT,
            )
        )
    elif case == "unforked_sibling_version":
        v1_digest = "sha256:" + "7" * 64
        tasks.extend(
            [
                _TaskRow(
                    contributor_id=STRANGER,
                    digest=v1_digest,
                    archive_digest="sha256:" + "8" * 64,
                    visibility=TaskVisibility.PRIVATE,
                ),
                _TaskRow(
                    contributor_id=STRANGER,
                    digest="sha256:" + "9" * 64,
                    archive_digest=target_manifest,
                    visibility=TaskVisibility.PRIVATE,
                ),
                _TaskRow(
                    contributor_id=OWNER,
                    digest="sha256:" + "0" * 64,
                    archive_digest="sha256:" + "1" * 64,
                    visibility=TaskVisibility.PRIVATE,
                    forked_from_digest=v1_digest,
                ),
            ]
        )
    elif case == "unshared_shared_task":
        tasks.append(
            _TaskRow(
                contributor_id=STRANGER,
                digest="sha256:" + "a" * 64,
                archive_digest=target_manifest,
                visibility=TaskVisibility.SHARED,
                shared_with=frozenset({"someone-else"}),
            )
        )

    session = _FakeSession(
        import_id=uuid4(),
        source_id=uuid4(),
        tasks=tasks,
        drafts=drafts,
        revisions=revisions,
    )
    github = _FakeGithub(
        _task_files(tmp_path, {"inputs.cas.toml": _pointer_toml(target_manifest)})
    )

    with pytest.raises(
        TaskImportRefused,
        match=re.escape(
            f"inputs.cas.toml: {target_manifest} is not in the content store"
        ),
    ):
        await read_folder(
            session,  # type: ignore[arg-type]
            storage,
            github,  # type: ignore[arg-type]
            session._import_id,
            session._path,
        )

    assert target_manifest not in storage.prefix_reads


@pytest.mark.asyncio
async def test_oversized_streamed_pointer_uses_max_manifest_bytes_before_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A streamed pointer exceeding `MAX_MANIFEST_BYTES` fails before `_copy_blobs`."""
    storage = _SpyStorage(tmp_path / "cas")
    oversized = b"x" * (repo_imports.MAX_MANIFEST_BYTES + 1)
    files = _task_files(tmp_path, {"inputs.cas.toml": b'manifest = "sha256:0"\n'})
    github = _FakeGithub(files)
    pointer_sha = _git_blob_sha(files["inputs.cas.toml"])
    github._by_sha[pointer_sha] = oversized
    session = _FakeSession(import_id=uuid4(), source_id=uuid4())
    copy_called = False

    async def spy_copy(*args: Any, **kwargs: Any) -> dict[str, StoredObject]:
        nonlocal copy_called
        copy_called = True
        return {}

    monkeypatch.setattr(repo_imports, "_copy_blobs", spy_copy)

    with pytest.raises(
        TaskImportRefused,
        match=re.escape(
            f"inputs.cas.toml is over {repo_imports.MAX_MANIFEST_BYTES} bytes"
        ),
    ):
        await read_folder(
            session,  # type: ignore[arg-type]
            storage,
            github,  # type: ignore[arg-type]
            session._import_id,
            session._path,
        )

    assert not copy_called
