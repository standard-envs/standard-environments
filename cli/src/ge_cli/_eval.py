"""List and pull saved eval artifacts and upload sanitized State Packs."""

from __future__ import annotations

import errno
import gzip
import hashlib
import io
import json
import os
import re
import shutil
import tarfile
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path, PurePosixPath
from typing import BinaryIO, NoReturn
from urllib.parse import quote
from uuid import uuid4

import httpx
import typer

from ge_cli import _push, _state_pack_upload, _task_archive
from ge_cli_core.harbor.safe_read import open_confined_bytes

app = typer.Typer(
    help="List, pull and push saved eval artifacts.", no_args_is_help=True
)

#: The hosted artifact sections, in display order.
SECTIONS = ("eval-plans", "edd", "state-packs", "eval-builds", "state-items")
_ARTIFACT_ID = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
_TOP_LEVEL = {"state-packs": "state-pack.json"}
_CHUNK = 64 * 1024


def _section(value: str) -> str:
    """Return *value* when it names a hosted section."""
    if value not in SECTIONS:
        raise _push.PushRefused(f"section must be one of: {', '.join(SECTIONS)}")
    return value


def _artifact_id(value: str) -> str:
    """Return *value* when it is safe to place in a URL path."""
    if _ARTIFACT_ID.fullmatch(value) is None:
        raise _push.PushRefused(f"invalid artifact id: {value!r}")
    return value


def _refused(response: httpx.Response) -> _push.PushRefused:
    """The refusal for a non-200 refinement response."""
    detail = _push.archive_error_detail(response)
    return _push.PushRefused(f"eval artifact request refused ({detail})")


def _get(client: httpx.Client, login: _push.Login, path: str) -> httpx.Response:
    """GET *path* with the stored login, refusing a redirect or an error."""
    response = client.get(
        f"{login.url}{path}",
        headers={**login.headers, "Accept-Encoding": "identity"},
    )
    if response.status_code != 200:
        raise _refused(response)
    return response


def _manifest(
    client: httpx.Client,
    login: _push.Login,
    section: str,
    artifact: str,
    revision: str | None,
) -> dict:
    """Fetch and check the manifest, resolving the revision once."""
    path = f"/refinement/eval-artifacts/{section}/{artifact}"
    response = _get(client, login, path)
    try:
        manifest = response.json()
        current = str(manifest["revision"])
    except (ValueError, KeyError, TypeError) as exc:
        raise _push.PushRefused("eval artifact manifest is unreadable") from exc
    if manifest.get("section") not in (None, section):
        raise _push.PushRefused("eval artifact manifest does not match the request")
    if manifest.get("id") not in (None, artifact):
        raise _push.PushRefused("eval artifact manifest does not match the request")
    if revision is not None and revision != current:
        raise _push.PushRefused(
            f"revision {revision} does not match current revision {current}"
        )
    return manifest


def _table(manifest: dict, key: str) -> dict:
    """One manifest file table, refused unless it is an object."""
    value = manifest.get(key)
    if value is None:
        value = {}
    if not isinstance(value, dict):
        raise _push.PushRefused(f"eval artifact manifest {key} is unreadable")
    return value


def _declared(manifest: dict, section: str) -> dict[str, dict]:
    """The manifest's declared files, both tables for a state pack."""
    files = _table(manifest, "files")
    if section == "state-packs":
        scenario = _table(manifest, "scenario_files")
        shared = set(files) & set(scenario)
        if shared:
            raise _push.PushRefused(
                f"manifest lists {sorted(shared)[0]} in both file tables"
            )
        files = {**files, **scenario}
    return files


def _check_member(rel: str, record: dict, written: Path) -> None:
    """Confirm one extracted file's length, hash and declared mode."""
    if not isinstance(record, dict):
        raise _push.PushRefused(f"eval artifact manifest entry {rel} is unreadable")
    digest = hashlib.sha256()
    try:
        with written.open("rb") as handle:
            for chunk in iter(lambda: handle.read(_CHUNK), b""):
                digest.update(chunk)
    except OSError as exc:
        raise _push.PushRefused(f"cannot read extracted file {rel}: {exc}") from exc
    size = written.stat().st_size
    if digest.hexdigest() != record.get("sha256") or size != record.get("bytes"):
        raise _push.PushRefused(f"hash mismatch for {rel}")
    expected = 0o755 if record.get("executable") else 0o644
    # Windows chmod only toggles the read-only bit, so the POSIX mode cannot match.
    if not _task_archive._is_windows() and (written.stat().st_mode & 0o777) != expected:
        raise _push.PushRefused(f"mode mismatch for {rel}")


def _top_matches(content: Path, top: str, manifest: dict, artifact: str) -> None:
    """Require the archive's top-level JSON to name this id and revision."""
    top_path = content / top
    if top_path.is_symlink() or not top_path.is_file():
        raise _push.PushRefused(f"archive is missing {top}")
    try:
        parsed = json.loads(top_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise _push.PushRefused(f"archive {top} is unreadable") from exc
    if not isinstance(parsed, dict):
        raise _push.PushRefused(f"archive {top} is unreadable")
    if parsed.get("id") != artifact or parsed.get("revision") != manifest["revision"]:
        raise _push.PushRefused(f"archive {top} does not match the manifest")


def _verify(content: Path, manifest: dict, section: str, artifact: str) -> None:
    """Match the extracted tree to the manifest, then the top-level JSON."""
    declared = _declared(manifest, section)
    top = _TOP_LEVEL.get(section, "artifact.json")
    found: set[str] = set()
    for dirpath, dirnames, filenames in os.walk(content):
        kept = []
        for name in dirnames:
            if (Path(dirpath) / name).is_symlink():
                raise _push.PushRefused(f"extracted symlink: {name}")
            kept.append(name)
        dirnames[:] = kept
        for name in filenames:
            full = Path(dirpath) / name
            rel = str(PurePosixPath(full.relative_to(content)))
            if full.is_symlink():
                raise _push.PushRefused(f"extracted symlink: {rel}")
            found.add(rel)
            if rel not in declared:
                if rel == top:
                    continue
                raise _push.PushRefused(f"undeclared archive entry: {rel}")
            _check_member(rel, declared[rel], full)
    missing = set(declared) - found
    if missing:
        first = sorted(missing)[0]
        raise _push.PushRefused(f"archive missing declared files: {first}")
    _top_matches(content, top, manifest, artifact)


def _stream(
    client: httpx.Client,
    login: _push.Login,
    section: str,
    artifact: str,
    revision: str,
    target: Path,
) -> None:
    """Stream the revision's archive into *target*, removing it on any error."""
    path = f"/refinement/eval-artifacts/{section}/{artifact}/archive"
    url = f"{login.url}{path}?revision={quote(str(revision), safe='')}"
    try:
        with client.stream(
            "GET", url, headers={**login.headers, "Accept-Encoding": "identity"}
        ) as response:
            if response.status_code != 200:
                response.read()
                raise _refused(response)
            with target.open("wb") as handle:
                for chunk in response.iter_raw(_CHUNK):
                    handle.write(chunk)
    except BaseException:
        with suppress(OSError):
            target.unlink()
        raise


def _stage(dest: Path, destination: Path) -> tuple[Path, list[Path]]:
    """Create the private sibling staging dir, recording parents made for it."""
    created: list[Path] = []
    probe, missing = dest.parent, []
    while not os.path.lexists(probe):
        missing.append(probe)
        probe = probe.parent
    try:
        for parent in reversed(missing):
            parent.mkdir(exist_ok=True)
            created.append(parent)
        prefix = f".{dest.name}.se-eval-"
        return Path(tempfile.mkdtemp(prefix=prefix, dir=dest.parent)), created
    except OSError as exc:
        for parent in reversed(created):
            with suppress(OSError):
                parent.rmdir()
        raise _push.PushRefused(
            f"cannot prepare destination {destination}: {exc}"
        ) from exc


def pull_eval(
    login: _push.Login,
    client: httpx.Client,
    section: str,
    artifact: str,
    destination: Path,
    *,
    revision: str | None,
) -> Path:
    """Download, verify and atomically publish one saved artifact."""
    section = _section(section)
    artifact = _artifact_id(artifact)
    manifest = _manifest(client, login, section, artifact, revision)
    dest = _task_archive.resolve_new_destination(destination)
    staging, created = _stage(dest, destination)
    published = False
    try:
        archive_path = staging / "archive.tar.gz"
        content = staging / "content"
        content.mkdir(mode=0o755)
        _stream(
            client, login, section, artifact, str(manifest["revision"]), archive_path
        )
        _task_archive._extract_archive(archive_path, content)
        _verify(content, manifest, section, artifact)
        _task_archive._publish_no_clobber(content, dest, destination)
        published = True
        return dest
    finally:
        shutil.rmtree(staging, ignore_errors=True)
        if not published:
            for parent in reversed(created):
                with suppress(OSError):
                    parent.rmdir()


def _plain(value: object) -> str:
    """*value* as text with ASCII control characters removed."""
    kept = (ch for ch in str(value) if ch == " " or 31 < ord(ch) < 127 or ord(ch) > 159)
    return "".join(kept)


def _items(page: object) -> list[dict]:
    """The manifest list, refused unless it is a list of objects."""
    items = page.get("items") if isinstance(page, dict) else None
    if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
        raise _push.PushRefused("eval artifact list is unreadable")
    return items


def _fail(exc: Exception) -> NoReturn:
    """Print *exc* and exit 2."""
    typer.secho(f"error: {_plain(exc)}", fg=typer.colors.RED, err=True)
    raise typer.Exit(code=2)


@app.command("ls")
def eval_ls(
    section: str | None = typer.Option(
        None, "--section", help="Limit to one section: " + ", ".join(SECTIONS) + "."
    ),
) -> None:
    """List saved eval artifacts."""
    try:
        if section is not None:
            _section(section)
        login = _push.load_login()
        with _push.client() as http:
            query = f"?section={section}" if section else ""
            page = _get(http, login, f"/refinement/eval-artifacts{query}").json()
            items = _items(page)
    except (_push.PushRefused, httpx.HTTPError, ValueError) as exc:
        _fail(exc)
    if not items:
        typer.echo("No saved artifacts.")
        return
    for item in items:
        typer.echo(
            f"{_plain(item.get('section', ''))}  {_plain(item.get('id', ''))}  "
            f"{_plain(item.get('name', ''))}  {_plain(item.get('revision', ''))}  "
            f"{_plain(item.get('file_count', 0))} files  "
            f"{_plain(item.get('total_bytes', 0))} bytes  "
            f"{_plain(item.get('updated_at', ''))}"
        )


@app.command("pull")
def eval_pull(
    section: str = typer.Argument(..., help="Section: " + ", ".join(SECTIONS) + "."),
    artifact: str = typer.Argument(..., help="Artifact id."),
    destination: Path | None = typer.Argument(
        None, help="New destination directory (defaults to SECTION-ID)."
    ),
    revision: str | None = typer.Option(
        None, "--revision", help="Exact revision; refuses when it is not current."
    ),
) -> None:
    """Download one saved artifact into a new directory."""
    target = destination or Path(f"{section}-{artifact}")
    try:
        _section(section)
        _artifact_id(artifact)
        login = _push.load_login()
        with _push.client() as http:
            dest = pull_eval(login, http, section, artifact, target, revision=revision)
    except (_push.PushRefused, httpx.HTTPError, ValueError, OSError) as exc:
        _fail(exc)
    typer.echo(f"Pulled {section}/{artifact} to {dest}")


push = typer.Typer(help="Upload a saved eval artifact.", no_args_is_help=True)
app.add_typer(push, name="push")

# STA-2092 (2027-01-01): local service checks returned 413 for a
# 16,783,290-byte gzip and a 33,566,720-byte tar including padding.
_PACK_COMPRESSED = 16 * 1024**2
_PACK_EXPANDED = 32 * 1024**2
_PACK_TABLES = {"files": "initial_state", "scenario_files": "scenario"}


def _unique_fields(pairs: list[tuple[str, object]]) -> dict:
    """Reject duplicate JSON fields before the parser discards an earlier value."""
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise _push.PushRefused(f"duplicate manifest field: {key!r}")
        result[key] = value
    return result


def _pack_manifest(raw: bytes, pack_id: str) -> dict[str, dict]:
    """Return the sanitized pack's two tables as one index of safe paths."""
    doc = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_fields)
    if not isinstance(doc, dict) or doc.get("id") != pack_id:
        raise _push.PushRefused("State Pack id must match the directory name or --id")
    privacy = doc.get("privacy")
    if not isinstance(privacy, dict) or privacy.get("sanitized") is not True:
        raise _push.PushRefused("State Pack requires privacy.sanitized set to true")
    index = _task_archive._ArchivePathIndex()
    for key, folder in _PACK_TABLES.items():
        if not isinstance(doc.get(key), dict):
            raise _push.PushRefused(f"missing or unreadable State Pack table: {key}")
        for name in doc[key]:
            path = _task_archive.canonical_member_path(name, is_dir=False)
            if path.parent.as_posix() != folder or not re.fullmatch(
                r"[A-Za-z0-9][A-Za-z0-9._-]*", path.name
            ):
                raise _push.PushRefused(f"unsafe {key} path: {name!r}")
            index.record(path, is_dir=False)
    return _declared(doc, "state-packs")


def _pack_files(root: Path) -> dict[str, Path]:
    """Inventory regular files without descending through links or extra folders."""
    if root.is_symlink() or root.is_junction() or not root.is_dir():
        raise _push.PushRefused("State Pack source must be a directory without links")
    files = {}
    for entry in root.iterdir():
        if entry.is_symlink() or entry.is_junction():
            raise _push.PushRefused(f"unexpected link: {entry.name}")
        if entry.name in _PACK_TABLES.values() and entry.is_dir():
            for child in entry.iterdir():
                if child.is_symlink() or not child.is_file():
                    raise _push.PushRefused(f"link or special entry: {child.name}")
                files[child.relative_to(root).as_posix()] = child
        elif entry.name == _TOP_LEVEL["state-packs"] and entry.is_file():
            files[entry.name] = entry
        else:
            raise _push.PushRefused(f"undeclared entry: {entry.name}")
    return files


@contextmanager
def _pack_open(root: Path, path: Path) -> Iterator[BinaryIO]:
    """Open without following links, rechecking the inventory on Windows."""
    if not _task_archive._is_windows():
        with open_confined_bytes(path, root=root) as source:
            yield source
        return
    # Windows lacks openat. Recheck links and junctions just before reading.
    if (
        any(p.is_symlink() or p.is_junction() for p in (root, path.parent, path))
        or not path.is_file()
    ):
        raise _push.PushRefused(f"link or special entry: {path.name}")
    with path.open("rb") as source:
        yield source


def _add_pack_file(
    archive: tarfile.TarFile, name: str, data: bytes, executable: bool = False
) -> None:
    """Use a regular file with fixed ownership, mode and modification time."""
    info = tarfile.TarInfo(name)
    info.size = len(data)
    info.mode = 0o755 if executable else 0o644
    archive.addfile(info, io.BytesIO(data))


class _ArchiveOverflow(_push.PushRefused):
    """A local size overflow that allows switching to direct upload."""


def _pack_inputs(
    root: Path, pack_id: str, *, archive: bool
) -> tuple[bytes, dict[str, Path], dict[str, dict]]:
    """Check membership and read the bounded manifest before any payload."""
    files = _pack_files(root)
    top = _TOP_LEVEL["state-packs"]
    if top not in files:
        raise _push.PushRefused(f"missing {top}")
    if archive and sum(p.stat().st_size for p in files.values()) > _PACK_EXPANDED:
        raise _ArchiveOverflow("State Pack exceeds 32 MiB expanded")
    with _pack_open(root, files.pop(top)) as source:
        raw = source.read(_push._LIST_BYTES + 1)
    if len(raw) > _push._LIST_BYTES:
        raise _push.PushRefused("State Pack manifest exceeds 1 MiB")
    declared = _pack_manifest(raw, pack_id)
    if extra := files.keys() - declared.keys():
        raise _push.PushRefused(f"undeclared file: {min(extra)}")
    if missing := declared.keys() - files.keys():
        raise _push.PushRefused(f"missing file: {min(missing)}")
    return raw, files, declared


def _check_pack_entry(name: str, entry: dict, size: int, digest: str) -> None:
    """Check the bytes used by either transport against their manifest entry."""
    if (
        not isinstance(entry, dict)
        or type(entry.get("bytes")) is not int
        or entry["bytes"] != size
    ):
        raise _push.PushRefused(f"size mismatch for {name}")
    if digest != entry.get("sha256"):
        raise _push.PushRefused(f"hash mismatch for {name}")


def _pack_archive(root: Path, pack_id: str) -> bytes:
    """Hash the same bytes that enter the deterministic gzip tar."""
    raw, files, declared = _pack_inputs(root, pack_id, archive=True)
    top = _TOP_LEVEL["state-packs"]
    sink = io.BytesIO()
    with gzip.GzipFile(fileobj=sink, mode="wb", mtime=0, compresslevel=6) as zipped:
        with tarfile.open(
            fileobj=zipped, mode="w", format=tarfile.PAX_FORMAT
        ) as archive:
            _add_pack_file(archive, top, raw)
            for name, path in sorted(files.items()):
                entry = declared[name]
                with _pack_open(root, path) as source:
                    data = source.read(_PACK_EXPANDED + 1)
                _check_pack_entry(
                    name, entry, len(data), hashlib.sha256(data).hexdigest()
                )
                executable = name.startswith("scenario/") and (
                    name.endswith(".sh")
                    or bool(path.stat().st_mode & 0o111)
                    or entry.get("executable") is True
                )
                _add_pack_file(archive, name, data, executable)
        if zipped.tell() > _PACK_EXPANDED:
            raise _ArchiveOverflow("State Pack exceeds 32 MiB expanded")
    if sink.tell() > _PACK_COMPRESSED:
        raise _ArchiveOverflow("Compressed State Pack exceeds 16 MiB")
    return sink.getvalue()


def _upload_pack(
    login: _push.Login, client: httpx.Client, pack_id: str, data: bytes
) -> str:
    """Retry transport failure with the same UUID and return the saved revision."""
    path = f"/refinement/eval-artifacts/state-packs/{pack_id}/save"
    url = f"{login.url}{path}?request_id={uuid4()}"
    headers = {**login.headers, "Content-Type": "application/gzip"}
    try:
        response = client.post(url, headers=headers, content=data)
    except httpx.TransportError:
        response = client.post(url, headers=headers, content=data)
    if response.status_code != 200:
        raise _refused(response)
    return _state_pack_upload.receipt_revision(response.json(), pack_id)


def _direct_pack(root: Path, pack_id: str) -> str:
    """Snapshot and verify every file before opening a direct upload."""
    raw, files, declared = _pack_inputs(root, pack_id, archive=False)
    blobs: dict[str, Path] = {}
    try:
        cache = Path.home() / ".cache" / "general-environments" / "tmp"
        cache.mkdir(parents=True, exist_ok=True, mode=0o700)
        with tempfile.TemporaryDirectory(prefix="se-state-pack-", dir=cache) as folder:
            for i, (name, path) in enumerate(files.items()):
                copy = Path(folder) / str(i)
                digest = hashlib.sha256()
                with _pack_open(root, path) as source, copy.open("wb") as target:
                    while chunk := source.read(_CHUNK):
                        digest.update(chunk)
                        target.write(chunk)
                key = digest.hexdigest()
                _check_pack_entry(name, declared[name], copy.stat().st_size, key)
                blobs[key] = copy
            # Downloads mark .sh scenarios executable for both transports.
            return _state_pack_upload.upload(pack_id, raw, blobs)
    except OSError as exc:
        if exc.errno in (errno.ENOSPC, getattr(errno, "EDQUOT", -1)):
            raise _push.PushRefused("Insufficient disk space for State Pack") from exc
        raise


@push.command("state-packs")
def push_state_pack(
    source_dir: Path = typer.Argument(
        ..., help="Directory containing state-pack.json."
    ),
    pack_id: str | None = typer.Option(
        None, "--id", help="Expected pack ID instead of the directory name."
    ),
    as_json: bool = typer.Option(
        False, "--json", help="Print the receipt and pull command as JSON."
    ),
) -> None:
    """Upload a sanitized State Pack to your Eval library."""
    try:
        name = _artifact_id(source_dir.absolute().name if pack_id is None else pack_id)
        try:
            data = _pack_archive(source_dir, name)
        except _ArchiveOverflow:
            data = None
        if data is None:
            revision = _direct_pack(source_dir, name)
        else:
            login = _push.load_login()
            with _push.client() as client:
                revision = _upload_pack(login, client, name, data)
    except (
        _push.PushRefused,
        httpx.HTTPError,
        OSError,
        ValueError,
        RecursionError,
    ) as exc:
        _fail(exc)
    pull = f"se eval pull state-packs {name} --revision {revision}"
    if as_json:
        typer.echo(
            json.dumps(
                {
                    "section": "state-packs",
                    "id": name,
                    "revision": revision,
                    "pull": pull,
                }
            )
        )
    else:
        typer.echo(f"state-packs  {name}  {revision}")
        typer.echo(pull)
