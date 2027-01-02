"""Portable harness source packages, validated without importing user code."""

from __future__ import annotations

import errno
import gzip
import io
import os
import re
import stat
import tarfile
import tomllib
import unicodedata
import zlib
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import IO

import pathspec
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ge_cli_core.bounded_tar import BoundedTarInfo
from ge_cli_core.repo_manifest import DEFAULT_MANIFEST_PATH, manifest_candidates

MAX_UNPACKED = 128 * 1024 * 1024
MAX_FILES = 10000
MAX_PATH_BYTES = 1024
MAX_DIRECTORY_HEADERS = MAX_FILES * (MAX_PATH_BYTES // 2) + 1
MAX_METADATA_BYTES = (2 * MAX_FILES + 1) * 1024
MAX_COMPONENT_BYTES = 255
MAX_MANIFEST_BYTES = 64 * 1024
MAX_REQUIREMENTS_BYTES = 1024 * 1024
MAX_REQUIREMENT_LINE_BYTES = 8 * 1024
MAX_REQUIREMENT_LINES = 10_000


def is_exact_commit(revision: object) -> bool:
    """Accept only a full lowercase Git commit identifier from untrusted metadata."""
    return (
        isinstance(revision, str)
        and re.fullmatch(r"[0-9a-f]{40}", revision) is not None
    )


def archive_digest(value: str) -> str:
    """`sha256:<lowercase hex>` for a source archive digest, prefixed or bare."""
    digest = value.lower().removeprefix("sha256:")
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError(f"Not a sha256 digest: {value[:80]!r}")
    return f"sha256:{digest}"


class SourceBudgetExceeded(ValueError):
    """A source archive exceeded its expanded or member budget."""


class CredentialsFound(ValueError):
    """The credential scan found secrets in a source tree, so it is refused."""


class _HarnessTarInfo(BoundedTarInfo):
    """Harness archive headers, refused as an exceeded source budget."""

    # Pen test 2026-11, hardening note 2: this path skipped the shared tar caps.
    refusal = SourceBudgetExceeded
    subject = "Harness archive"


class SourceFiles(dict[str, bytes]):
    """Source bytes with executable permissions and symbolic links preserved."""

    def __init__(self) -> None:
        """Start an empty source tree with no executables or links."""
        super().__init__()
        self.executables: set[str] = set()
        self.links: dict[str, str] = {}


class HarnessManifest(BaseModel):
    """The execution metadata carried in a project's se.toml [harness] section."""

    model_config = ConfigDict(extra="forbid")
    name: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,79}$")
    entrypoint: str | None = Field(
        default=None,
        max_length=MAX_PATH_BYTES,
        pattern=r"^[A-Za-z_]\w*(\.[A-Za-z_]\w*)*:[A-Za-z_]\w*$",
    )
    requirements: str | None = Field(default=None, max_length=MAX_PATH_BYTES)
    parent: str | None = Field(
        default=None, max_length=80, pattern=r"^[a-z0-9][a-z0-9-]{0,79}$"
    )


def safe_path(value: str) -> str:
    """Require a canonical relative POSIX filename before reading or writing it."""
    path = PurePosixPath(value)
    if (
        not value
        or not path.parts
        or path.is_absolute()
        or PureWindowsPath(value).drive
        or str(path) != value
        or any(p.lower() in {"..", ".git"} for p in path.parts)
        or "\\" in value
        or "\x00" in value
        or len(value.encode("utf-8")) > MAX_PATH_BYTES
        or any(len(part.encode("utf-8")) > MAX_COMPONENT_BYTES for part in path.parts)
    ):
        raise ValueError(f"Unsafe package path: {value[:160]!r}")
    return value


class SourceArchiveBudget:
    """Expanded tar bytes left for one source operation, including metadata."""

    def __init__(self) -> None:
        """Start with the existing archive allowance."""
        # STA-2089, 2027-01-01: two scans expanded 20,480 bytes for 41 characters.
        self.remaining = MAX_UNPACKED + MAX_METADATA_BYTES


class _ArchiveReader(io.BufferedIOBase):
    """Limit all decompressed tar bytes, including hidden extension headers."""

    def __init__(self, source: gzip.GzipFile, budget: SourceArchiveBudget) -> None:
        """Charge reads to the caller's expansion budget."""
        self.source = source
        self.budget = budget

    def read(self, size: int | None = -1) -> bytes:
        """Refuse expansion before tarfile can accumulate oversized metadata."""
        limit = self.budget.remaining + 1
        data = self.source.read(limit if size is None or size < 0 else min(size, limit))
        self.budget.remaining -= len(data)
        if self.budget.remaining < 0:
            raise SourceBudgetExceeded("Source archive exceeds expanded metadata limit")
        return data


@contextmanager
def source_archive(
    data: bytes | IO[bytes], *, budget: SourceArchiveBudget | None = None
) -> Iterator[tarfile.TarFile]:
    """Stream bounded tar content without temporary disk or path extraction."""
    try:
        with gzip.GzipFile(
            fileobj=io.BytesIO(data) if isinstance(data, bytes) else data
        ) as zipped:
            reader = _ArchiveReader(zipped, budget or SourceArchiveBudget())
            with tarfile.open(
                fileobj=reader, mode="r|", tarinfo=_HarnessTarInfo
            ) as archive:
                yield archive
                while reader.read(1 << 16):
                    pass
    except (tarfile.TarError, EOFError, gzip.BadGzipFile, zlib.error):
        raise ValueError("Expected a complete .tar.gz source archive") from None


def unpack(data: bytes | IO[bytes]) -> SourceFiles:
    """Read bounded regular files without extracting onto the API filesystem."""
    return _unpack(data, repository=False)


def _unpack(
    data: bytes | IO[bytes], *, repository: bool, links: bool = False
) -> SourceFiles:
    """Apply package limits to relative files after optional repository wrapping."""
    result = SourceFiles()
    root: str | None = None
    size = 0
    directories = 0
    with source_archive(data) as archive:
        for member in archive:
            name = member.name
            if repository:
                prefix, separator, name = name.partition("/")
                safe_path(prefix)
                if root is not None and prefix != root:
                    raise ValueError("Repository archive must have one root")
                root = prefix
                if not separator and not member.isdir():
                    raise ValueError("Repository archive file has no root")
            if member.isdir():
                directories += 1
                if directories > MAX_DIRECTORY_HEADERS:
                    raise SourceBudgetExceeded(
                        "Source archive exceeds directory count limit"
                    )
                continue
            name = safe_path(name)
            if (
                not (member.isfile() or (links and member.issym()))
                or name in result
                or name in result.links
            ):
                raise ValueError(f"Duplicate or non-regular file: {name}")
            if member.issym():
                if len(result) + len(result.links) >= MAX_FILES:
                    raise SourceBudgetExceeded(
                        "Source archive exceeds expanded size or file count limit"
                    )
                result.links[name] = member.linkname
                continue
            size += member.size
            if size > MAX_UNPACKED or len(result) + len(result.links) >= MAX_FILES:
                raise SourceBudgetExceeded(
                    "Source archive exceeds expanded size or file count limit"
                )
            handle = archive.extractfile(member)
            if handle is None:
                raise ValueError(f"Missing archive file: {name}")
            result[name] = handle.read()
            if member.mode & 0o111:
                result.executables.add(name)
    if repository and not result and not result.links:
        raise ValueError("Repository archive must have one root")
    _reject_file_collisions(result)
    return result


def _reject_file_collisions(files: dict[str, bytes]) -> None:
    """Reject case or canonical Unicode aliases without changing original paths."""
    paths = [*files, *files.links] if isinstance(files, SourceFiles) else list(files)
    identities = {unicodedata.normalize("NFC", path).casefold() for path in paths}
    if len(identities) != len(paths):
        raise ValueError("Package file paths collide under portable name comparison")
    for path in identities:
        parent = path.rpartition("/")[0]
        while parent:
            if parent in identities:
                raise ValueError("Package file paths collide with parent directories")
            parent = parent.rpartition("/")[0]


def pack(files: dict[str, bytes]) -> bytes:
    """Build a deterministic archive from a bounded source tree; links in
    `SourceFiles.links` are written verbatim, and extractors must not follow them."""
    links = files.links if isinstance(files, SourceFiles) else {}
    if (
        len(files) + len(links) > MAX_FILES
        or sum(map(len, files.values())) > MAX_UNPACKED
    ):
        raise ValueError("Source tree exceeds expanded size or file count limit")
    _reject_file_collisions(files)
    buffer = io.BytesIO()
    with (
        gzip.GzipFile(fileobj=buffer, mode="wb", mtime=0) as zipped,
        tarfile.open(fileobj=zipped, mode="w") as archive,
    ):
        for path in sorted([*files, *links]):
            info = tarfile.TarInfo(safe_path(path))
            if path in links:
                info.type = tarfile.SYMTYPE
                info.linkname = links[path]
                info.mode = 0o777
                archive.addfile(info)
                continue
            content = files[path]
            info.size = len(content)
            # Plain byte mappings mean non-executable; transports retain SourceFiles.
            info.mode = (
                0o755
                if isinstance(files, SourceFiles) and path in files.executables
                else 0o644
            )
            archive.addfile(info, io.BytesIO(content))
    return buffer.getvalue()


def manifest(files: dict[str, bytes]) -> HarnessManifest:
    """Validate files and exact dependency pins without executing setup code."""
    name = next(
        (n for n in manifest_candidates(DEFAULT_MANIFEST_PATH) if n in files),
        DEFAULT_MANIFEST_PATH,
    )
    configuration = files.get(name, b"")
    if len(configuration) > MAX_MANIFEST_BYTES:
        raise ValueError(f"{name} exceeds the configuration size limit")
    try:
        document = tomllib.loads(configuration.decode("utf-8"))
        parsed = HarnessManifest.model_validate(document.get("harness", {}))
    except (UnicodeError, tomllib.TOMLDecodeError, ValidationError):
        raise ValueError(
            f"Invalid {name}; check UTF-8 TOML and the [harness] fields"
        ) from None
    if parsed.entrypoint and entrypoint_path(files, parsed.entrypoint) is None:
        raise ValueError("Harness entrypoint module is absent from the package")
    if parsed.requirements:
        path = safe_path(parsed.requirements)
        if path not in files:
            raise ValueError("Harness requirements file is absent")
        from packaging.requirements import InvalidRequirement, Requirement

        for line in requirement_lines(files[path]):
            line = re.sub(r"\s+#.*$", "", line).strip()
            # re.sub replaces every hash annotation, including joined continuations.
            line = re.sub(r"\s+--hash=\S+", "", line)
            if not line or line.startswith("#"):
                continue
            try:
                requirement = Requirement(line)
            except InvalidRequirement:
                raise ValueError(
                    "Invalid requirements entry; use package==version pins"
                ) from None
            pins = list(requirement.specifier)
            if (
                requirement.url
                or len(pins) != 1
                or pins[0].operator != "=="
                or "*" in pins[0].version
            ):
                raise ValueError("Harness dependencies must use exact == versions")
    return parsed


def requirement_lines(data: bytes) -> list[str]:
    """Bound uploaded requirements before decoding and parsing logical lines."""
    if len(data) > MAX_REQUIREMENTS_BYTES:
        raise ValueError("requirements file exceeds the size limit")
    try:
        text = data.decode("utf-8")
    except UnicodeError:
        raise ValueError("Invalid requirements encoding; use UTF-8 text") from None
    lines = text.replace("\\\r\n", " ").replace("\\\n", " ").splitlines()
    if len(lines) > MAX_REQUIREMENT_LINES:
        raise ValueError("requirements file exceeds the line count limit")
    if any(len(line.encode("utf-8")) > MAX_REQUIREMENT_LINE_BYTES for line in lines):
        raise ValueError("requirements entry exceeds the logical line size limit")
    return lines


def scan_source(
    files: dict[str, bytes], *, platform_key_prefix: str | None = None
) -> None:
    """Apply the existing credential scan before a source archive leaves its owner."""
    from ge_cli_core.secret_scan import (
        DEFAULT_KEY_PREFIX,
        Findings,
        InspectionBudget,
        OverBudget,
        platform_key,
        refusal_summary,
        scan_file,
    )

    findings = Findings()
    platform = platform_key(platform_key_prefix or DEFAULT_KEY_PREFIX)
    budget = InspectionBudget(bytes_left=MAX_UNPACKED, members_left=MAX_FILES)
    try:
        for name, content in files.items():
            budget.spend(members=1)
            scan_file(
                io.BytesIO(content), name, len(content), 0, platform, findings, budget
            )
    except OverBudget as exc:
        raise SourceBudgetExceeded(
            f"Source credential inspection limit: {exc}"
        ) from exc
    if findings:
        raise CredentialsFound(
            "Remove credentials before uploading: " + refusal_summary(findings)
        )


def entrypoint_path(files: dict[str, bytes], entrypoint: str | None) -> str | None:
    """Find the declared module in flat, package or src layouts."""
    if not entrypoint:
        return None
    module = entrypoint.split(":")[0].replace(".", "/")
    candidates = (
        module + ".py",
        module + "/__init__.py",
        "src/" + module + ".py",
        "src/" + module + "/__init__.py",
    )
    return next((path for path in candidates if path in files), None)


def repository_name(url: str) -> str:
    """Accept only a credential-free HTTPS GitHub repository identity."""
    from urllib.parse import urlparse

    parsed = urlparse(url)
    name = parsed.path.strip("/").removesuffix(".git")
    if (
        parsed.scheme != "https"
        or parsed.netloc != "github.com"
        or not re.fullmatch(r"[\w.-]+/[\w.-]+", name)
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("Source is not a GitHub repository; use its upstream link")
    return name


def unpack_repository(data: bytes | IO[bytes], *, links: bool = False) -> SourceFiles:
    """Strip one GitHub archive root and validate entries; with `links=True`, keep
    symlinks verbatim in `links`, and whoever extracts must not follow them."""
    return _unpack(data, repository=True, links=links)


def git_ignored(root: Path, path: Path, *, directory: bool = False) -> bool:
    """Apply ancestor ignore rules before entering a directory or publishing a file."""
    # Review asked to cache parsed ignore files per walk; measured on 2026-12-05, all 93
    # catalogue servers (5,519 files, 7 .gitignore files) collect in 0.8 to 3.2 s, so
    # rereading them is not a bottleneck worth the cache.
    excluded = False
    for parent in dict.fromkeys([root, *reversed(path.parent.parents), path.parent]):
        if not parent.is_relative_to(root):
            continue
        ignore = parent / ".gitignore"
        if ignore.is_file():
            spec = pathspec.GitIgnoreSpec.from_lines(ignore.read_text().splitlines())
            relative = path.relative_to(parent).as_posix() + ("/" if directory else "")
            match = spec.check_file(relative)
            if match.include is not None:
                excluded = match.include
    return excluded


#: Flags that keep a collected read off links and FIFOs where the platform has them.
_READ_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_NONBLOCK", 0)
    | getattr(os, "O_BINARY", 0)
)


def _walk(
    root: Path, onerror: Callable[[OSError], None]
) -> Iterator[tuple[str, list[str], list[str], int | None]]:
    """Each folder under *root* with its descriptor, or None where the platform has no
    `os.fwalk` (Windows), so its checks and reads go by path."""
    if hasattr(os, "fwalk"):
        yield from os.fwalk(root, follow_symlinks=False, onerror=onerror)
        return
    for directory, directories, filenames in os.walk(
        root, followlinks=False, onerror=onerror
    ):
        yield directory, directories, filenames, None


def _entry(directory: str, name: str, directory_fd: int | None) -> str:
    """*name* as an `os` call takes it: relative to *directory_fd*, else a full path."""
    return name if directory_fd is not None else os.path.join(directory, name)


def _read_checked(
    entry: str, directory_fd: int | None, checked: os.stat_result, relative: str
) -> bytes:
    """Read *entry* without following a link, refusing it when it is no longer the file
    *checked* describes or its length differs from the size the tree budget charged."""
    changed = f"Source path changed while collected: {relative}"
    try:
        descriptor = os.open(entry, _READ_FLAGS, dir_fd=directory_fd)
    except OSError as exc:
        if exc.errno != errno.ELOOP:
            raise
        raise ValueError(changed) from exc
    with os.fdopen(descriptor, "rb") as handle:
        if not os.path.samestat(os.fstat(handle.fileno()), checked):
            raise ValueError(changed)
        content = handle.read(checked.st_size + 1)
    # Review (2026-12-06), shown invalid: exact on purpose. A fresh fstat
    # would let a file that shrank after its check pass, and a file whose st_size is
    # not its length (procfs-like) is not source, so it is refused like a resized one.
    if len(content) != checked.st_size:
        raise ValueError(changed)
    return content


def local_files(root: Path, *, exclude: os.stat_result | None = None) -> SourceFiles:
    """Collect regular source files, skipping links, ignored files, and *exclude*."""
    root = root.resolve()
    from ge_cli_core.secret_scan import secret_name

    files = SourceFiles()
    total = 0
    ignored = {".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache"}

    def refuse_traversal_error(error: OSError) -> None:
        """Never publish a partial tree when a source directory cannot be read."""
        raise error

    def changed(directory: str) -> ValueError:
        """The refusal for a kept folder the walk lists as another folder, or skips."""
        relative = Path(directory).relative_to(root).as_posix()
        return ValueError(f"Source path changed while collected: {relative}")

    # Each folder the filter keeps must be the one the walk lists: walking by path can
    # list a link swapped in after the check, and either walk skips one in silence.
    kept: dict[str, os.stat_result] = {}
    # Where the walk has folder descriptors, every check and read goes through them, so
    # a link swapped in after a check cannot send a read outside the tree.
    for directory, directories, filenames, directory_fd in _walk(
        root, refuse_traversal_error
    ):
        current = Path(directory)
        listed = os.lstat(directory) if directory_fd is None else os.fstat(directory_fd)
        if directory in kept and not os.path.samestat(listed, kept.pop(directory)):
            raise changed(directory)
        names = []
        for name in directories:
            if name in ignored:
                continue
            metadata = os.lstat(
                _entry(directory, name, directory_fd), dir_fd=directory_fd
            )
            if stat.S_ISLNK(metadata.st_mode) or git_ignored(
                root, current / name, directory=True
            ):
                continue
            kept[os.path.join(directory, name)] = metadata
            names.append(name)
        directories[:] = names
        for name in filenames:
            file = current / name
            if name in ignored or any(
                part.startswith(".env") and secret_name(part)
                for part in file.relative_to(root).parts
            ):
                continue
            entry = _entry(directory, name, directory_fd)
            metadata = os.lstat(entry, dir_fd=directory_fd)
            if stat.S_ISLNK(metadata.st_mode):
                continue
            if exclude is not None and os.path.samestat(metadata, exclude):
                continue
            relative = safe_path(file.relative_to(root).as_posix())
            if git_ignored(root, file):
                continue
            if not stat.S_ISREG(metadata.st_mode):
                raise ValueError(f"Source path is not a regular file: {relative}")
            total += metadata.st_size
            if total > MAX_UNPACKED or len(files) >= MAX_FILES:
                raise ValueError(
                    "Source tree exceeds expanded size or file count limit"
                )
            files[relative] = _read_checked(entry, directory_fd, metadata, relative)
            # Review (2026-12-06), shown invalid: only a platform without os.fwalk walks
            # by path: a user's own Windows machine collecting their own tree, never the
            # server. A folder swapped and restored around this check needs a folder
            # handle os.open cannot use there; a folder left swapped is refused here.
            if directory_fd is None and not os.path.samestat(
                os.lstat(directory), listed
            ):
                raise ValueError(f"Source path changed while collected: {relative}")
            if metadata.st_mode & 0o111:
                files.executables.add(relative)
    # Review (2026-12-06), shown invalid: any folder left here is one the walk skipped,
    # and a walk skips a kept folder only when it changed after the filter, so each is
    # real.
    if kept:
        raise changed(min(kept))
    return files
