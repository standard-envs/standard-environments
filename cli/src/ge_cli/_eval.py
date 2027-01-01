"""List and pull saved eval artifacts with verified extraction."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
from contextlib import suppress
from pathlib import Path, PurePosixPath
from typing import NoReturn
from urllib.parse import quote

import httpx
import typer

from ge_cli import _push, _task_archive

app = typer.Typer(help="List and pull saved eval artifacts.", no_args_is_help=True)

#: The four hosted artifact sections, in display order.
SECTIONS = ("eval-plans", "edd", "state-packs", "eval-builds")
_ARTIFACT_ID = re.compile(r"^[a-z0-9][a-z0-9._-]{0,95}$")
_TOP_LEVEL = {"state-packs": "state-pack.json"}
_CHUNK = 64 * 1024


def _section(value: str) -> str:
    """Return *value* when it names a hosted section."""
    if value not in SECTIONS:
        raise _push.PushRefused(f"section must be one of: {', '.join(SECTIONS)}")
    return value


def _artifact_id(value: str) -> str:
    """Return *value* when it is safe to place in a URL path."""
    if _ARTIFACT_ID.fullmatch(value) is None or ".." in value:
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
