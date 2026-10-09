"""Platform I/O for `ge auth` and `ge push`: one stored API key, task uploads, trust.

The key is the platform's own CLI credential (`ge-sk-...`, SPEC 402), sent as a bearer
token; it is stored once, mode 0600, and never printed back.
"""

from __future__ import annotations

import fnmatch
import gzip
import io
import json
import os
import re
import tarfile
import tomllib
import zipfile
import zlib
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
from ge_core.scrubber import SHAPES, is_sensitive_key

#: Where `ge auth` keeps the URL and key; `GE_CONFIG_HOME` moves it (tests, CI).
CONFIG_NAME = "auth.json"
#: The web bridge path; a URL ending in it maps back to the site for task links.
BRIDGE_PATH = "/api/ge"
_TIMEOUT = httpx.Timeout(30.0, read=600.0, write=600.0)

#: File names that only ever hold credentials.
_SECRET_NAMES = re.compile(
    r"(^|/)(\.env(\.[^/]+)?|[^/]+\.env|\.netrc|auth\.json|credentials(\.json)?|"
    r"antigravity-oauth-token|id_(rsa|dsa|ecdsa|ed25519)|[^/]*\.(pem|key|p12|pfx))$"
)
#: Committed dotenv templates carry placeholders, so they ship.
_TEMPLATE_NAMES = re.compile(
    r"(^|/)[^/]*\.env(\.[^/]+)*\.(example|sample|template|dist)$"
)


def _secret_name(path: str) -> bool:
    """Whether *path* names a file that only ever holds credentials."""
    return bool(_SECRET_NAMES.search(path)) and not _TEMPLATE_NAMES.search(path)


#: Shapes the platform's sensitive-key registry lacks. They stay here because that
#: policy file is hashed into custom-agent source identities; adding rows re-keys runs.
_EXTRA_SHAPES = (
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{30,}"),
    re.compile(r"\bya29\.[A-Za-z0-9_-]{20,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
)
#: Package-manager configs: committed for settings, refused only when they carry auth.
#: Only these files are read for `password` lines; elsewhere such a line is task data.
_CONFIG_NAMES = re.compile(r"(^|/)\.(npmrc|pypirc)$")
_CONFIG_AUTH = re.compile(
    rb"^[ \t]*(\S*:)?_(authToken|auth|password)[ \t]*=|^[ \t]*password[ \t]*[=:]",
    re.MULTILINE,
)


#: The platform's own key prefix when no stored key says otherwise.
DEFAULT_KEY_PREFIX = "ge-sk-"
#: Archive formats opened and scanned member by member, to `_MAX_DEPTH` levels.
_ARCHIVE_SUFFIXES = (".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tar.xz", ".zip")
_MAX_DEPTH = 3
#: Per shipped archive, everything inside it together; past either, it is refused.
_MAX_INSPECT_BYTES = 512 * 1024 * 1024
_MAX_INSPECT_MEMBERS = 100_000


def key_prefix(key: str) -> str:
    """The prefix a platform key was issued under: `<prefix><12 hex>.<secret>`."""
    match = re.match(r"(.+?)[0-9a-f]{12}\.", key)
    return match.group(1) if match else DEFAULT_KEY_PREFIX


def _platform_key(prefix: str) -> re.Pattern[str]:
    """This deployment's own API key shape, under its configured prefix."""
    return re.compile(
        rf"(?<![A-Za-z0-9_-]){re.escape(prefix)}[0-9a-f]{{12}}\.[A-Za-z0-9_-]{{20,}}"
    )


def _leaks(name: str, data: bytes, platform: re.Pattern[str]) -> bool:
    """Whether *data*, read from a file called *name*, holds a credential."""
    text = data.decode("latin-1")
    return bool(
        any(pattern.search(text) for _, pattern in SHAPES)
        or any(pattern.search(text) for pattern in _EXTRA_SHAPES)
        or platform.search(text)
        or (_CONFIG_NAMES.search(name) and _CONFIG_AUTH.search(data))
    )


_SCAN_BYTES = 4 * 1024 * 1024
#: Carried between chunks so a token split across a boundary is still seen whole.
_OVERLAP = 64 * 1024


class _OverBudget(Exception):
    """An archive's contents passed the inspection budget; the reason names which."""


@dataclass
class _Budget:
    """Decompressed bytes and members one shipped archive may spend being inspected."""

    bytes_left: int
    members_left: int

    def spend(self, size: int = 0, members: int = 0) -> None:
        """Charge *size* bytes and *members* members, or raise `_OverBudget`."""
        self.bytes_left -= size
        self.members_left -= members
        if self.bytes_left < 0:
            raise _OverBudget("archive expands past the inspection limit")
        if self.members_left < 0:
            raise _OverBudget("archive has too many members to inspect")


def _chunks(handle: Any, budget: _Budget | None) -> Any:
    """*handle*'s bytes in `_SCAN_BYTES` chunks, each charged to *budget* if any."""
    while chunk := handle.read(_SCAN_BYTES):
        if budget is not None:
            budget.spend(size=len(chunk))
        yield chunk


def _stream_leaks(
    name: str, handle: Any, platform: re.Pattern[str], budget: _Budget | None = None
) -> bool:
    """Whether any part of *handle*, read in overlapping chunks, holds a credential."""
    tail = b""
    for chunk in _chunks(handle, budget):
        if _leaks(name, tail + chunk, platform):
            return True
        tail = (tail + chunk)[-_OVERLAP:]
    return False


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


def _scan_file(
    handle: Any,
    where: str,
    size: int,
    depth: int,
    platform: re.Pattern[str],
    out: list[str],
    budget: _Budget | None = None,
) -> None:
    """One file at *where*: its name, its whole content, its members if an archive.
    Findings go to *out* as they appear, so a later refusal never hides them."""
    if _secret_name(where.rpartition("!")[2]):
        out.append(f"{where}: credential file name")
        return
    if _stream_leaks(where, handle, platform, budget):
        out.append(f"{where}: looks like a credential")
    if not where.lower().endswith(_ARCHIVE_SUFFIXES):
        return
    if size > _MAX_INSPECT_BYTES:
        out.append(f"{where}: archive too large to inspect")
        return
    handle.seek(0)
    if budget is not None:
        inner = io.BytesIO(b"".join(_chunks(handle, budget)))
        _scan_archive(inner, where, depth + 1, platform, out, budget)
        return
    # Each shipped archive gets its own budget, shared by everything inside it.
    try:
        inner = io.BytesIO(b"".join(_chunks(handle, None)))
        budget = _Budget(_MAX_INSPECT_BYTES, _MAX_INSPECT_MEMBERS)
        _scan_archive(inner, where, depth + 1, platform, out, budget)
    except _OverBudget as exc:
        out.append(f"{where}: {exc}")


def _scan_archive(
    handle: Any,
    rel: str,
    depth: int,
    platform: re.Pattern[str],
    out: list[str],
    budget: _Budget,
) -> None:
    """Every member of the tar or zip at *rel*; one we cannot read through is refused,
    keeping what it already showed."""
    if depth > _MAX_DEPTH:
        out.append(f"{rel}: archive nested too deep to inspect")
        return
    try:
        if rel.lower().endswith(".zip"):
            with zipfile.ZipFile(handle) as archive:
                for info in archive.infolist():
                    if not info.is_dir():
                        budget.spend(members=1)
                        with archive.open(info) as inner:
                            where = f"{rel}!{info.filename}"
                            _scan_file(
                                inner,
                                where,
                                info.file_size,
                                depth,
                                platform,
                                out,
                                budget,
                            )
        else:
            with tarfile.open(fileobj=handle) as archive:
                for member in archive:
                    budget.spend(members=1)
                    entry = archive.extractfile(member) if member.isfile() else None
                    if entry is not None:
                        where = f"{rel}!{member.name}"
                        _scan_file(
                            entry, where, member.size, depth, platform, out, budget
                        )
    except (
        tarfile.TarError,
        zipfile.BadZipFile,
        OSError,
        EOFError,
        zlib.error,
        RuntimeError,  # an encrypted zip entry
        NotImplementedError,  # a zip compression method Python cannot read
    ) as exc:
        out.append(f"{rel}: unreadable archive ({exc})")


def allowed(reason: str, patterns: list[str]) -> bool:
    """Whether a refusal's path matches a glob the author passed to `--allow`."""
    path = reason.rpartition(": ")[0]
    return any(fnmatch.fnmatchcase(path, pattern) for pattern in patterns)


def check_url(url: str) -> None:
    """Refuse a platform URL the key must not travel to: HTTPS, or HTTP on loopback."""
    parsed = urlparse(url)
    loopback = parsed.hostname in {"localhost", "127.0.0.1", "::1"}
    if not parsed.hostname or not (
        parsed.scheme == "https" or (parsed.scheme == "http" and loopback)
    ):
        raise PushRefused(f"{url}: use an https:// URL (plain http only for localhost)")


def unsafe_reasons(
    task_dir: Path, bundle: bytes | None = None, key_prefix: str = DEFAULT_KEY_PREFIX
) -> list[str]:
    """Symlinks in *task_dir*, then credentials in *bundle* (its packed bytes by
    default): the scan reads exactly what uploads."""
    reasons: list[str] = []
    for root, dirs, files in os.walk(task_dir, followlinks=False):
        for name in sorted([*dirs, *files]):
            path = Path(root) / name
            if path.is_symlink():
                reasons.append(f"{path.relative_to(task_dir).as_posix()}: symlink")
    platform = _platform_key(key_prefix)
    data = pack(task_dir) if bundle is None else bundle
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        for member in archive:
            handle = archive.extractfile(member) if member.isfile() else None
            if handle is not None:
                _scan_file(handle, member.name, member.size, 0, platform, reasons)
                if member.name == "task.toml":
                    handle.seek(0)
                    reasons += _toml_secrets(handle.read())
    return reasons


#: How task.toml names a secret it does not hold: `${NAME}` or `${NAME:-default}`.
_PLACEHOLDER = re.compile(r"\$\{[A-Za-z_][A-Za-z0-9_]*(:-[^}]*)?\}")


def _toml_secrets(data: bytes) -> list[str]:
    """Literal values under the platform's sensitive key names in a task.toml."""
    try:
        document = tomllib.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        return []  # the structure check refuses a task.toml it cannot parse
    reasons: list[str] = []

    def walk(node: Any, path: str) -> None:
        """Visit every string value, naming it by its dotted key path."""
        if isinstance(node, dict):
            for key, value in node.items():
                where = f"{path}.{key}" if path else str(key)
                if isinstance(value, str) and is_sensitive_key(str(key)):
                    if value and not _PLACEHOLDER.fullmatch(value):
                        reasons.append(f"task.toml: {where} holds a literal secret")
                else:
                    walk(value, where)
        elif isinstance(node, list):
            for item in node:
                walk(item, path)

    walk(document, "")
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


def pack(task_dir: Path) -> bytes:
    """Harbor's publishable files as a deterministic .tar.gz, owner and times zeroed."""
    # harbor is a pinned dependency of ge-core, which the CLI depends on, so it is
    # always importable here (review note, PR 785).
    from harbor.publisher.packager import Packager

    root = task_dir.resolve()
    files = Packager.collect_files(root)
    if (root / ".gitignore").is_file():
        # The server selects files by this policy too, so it travels with them.
        files = sorted([*files, root / ".gitignore"], key=lambda f: f.relative_to(root))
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
    login: Login, client: httpx.Client, bundle: bytes, label: str | None
) -> dict[str, Any]:
    """POST packed skill folders to `/skill-overlays`; returns the stored overlay."""
    response = client.post(
        f"{login.url}/skill-overlays",
        headers={**login.headers, "Content-Type": "application/gzip"},
        params={"label": label} if label else None,
        content=bundle,
    )
    if response.status_code != 201:
        raise PushRefused(f"upload refused: {_detail(response)}")
    return response.json()


def upload(
    login: Login, client: httpx.Client, task_dir: Path, bundle: bytes
) -> dict[str, Any]:
    """POST the packed *bundle* of *task_dir* to `/bundles`; returns the response."""
    response = client.post(
        f"{login.url}/bundles",
        headers=login.headers,
        files={"bundle": (f"{task_dir.name}.tar.gz", bundle, "application/gzip")},
    )
    if response.status_code not in (200, 201):
        raise PushRefused(f"{task_dir.name}: upload refused: {_detail(response)}")
    return response.json()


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
