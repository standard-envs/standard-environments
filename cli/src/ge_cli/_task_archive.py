"""Safe streaming download and extraction of task `.tar.gz` archives."""

from __future__ import annotations

import gzip
import os
import shutil
import tarfile
import tempfile
import tomllib
import unicodedata
import zlib
from contextlib import suppress
from pathlib import Path, PurePosixPath, PureWindowsPath
from urllib.parse import quote

import httpx

from ge_cli import _push
from ge_cli_core.repo_manifest import LAUNCHER, authored_package_task

_CHUNK_BYTES = 64 * 1024
_DIR_MODE = 0o755
_FILE_MODE = 0o644
_EXEC_MODE = 0o755
_FORBIDDEN_WINDOWS_CHARS = frozenset(':<>|"?*')
_VCS_CONTROL_DIRS = frozenset({".git", ".hg", ".svn"})
_WINDOWS_RESERVED_DEVICES = frozenset(
    {
        "con",
        "prn",
        "aux",
        "nul",
        *(f"com{i}" for i in range(1, 10)),
        *(f"lpt{i}" for i in range(1, 10)),
    }
)


def _is_windows() -> bool:
    """Return whether the CLI is executing on Windows (`nt`)."""
    return os.name == "nt"


def canonical_member_path(
    raw_name: str, *, is_dir: bool, strict_windows_names: bool | None = None
) -> PurePosixPath:
    """Validate and return a safe, portable relative POSIX path for a member or leaf."""
    name = (
        raw_name[:-1]
        if is_dir and raw_name.endswith("/") and len(raw_name) > 1
        else raw_name
    )
    is_windows = _is_windows() if strict_windows_names is None else strict_windows_names
    if (
        not name
        or name.startswith("/")
        or "\\" in name
        or PureWindowsPath(name).drive
        or any(
            ord(ch) < 32
            or ord(ch) == 127
            or (is_windows and ch in _FORBIDDEN_WINDOWS_CHARS)
            for ch in name
        )
    ):
        raise _push.PushRefused(f"unsafe archive member path: {raw_name!r}")
    posix = PurePosixPath(name)
    if posix.is_absolute() or not posix.parts or str(posix) != name:
        raise _push.PushRefused(f"unsafe archive member path: {raw_name!r}")
    for part in posix.parts:
        # Windows name rules mocked via _is_windows on Linux; unverified on Windows.
        invalid_windows = is_windows and (
            part.endswith((" ", "."))
            or part.partition(".")[0].rstrip(" ").casefold()
            in _WINDOWS_RESERVED_DEVICES
        )
        if (
            part in {"", ".", ".."}
            or part.casefold() in _VCS_CONTROL_DIRS
            or invalid_windows
        ):
            raise _push.PushRefused(f"unsafe archive member path: {raw_name!r}")
    return posix


class _ArchivePathIndex:
    """Track extracted paths and reject duplicates, case aliases, and collisions."""

    def __init__(self) -> None:
        """Initialize empty exact, folded, file, and directory spelling tables."""
        self._seen_exact: set[str] = set()
        self._seen_folded: set[str] = set()
        self._files_folded: set[str] = set()
        self._dir_canonical_by_folded: dict[str, str] = {}

    def record(self, posix: PurePosixPath, *, is_dir: bool) -> None:
        """Validate *posix* against prior entries and record its canonical spelling."""
        canonical = str(posix)
        folded = unicodedata.normalize("NFC", canonical).casefold()
        if canonical in self._seen_exact or folded in self._seen_folded:
            raise _push.PushRefused(
                f"conflicting duplicate archive path: {canonical!r}"
            )
        ancestors = [
            (str(parent), unicodedata.normalize("NFC", str(parent)).casefold())
            for parent in posix.parents
            if str(parent) != "."
        ]
        for anc_canonical, anc_folded in ancestors:
            if anc_folded in self._files_folded:
                raise _push.PushRefused(
                    f"archive path collides with regular file: {canonical!r}"
                )
            prev = self._dir_canonical_by_folded.get(anc_folded)
            if prev is not None and prev != anc_canonical:
                raise _push.PushRefused(
                    f"conflicting directory alias: {anc_canonical!r} vs {prev!r}"
                )
            self._dir_canonical_by_folded[anc_folded] = anc_canonical
        if is_dir:
            prev = self._dir_canonical_by_folded.get(folded)
            if prev is not None and prev != canonical:
                raise _push.PushRefused(
                    f"conflicting directory alias: {canonical!r} vs {prev!r}"
                )
            self._dir_canonical_by_folded[folded] = canonical
        else:
            if folded in self._dir_canonical_by_folded:
                raise _push.PushRefused(
                    f"archive file collides with directory: {canonical!r}"
                )
            self._files_folded.add(folded)
        self._seen_exact.add(canonical)
        self._seen_folded.add(folded)


def _archive_error(response: httpx.Response, task_id: str) -> str:
    """Format an actionable error message for a failed archive download."""
    detail = _push.archive_error_detail(response)
    if response.status_code == 404:
        return f"task {task_id} not found or not visible ({detail})"
    if response.status_code == 409:
        return f"task {task_id} archive is unavailable ({detail})"
    return f"task archive download refused ({detail})"


def _stream_download(
    login: _push.Login, client: httpx.Client, task_id: str, archive_path: Path
) -> None:
    """Download raw archive bytes in bounded chunks into the private staging file."""
    url = f"{login.url}/tasks/{quote(task_id, safe='')}/archive"
    headers = {**login.headers, "Accept-Encoding": "identity"}
    with client.stream("GET", url, headers=headers) as response:
        if response.status_code != 200:
            response.read()
            raise _push.PushRefused(_archive_error(response, task_id))
        with archive_path.open("wb") as handle:
            for chunk in response.iter_raw(_CHUNK_BYTES):
                handle.write(chunk)


def _mkdir_parents(root: Path, rel_parent: PurePosixPath) -> None:
    """Create missing parent directories under *root* with portable permissions."""
    current = root
    for part in rel_parent.parts:
        current = current / part
        if not os.path.lexists(current):
            os.mkdir(current, _DIR_MODE)
            os.chmod(current, _DIR_MODE)


def _extract_archive(archive_path: Path, content_dir: Path) -> None:
    """Verify the full gzip tar stream and safely extract regular files and dirs."""
    path_index = _ArchivePathIndex()
    explicit_dirs: list[Path] = []
    try:
        with (
            archive_path.open("rb") as raw_stream,
            gzip.GzipFile(fileobj=raw_stream, mode="rb") as zipped,
        ):
            with tarfile.open(fileobj=zipped, mode="r|") as archive:
                for member in archive:
                    is_dir = member.isdir()
                    is_reg = member.isreg() and not member.islnk()
                    if (
                        member.issym()
                        or member.islnk()
                        or member.ischr()
                        or member.isblk()
                        or member.isfifo()
                        or member.isdev()
                        or not (is_dir or is_reg)
                    ):
                        raise _push.PushRefused(
                            f"unsupported archive entry type for {member.name!r}"
                        )
                    posix = canonical_member_path(member.name, is_dir=is_dir)
                    path_index.record(posix, is_dir=is_dir)
                    canonical = str(posix)
                    target = content_dir / posix
                    if is_dir:
                        _mkdir_parents(content_dir, posix)
                        explicit_dirs.append(target)
                    else:
                        _mkdir_parents(content_dir, posix.parent)
                        handle = archive.extractfile(member)
                        if handle is None:
                            raise _push.PushRefused(
                                f"unreadable regular file in archive: {canonical!r}"
                            )
                        written = 0
                        with handle, target.open("wb") as out:
                            while chunk := handle.read(_CHUNK_BYTES):
                                out.write(chunk)
                                written += len(chunk)
                        if written != member.size:
                            raise _push.PushRefused(
                                f"truncated archive member: {canonical!r}"
                            )
                        mode = _EXEC_MODE if (member.mode & 0o111) else _FILE_MODE
                        os.chmod(target, mode)
            # Drain past tar EOF so gzip verifies the CRC32 and ISIZE trailer.
            while zipped.read(_CHUNK_BYTES):
                pass
    except (EOFError, gzip.BadGzipFile, tarfile.TarError, zlib.error) as exc:
        raise _push.PushRefused("corrupt or truncated task archive") from exc
    except OSError as exc:
        raise _push.PushRefused(f"cannot write extracted task files: {exc}") from exc
    for directory in explicit_dirs:
        os.chmod(directory, _DIR_MODE)


def _verify_task_toml(content_dir: Path, expected_task_name: str) -> None:
    """Confirm root `task.toml` parses and matches the selected `org/name`."""
    toml_path = content_dir / "task.toml"
    if toml_path.is_symlink() or not toml_path.is_file():
        raise _push.PushRefused("task archive is missing root task.toml")
    try:
        parsed = tomllib.loads(toml_path.read_text(encoding="utf-8"))
        actual = (parsed.get("task") or {}).get("name")
    except (
        OSError,
        UnicodeDecodeError,
        tomllib.TOMLDecodeError,
        AttributeError,
    ) as exc:
        raise _push.PushRefused(f"invalid task.toml in archive: {exc}") from exc
    if actual != expected_task_name:
        raise _push.PushRefused(
            f"archive task.toml identity {actual!r} does not match "
            f"{expected_task_name!r}"
        )


def _restore_package(content: Path) -> Path:
    """Restore the launcher around its verified Harbor task in private staging."""
    launcher = content / LAUNCHER
    if not (launcher / "start.sh").is_file():
        return content
    package = content.parent / "package"
    launcher.rename(package)
    declaration = content / "task.toml"
    raw = declaration.read_bytes()
    authored = authored_package_task(raw)
    if authored != raw:
        declaration.write_bytes(authored)
    task = package / "task"
    if task.exists():
        for override in task.rglob("*"):
            if override.is_file():
                target = content / override.relative_to(task)
                target.parent.mkdir(parents=True, exist_ok=True)
                if target.exists():
                    raise _push.PushRefused(f"duplicate launcher file: {override.name}")
                override.rename(target)
        shutil.rmtree(task)
    content.rename(task)
    return package


def _publish_no_clobber(content_dir: Path, dest: Path, destination: Path) -> None:
    """Publish *content_dir* to *dest* atomically without clobbering existing paths."""
    if _is_windows():
        try:
            os.rename(content_dir, dest)
        except FileExistsError as exc:
            raise _push.PushRefused(
                f"destination already exists: {destination}; choose a new path"
            ) from exc
        return
    try:
        os.mkdir(dest, _DIR_MODE)
    except FileExistsError as exc:
        raise _push.PushRefused(
            f"destination already exists: {destination}; choose a new path"
        ) from exc
    try:
        os.chmod(dest, _DIR_MODE)
        os.replace(content_dir, dest)
    except BaseException:
        with suppress(OSError):
            os.rmdir(dest)
        raise


def resolve_new_destination(destination: Path) -> Path:
    """Resolve *destination*'s real parent and fail if the target already exists."""
    raw = destination if destination.is_absolute() else Path.cwd() / destination
    if not raw.name or raw.name in {".", ".."}:
        raise _push.PushRefused(
            f"destination already exists: {destination}; choose a new path"
        )
    dest = Path(os.path.realpath(raw.parent)) / raw.name
    if os.path.lexists(dest):
        raise _push.PushRefused(
            f"destination already exists: {destination}; choose a new path"
        )
    return dest


def pull_archive(
    login: _push.Login,
    client: httpx.Client,
    task_id: str,
    destination: Path,
    *,
    expected_task_name: str,
) -> Path:
    """Download, verify, extract, and atomically publish a task archive."""
    dest = resolve_new_destination(destination)
    created_parents: list[Path] = []
    probe = dest.parent
    missing_parents: list[Path] = []
    while not os.path.lexists(probe):
        missing_parents.append(probe)
        if probe.parent == probe:
            break
        probe = probe.parent
    try:
        for parent_dir in reversed(missing_parents):
            parent_dir.mkdir(exist_ok=True)
            created_parents.append(parent_dir)
        staging = Path(
            tempfile.mkdtemp(prefix=f".{dest.name}.se-pull-", dir=dest.parent)
        )
    except OSError as exc:
        for created_dir in reversed(created_parents):
            with suppress(OSError):
                created_dir.rmdir()
        raise _push.PushRefused(
            f"cannot prepare destination {destination}: {exc}"
        ) from exc

    published = False
    try:
        archive_path = staging / "archive.tar.gz"
        content_dir = staging / "content"
        content_dir.mkdir(mode=_DIR_MODE)
        os.chmod(content_dir, _DIR_MODE)
        _stream_download(login, client, task_id, archive_path)
        _extract_archive(archive_path, content_dir)
        _verify_task_toml(content_dir, expected_task_name)
        _publish_no_clobber(_restore_package(content_dir), dest, destination)
        published = True
        return dest
    finally:
        shutil.rmtree(staging, ignore_errors=True)
        if not published:
            for created_dir in reversed(created_parents):
                with suppress(OSError):
                    created_dir.rmdir()
