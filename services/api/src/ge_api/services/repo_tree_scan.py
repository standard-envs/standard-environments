"""Read detector inputs from an owner's connected repository at a pinned commit."""

from __future__ import annotations

import codecs
import re
import tarfile
import threading
import unicodedata
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import partial
from pathlib import PurePosixPath, PureWindowsPath
from typing import IO, Protocol
from uuid import UUID

import anyio
import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.services.bundle_stream import unsafe_path
from ge_api.services.harness_workers import source_operation, source_stream
from ge_api.services.repo_sources import authorize_source_access, load_own_repo_source
from ge_cli_core.harness_package import (
    MAX_COMPONENT_BYTES,
    MAX_PATH_BYTES,
    SourceArchiveBudget,
    SourceBudgetExceeded,
    is_exact_commit,
    source_archive,
)
from ge_cli_core.secret_scan import (
    DEFAULT_KEY_PREFIX,
    LeakScan,
    platform_key,
    secret_name,
)
from ge_core.bundle import MAX_TREE_ENTRIES
from ge_core.github_app import GithubApp, GithubFileMissing, OneCallApp
from ge_core.ports.identity import Principal

# Match the input patterns in trace-to-skill eval_planner/detectors.py.
_CODE_EXTENSIONS = {".py", ".ts", ".tsx", ".js", ".mjs", ".cjs", ".go", ".sh"}
_MANIFEST_NAMES = {
    "se.toml",
    ".mcp.json",
    "mcp.json",
    "claude_desktop_config.json",
    "pyproject.toml",
    "package.json",
    "mise.toml",
    "plugin.json",
}
_SKIP_DIRS = {
    ".git",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "dist",
    "build",
    "target",
    ".next",
    ".artifacts",
    ".t3",
    "vendor",
}
_NOISE_DIRS = {
    "docs",
    "tests",
    "test",
    "__tests__",
    "fixtures",
    "evals",
    "jobs",
    "examples",
}
_WORKFLOWS = PurePosixPath(".github/workflows")
_HIDDEN_DIRS = {_WORKFLOWS.parent.name, ".claude-plugin", ".devcontainer"}
_ENV_TEMPLATES = {".env.example", ".env.sample", ".env.template"}
_LOCKFILES = {"package-lock.json", "npm-shrinkwrap.json", "pnpm-lock.yaml", "go.sum"}
_COMPOSE = re.compile(r"(?:docker-)?compose(?:\.[a-z0-9_-]+)?\.ya?ml", re.IGNORECASE)
_REGULAR_TYPES = {tarfile.REGTYPE, tarfile.AREGTYPE}
_PLATFORM_KEY = platform_key(DEFAULT_KEY_PREFIX)


@dataclass(frozen=True, slots=True)
class ExtractedRepoTree:
    """Text keyed by detector paths, with omission warnings."""

    files: dict[str, str] = field(repr=False)
    warnings: tuple[str, ...]
    truncated: bool


@dataclass(frozen=True, slots=True)
class ScannedRepoTree:
    """An extracted tree and its authorized repository, folder and pinned revision."""

    source_id: UUID
    full_name: str
    commit_sha: str
    folder: str | None
    files: dict[str, str] = field(repr=False)
    warnings: tuple[str, ...]
    truncated: bool


class RepoTreeCommitMismatch(RuntimeError):
    """The selected branch no longer points at the caller's expected commit."""


@dataclass(slots=True)
class _ArchivePath:
    """The original spelling and type of a member or implied parent directory."""

    name: str
    directory: bool
    explicit: bool


def _path_parts(path: str) -> list[str]:
    """Validate a relative UTF-8 path using the existing source package limits."""
    parts = path.split("/")
    if unsafe_path(path) or any(PureWindowsPath(part).drive for part in parts):
        raise ValueError("Unsafe path in repository scan")
    try:
        too_long = len(path.encode()) > MAX_PATH_BYTES or any(
            len(part.encode()) > MAX_COMPONENT_BYTES for part in parts
        )
    except UnicodeEncodeError:
        raise ValueError("Repository scan path is not UTF-8") from None
    if too_long:
        raise ValueError("Repository scan path exceeds source package limits")
    return parts


def _record_path(paths: dict[str, _ArchivePath], name: str, directory: bool) -> None:
    """Check member and ancestor names against paths already seen."""
    explicit = True
    while name:
        key = unicodedata.normalize("NFC", name).casefold()
        if (known := paths.get(key)) is not None:
            if (
                known.name != name
                or not (directory and known.directory)
                or (explicit and known.explicit)
            ):
                raise ValueError("Repository archive paths collide")
            known.explicit |= explicit
            return
        if len(paths) >= MAX_TREE_ENTRIES:
            raise SourceBudgetExceeded(
                "Repository archive exceeds the tree entry limit"
            )
        paths[key] = _ArchivePath(name, directory, explicit)
        name = name.rpartition("/")[0]
        directory, explicit = True, False


def _excluded(parts: list[str]) -> bool:
    """Whether a repository path names metadata, dependencies or a secret."""
    *folders, name = (part.lower() for part in parts)
    return (
        any(
            part in _SKIP_DIRS or part.startswith(".env.") or secret_name(part)
            for part in folders
        )
        or (
            name not in _ENV_TEMPLATES
            and (name.startswith(".env.") or secret_name(name))
        )
        or name in _LOCKFILES
        or name.endswith((".lock", ".db"))
        or ".sqlite" in name
    )


def _detector_root(scope: list[str]) -> int:
    """Strip the selected folder except for the prefix GitHub Actions requires."""
    for prefix in (_WORKFLOWS.parts, _WORKFLOWS.parent.parts):
        if tuple(scope[-len(prefix) :]) == prefix:
            return len(scope) - len(prefix)
    return len(scope)


def _detector_input(path: PurePosixPath) -> bool:
    """Select Compose, workflows, manifests and code below the scan folder."""
    name, suffix = path.name.lower(), path.suffix.lower()
    folders = set(path.parts[:-1])
    if any(part.startswith(".") and part not in _HIDDEN_DIRS for part in folders):
        return False
    if (
        _COMPOSE.fullmatch(name)
        or name == "dockerfile"
        or name.startswith("dockerfile.")
        or name.endswith(".dockerfile")
        or (path.parent == _WORKFLOWS and suffix in {".yaml", ".yml"})
    ):
        return True
    if folders & _NOISE_DIRS:
        return False
    return (
        name in _MANIFEST_NAMES
        or name in _ENV_TEMPLATES
        or suffix in _CODE_EXTENSIONS
        or (
            suffix == ".sql"
            and bool(folders & {"sync", "schema", "docker-sandbox-environments"})
        )
        or (
            not suffix
            and not name.startswith(".")
            and bool(folders & {"bin", "scripts", "docker-sandbox-environments"})
        )
    )


class RepoTreeTooLarge(ValueError):
    """An eligible file exceeds the caller's remaining file or character budget."""


def _read_text(
    tar: tarfile.TarFile,
    member: tarfile.TarInfo,
    path: str,
    remaining: int | None,
    omitted: Counter[str],
) -> str | None:
    """Keep text within budget while checking the whole member for omissions."""
    handle = tar.extractfile(member)
    if handle is None:
        raise ValueError("Repository archive member has no contents")
    scan = LeakScan(path.lower(), _PLATFORM_KEY)
    decoder = codecs.getincrementaldecoder("utf-8")()
    pieces: list[str] = []
    with handle:
        while True:
            chunk = handle.read(1 << 16)
            try:
                text = decoder.decode(chunk, final=not chunk)
            except UnicodeDecodeError:
                omitted["encoding"] += 1
                return None
            if not chunk:
                break
            if "\x00" in text:
                omitted["encoding"] += 1
                return None
            scan.feed(chunk)
            if remaining is not None:
                remaining -= len(text)
                if remaining < 0:
                    # A later credential or binary byte can still exclude this file.
                    pieces.clear()
                    continue
            pieces.append(text)
    name = LeakScan("", _PLATFORM_KEY)
    name.feed(path.encode())
    if scan.close() or name.close():
        omitted["credentials"] += 1
        return None
    if remaining is not None and remaining < 0:
        raise RepoTreeTooLarge
    return "".join(pieces)


@dataclass(slots=True)
class _Folder:
    """Accumulate detector inputs and omissions for one selected folder."""

    start: int
    files: dict[str, str] = field(default_factory=dict, repr=False)
    omitted: Counter[str] = field(default_factory=Counter)

    def result(self) -> ExtractedRepoTree:
        """Report omissions without naming files or exposing their contents."""
        descriptions = {
            "nonregular": "non-regular archive entries",
            "encoding": "matching files that are not UTF-8 text",
            "credentials": "matching files with detected credentials",
        }
        warnings = tuple(
            f"Skipped {description} ({self.omitted[kind]})."
            for kind, description in descriptions.items()
            if self.omitted[kind]
        )
        return ExtractedRepoTree(self.files, warnings, False)


def _select_folders(folders: list[str | None]) -> dict[tuple[str, ...], _Folder]:
    """Validate each scope once and reserve one result per folder in request order."""
    selected: dict[tuple[str, ...], _Folder] = {}
    for folder in folders:
        parts = _path_parts(folder) if folder else []
        scope = tuple(parts)
        if scope in selected:
            raise ValueError("Duplicate repository folder")
        selected[scope] = _Folder(_detector_root(parts))
    return selected


def extract_repo_tree(
    data: bytes | IO[bytes],
    *,
    budget: SourceArchiveBudget | None = None,
    folder: str | None = None,
    max_files: int | None = None,
    max_chars: int | None = None,
) -> ExtractedRepoTree:
    """Validate a GitHub tarball and keep eligible text below the optional folder."""
    return _extract_repo_trees(
        data,
        selected=_select_folders([folder]),
        budget=budget,
        max_files=max_files,
        max_chars=max_chars,
    )[0]


def _extract_repo_trees(
    data: bytes | IO[bytes],
    *,
    selected: dict[tuple[str, ...], _Folder],
    budget: SourceArchiveBudget | None,
    max_files: int | None,
    max_chars: int | None,
) -> list[ExtractedRepoTree]:
    """Read each member once and charge every selected copy of its path and text."""
    depths = {len(scope) for scope in selected}
    root: str | None = None
    paths: dict[str, _ArchivePath] = {}
    with source_archive(data, budget=budget) as tar:
        for member in tar:
            prefix, *parts = _path_parts(member.name)
            if (root is not None and prefix != root) or (
                not parts and not member.isdir()
            ):
                raise ValueError("Repository archive must have one directory root")
            root = prefix
            _record_path(paths, member.name, member.isdir())
            if member.size < 0:
                raise ValueError("Repository archive has a negative member size")
            if member.isdir():
                continue
            matches: list[tuple[_Folder, str]] = []
            for depth in depths:
                if depth >= len(parts):
                    continue
                target = selected.get(tuple(parts[:depth]))
                if target is None:
                    continue
                path = PurePosixPath(*parts[target.start :])
                if _detector_input(path):
                    matches.append((target, path.as_posix()))
            if not matches or _excluded(parts):
                continue
            if member.type not in _REGULAR_TYPES:
                for target, _ in matches:
                    target.omitted["nonregular"] += 1
                continue
            path_chars = sum(len(key) for _, key in matches)
            remaining = (
                None if max_chars is None else (max_chars - path_chars) // len(matches)
            )
            if max_files is not None and len(matches) > max_files:
                remaining = -1
            omitted: Counter[str] = Counter()
            text = _read_text(tar, member, "/".join(parts), remaining, omitted)
            if text is None:
                for target, _ in matches:
                    target.omitted.update(omitted)
                continue
            for target, key in matches:
                target.files[key] = text
            if max_files is not None:
                max_files -= len(matches)
            if max_chars is not None:
                max_chars -= path_chars + len(text) * len(matches)
    if root is None:
        raise ValueError("Repository archive must have one directory root")
    return [target.result() for target in selected.values()]


# STA-2089, 2027-01-01: three local scans retained trees through simulated delivery,
# even for one owner. Reserve room for a second owner without a third reader.
_SCAN_SLOTS = 2
_SCANNING: set[str] = set()
_SCAN_LOCK = threading.Lock()


class RepoScanBusy(RuntimeError):
    """The owner or the API process is already using its scan capacity."""


@contextmanager
def repo_scans(
    session: AsyncSession, principal: Principal, github: GithubApp
) -> Iterator[RepoScanner]:
    """Share a scan slot and an expansion budget across sequential source reads."""
    owner = principal.user_id
    with _SCAN_LOCK:
        if owner in _SCANNING or len(_SCANNING) >= _SCAN_SLOTS:
            raise RepoScanBusy
        _SCANNING.add(owner)
    try:
        yield partial(
            _scan_repo_trees, session, principal, github, SourceArchiveBudget()
        )
    finally:
        with _SCAN_LOCK:
            _SCANNING.remove(owner)


class RepoScanner(Protocol):
    """Read selected folders at one branch tip for the owner bound by repo_scans."""

    async def __call__(
        self,
        source_id: UUID,
        *,
        folders: list[str | None],
        ref: str | None = None,
        expected_commit: str | None = None,
        max_files: int | None = None,
        max_chars: int | None = None,
    ) -> list[ScannedRepoTree]:
        """Authorize the owner and scan the selected branch tip."""
        ...


async def scan_repo_tree(
    session: AsyncSession,
    principal: Principal,
    github: GithubApp,
    source_id: UUID,
    *,
    folder: str | None = None,
    ref: str | None = None,
    expected_commit: str | None = None,
) -> ScannedRepoTree:
    """Authorize the owner and scan one GitHub archive at the selected branch tip."""
    with repo_scans(session, principal, github) as scanner:
        (tree,) = await scanner(
            source_id, folders=[folder], ref=ref, expected_commit=expected_commit
        )
        return tree


async def _scan_repo_trees(
    session: AsyncSession,
    principal: Principal,
    github: GithubApp,
    budget: SourceArchiveBudget,
    source_id: UUID,
    *,
    folders: list[str | None],
    ref: str | None = None,
    expected_commit: str | None = None,
    max_files: int | None = None,
    max_chars: int | None = None,
) -> list[ScannedRepoTree]:
    """Resolve and read one branch tip while the caller holds a scan slot."""
    selected = _select_folders(folders)
    if ref is not None:
        _path_parts(ref)
    source = await load_own_repo_source(session, principal, source_id)
    await session.commit()
    app = OneCallApp(github, "a repository tree scan")
    try:
        token, repo = await authorize_source_access(source, app)
        branch = repo.default_branch if ref is None else ref
        revision = await app.branch_head(token, repo.full_name, branch)
        if revision is None:
            raise GithubFileMissing("The selected repository branch has no commit")
        if not is_exact_commit(revision):
            raise ValueError("GitHub returned an invalid repository branch commit")
        if expected_commit is not None and revision != expected_commit:
            raise RepoTreeCommitMismatch(f"Repository branch moved to {revision}")
        trees = await source_stream(
            partial(
                _extract_repo_trees,
                budget=budget,
                selected=selected,
                max_files=max_files,
                max_chars=max_chars,
            ),
            app.archive(token, repo.full_name, revision),
        )
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == httpx.codes.NOT_FOUND:
            raise GithubFileMissing("Repository or archive not found") from None
        raise
    finally:
        with anyio.CancelScope(shield=True):
            await source_operation(app.end())
    return [
        ScannedRepoTree(
            source_id,
            repo.full_name,
            revision,
            folder or None,
            tree.files,
            tree.warnings,
            tree.truncated,
        )
        for folder, tree in zip(folders, trees, strict=True)
    ]
