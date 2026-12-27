"""Authenticate and upload tasks with a stored, owner-readable CLI credential."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import re
import subprocess
import tarfile
import tempfile
import time
import tomllib
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from itertools import batched, groupby
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from ge_cli import COMMAND
from ge_cli._workflow_state import config_homes
from ge_cli_core.harbor.publishable_files import collect_publishable_files
from ge_cli_core.harbor.safe_read import MAX_INGEST_JSON_BYTES, read_confined_bytes
from ge_cli_core.harbor.task_identity import qualified_upload_toml
from ge_cli_core.job_history import history_member, job_trials
from ge_cli_core.repo_manifest import (
    LAUNCHER_LINE,
    MANIFEST_NAMES,
    MAX_MANIFEST_BYTES,
    ManifestInvalid,
    RepoManifest,
    WorkflowManifest,
    package_names,
    package_version,
    parse_manifest,
)

# `key_prefix` is re-exported for `se push` and `se skills push`.
from ge_cli_core.secret_scan import DEFAULT_KEY_PREFIX as DEFAULT_KEY_PREFIX
from ge_cli_core.secret_scan import (
    AllowWorkSpent,
    Findings,
    add_finding,
    allow_limits_refusal,
    platform_key,
    scan_file,
    task_toml_refusal,
    toml_secrets,
)
from ge_cli_core.secret_scan import key_prefix as key_prefix
from ge_cli_core.task_layout import (
    COMPOSE_FILENAMES,
    MAX_BUNDLE_BYTES,
    MAX_BUNDLE_DECOMPRESSED_BYTES,
    MAX_BUNDLE_ENTRIES,
    MAX_SKILL_OVERLAY_BYTES,
    SKILL_FILE,
    is_skill_folder,
)
from ge_cli_core.task_path import FileTooLarge
from ge_cli_core.team import linked_path, plugin_sources

#: Where `se auth` keeps the URL and key; `SE_CONFIG_HOME`, or the older
#: `GE_CONFIG_HOME`, moves it (tests, CI).
CONFIG_NAME = "auth.json"
#: The web bridge path; a URL ending in it maps back to the site for task links.
BRIDGE_PATH = "/api/ge"
_TIMEOUT = httpx.Timeout(30.0, read=600.0, write=600.0)
#: Bytes of a file read, hashed or sent at a time.
UPLOAD_CHUNK_BYTES = 8 * 1024 * 1024
#: Times one file is sent to storage before the push gives up on it.
_UPLOAD_ATTEMPTS = 4
#: A signed upload target lasts 15 minutes; one older than this is asked for again.
_TARGET_FRESH_SECONDS = 600.0
#: The platform takes an upload with no request for ten minutes as abandoned.
_QUIET_SECONDS = 240.0
#: The web bridge takes no larger request from an API key, bar a packed upload.
_LIST_BYTES = 1024 * 1024
#: A GitHub repository as `se push --repo` takes it: its https URL or git's SSH form,
#: `.git` optional; no leading, trailing or doubled owner hyphen; name not `.` or `..`.
# Review finding shown invalid: `ssh://` and `www.` are refused on purpose; owners get
# no length cap and names like `.git` no ban, as they only read as not connected.
_GITHUB_REPO = re.compile(
    r"^(?:https://github\.com/|git@github\.com:)"
    r"(?P<name>[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*/(?!\.{1,2}(?:\.git)?/?$)"
    r"[A-Za-z0-9._-]+?)(?:\.git)?/?$"
)
#: The Settings page that connects a repository, so Import evals can refresh its tasks.
REPOSITORIES_PAGE = "/settings?section=repositories"


class _Dropped(Exception):
    """One file's upload to storage failed in a way worth trying again."""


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

    def page_link(self, path: str) -> str:
        """*path* on the site, or off the API URL when it is not the bridge."""
        if self.url.endswith(BRIDGE_PATH):
            return f"{self.url[: -len(BRIDGE_PATH)]}{path}"
        return f"{self.url}{path}"

    def task_link(self, task_id: str) -> str:
        """The task's page on the site, or its API path off the bridge."""
        return self.page_link(f"/tasks/{task_id}")


def _config_homes() -> list[Path]:
    """The folders a login is read from, newest name first."""
    return config_homes()


def config_path() -> Path:
    """Where `se auth` writes the login."""
    return _config_homes()[0] / CONFIG_NAME


def login_path() -> Path:
    """The stored login's file: the newest-named folder holding one, else where
    `se auth` would write it."""
    paths = [home / CONFIG_NAME for home in _config_homes()]
    return next((path for path in paths if path.is_file()), paths[0])


def save_login(login: Login) -> Path:
    """Write the login readable by its owner only."""
    path = config_path()
    # Review finding shown invalid: a linked key lands in a file another tool
    # manages, so the login must refuse the symlink.
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(path, flags, 0o600)
    except OSError as exc:
        if path.is_symlink():
            raise PushRefused(
                f"{path} is a symlink; remove it and sign in again"
            ) from exc
        raise PushRefused(f"cannot write {path}: {exc.strerror}") from exc
    # O_CREAT's mode binds only a new file; narrow an existing one before the key lands.
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w") as handle:
        json.dump({"url": login.url, "key": login.key}, handle)
    return path


def load_login() -> Login:
    """The stored login, or `PushRefused` telling the user to run `se auth`."""
    path = login_path()
    try:
        raw = json.loads(path.read_text())
        return Login(url=raw["url"], key=raw["key"])
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise PushRefused(f"no login at {path}; run `{COMMAND} auth` first") from exc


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
            f"{login.url}/identity/current answered, but not an SE identity"
        )
    return user


def _collection_path(path: Path, relative: str, field: str) -> Path:
    """Keep both parts of collection discovery on unlinked repository paths."""
    # task_dirs resolves the CLI argument '.' before collection discovery.
    candidate = path / relative
    if linked_path(path, relative) or not candidate.resolve().is_relative_to(path):
        raise PushRefused(f"{field} must stay inside the repository without links")
    return candidate


def _collection(
    path: Path, selected: Path | None = None
) -> tuple[RepoManifest | None, str]:
    """Select a committed collection when the author declares one."""
    for name in MANIFEST_NAMES:
        manifest = _collection_path(path, name, name)
        if not manifest.is_file():
            continue
        with manifest.open("rb") as stream:
            raw = stream.read(MAX_MANIFEST_BYTES + 1)
        try:
            collection = parse_manifest(raw)
        except WorkflowManifest:
            continue
        except ManifestInvalid as exc:
            if selected is not None:
                continue
            raise PushRefused(f"{name}: {exc}") from exc
        if collection.tasks and collection.tasks.kind == "team-package":
            if selected is not None and not selected.is_relative_to(
                path / collection.tasks.root
            ):
                continue
            revision = (
                subprocess.run(
                    ["git", "rev-parse", "--verify", "HEAD"],
                    cwd=path,
                    capture_output=True,
                )
                .stdout.decode()
                .strip()
            )
            committed = subprocess.run(
                ["git", "cat-file", "blob", f"{revision}:./{name}"],
                cwd=path,
                capture_output=True,
            )
            if not revision or committed.returncode:
                raise PushRefused(f"commit {name} with the packages before pushing")
            pinned = parse_manifest(committed.stdout)
            if not pinned.tasks or pinned.tasks.kind != "team-package":
                raise PushRefused(
                    f"commit the package mapping in {name} before pushing"
                )
            return pinned, revision
        return collection, ""
    return None, ""


@dataclass(frozen=True)
class Package:
    """A committed launcher package, with its selected blobs in Git tree order."""

    repo: Path
    blobs: list[tuple[str, str, str]]


def _packages(
    repo: Path, root: Path, manifest: RepoManifest, revision: str
) -> dict[Path, Package]:
    """Read the committed tree once so a local install never becomes an upload."""
    collection = manifest.tasks
    assert collection is not None
    listing = subprocess.run(
        [
            "git",
            "--literal-pathspecs",
            "ls-tree",
            "-rz",
            revision,
            "--",
            collection.root,
        ],
        cwd=repo,
        capture_output=True,
    )
    if listing.returncode:
        raise PushRefused(f"cannot list committed packages in {repo}")
    files = {}
    for record in listing.stdout.split(b"\0"):
        if record:
            header, path = record.decode().split("\t", 1)
            mode, _, sha = header.split()
            files[(repo / path).relative_to(root).as_posix()] = (mode, sha)
    packages = {root / name: Package(repo, []) for name in package_names(set(files))}
    for name, (mode, sha) in files.items():
        child, _, path = name.partition("/")
        package = packages.get(root / child)
        if package is None or not path or path == manifest.gate.evidence:
            continue
        if dest := collection.package_path(path):
            if mode not in {"100644", "100755"}:
                raise PushRefused(f"cannot publish a link or submodule: {name}")
            package.blobs.append((dest, mode, sha))
    return packages


@contextmanager
def staged(path: Path, package: Package | None) -> Iterator[Path]:
    """Expose the exact committed bytes to the existing scanner and uploader."""
    if package is None:
        yield path
        return
    from ge_cli import _task_archive

    cache = Path.home() / ".cache" / "general-environments" / "tmp"
    cache.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (
        tempfile.TemporaryDirectory(prefix="se-package-", dir=cache) as temp,
        tempfile.TemporaryFile(dir=temp) as requests,
    ):
        root = Path(temp) / path.name
        names = _task_archive._ArchivePathIndex()
        for _, _, sha in package.blobs:
            requests.write(f"{sha}\n".encode())
        requests.seek(0)
        digests = []
        with subprocess.Popen(
            ["git", "cat-file", "--batch"],
            cwd=package.repo,
            stdin=requests,
            stdout=subprocess.PIPE,
        ) as git:
            assert git.stdout is not None
            total = 0
            for name, mode, sha in package.blobs:
                relative = _task_archive.canonical_member_path(name, is_dir=False)
                names.record(relative, is_dir=False)
                header = git.stdout.readline().decode().split()
                if header[:2] != [sha, "blob"]:
                    raise PushRefused(f"cannot read {name} from Git")
                size = int(header[2])
                total += size
                if total > MAX_BUNDLE_DECOMPRESSED_BYTES:
                    raise PushRefused("the task unpacks past what the server accepts")
                dest = root / relative
                dest.parent.mkdir(parents=True, exist_ok=True)
                body = git.stdout.read(size)
                dest.write_bytes(body)
                if name != "task.toml":
                    digests.append((name, "sha256:" + hashlib.sha256(body).hexdigest()))
                if git.stdout.read(1) != b"\n":
                    raise PushRefused(f"incomplete Git blob for {name}")
                dest.chmod(int(mode, 8) & 0o777)
        task = root / "task.toml"
        task.write_bytes(package_version(task.read_bytes(), digests))
        yield root


def task_dirs(paths: list[Path]) -> list[Path]:
    """List task and package directories in publication order."""
    return list(push_targets(paths))


def push_targets(paths: list[Path]) -> dict[Path, Package | None]:
    """Collect ordinary task folders and packages named by a repository manifest."""
    found: dict[Path, Package | None] = {}
    for path in paths:
        path = path.resolve()
        repo = next((p for p in (path, *path.parents) if (p / ".git").exists()), None)
        if repo and repo != path:
            mapping, revision = _collection(repo, path)
            if mapping and mapping.tasks and revision:
                root = _collection_path(repo, mapping.tasks.root, "tasks.root")
                packages = _packages(repo, root, mapping, revision)
                if path == root:
                    found.update(packages)
                    continue
                package = (
                    path.parent
                    if path.name == "task" and path.parent in packages
                    else path
                )
                if package in packages:
                    found[package] = packages[package]
                    continue
        if (path / "task.toml").is_file():
            found[path] = None
            continue
        manifest, revision = _collection(path)
        if manifest and manifest.tasks:
            root = _collection_path(path, manifest.tasks.root, "tasks.root")
            if manifest.tasks.kind == "team-package":
                found.update(_packages(path, root, manifest, revision))
                continue
            path = root
        for folder, children, files in os.walk(path):
            if "task.toml" in files:
                found[Path(folder)] = None
                children.clear()
            else:
                children[:] = sorted(
                    d for d in children if d not in {".git", ".venv", ".eval-venv"}
                )
    if not found:
        raise PushRefused("no task.toml under " + ", ".join(map(str, paths)))
    return found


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


@contextmanager
def gate_task(task_dir: Path, bundle: bytes, user_id: str) -> Iterator[Path]:
    """Run Harbor on a qualified copy of the checked pack if its name was bare."""
    original = (task_dir / "task.toml").read_bytes()
    qualified = qualified_upload_toml(original, user_id)
    if qualified == original:
        yield task_dir
        return

    from ge_cli import _task_archive

    cache = Path.home() / ".cache" / "general-environments" / "tmp"
    cache.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.TemporaryDirectory(prefix="se-gate-task-", dir=cache) as temp:
        archive = Path(temp) / "task.tar.gz"
        archive.write_bytes(bundle)
        root = Path(temp) / "checked" / task_dir.name
        root.mkdir(parents=True)
        _task_archive._extract_archive(archive, root)
        declaration = root / "task.toml"
        if declaration.read_bytes() != original:
            raise PushRefused("task.toml changed after packing")
        declaration.write_bytes(qualified)
        yield root


def publishable_files(root: Path) -> list[Path]:
    """Harbor's publishable files under *root*, plus its `.gitignore`, in path order."""
    root = root.resolve()
    task = root / "task.toml"
    plugins: tuple[str, ...] = ()
    if (
        task.is_file()
        and not task.is_symlink()
        and not task_toml_refusal(task.stat().st_size)
    ):
        data = task.read_bytes()
        if not task_toml_refusal(len(data), data):
            plugins = plugin_sources(data)
    for name in plugins:
        directory = root / name
        if (
            not directory.resolve().is_relative_to(root.resolve())
            or not directory.is_dir()
        ):
            raise PushRefused(
                f"team plugin must be a directory inside the task: {name}"
            )
        if linked_path(root, name):
            raise PushRefused(f"team plugin cannot follow a link: {name}")
    files = [
        p
        for p in collect_publishable_files(root, extra_dirs=plugins)
        if not p.is_relative_to(root / "jobs")
    ]
    for path in files:
        if (
            plugins
            and path.is_symlink()
            and any(path.is_relative_to(root / name) for name in plugins)
        ):
            raise PushRefused(
                f"team plugin cannot follow a link: {path.relative_to(root)}"
            )
    if (root / ".gitignore").is_file():
        # The server selects files by this policy too, so it travels with them.
        files = sorted([*files, root / ".gitignore"], key=lambda f: f.relative_to(root))
    return files


def _member(archive: tarfile.TarFile, path: Path, name: str) -> tarfile.TarInfo:
    """*path*'s tar header as *name*, owner and times zeroed. A second hard link to a
    file already packed is written as the file it is, never as a link member."""
    info = archive.gettarinfo(path, name)
    if info.islnk():
        info.type, info.linkname, info.size = tarfile.REGTYPE, "", path.stat().st_size
    info.uid = info.gid = 0
    info.uname = info.gname = ""
    info.mtime = 0
    return info


def pack(task_dir: Path, *, package: bool = False) -> bytes:
    """Harbor's publishable files as a deterministic .tar.gz, owner and times zeroed."""
    root = task_dir.resolve()
    files = (
        sorted(p for p in root.rglob("*") if p.is_file())
        if package
        else publishable_files(root)
    )
    return _archive(root, files)


def _archive(
    root: Path, files: list[Path], whole: Callable[[str], bool] = lambda _: True
) -> bytes:
    """*files* of *root* as a deterministic .tar.gz; a file not *whole* goes empty."""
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
            info = _member(archive, path, path.relative_to(root).as_posix())
            if not whole(info.name):
                info.size = 0
                archive.addfile(info)
                continue
            with path.open("rb") as handle:
                archive.addfile(info, handle)
    return sink.getvalue()


def _sheet_file(name: str) -> bool:
    """Whether the start sheet always reads *name*: task.toml, a Dockerfile, a Compose
    file. The server asks for any other recipe a Compose file names."""
    return name == "task.toml" or Path(name).name in ("Dockerfile", *COMPOSE_FILENAMES)


def unsent_start_sheet(
    login: Login, client: httpx.Client, task_dir: Path
) -> list[dict[str, Any]]:
    """The server's start sheet of *task_dir*, which uploads and stores nothing. A file
    goes with its contents only when the sheet reads it, else empty."""
    root = task_dir.resolve()
    files = publishable_files(root)

    def ask(whole: Callable[[str], bool]) -> dict[str, Any]:
        """The answer to the task's files, with contents for those *whole* picks."""
        bundle = _archive(root, files, whole)
        response = client.post(
            f"{login.url}/bundles/start-sheet",
            headers=login.headers,
            files={"bundle": (f"{task_dir.name}.tar.gz", bundle, "application/gzip")},
        )
        if response.status_code != 200:
            raise PushRefused(_detail(response))
        return dict(response.json())

    sheet = ask(_sheet_file)
    held = {p.relative_to(root).as_posix() for p in files if p.stat().st_size}
    if more := {name for name in sheet["unread"] if name in held}:
        sheet = ask(lambda name: _sheet_file(name) or name in more)
    return list(sheet["lines"])


def with_launcher(lines: list[dict[str, Any]], task_dir: Path) -> list[dict[str, Any]]:
    """*lines*, plus the launcher's for a `start.sh` in or beside *task_dir*: a push
    sends neither, so the server cannot say it."""
    root = task_dir.resolve()
    said = any(line["heading"] == LAUNCHER_LINE["heading"] for line in lines)
    # Review finding shown invalid (look in `team/launcher` too): only a stored version
    # has that folder. On disk a package keeps `start.sh` beside `task/`, and
    # `restore_package` puts a pulled one back so.
    if said or not any((at / "start.sh").is_file() for at in (root, root.parent)):
        return lines
    return [*lines, dict(LAUNCHER_LINE)]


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
                with path.open("rb") as handle:
                    archive.addfile(_member(archive, path, name), handle)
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


def refresh_models(
    login: Login, client: httpx.Client, credential_id: str | None
) -> list[tuple[str, str, str]]:
    """Ask the platform to list your sign-ins' models again (only `credential_id`'s
    when named); returns `(label, harness, version)` per listing it queued."""
    if credential_id is None:
        listed = client.get(f"{login.url}/settings/credentials", headers=login.headers)
        if listed.status_code != 200:
            raise PushRefused(f"credentials refused: {_detail(listed)}")
        targets = [(row["credential_id"], row["label"]) for row in listed.json()]
    else:
        targets = [(credential_id, credential_id)]
    queued: list[tuple[str, str, str]] = []
    for target, label in targets:
        response = client.post(
            f"{login.url}/settings/credentials/{target}/models/refresh",
            headers=login.headers,
        )
        if response.status_code != 200:
            raise PushRefused(f"refresh refused for {label}: {_detail(response)}")
        queued.extend(
            (label, row["harness"], row["version"])
            for row in response.json()["requested"]
        )
    return queued


def bundle_files(bundle: bytes) -> list[dict[str, Any]]:
    """The files of a packed *bundle* as an upload session lists them: path, sha256,
    size and whether it is executable, so the list is of the bytes that were checked."""
    listed = []
    with tarfile.open(fileobj=io.BytesIO(bundle), mode="r:gz") as archive:
        for member in archive:
            body = archive.extractfile(member) if member.isreg() else None
            if body is None:
                # Left out of the list it would be left out of the task, unnoticed.
                raise PushRefused(
                    f"{member.name} is not a regular file; nothing uploaded"
                )
            digest = hashlib.sha256()
            while chunk := body.read(UPLOAD_CHUNK_BYTES):
                digest.update(chunk)
            listed.append(
                {
                    "path": member.name,
                    "digest": f"sha256:{digest.hexdigest()}",
                    "size": member.size,
                    "executable": bool(member.mode & 0o111),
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
    bundle: bytes | None = None,
) -> dict[str, Any]:
    """Upload *task_dir* through an upload session: list the files of *bundle*, the pack
    that was checked, send those the server lacks to storage, then finalize."""
    # Reviewed: the pack is what the local scan and gate read, so its 256 MiB cap still
    # bounds a push; a session's 2 GiB is for what those bytes unpack to.
    bundle = pack(task_dir) if bundle is None else bundle
    # The list is the checked pack's, so finalize refuses a file changed on disk since.
    files = bundle_files(bundle)
    metadata = {"task": _task_name(task_dir), "allow": allow or []}
    listing = json.dumps({**metadata, "files": files}).encode()
    if len(listing) > _LIST_BYTES:
        # A list the bridge would refuse goes as one packed upload instead.
        return _upload_packed(login, client, task_dir, allow, bundle)
    return upload_files(login, client, task_dir, files, metadata)


def history_files(root: Path) -> list[dict[str, Any]]:
    """List raw Harbor jobs on disk separately from the committed task."""
    jobs = root / "jobs"
    if jobs.is_symlink() or not jobs.is_dir():
        return []
    files = {
        path.relative_to(root).as_posix(): path
        for path in jobs.rglob("*")
        if not path.is_symlink() and path.is_file()
    }
    selected = job_trials(files)
    grades = set()
    for job, trials in selected.items():
        for trial in trials:
            lock = files.get(f"jobs/{job}/{trial}/lock.json")
            if lock:
                try:
                    doc = json.loads(
                        read_confined_bytes(
                            lock, root=root, max_bytes=MAX_INGEST_JSON_BYTES
                        )
                    )
                except (FileTooLarge, ValueError, RecursionError):
                    continue
                source = doc.get("source_trial") if isinstance(doc, dict) else None
                if isinstance(source, dict) and source.get("action") == "regrade":
                    grades.add(job)
                    break
    listed = []
    for name, path in sorted(files.items()):
        if not history_member(name, selected):
            continue
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256")
            stat = os.fstat(stream.fileno())
        listed.append(
            {
                "path": name,
                "digest": "sha256:" + digest.hexdigest(),
                "size": stat.st_size,
                "executable": bool(stat.st_mode & 0o111),
            }
        )
    # Finalize execution jobs before regrades even when sessions split them.
    return sorted(listed, key=lambda f: f["path"].split("/")[1] in grades)


def history_batches(
    files: list[dict[str, Any]], metadata: dict[str, Any]
) -> Iterator[list[dict[str, Any]]]:
    """Split the execution-first inventory between whole jobs."""
    empty = len(json.dumps({**metadata, "files": []}).encode())
    batch: list[dict[str, Any]] = []
    listed = empty
    entries = 1  # Only jobs/ is shared between distinct jobs.
    size = 0
    for job, members in groupby(files, key=lambda file: file["path"].split("/")[1]):
        group = list(members)
        # Drop the array brackets. json.dumps separates adjacent items with ", ".
        length = len(json.dumps(group).encode()) - 2
        content = sum(f["size"] for f in group)
        folders = {
            parent
            for f in group
            for parent in Path(f["path"]).parents
            if len(parent.parts) > 1
        }
        count = len(group) + len(folders)
        if (
            empty + length > _LIST_BYTES
            or content > MAX_BUNDLE_DECOMPRESSED_BYTES
            or count + 1 > MAX_BUNDLE_ENTRIES
        ):
            raise PushRefused(
                f"jobs/{job} exceeds one session ({length + empty} listing bytes, "
                f"{content} file bytes, {count + 1} entries). Reduce and retry."
            )
        if batch and (
            listed + 2 + length > _LIST_BYTES
            or size + content > MAX_BUNDLE_DECOMPRESSED_BYTES
            or entries + count > MAX_BUNDLE_ENTRIES
        ):
            yield batch
            batch = []
            size = 0
            listed = empty
            entries = 1
        entries += count
        listed += length + (2 if batch else 0)
        size += content
        batch.extend(group)
    if batch:
        yield batch


def upload_files(
    login: Login,
    client: httpx.Client,
    root: Path,
    files: list[dict[str, Any]],
    metadata: dict[str, Any],
    *,
    name: str | None = None,
) -> dict[str, Any]:
    """Upload listed files through targets, finalize, and cancel on failure."""
    name = name or root.name
    listing = json.dumps({**metadata, "files": files}).encode()
    if len(listing) > _LIST_BYTES:
        raise PushRefused("the upload file list exceeds what the platform accepts")
    opened = client.post(
        f"{login.url}/uploads",
        headers={**login.headers, "Content-Type": "application/json"},
        content=listing,
    )
    if opened.status_code != 201:
        raise PushRefused(f"{name}: upload refused: {_detail(opened)}")
    url = f"{login.url}/uploads/{opened.json()['session_id']}"
    session = _Session(login, client, url, name)
    try:
        start: int | None = 0
        while start is not None:
            page = session.targets(start)
            signed = time.monotonic()
            for target in page["items"]:
                _send_file(session, login, client, root, files, target, signed)
            start = page.get("next_start")
        done = client.post(f"{url}/finalize", headers=login.headers)
        if done.status_code not in (200, 201):
            raise PushRefused(f"{name}: upload refused: {_detail(done)}")
        return dict(done.json())
    except BaseException:
        # A failed or interrupted push frees its slot at once; a finalized session
        # answers not found and is left alone, as is a platform that cannot be reached.
        with suppress(httpx.HTTPError):
            client.delete(url, headers=login.headers)
        raise


def _upload_packed(
    login: Login,
    client: httpx.Client,
    task_dir: Path,
    allow: list[str] | None,
    bundle: bytes,
) -> dict[str, Any]:
    """POST the checked *bundle* to `/bundles`, which a task with too many files for
    a session's list still uses; its bytes pass through the web tier."""
    response = client.post(
        f"{login.url}/bundles",
        headers=login.headers,
        params={"allow": allow or []},
        files={"bundle": (f"{task_dir.name}.tar.gz", bundle, "application/gzip")},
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


def _send_file(
    session: _Session,
    login: Login,
    client: httpx.Client,
    task_dir: Path,
    files: list[dict[str, Any]],
    target: dict[str, Any],
    signed: float,
) -> None:
    """Send the file *target* names, signed at *signed*: again after a dropped upload,
    and to a target read afresh once the one in hand is older than a URL stays good."""
    for attempt in range(_UPLOAD_ATTEMPTS):
        if time.monotonic() - signed > _TARGET_FRESH_SECONDS:
            target = session.targets(int(target["ordinal"]), limit=1)["items"][0]
            signed = time.monotonic()
        path = task_dir / _own_file(files, target)
        try:
            return _send(login, client, path, target, session.alive)
        except _Dropped:
            if attempt + 1 == _UPLOAD_ATTEMPTS:
                raise PushRefused(
                    f"{path.name}: storage kept failing; push again"
                ) from None


def _send(
    login: Login,
    client: httpx.Client,
    path: Path,
    target: dict[str, Any],
    alive: Callable[[], None] = lambda: None,
) -> None:
    """Send one file to its target: an API PUT carrying the key, or a signed storage
    PUT that never sees it and calls *alive* between chunks."""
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
    if path.stat().st_size != size:
        raise PushRefused(f"{path.name} changed after it was checked; nothing uploaded")

    def chunks() -> Iterator[bytes]:
        """The file a chunk at a time, keeping the session active in between."""
        with path.open("rb") as handle:
            while chunk := handle.read(UPLOAD_CHUNK_BYTES):
                alive()
                yield chunk

    # The size header is in the signature: storage takes exactly *size* bytes or none.
    headers = {
        "x-goog-content-length-range": f"{size},{size}",
        "Content-Length": str(size),
    }
    try:
        response = client.put(url, content=chunks(), headers=headers)
    except httpx.TransportError as exc:
        raise _Dropped from exc
    # Storage's own retryable answers: a timed-out request, a rate limit, a 5xx.
    if response.status_code >= 500 or response.status_code in (408, 429):
        raise _Dropped
    if response.status_code not in (200, 201):
        raise PushRefused(
            f"{path.name}: storage refused the upload: {_detail(response)}"
        )


def _owned_benchmark(login: Login, http: httpx.Client, name: str) -> str | None:
    """Look up a private destination by exact name across My Benchmarks."""
    offset = 0
    while True:
        response = http.get(
            f"{login.url}/custom-benchmarks",
            headers=login.headers,
            params={"offset": offset},
        )
        if not response.is_success:
            raise PushRefused(_detail(response))
        page = response.json()
        for row in page["items"]:
            if row["name"] == name:
                if row["visibility"] != "private":
                    raise PushRefused(
                        f"{name!r} is public. Choose a private benchmark name."
                    )
                return str(row["benchmark_id"])
        offset += len(page["items"])
        if not page["items"] or offset >= page["total"]:
            return None


def _primary_key(tasks: Sequence[dict[str, Any]], field: str) -> str | None:
    """Match the site's most frequent primary key, breaking ties in upload order."""
    counts = Counter(
        term["key"] for task in tasks for term in task.get(field, []) if term["primary"]
    )
    return counts.most_common(1)[0][0] if counts else None


def _missing_labels(login: Login, http: httpx.Client, axes: list[str]) -> str:
    """Show the missing creation options with the site's current taxonomy keys."""
    flags = " and ".join(f"--benchmark-{axis}" for axis in axes)
    message = f"To create this benchmark, supply {flags}."
    try:
        response = http.get(
            f"{login.url}/custom-benchmarks/taxonomy", headers=login.headers
        )
        response.raise_for_status()
        for group in response.json()["axes"]:
            if group["axis"] in axes:
                keys = ", ".join(term["key"] for term in group["terms"])
                message += f"\n  --benchmark-{group['axis']}: {keys}"
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        message += " Could not load the available keys."
    return message


def to_benchmark(
    login: Login,
    http: httpx.Client,
    name: str,
    uploaded: list[dict[str, Any]],
    domain: str | None,
    capability: str | None,
) -> str:
    """Create or extend a private benchmark with the exact versions just uploaded."""
    benchmark_id = _owned_benchmark(login, http, name)
    tasks = list({task["task_id"]: task for task in uploaded}.values())
    root = f"{login.url}/custom-benchmarks"
    refs = ({"task_id": task["task_id"], "digest": task["digest"]} for task in tasks)
    # CustomBenchmarkCreate and AppendOwnedTasks accept 1,000 versions per request.
    for batch in batched(refs, 1000):
        payload: dict[str, Any] = {"tasks": batch}
        if benchmark_id is None:
            labels = {
                "domain": domain or _primary_key(tasks, "domains"),
                "capability": capability or _primary_key(tasks, "capabilities"),
            }
            missing = [axis for axis, key in labels.items() if not key]
            if missing:
                raise PushRefused(_missing_labels(login, http, missing))
            payload.update(name=name, visibility="private")
            payload.update({f"{axis}_keys": [key] for axis, key in labels.items()})
            url = root
        else:
            url = f"{root}/{benchmark_id}/tasks/append"
        response = http.post(url, headers=login.headers, json=payload)
        if not response.is_success:
            raise PushRefused(_detail(response))
        benchmark_id = response.json()["benchmark_id"]
    return login.page_link(f"/benchmarks/custom/{benchmark_id}")


def github_repo(url: str) -> str:
    """The `owner/name` a GitHub repository URL names, or `PushRefused`."""
    if match := _GITHUB_REPO.match(url):
        return match["name"]
    raise PushRefused(
        f"{url}: not a GitHub repository URL (https://github.com/<owner>/<repo>)"
    )


def connected_repo(login: Login, client: httpx.Client, full_name: str) -> str | None:
    """The caller's connected repository *full_name* as the platform stores its name,
    or None; GitHub names ignore case."""
    response = client.get(
        f"{login.url}/repo-sources",
        headers=login.headers,
        params={"full_name": full_name},
    )
    if response.status_code != 200:
        raise PushRefused(f"repositories refused: {_detail(response)}")
    # Review note (#1690 review): `--repo` is the author's word for where the tasks
    # come from; a push sends no repository name, so the CLI cannot check it.
    # Matched here too: a platform older than the filter lists its newest sources.
    wanted = full_name.casefold()
    try:
        rows = response.json()
        if not isinstance(rows, list):
            raise TypeError(type(rows).__name__)
        names = [str(row["full_name"]) for row in rows]
    except (ValueError, KeyError, TypeError) as exc:
        raise PushRefused("repositories answered, but not with a list") from exc
    return next((name for name in names if name.casefold() == wanted), None)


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
        detail = response.json()["detail"]
    except (ValueError, KeyError, TypeError):
        return f"HTTP {response.status_code}"
    return detail_text(detail)


def detail_text(detail: Any) -> str:
    """A refusal's `detail` in words: `<field>: <msg>` per field, else the value."""
    if (
        isinstance(detail, list)
        and detail
        and all(
            isinstance(entry, dict) and isinstance(entry.get("msg"), str)
            for entry in detail
        )
    ):
        return "; ".join(_refusal_part(entry) for entry in detail)
    return str(detail)


def _refusal_part(entry: dict[str, Any]) -> str:
    """One refused field as `<field>: <msg>`; `input` and `ctx` are never read."""
    loc = entry.get("loc")
    field = ".".join(str(part) for part in loc[1:]) if isinstance(loc, list) else ""
    message = entry["msg"].removeprefix("Value error, ")
    return f"{field}: {message}" if field else message


def archive_error_detail(response: httpx.Response) -> str:
    """Tell a caller how to retry a pull refused for lack of prepaid credit."""
    if response.status_code == 402:
        return (
            "The organization paying for this download has no prepaid credit left. "
            "Ask an owner to add credit in Settings → Usage, then retry."
        )
    return _detail(response)


#: httpx 0.28.1 reads no IPv6 address in NO_PROXY written `[::1]` or `::1/128`.
_IPV6_PATTERN = re.compile(r"^all://\*?\[([^\]/]*:[^\]/]*)(/\d+)?\]")


class _Client(httpx.Client):
    """An `httpx.Client` that reads the IPv6 forms of NO_PROXY."""

    def _get_proxy_map(self, proxy: Any, allow_env_proxies: bool) -> dict[str, Any]:
        """Repair keys from a private httpx method; the `httpx==0.28.1` pin and
        `test_client_reads_ipv6_no_proxy` guard it."""
        found = super()._get_proxy_map(proxy, allow_env_proxies)
        return {
            _IPV6_PATTERN.sub(r"all://[\1]\2", key): to for key, to in found.items()
        }


def client() -> httpx.Client:
    """An HTTP client with upload-sized timeouts."""
    return _Client(timeout=_TIMEOUT, follow_redirects=False)
