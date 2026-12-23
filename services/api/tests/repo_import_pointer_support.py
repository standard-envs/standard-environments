"""Shared fakes and SQL evaluator for repo-import `*.cas.toml` pointer tests."""

from __future__ import annotations

import hashlib
import re
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import RepoImport, RepoImportTask, RepoSource
from ge_api.testing import write_bundle
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.github_app import TreeEntry
from ge_core.layer_manifest import LayerEntry, encode_layer_manifest
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Role

OWNER = "user-owner"
STRANGER = "user-stranger"


def task_files(root: Path, extra: Mapping[str, bytes]) -> dict[str, bytes]:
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
class TaskRow:
    """In-memory task row matching `tasks` columns used by pointer checks."""

    contributor_id: str
    digest: str
    archive_digest: str | None
    visibility: TaskVisibility = TaskVisibility.PRIVATE
    state: ReviewState = ReviewState.DRAFT
    forked_from_digest: str | None = None
    shared_with: frozenset[str] = frozenset()
    in_public_benchmark: bool = False
    shared_benchmark_users: frozenset[str] = frozenset()


@dataclass(frozen=True)
class DraftRow:
    """In-memory draft row matching `task_drafts` columns used by pointer checks."""

    draft_id: UUID
    contributor_id: str
    forked_from_digest: str | None = None


@dataclass(frozen=True)
class DraftRevisionRow:
    """In-memory draft revision row matching `draft_revisions` columns."""

    draft_id: UUID
    manifest_digest: str


def git_blob_sha(data: bytes) -> str:
    """Compute Git's blob object SHA-1 for *data*."""
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def tree_entry(path: str, data: bytes, mode: str = "100644") -> TreeEntry:
    """Build a GitHub tree entry for a committed file."""
    return TreeEntry(
        path=path, mode=mode, kind="blob", sha=git_blob_sha(data), size=len(data)
    )


class SpyStorage(LocalFileStorage):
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


class FakeGithub:
    """Minimal GitHub App fake serving one folder tree and its blob bytes."""

    def __init__(self, files: Mapping[str, bytes]) -> None:
        """Index *files* by path and by Git blob sha."""
        self._entries = [tree_entry(path, data) for path, data in sorted(files.items())]
        self._by_sha = {git_blob_sha(data): data for data in files.values()}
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


def compile_pg(stmt: Any) -> tuple[str, dict[str, Any]]:
    """Compile a SQLAlchemy statement for PostgreSQL and return (sql, params)."""
    compiled = stmt.compile(dialect=postgresql.dialect())
    return str(compiled), dict(compiled.params)


def _bound_values(sql: str, params: Mapping[str, Any], column_pattern: str) -> set[str]:
    """Extract digests bound to `<column_pattern> = ANY (%(p)s)` or `IN (...)`."""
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
    tasks: Sequence[TaskRow],
    drafts: Sequence[DraftRow],
    revisions: Sequence[DraftRevisionRow],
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
        bench_vis = _bound_scalar(sql, params, r"custom_benchmarks\.visibility")
        allows_benchmark = (
            TaskVisibility.BENCHMARK in vis_values or "benchmark" in vis_values
        )
        allows_listed_accepted = (
            TaskVisibility.LISTED in vis_values or "listed" in vis_values
        ) and (ReviewState.ACCEPTED in state_values or "accepted" in state_values)
        share_user = _bound_scalar(sql, params, r"task_shares\.user_id")
        allows_shared = "from task_shares" in sql and share_user is not None
        allows_public_member = (
            "from custom_benchmark_tasks join custom_benchmarks" in sql
            and bench_vis == "public"
        )
        bench_share_user = _bound_scalar(
            sql, params, r"custom_benchmark_shares\.user_id"
        )
        allows_bench_share = (
            "from custom_benchmark_shares" in sql and bench_share_user is not None
        )
        has_fail_open = bool(
            re.search(r"\b(?:or\s+true|true\s+or|where\s+true)\b", sql)
        )
        has_access_filter = not has_fail_open and bool(
            owner is not None
            or allows_benchmark
            or allows_listed_accepted
            or allows_shared
            or allows_public_member
            or allows_bench_share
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
            is_public_member = allows_public_member and t.in_public_benchmark
            is_bench_share = (
                allows_bench_share and bench_share_user in t.shared_benchmark_users
            )
            if (
                is_own
                or is_benchmark
                or is_listed
                or is_shared
                or is_public_member
                or is_bench_share
            ):
                out.add(t.archive_digest)
        return out
    return set()


class FakeSession:
    """Mocked AsyncSession serving repo-import reads and evaluating ownership SQL."""

    def __init__(
        self,
        *,
        import_id: UUID,
        source_id: UUID,
        owner_id: str = OWNER,
        owner_role: Role = Role.CONTRIBUTOR,
        path: str = "evals/demo",
        tasks: Sequence[TaskRow] = (),
        drafts: Sequence[DraftRow] = (),
        revisions: Sequence[DraftRevisionRow] = (),
        kept_rows: Sequence[Any] = (),
        package: Mapping[str, str] | None = None,
    ) -> None:
        """Bind fixtures for one repo-import folder read."""
        self.import_id = import_id
        self._source_id = source_id
        self._owner_role = owner_role
        self.path = path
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
        self._package = package
        self.compiled_queries: list[str] = []
        self.scalar_queries: list[str] = []
        self.commits = 0

    async def get(self, model: Any, ident: Any, **kwargs: Any) -> Any:
        """Return the pending `RepoImportTask` row."""
        if model is RepoImportTask and ident == (self.import_id, self.path):
            return self._task_row
        return None

    async def get_one(self, model: Any, ident: Any, **kwargs: Any) -> Any:
        """Return the running `RepoImport` or `RepoSource` row."""
        if model is RepoImport and ident == self.import_id:
            return self._import_row
        if model is RepoSource and ident == self._source_id:
            return self._source_row
        raise LookupError((model, ident))

    async def scalar(self, stmt: Any) -> Any:
        """Serve the owner's role from `users.role` and the pinned package mapping."""
        sql, _ = compile_pg(stmt)
        self.scalar_queries.append(sql)
        if "from users" in sql.lower():
            return self._owner_role
        if "from repo_import_trees" in sql.lower():
            return self._package
        return None

    async def scalars(self, stmt: Any) -> list[Any]:
        """Evaluate ownership queries from compiled SQL and return mocked rows."""
        compiled_sql, compiled_params = compile_pg(stmt)
        self.compiled_queries.append(compiled_sql)
        lowered = compiled_sql.lower()
        if "from repo_blob_objects" in lowered:
            return list(self.kept_rows)
        if "from content_scans" in lowered:
            return []
        if isinstance(stmt, sa.CompoundSelect):
            found: set[str] = set()
            for branch in stmt.selects:
                branch_sql, branch_params = compile_pg(branch)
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


async def stage_manifest(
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


def pointer_toml(manifest_digest: str, prefix: str = "") -> bytes:
    """Render a valid `*.cas.toml` pointer file."""
    lines = [f'manifest = "{manifest_digest}"']
    if prefix:
        lines.append(f'prefix = "{prefix}"')
    return ("\n".join(lines) + "\n").encode("utf-8")
