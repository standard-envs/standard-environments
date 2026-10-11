"""Platform I/O for `ge auth` and `ge push`: one stored API key, task uploads, trust.

The key is the platform's own CLI credential (`ge-sk-...`, SPEC 402), sent as a bearer
token; it is stored once, mode 0600, and never printed back.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import tarfile
import time
import tomllib
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from ge_core.bundle import (
    MAX_BUNDLE_BYTES,
    MAX_BUNDLE_DECOMPRESSED_BYTES,
    MAX_BUNDLE_ENTRIES,
    MAX_SKILL_OVERLAY_BYTES,
    SKILL_FILE,
    is_skill_folder,
)

# `key_prefix` and `refusal_summary` are re-exported for `ge push` and `ge skills push`.
from ge_core.secret_scan import DEFAULT_KEY_PREFIX as DEFAULT_KEY_PREFIX
from ge_core.secret_scan import (
    AllowWorkSpent,
    Findings,
    add_finding,
    allow_limits_refusal,
    platform_key,
    scan_file,
    task_toml_refusal,
    toml_secrets,
)
from ge_core.secret_scan import key_prefix as key_prefix
from ge_core.secret_scan import refusal_summary as refusal_summary

#: Where `ge auth` keeps the URL and key; `GE_CONFIG_HOME` moves it (tests, CI).
CONFIG_NAME = "auth.json"
#: The web bridge path; a URL ending in it maps back to the site for task links.
BRIDGE_PATH = "/api/ge"
_TIMEOUT = httpx.Timeout(30.0, read=600.0, write=600.0)
#: A resumable upload's chunk; GCS takes multiples of 256 KiB.
UPLOAD_CHUNK_BYTES = 8 * 1024 * 1024
#: Failed requests in a row one file's upload survives before the push gives up.
_UPLOAD_ATTEMPTS = 4
#: A signed upload target lasts 15 minutes; one older than this is asked for again.
_TARGET_FRESH_SECONDS = 600.0
#: The platform takes an upload with no request for ten minutes as abandoned.
_QUIET_SECONDS = 240.0
#: The web bridge takes no larger request from an API key, bar a packed upload.
_LIST_BYTES = 1024 * 1024


class PushRefused(ValueError):
    """A directory that must not leave this machine, or a platform refusal."""


@dataclass(frozen=True)
class Login:
    """The stored API location and key."""

    url: str
    key: str

    @property
    def headers(self) -> dict[str, str]:
        """The bearer header every call sends."""
        return {"Authorization": f"Bearer {self.key}"}

    def task_link(self, task_id: str) -> str:
        """The task's page on the site, or its API path off the bridge."""
        if self.url.endswith(BRIDGE_PATH):
            return f"{self.url[: -len(BRIDGE_PATH)]}/tasks/{task_id}"
        return f"{self.url}/tasks/{task_id}"


def config_path() -> Path:
    """The stored login's file."""
    home = os.environ.get("GE_CONFIG_HOME") or Path.home() / ".config" / "ge"
    return Path(home) / CONFIG_NAME


def save_login(login: Login) -> Path:
    """Write the login readable by its owner only."""
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    # O_CREAT's mode binds only a new file; narrow an existing one before the key lands.
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w") as handle:
        json.dump({"url": login.url, "key": login.key}, handle)
    return path


def load_login() -> Login:
    """The stored login, or `PushRefused` telling the user to run `ge auth`."""
    path = config_path()
    try:
        raw = json.loads(path.read_text())
        return Login(url=raw["url"], key=raw["key"])
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise PushRefused(f"no login at {path}; run `ge auth` first") from exc


def whoami(login: Login, client: httpx.Client) -> str:
    """The user id the key authenticates as; a refusal names the status."""
    response = client.get(f"{login.url}/identity/current", headers=login.headers)
    if response.status_code != 200:
        raise PushRefused(f"the platform refused the key ({response.status_code})")
    try:
        user = response.json().get("user_id")
    except (ValueError, AttributeError):
        user = None
    if not isinstance(user, str) or not user:
        raise PushRefused(
            f"{login.url}/identity/current answered, but not a GE identity"
        )
    return user


def task_dirs(paths: list[Path]) -> list[Path]:
    """Each task dir in *paths*: one with task.toml, or every one below it."""
    found: list[Path] = []
    for path in paths:
        path = path.resolve()
        if (path / "task.toml").is_file():
            found.append(path)
            continue
        below = sorted(p.parent for p in path.rglob("task.toml") if p.is_file())
        # A task inside another task's tree is that task's data, not a second task.
        found += [d for d in below if not any(o in d.parents for o in below)]
    if not found:
        raise PushRefused("no task.toml under " + ", ".join(map(str, paths)))
    return list(dict.fromkeys(found))


def check_url(url: str) -> None:
    """Refuse a platform URL the key must not travel to: HTTPS, or HTTP on loopback."""
    parsed = urlparse(url)
    loopback = parsed.hostname in {"localhost", "127.0.0.1", "::1"}
    if not parsed.hostname or not (
        parsed.scheme == "https" or (parsed.scheme == "http" and loopback)
    ):
        raise PushRefused(f"{url}: use an https:// URL (plain http only for localhost)")


def check_allow(allow: Sequence[str]) -> None:
    """Refuse *allow* globs past the server's limits before anything is packed."""
    if refusal := allow_limits_refusal(allow):
        raise PushRefused(refusal)


def unsafe_reasons(
    task_dir: Path,
    bundle: bytes | None = None,
    key_prefix: str = DEFAULT_KEY_PREFIX,
    allow: Sequence[str] = (),
) -> Findings:
    """Symlinks in *task_dir*, then credentials in *bundle* (its packed bytes by
    default), those *allow* names apart: the scan reads exactly what uploads."""
    try:
        return _findings(task_dir, bundle, key_prefix, allow)
    except AllowWorkSpent as exc:
        raise PushRefused(str(exc)) from exc


def _findings(
    task_dir: Path, bundle: bytes | None, key_prefix: str, allow: Sequence[str]
) -> Findings:
    """`unsafe_reasons`, which may run past the allow globs' matching budget."""
    reasons = Findings(allow)
    for root, dirs, files in os.walk(task_dir, followlinks=False):
        for name in sorted([*dirs, *files]):
            path = Path(root) / name
            if path.is_symlink():
                add_finding(reasons, path.relative_to(task_dir).as_posix(), "symlink")
    platform = platform_key(key_prefix)
    data = pack(task_dir) if bundle is None else bundle
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        for member in archive:
            if member.name == "task.toml" and (
                refusal := task_toml_refusal(member.size)
            ):
                raise PushRefused(refusal)  # as the API does, past any `allow`
            handle = archive.extractfile(member) if member.isfile() else None
            if handle is not None:
                scan_file(handle, member.name, member.size, 0, platform, reasons)
                if member.name == "task.toml":
                    handle.seek(0)
                    # Too deep, not UTF-8 or not TOML: refused as the API does.
                    if refusal := toml_secrets(handle.read(), reasons):
                        raise PushRefused(refusal)
    return reasons


class _CappedSink(io.BytesIO):
    """A buffer that refuses the write that would take it past the upload limit."""

    def __init__(self, limit: int | None = None, packed: str = "task") -> None:
        """Cap the buffer at *limit* bytes (a task's cap when None); *packed* names what
        the refusal is about."""
        super().__init__()
        self._limit = limit
        self._packed = packed

    def write(self, data: Any) -> int:
        """Append *data*, or raise `PushRefused` before exceeding the limit."""
        limit = MAX_BUNDLE_BYTES if self._limit is None else self._limit
        if self.tell() + len(data) > limit:
            raise PushRefused(f"the packed {self._packed} is over the upload limit")
        return super().write(data)


def publishable_files(root: Path) -> list[Path]:
    """Harbor's publishable files under *root*, plus its `.gitignore`, in path order."""
    # harbor is a pinned dependency of ge-core, which the CLI depends on, so it is
    # always importable here (review note).
    from harbor.publisher.packager import Packager

    files = Packager.collect_files(root)
    if (root / ".gitignore").is_file():
        # The server selects files by this policy too, so it travels with them.
        files = sorted([*files, root / ".gitignore"], key=lambda f: f.relative_to(root))
    return files


def pack(task_dir: Path) -> bytes:
    """Harbor's publishable files as a deterministic .tar.gz, owner and times zeroed."""
    root = task_dir.resolve()
    files = publishable_files(root)
    sink = _CappedSink()
    # mtime=0 on the gzip layer too, so the same tree packs to the same bytes.
    with (
        gzip.GzipFile(fileobj=sink, mode="wb", compresslevel=6, mtime=0) as zipped,
        tarfile.open(fileobj=zipped, mode="w") as archive,
    ):
        if len(files) > MAX_BUNDLE_ENTRIES:
            raise PushRefused(f"{len(files)} files: more files than the server accepts")
        unpacked = 0
        for path in files:
            unpacked += path.stat().st_size
            if unpacked > MAX_BUNDLE_DECOMPRESSED_BYTES:
                raise PushRefused("the task unpacks past what the server accepts")
            info = archive.gettarinfo(path, path.relative_to(root).as_posix())
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            info.mtime = 0
            with path.open("rb") as handle:
                archive.addfile(info, handle)
    return sink.getvalue()


def skill_folders(skills_dir: Path) -> list[Path]:
    """The skill folders under *skills_dir*, or *skills_dir* itself when it is one."""
    root = skills_dir.resolve()
    if (root / SKILL_FILE).is_file():
        folders = [root]
    else:
        folders = [
            child
            for child in sorted(root.iterdir())
            if child.is_dir() and not child.name.startswith(".")
        ]
    if unnamed := [child.name for child in folders if not is_skill_folder(child.name)]:
        raise PushRefused(f"not a skill folder name: {', '.join(unnamed)}")
    missing = [child.name for child in folders if not (child / SKILL_FILE).is_file()]
    if missing:
        raise PushRefused(f"no {SKILL_FILE} in: {', '.join(missing)}")
    if not folders:
        raise PushRefused(f"{skills_dir} holds no folder with a {SKILL_FILE}")
    return folders


def _skill_files(folder: Path) -> list[Path]:
    """*folder*'s files, minus hidden ones and the compiled Python a run leaves."""
    files = []
    for path in sorted(folder.rglob("*")):
        parts = path.relative_to(folder).parts
        if any(part.startswith(".") or part == "__pycache__" for part in parts):
            continue
        if path.is_file() and path.suffix != ".pyc":
            files.append(path)
    return files


def pack_skills(skills_dir: Path) -> bytes:
    """Each skill folder under its own name, as a deterministic .tar.gz."""
    files = [(folder, _skill_files(folder)) for folder in skill_folders(skills_dir)]
    # The server caps the unpacked bytes too, which compressible files pack far under.
    if sum(path.stat().st_size for _, paths in files for path in paths) > (
        MAX_SKILL_OVERLAY_BYTES
    ):
        raise PushRefused("the skills are over the upload limit")
    sink = _CappedSink(MAX_SKILL_OVERLAY_BYTES, "skills")
    with (
        gzip.GzipFile(fileobj=sink, mode="wb", compresslevel=6, mtime=0) as zipped,
        tarfile.open(fileobj=zipped, mode="w") as archive,
    ):
        for folder, paths in files:
            for path in paths:
                name = f"{folder.name}/{path.relative_to(folder).as_posix()}"
                info = archive.gettarinfo(path, name)
                info.uid = info.gid = 0
                info.uname = info.gname = ""
                info.mtime = 0
                with path.open("rb") as handle:
                    archive.addfile(info, handle)
    return sink.getvalue()


def upload_skills(
    login: Login,
    client: httpx.Client,
    bundle: bytes,
    label: str | None,
    allow: list[str] | None = None,
) -> dict[str, Any]:
    """POST packed skill folders to `/skill-overlays`, with the `--allow` globs the
    server's own credential check applies; returns the stored overlay."""
    params: dict[str, Any] = {"allow": allow or []}
    if label:
        params["label"] = label
    response = client.post(
        f"{login.url}/skill-overlays",
        headers={**login.headers, "Content-Type": "application/gzip"},
        params=params,
        content=bundle,
    )
    if response.status_code != 201:
        raise PushRefused(f"upload refused: {_detail(response)}")
    return response.json()


def file_list(task_dir: Path) -> list[dict[str, Any]]:
    """Each file `pack` ships, as the upload session lists it: path, sha256, size and
    whether it is executable; refused past the server's caps before hashing."""
    root = task_dir.resolve()
    files = publishable_files(root)
    if len(files) > MAX_BUNDLE_ENTRIES:
        raise PushRefused(f"{len(files)} files: more files than the server accepts")
    if sum(path.stat().st_size for path in files) > MAX_BUNDLE_DECOMPRESSED_BYTES:
        raise PushRefused("the task unpacks past what the server accepts")
    listed = []
    for path in files:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            while chunk := handle.read(UPLOAD_CHUNK_BYTES):
                digest.update(chunk)
        listed.append(
            {
                "path": path.relative_to(root).as_posix(),
                "digest": f"sha256:{digest.hexdigest()}",
                "size": path.stat().st_size,
                "executable": bool(path.stat().st_mode & 0o111),
            }
        )
    return listed


def _task_name(task_dir: Path) -> str | None:
    """task.toml's `[task] name`, which lets the server skip files you already sent."""
    try:
        name = tomllib.loads((task_dir / "task.toml").read_text())["task"]["name"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return name if isinstance(name, str) else None


class _Session:
    """One open upload session, and when this push last spoke to the platform."""

    def __init__(self, login: Login, client: httpx.Client, url: str, task: str):
        """The session at *url*, opened just now for the task named *task*."""
        self._login, self._client, self.url, self._task = login, client, url, task
        self._spoke = time.monotonic()

    def targets(self, start: int, limit: int | None = None) -> dict[str, Any]:
        """A page of upload targets from ordinal *start*, at most *limit* of them."""
        params = {"start": start} | ({} if limit is None else {"limit": limit})
        page = self._client.get(
            f"{self.url}/targets", params=params, headers=self._login.headers
        )
        if page.status_code != 200:
            raise PushRefused(f"{self._task}: upload refused: {_detail(page)}")
        self._spoke = time.monotonic()
        return dict(page.json())

    def alive(self) -> None:
        """Read one target when the platform has heard nothing for a while, so a
        long file sent straight to storage does not look like an abandoned push."""
        if time.monotonic() - self._spoke > _QUIET_SECONDS:
            self.targets(0, limit=1)


def upload(
    login: Login,
    client: httpx.Client,
    task_dir: Path,
    allow: list[str] | None = None,
) -> dict[str, Any]:
    """Upload *task_dir* through an upload session: list its files, send the ones the
    server lacks straight to storage, then finalize; returns the finalize response."""
    files = file_list(task_dir)
    listing = json.dumps(
        {"task": _task_name(task_dir), "files": files, "allow": allow or []}
    ).encode()
    if len(listing) > _LIST_BYTES:
        # A list the bridge would refuse goes as one packed upload instead.
        return _upload_packed(login, client, task_dir, allow)
    opened = client.post(
        f"{login.url}/uploads",
        headers={**login.headers, "Content-Type": "application/json"},
        content=listing,
    )
    if opened.status_code != 201:
        raise PushRefused(f"{task_dir.name}: upload refused: {_detail(opened)}")
    url = f"{login.url}/uploads/{opened.json()['session_id']}"
    session = _Session(login, client, url, task_dir.name)
    try:
        start: int | None = 0
        while start is not None:
            page = session.targets(start)
            read = time.monotonic()
            for target in page["items"]:
                if time.monotonic() - read > _TARGET_FRESH_SECONDS:
                    target = session.targets(int(target["ordinal"]), limit=1)["items"][
                        0
                    ]
                path = task_dir / _own_file(files, target)
                _send(login, client, path, target, session.alive)
            start = page.get("next_start")
        done = client.post(f"{url}/finalize", headers=login.headers)
        if done.status_code not in (200, 201):
            raise PushRefused(f"{task_dir.name}: upload refused: {_detail(done)}")
        return dict(done.json())
    except BaseException:
        # A failed or interrupted push frees its slot at once; a finalized session
        # answers not found and is left alone, as is a platform that cannot be reached.
        with suppress(httpx.HTTPError):
            client.delete(url, headers=login.headers)
        raise


def _upload_packed(
    login: Login, client: httpx.Client, task_dir: Path, allow: list[str] | None
) -> dict[str, Any]:
    """POST the task as one packed bundle to `/bundles`, which a task with too many
    files for a session's list still uses; its bytes pass through the web tier."""
    response = client.post(
        f"{login.url}/bundles",
        headers=login.headers,
        params={"allow": allow or []},
        files={
            "bundle": (f"{task_dir.name}.tar.gz", pack(task_dir), "application/gzip")
        },
    )
    if response.status_code not in (200, 201):
        raise PushRefused(f"{task_dir.name}: upload refused: {_detail(response)}")
    return dict(response.json())


def _own_file(files: list[dict[str, Any]], target: dict[str, Any]) -> str:
    """The path this push listed at the target's ordinal. A target naming any other
    path or size is refused: the platform never chooses which local file is sent."""
    ordinal = target.get("ordinal")
    listed = (
        files[ordinal]
        if isinstance(ordinal, int) and 0 <= ordinal < len(files)
        else None
    )
    if (
        listed is None
        or target.get("path") != listed["path"]
        or target.get("size") != listed["size"]
    ):
        raise PushRefused("the platform named a file this push did not list")
    return str(listed["path"])


def _send(
    login: Login,
    client: httpx.Client,
    path: Path,
    target: dict[str, Any],
    alive: Callable[[], None] = lambda: None,
) -> None:
    """Send one file to its target: an API PUT carrying the key, or a signed
    resumable upload that never sees it and calls *alive* between chunks."""
    url = str(target["url"])
    if target["protocol"] == "put":
        if not url.startswith("/uploads/"):
            raise PushRefused(f"the platform named an odd upload path: {url}")
        with path.open("rb") as handle:
            response = client.put(
                f"{login.url}{url}", headers=login.headers, content=handle
            )
        if response.status_code != 204:
            raise PushRefused(f"{path.name}: upload refused: {_detail(response)}")
        return
    if urlparse(url).scheme != "https":
        raise PushRefused("the platform named a non-HTTPS upload URL")
    size = int(target["size"])
    # Both headers are in the signature: GCS refuses a start without them, and any
    # body other than exactly *size* bytes.
    started = client.post(
        url,
        headers={
            "x-goog-resumable": "start",
            "x-goog-content-length-range": f"{size},{size}",
        },
    )
    location = started.headers.get("location")
    if started.status_code not in (200, 201) or not location:
        raise PushRefused(
            f"{path.name}: storage refused the upload: {_detail(started)}"
        )
    _resumable(client, location, path, size, alive)


def _resumable(
    client: httpx.Client,
    location: str,
    path: Path,
    size: int,
    alive: Callable[[], None] = lambda: None,
) -> None:
    """PUT *path* to a resumable session a chunk at a time; after a dropped request
    ask the session how much it holds and carry on from there."""
    offset, failures = 0, 0
    with path.open("rb") as handle:
        while True:
            alive()
            handle.seek(offset)
            chunk = handle.read(UPLOAD_CHUNK_BYTES)
            span = (
                f"bytes {offset}-{offset + len(chunk) - 1}/{size}"
                if chunk
                else f"bytes */{size}"
            )
            try:
                response = client.put(
                    location, content=chunk, headers={"Content-Range": span}
                )
            except httpx.TransportError:
                response = None
            if response is not None and response.status_code in (200, 201):
                return
            if response is None or response.status_code >= 500:
                failures += 1
                if failures >= _UPLOAD_ATTEMPTS:
                    raise PushRefused(f"{path.name}: storage kept failing; push again")
                response = client.put(
                    location, content=b"", headers={"Content-Range": f"bytes */{size}"}
                )
                if response.status_code in (200, 201):
                    return
            if response.status_code != 308:
                raise PushRefused(f"{path.name}: storage refused: {_detail(response)}")
            # A 308 names what the session holds, "bytes=0-N"; none means nothing yet.
            held = response.headers.get("range", "")
            persisted = int(held.rpartition("-")[2]) + 1 if held else 0
            if persisted > offset:
                failures = 0
            offset = persisted


def trust(
    login: Login, client: httpx.Client, task_id: str, evidence: dict[str, Any]
) -> dict[str, Any]:
    """POST the local gate document as the evidence for trusting *task_id*."""
    response = client.post(
        f"{login.url}/tasks/{task_id}/trust",
        headers=login.headers,
        json={"evidence": evidence},
    )
    if response.status_code != 200:
        raise PushRefused(f"trust refused: {_detail(response)}")
    return response.json()


def _detail(response: httpx.Response) -> str:
    """The API's `detail`, or the status line when the body has none."""
    try:
        return str(response.json()["detail"])
    except (ValueError, KeyError, TypeError):
        return f"HTTP {response.status_code}"


def client() -> httpx.Client:
    """An HTTP client with upload-sized timeouts."""
    return httpx.Client(timeout=_TIMEOUT, follow_redirects=False)
