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

_CHUNK_BYTES = 64 * 1024
_DIR_MODE = 0o755
_FILE_MODE = 0o644
_EXEC_MODE = 0o755


def _canonical_member_path(raw_name: str, *, is_dir: bool) -> PurePosixPath:
    """Validate and return a canonical relative POSIX path for a tar member."""
    name = (
        raw_name[:-1]
        if is_dir and raw_name.endswith("/") and len(raw_name) > 1
        else raw_name
    )
    if (
        not name
        or name.startswith("/")
        or "\\" in name
        or "\x00" in name
        or PureWindowsPath(name).drive
    ):
        raise _push.PushRefused(f"unsafe archive member path: {raw_name!r}")
    posix = PurePosixPath(name)
    if (
        posix.is_absolute()
        or not posix.parts
        or any(part in {"", ".", ".."} for part in posix.parts)
        or str(posix) != name
    ):
        raise _push.PushRefused(f"unsafe archive member path: {raw_name!r}")
    return posix


def _archive_error(response: httpx.Response, task_id: str) -> str:
    """Format an actionable error message for a failed archive download."""
    detail = _push._detail(response)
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
        chunks = (
            response.iter_bytes(_CHUNK_BYTES)
            if response.is_stream_consumed
            else response.iter_raw(_CHUNK_BYTES)
        )
        with archive_path.open("wb") as handle:
            for chunk in chunks:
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
    seen_exact: set[str] = set()
    seen_folded: set[str] = set()
    files_folded: set[str] = set()
    dir_canonical_by_folded: dict[str, str] = {}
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
                    posix = _canonical_member_path(member.name, is_dir=is_dir)
                    canonical = str(posix)
                    folded = unicodedata.normalize("NFC", canonical).casefold()
                    if canonical in seen_exact or folded in seen_folded:
                        raise _push.PushRefused(
                            f"conflicting duplicate archive path: {canonical!r}"
                        )
                    ancestors = [
                        (
                            str(parent),
                            unicodedata.normalize("NFC", str(parent)).casefold(),
                        )
                        for parent in posix.parents
                        if str(parent) != "."
                    ]
                    for anc_canonical, anc_folded in ancestors:
                        if anc_folded in files_folded:
                            raise _push.PushRefused(
                                f"archive path collides with regular file: "
                                f"{canonical!r}"
                            )
                        prev = dir_canonical_by_folded.get(anc_folded)
                        if prev is not None and prev != anc_canonical:
                            raise _push.PushRefused(
                                f"conflicting directory alias: "
                                f"{anc_canonical!r} vs {prev!r}"
                            )
                        dir_canonical_by_folded[anc_folded] = anc_canonical
                    target = content_dir / posix
                    if is_dir:
                        prev = dir_canonical_by_folded.get(folded)
                        if prev is not None and prev != canonical:
                            raise _push.PushRefused(
                                f"conflicting directory alias: {canonical!r} vs "
                                f"{prev!r}"
                            )
                        dir_canonical_by_folded[folded] = canonical
                        _mkdir_parents(content_dir, posix)
                        explicit_dirs.append(target)
                    else:
                        if folded in dir_canonical_by_folded:
                            raise _push.PushRefused(
                                f"archive file collides with directory: {canonical!r}"
                            )
                        files_folded.add(folded)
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
                    seen_exact.add(canonical)
                    seen_folded.add(folded)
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


def _publish_no_clobber(content_dir: Path, dest: Path, destination: Path) -> None:
    """Publish *content_dir* to *dest* atomically without clobbering existing paths."""
    if os.name == "nt":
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


def pull_archive(
    login: _push.Login,
    client: httpx.Client,
    task_id: str,
    destination: Path,
    *,
    expected_task_name: str,
) -> Path:
    """Download, verify, extract, and atomically publish a task archive."""
    dest = Path(os.path.abspath(destination))
    if os.path.lexists(dest):
        raise _push.PushRefused(
            f"destination already exists: {destination}; choose a new path"
        )
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        staging = Path(
            tempfile.mkdtemp(prefix=f".{dest.name}.se-pull-", dir=dest.parent)
        )
    except OSError as exc:
        raise _push.PushRefused(
            f"cannot prepare destination {destination}: {exc}"
        ) from exc

    try:
        archive_path = staging / "archive.tar.gz"
        content_dir = staging / "content"
        content_dir.mkdir(mode=_DIR_MODE)
        os.chmod(content_dir, _DIR_MODE)
        _stream_download(login, client, task_id, archive_path)
        _extract_archive(archive_path, content_dir)
        _verify_task_toml(content_dir, expected_task_name)
        _publish_no_clobber(content_dir, dest, destination)
        return dest
    finally:
        shutil.rmtree(staging, ignore_errors=True)
