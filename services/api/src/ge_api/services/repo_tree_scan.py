"""Read detector inputs from a GitHub repository at a pinned commit."""

from __future__ import annotations

import codecs
import re
import tarfile
import threading
import unicodedata
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from functools import partial
from pathlib import PurePosixPath, PureWindowsPath
from typing import IO, Protocol
from uuid import UUID

import anyio
import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.services import public_repo_scan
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
# _detector_input and _excluded both lowercase names before matching.
_ENV_TEMPLATE = re.compile(r"\.env(?:\.[a-z0-9_-]+)?\.(?:example|sample|template)")
_LOCKFILES = {"package-lock.json", "npm-shrinkwrap.json", "pnpm-lock.yaml", "go.sum"}
_COMPOSE = re.compile(r"(?:docker-)?compose(?:\.[a-z0-9_-]+)?\.ya?ml", re.IGNORECASE)
_REGULAR_TYPES = {tarfile.REGTYPE, tarfile.AREGTYPE}


@dataclass(frozen=True, slots=True)
class ExtractedRepoTree:
    """Text keyed by detector paths, with omission warnings."""

    files: dict[str, str] = field(repr=False)
    warnings: tuple[str, ...]
    truncated: bool


@dataclass(frozen=True, slots=True)
class ScannedRepoTree:
    """An extracted tree and its authorized repository, folder and pinned revision."""

    source_id: UUID | str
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


def _path_key(name: str) -> str:
    """Index archive paths consistently for collision and directory checks."""
    return unicodedata.normalize("NFC", name).casefold()


def _record_path(paths: dict[str, _ArchivePath], name: str, directory: bool) -> None:
    """Check member and ancestor names against paths already seen."""
    explicit = True
    while name:
        key = _path_key(name)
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
        or secret_name(name)
        or (name.startswith(".env.") and not _ENV_TEMPLATE.fullmatch(name))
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
        or bool(_ENV_TEMPLATE.fullmatch(name))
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


class InvalidFolder(ValueError):
    """The requested folder is not a relative repository path."""


class InvalidBranch(ValueError):
    """The requested branch is not a relative ref."""


class InvalidBranchMetadata(ValueError):
    """GitHub returned invalid repository or branch details."""


class MissingFolder(ValueError):
    """The selected commit does not contain this folder."""


class RepoTreeTooLarge(ValueError):
    """An eligible file exceeds the caller's remaining file or character budget."""


def _read_text(
    tar: tarfile.TarFile,
    member: tarfile.TarInfo,
    path: str,
    remaining: int | None,
    omitted: Counter[str],
    *,
    key_prefix: str = DEFAULT_KEY_PREFIX,
) -> str | None:
    """Keep text within budget while checking the whole member for omissions."""
    handle = tar.extractfile(member)
    if handle is None:
        raise ValueError("Repository archive member has no contents")
    platform = platform_key(key_prefix)
    scan = LeakScan(path.lower(), platform)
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
    name = LeakScan("", platform)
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

    folder: str | None
    ref: str | None = None
    scope: tuple[str, ...] = field(init=False)
    start: int = field(init=False)
    files: dict[str, str] = field(default_factory=dict, repr=False)
    omitted: Counter[str] = field(default_factory=Counter)

    def __post_init__(self) -> None:
        """Validate the paths before looking up a connection."""
        try:
            parts = _path_parts(self.folder) if self.folder else []
        except ValueError as exc:
            raise InvalidFolder(str(exc)) from None
        self.scope = tuple(parts)
        self.start = _detector_root(parts)
        if self.ref is not None:
            try:
                _path_parts(self.ref)
            except ValueError as exc:
                raise InvalidBranch(str(exc)) from None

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

    def scanned(
        self, source_id: UUID | str, name: str, revision: str
    ) -> ScannedRepoTree:
        """Identify the source and commit of a selected folder."""
        tree = self.result()
        return ScannedRepoTree(
            source_id,
            name,
            revision,
            self.folder or None,
            tree.files,
            tree.warnings,
            tree.truncated,
        )


def extract_repo_tree(
    data: bytes | IO[bytes],
    *,
    key_prefix: str = DEFAULT_KEY_PREFIX,
    budget: SourceArchiveBudget | None = None,
    folder: str | None = None,
    max_files: int | None = None,
    max_chars: int | None = None,
) -> ExtractedRepoTree:
    """Validate a GitHub tarball and keep eligible text below the optional folder."""
    target = _Folder(folder)
    _extract_repo_trees(
        data,
        selected=[target],
        key_prefix=key_prefix,
        budget=budget,
        max_files=max_files,
        max_chars=max_chars,
    )
    return target.result()


def _extract_repo_trees(
    data: bytes | IO[bytes],
    *,
    selected: list[_Folder],
    key_prefix: str = DEFAULT_KEY_PREFIX,
    budget: SourceArchiveBudget | None,
    max_files: int | None,
    max_chars: int | None,
) -> tuple[int | None, int | None]:
    """Fill each selection and return the remaining file and text allowances."""
    scopes: dict[tuple[str, ...], list[_Folder]] = {}
    for target in selected:
        scopes.setdefault(target.scope, []).append(target)
    depths = {len(scope) for scope in scopes}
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
                targets = scopes.get(tuple(parts[:depth]))
                if targets:
                    path = PurePosixPath(*parts[targets[0].start :])
                    if _detector_input(path):
                        matches.extend((target, path.as_posix()) for target in targets)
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
            text = _read_text(
                tar, member, "/".join(parts), remaining, omitted, key_prefix=key_prefix
            )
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
    for scope in scopes:
        name = "/".join((root, *scope))
        entry = paths.get(_path_key(name))
        if not entry or entry.name != name or not entry.directory:
            raise MissingFolder
    return max_files, max_chars


# STA-2089, 2027-01-01: three local scans retained trees through simulated delivery,
# even for one owner. Reserve room for a second owner without a third reader.
_SCAN_SLOTS = 2
_SCANNING: set[str] = set()
_SCAN_LOCK = threading.Lock()


class RepoScanBusy(RuntimeError):
    """The owner or the API process is already using its scan capacity."""


@contextmanager
def repo_scans(
    session: AsyncSession,
    principal: Principal,
    github: GithubApp | None,
    *,
    key_prefix: str = DEFAULT_KEY_PREFIX,
) -> Iterator[RepoScanner]:
    """Share a scan slot and an expansion budget across sequential source reads."""
    owner = principal.user_id
    with _SCAN_LOCK:
        if owner in _SCANNING or len(_SCANNING) >= _SCAN_SLOTS:
            raise RepoScanBusy
        _SCANNING.add(owner)
    try:
        yield partial(
            _scan_repo_trees,
            session,
            principal,
            github,
            SourceArchiveBudget(),
            key_prefix=key_prefix,
        )
    finally:
        with _SCAN_LOCK:
            _SCANNING.remove(owner)


class RepoScanner(Protocol):
    """Read branch and folder pairs for the owner bound by repo_scans."""

    async def __call__(
        self,
        source_id: UUID | str,
        *,
        selections: list[tuple[str | None, str | None]],
        expected_commit: str | None = None,
        max_files: int | None = None,
        max_chars: int | None = None,
    ) -> list[ScannedRepoTree]:
        """Scan each resolved commit once for one repository."""
        ...


async def scan_repo_tree(
    session: AsyncSession,
    principal: Principal,
    github: GithubApp,
    source_id: UUID,
    *,
    key_prefix: str = DEFAULT_KEY_PREFIX,
    folder: str | None = None,
    ref: str | None = None,
    expected_commit: str | None = None,
) -> ScannedRepoTree:
    """Authorize the owner and scan one GitHub archive at the selected branch tip."""
    with repo_scans(session, principal, github, key_prefix=key_prefix) as scanner:
        (tree,) = await scanner(
            source_id, selections=[(ref, folder)], expected_commit=expected_commit
        )
        return tree


@dataclass(frozen=True, slots=True)
class _Reader:
    """Bind branch and archive reads to one checked repository."""

    source_id: UUID | str
    full_name: str
    default_branch: str
    head: Callable[[str], Awaitable[str | None]]
    archive: Callable[[str], AsyncIterator[bytes]]


async def _metadata[T](read: Awaitable[T]) -> T:
    """Distinguish malformed GitHub responses from archive validation errors."""
    try:
        return await read
    except (KeyError, TypeError, ValueError) as exc:
        raise InvalidBranchMetadata from exc


@asynccontextmanager
async def _reader(
    session: AsyncSession,
    principal: Principal,
    github: GithubApp | None,
    source_id: UUID | str,
) -> AsyncIterator[_Reader]:
    """Keep anonymous requests separate from the owner's per-use token."""
    if isinstance(source_id, str):
        async with httpx.AsyncClient(timeout=30, trust_env=False) as client:
            repo = await _metadata(
                public_repo_scan.public_repository(client, source_id)
            )
            yield _Reader(
                f"github-public-{repo.github_repo_id}",
                repo.full_name,
                repo.default_branch,
                partial(public_repo_scan.branch_head, client, repo.full_name),
                partial(public_repo_scan.archive, client, repo.full_name),
            )
        return

    assert github is not None
    source = await load_own_repo_source(session, principal, source_id)
    await session.commit()
    app = OneCallApp(github, "a repository tree scan")
    try:
        token, repo = await _metadata(authorize_source_access(source, app))
        yield _Reader(
            source_id,
            repo.full_name,
            repo.default_branch,
            partial(app.branch_head, token, repo.full_name),
            partial(app.archive, token, repo.full_name),
        )
    finally:
        with anyio.CancelScope(shield=True):
            await source_operation(app.end())


async def _scan_repo_trees(
    session: AsyncSession,
    principal: Principal,
    github: GithubApp | None,
    budget: SourceArchiveBudget,
    source_id: UUID | str,
    *,
    selections: list[tuple[str | None, str | None]],
    key_prefix: str = DEFAULT_KEY_PREFIX,
    expected_commit: str | None = None,
    max_files: int | None = None,
    max_chars: int | None = None,
) -> list[ScannedRepoTree]:
    """Pin each branch once and read each distinct commit under one authorization."""
    selected = [_Folder(folder, ref) for ref, folder in selections]
    if len({(item.ref, item.scope) for item in selected}) != len(selected):
        raise ValueError("Duplicate repository folder")
    try:
        async with _reader(session, principal, github, source_id) as reader:
            return await _scan_selected(
                reader,
                selected,
                budget,
                key_prefix,
                expected_commit,
                max_files,
                max_chars,
            )
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == httpx.codes.NOT_FOUND:
            raise GithubFileMissing("Repository or archive not found") from None
        raise


async def _scan_selected(
    reader: _Reader,
    selected: list[_Folder],
    budget: SourceArchiveBudget,
    key_prefix: str,
    expected_commit: str | None,
    max_files: int | None,
    max_chars: int | None,
) -> list[ScannedRepoTree]:
    """Resolve each branch once and stream one archive per distinct commit."""
    tips: dict[str, str] = {}
    commits: dict[str, list[_Folder]] = {}
    for item in selected:
        branch = item.ref or reader.default_branch
        if not isinstance(branch, str):
            raise InvalidBranchMetadata
        if branch not in tips:
            if item.ref is None:
                try:
                    _path_parts(branch)
                except ValueError as exc:
                    raise InvalidBranchMetadata from exc
            tip = await _metadata(reader.head(branch))
            if tip is None:
                raise GithubFileMissing("The selected repository branch has no commit")
            if not is_exact_commit(tip):
                raise InvalidBranchMetadata(
                    "GitHub returned an invalid repository branch commit"
                )
            if expected_commit is not None and tip != expected_commit:
                raise RepoTreeCommitMismatch(f"Repository branch moved to {tip}")
            tips[branch] = tip
        commits.setdefault(tips[branch], []).append(item)
    for revision, folders in commits.items():
        max_files, max_chars = await source_stream(
            partial(
                _extract_repo_trees,
                budget=budget,
                key_prefix=key_prefix,
                selected=folders,
                max_files=max_files,
                max_chars=max_chars,
            ),
            reader.archive(revision),
        )
    return [
        item.scanned(
            reader.source_id, reader.full_name, tips[item.ref or reader.default_branch]
        )
        for item in selected
    ]
