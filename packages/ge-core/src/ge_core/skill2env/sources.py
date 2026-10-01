"""Bounded, non-executing intake of pinned public skills and uploaded bundles."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import shutil
import stat
import tempfile
import zipfile
from functools import lru_cache
from pathlib import Path, PurePosixPath
from typing import Literal
from urllib.parse import quote, unquote, urlsplit

import httpx
import yaml

from ge_core.config import get_settings
from ge_core.ports.storage import ObjectStorage
from ge_core.skill2env.contracts import (
    MAX_SOURCE_BYTES,
    MAX_SOURCE_FILES,
    MAX_UPLOAD_BYTES,
    UPSTREAM_REVISION,
    SkillSource,
)

_CATALOG = Path(__file__).with_name("skillhub.json")
_GITHUB_COMPONENT = re.compile(r"[A-Za-z0-9_.-]+")


def safe_path(value: str) -> PurePosixPath:
    """Accept normalized relative file paths with no archive escape semantics."""
    path = PurePosixPath(value)
    if (
        not value
        or "\\" in value
        or "\x00" in value
        or path.is_absolute()
        or any(part in {"", ".", ".."} for part in value.split("/"))
        or ":" in path.parts[0]
    ):
        raise ValueError("skill path must be a canonical relative path")
    return path


def github_location(url: str) -> tuple[str, str, str, str]:
    """Parse a credential-free GitHub repository, tree, or SKILL.md URL."""
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or parsed.netloc != "github.com"
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("use a public HTTPS GitHub URL without credentials")
    parts = unquote(parsed.path).strip("/").split("/")
    if len(parts) < 2 or not all(_GITHUB_COMPONENT.fullmatch(p) for p in parts[:2]):
        raise ValueError("GitHub URL must name an owner and repository")
    owner, repository = parts[:2]
    if len(parts) == 2:
        return owner, repository.removesuffix(".git"), "HEAD", ""
    if len(parts) < 4 or parts[2] not in {"tree", "blob"}:
        raise ValueError("use a repository or skill-folder GitHub URL")
    safe_path("/".join(parts[3:]))
    return owner, repository, parts[3], "/".join(parts[4:])


def intake_root() -> Path:
    """Keep disposable source files beneath the configured bundle root."""
    parent = get_settings().bundle_root / "skill2env-intake"
    parent.mkdir(parents=True, exist_ok=True)
    return parent


async def _read_url(
    client: httpx.AsyncClient, url: str, limit: int, destination: Path
) -> int:
    """Stream a bounded fixed-origin object to disk without proxy or redirects."""
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or parsed.netloc not in {"api.github.com", "raw.githubusercontent.com"}
        or parsed.username
        or parsed.password
    ):
        raise ValueError("unsupported skill download origin")
    count = 0
    try:
        async with client.stream("GET", url) as response:
            response.raise_for_status()
            value = response.headers.get("content-length")
            if value is not None and int(value) > limit:
                raise ValueError("skill download exceeds its byte limit")
            with destination.open("wb") as output:
                async for chunk in response.aiter_bytes(chunk_size=65536):
                    count += len(chunk)
                    if count > limit:
                        raise ValueError("skill download exceeds its byte limit")
                    output.write(chunk)
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        if status == 404:
            message = "repository, ref or path not found or not public"
        elif status in {403, 429}:
            message = "GitHub rate limit reached; upload the skill ZIP instead"
        else:
            message = "GitHub source download failed; upload the skill ZIP instead"
        raise ValueError(message) from None
    except httpx.HTTPError:
        raise ValueError(
            "GitHub did not respond; upload the skill ZIP instead"
        ) from None
    return count


async def _json_url(client: httpx.AsyncClient, url: str) -> dict:
    """Parse bounded GitHub inventory metadata from its temporary disk spool."""
    with tempfile.TemporaryDirectory(dir=intake_root()) as temporary:
        path = Path(temporary) / "metadata.json"
        await _read_url(client, url, MAX_UPLOAD_BYTES, path)
        try:
            with path.open(encoding="utf-8") as handle:
                payload = json.load(handle)
        except (ValueError, UnicodeError):
            raise ValueError("GitHub returned invalid repository metadata") from None
    if not isinstance(payload, dict):
        raise ValueError("GitHub returned invalid repository metadata")
    return payload


async def preview_github(
    storage: ObjectStorage,
    url: str,
    skill_path: str | None = None,
    *,
    _license_files: dict[str, Path] | None = None,
) -> list[SkillSource]:
    """Snapshot selected GitHub skill folders at one immutable repository commit."""
    owner, repository, ref, folder = github_location(url)
    if skill_path is not None:
        folder = str(safe_path(skill_path)) if skill_path else ""
    if folder.endswith("/SKILL.md") or folder == "SKILL.md":
        folder = str(PurePosixPath(folder).parent)
        if folder == ".":
            folder = ""
    origin = f"https://api.github.com/repos/{owner}/{repository}"
    with tempfile.TemporaryDirectory(dir=intake_root()) as temporary:
        async with httpx.AsyncClient(
            timeout=30, follow_redirects=False, trust_env=False
        ) as client:
            commit = await _json_url(client, f"{origin}/commits/{quote(ref, safe='')}")
            revision = commit.get("sha")
            if (
                not isinstance(revision, str)
                or re.fullmatch(r"[0-9a-f]{40}", revision) is None
            ):
                raise ValueError("GitHub did not resolve an immutable commit")
            tree = await _json_url(client, f"{origin}/git/trees/{revision}?recursive=1")
            if tree.get("truncated"):
                raise ValueError(
                    "repository inventory is too large; upload the skill ZIP"
                )
            prefix = folder + "/" if folder else ""
            entries = [
                entry
                for entry in tree.get("tree", [])
                if isinstance(entry, dict)
                and str(entry.get("path", "")).startswith(prefix)
                and entry.get("type") == "blob"
            ]
            if not entries or len(entries) > MAX_SOURCE_FILES:
                raise ValueError("skill folder is missing or exceeds the file limit")
            if any(entry.get("mode") == "120000" for entry in entries):
                raise ValueError("GitHub skill folders cannot contain symlinks")
            if sum(int(entry.get("size", 0)) for entry in entries) > MAX_SOURCE_BYTES:
                raise ValueError("skill folder exceeds 128 MiB")
            ancestors = (
                {PurePosixPath(folder).parent, *PurePosixPath(folder).parents}
                if folder
                else set()
            )
            license_entries = [
                entry
                for entry in tree.get("tree", [])
                if isinstance(entry, dict)
                and entry.get("type") == "blob"
                and PurePosixPath(entry.get("path", "")).parent in ancestors
                and PurePosixPath(entry.get("path", ""))
                .name.upper()
                .startswith(("LICENSE", "COPYING", "NOTICE"))
            ]
            files: dict[str, Path] = {}
            budget = MAX_SOURCE_BYTES
            semaphore = asyncio.Semaphore(4)

            async def download(entry: dict) -> None:
                """Fetch a regular frozen blob within the shared budget."""
                nonlocal budget
                relative = str(safe_path(str(entry["path"])[len(prefix) :]))
                if entry.get("mode") not in {"100644", "100755"}:
                    raise ValueError("unsupported GitHub file mode")
                remote = (
                    f"https://raw.githubusercontent.com/{owner}/{repository}/{revision}/"
                    + quote(entry["path"], safe="/")
                )
                async with semaphore:
                    path = (
                        Path(temporary)
                        / hashlib.sha256(entry["path"].encode()).hexdigest()
                    )
                    size = await _read_url(
                        client,
                        remote,
                        min(
                            MAX_SOURCE_BYTES,
                            int(entry.get("size", MAX_SOURCE_BYTES)) + 1,
                        ),
                        path,
                    )
                    if size != int(entry.get("size", size)):
                        raise ValueError("GitHub file size differs from its inventory")
                    budget -= size
                    if budget < 0:
                        raise ValueError("skill folder exceeds 128 MiB")
                    files[relative] = path

            try:
                async with asyncio.TaskGroup() as tasks:
                    for entry in entries:
                        tasks.create_task(download(entry))
            except* ValueError as errors:
                raise ValueError(str(errors.exceptions[0])) from None
            for entry in license_entries:
                if (
                    entry.get("mode") not in {"100644", "100755"}
                    or int(entry.get("size", 0)) > 1024**2
                ):
                    raise ValueError("unsupported source license file")
                remote = (
                    f"https://raw.githubusercontent.com/{owner}/{repository}/{revision}/"
                    + quote(entry["path"], safe="/")
                )
                path = Path(temporary) / ("license-" + str(id(entry)))
                size = await _read_url(client, remote, 1024**2, path)
                budget -= size
                if budget < 0:
                    raise ValueError("skill folder exceeds 128 MiB")
                files["source-licenses/" + str(safe_path(entry["path"]))] = path
        if _license_files:
            files.update(_license_files)
        if (
            sum(path.stat().st_size for path in files.values()) > MAX_SOURCE_BYTES
            or len(files) > MAX_SOURCE_FILES
        ):
            raise ValueError("skill folder exceeds its source limits")
        return await _snapshots(storage, files, "github", url, revision, folder)


async def preview_upload(
    storage: ObjectStorage, data: bytes | Path
) -> list[SkillSource]:
    """Extract a bounded disk-spooled ZIP into separate immutable skill snapshots."""
    with tempfile.TemporaryDirectory(dir=intake_root()) as temporary:
        root = Path(temporary)
        if isinstance(data, bytes):
            archive_path = root / "upload.zip"
            if len(data) > MAX_UPLOAD_BYTES:
                raise ValueError("skill ZIP exceeds 32 MiB")
            archive_path.write_bytes(data)
        else:
            archive_path = data
        if archive_path.stat().st_size > MAX_UPLOAD_BYTES:
            raise ValueError("skill ZIP exceeds 32 MiB")
        files: dict[str, Path] = {}
        try:
            with zipfile.ZipFile(archive_path) as archive:
                entries = archive.infolist()
                if len(entries) > MAX_SOURCE_FILES:
                    raise ValueError("skill ZIP exceeds 10,000 entries")
                total = 0
                seen: set[str] = set()
                for index, entry in enumerate(entries):
                    relative = str(safe_path(entry.filename.rstrip("/")))
                    if relative in seen:
                        raise ValueError("skill ZIP contains duplicate paths")
                    seen.add(relative)
                    mode = entry.external_attr >> 16
                    if stat.S_ISLNK(mode) or stat.S_IFMT(mode) not in {
                        0,
                        stat.S_IFREG,
                        stat.S_IFDIR,
                    }:
                        raise ValueError("skill ZIP contains a symlink or special file")
                    if entry.flag_bits & 1:
                        raise ValueError("encrypted skill ZIPs are unsupported")
                    if entry.is_dir():
                        continue
                    total += entry.file_size
                    if total > MAX_SOURCE_BYTES:
                        raise ValueError("expanded skill ZIP exceeds 128 MiB")
                    path = root / f"file-{index}"
                    count = 0
                    with archive.open(entry) as source, path.open("wb") as output:
                        while chunk := source.read(65536):
                            count += len(chunk)
                            if count > entry.file_size:
                                raise ValueError(
                                    "skill ZIP file size differs from its inventory"
                                )
                            output.write(chunk)
                    if count != entry.file_size:
                        raise ValueError(
                            "skill ZIP file size differs from its inventory"
                        )
                    files[relative] = path
        except (zipfile.BadZipFile, RuntimeError, OSError) as exc:
            raise ValueError("upload a valid unencrypted skill ZIP") from exc
        return await _snapshots(storage, files, "upload", None, None, "")


def _metadata(path: Path) -> dict[str, str]:
    """Guard exactly the delimiter semantics used by upstream before it parses YAML."""
    if path.stat().st_size > 1024**2:
        raise ValueError("SKILL.md exceeds 1 MiB")
    lines: list[str] = []
    size = 0
    try:
        with path.open(encoding="utf-8") as handle:
            if handle.readline().strip() != "---":
                return {}
            for line in handle:
                if line.strip() == "---":
                    break
                size += len(line.encode("utf-8"))
                if size > 16384:
                    raise ValueError(
                        "skill frontmatter cannot contain aliases or exceed 16 KiB"
                    )
                lines.append(line)
            else:
                raise ValueError("skill frontmatter is missing its closing delimiter")
    except UnicodeError:
        raise ValueError("SKILL.md must be UTF-8 text") from None
    frontmatter = "".join(lines)
    try:
        if any(
            isinstance(token, (yaml.tokens.AnchorToken, yaml.tokens.AliasToken))
            for token in yaml.scan(frontmatter)
        ):
            raise ValueError("skill frontmatter cannot contain YAML aliases")
        value = yaml.safe_load(frontmatter)
    except yaml.YAMLError as exc:
        raise ValueError("skill frontmatter is invalid YAML") from exc
    if not isinstance(value, dict):
        return {}
    return {
        key: item[:4000]
        for key, item in value.items()
        if key in {"name", "description", "license"} and isinstance(item, str)
    }


async def _snapshots(
    storage: ObjectStorage,
    files: dict[str, Path],
    kind: Literal["github", "upload", "skillhub"],
    url: str | None,
    revision: str | None,
    folder: str,
) -> list[SkillSource]:
    """Store each discovered skill's own subtree as an immutable layered snapshot."""
    from ge_core.skill2env._upstream.bundle import load_skill_bundle

    roots = sorted(
        PurePosixPath(name).parent
        for name in files
        if PurePosixPath(name).name == "SKILL.md"
    )
    if not roots:
        raise ValueError("source contains no SKILL.md")
    sources: list[SkillSource] = []
    for root in roots:
        with tempfile.TemporaryDirectory(dir=intake_root()) as temporary:
            selected = {
                str(PurePosixPath(name).relative_to(root)): content
                for name, content in files.items()
                if PurePosixPath(name).is_relative_to(root)
            }
            selected.update(
                {
                    name: data
                    for name, data in files.items()
                    if name.startswith("source-licenses/")
                }
            )
            for name, content in files.items():
                license_path = PurePosixPath(name)
                if (
                    license_path.parent != root
                    and root.is_relative_to(license_path.parent)
                    and license_path.name.upper().startswith(
                        ("LICENSE", "COPYING", "NOTICE")
                    )
                ):
                    selected[f"source-licenses/{name}"] = content
            metadata = _metadata(selected["SKILL.md"])
            directory = Path(temporary)
            for name, content in selected.items():
                path = directory.joinpath(*safe_path(name).parts)
                path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(content, path)
                if path.suffix == ".sh":
                    path.chmod(0o755)
            bundle = load_skill_bundle(directory)
            stored = await storage.put_dir_layered(directory)
            relative = "/".join(
                part for part in (folder, root.as_posix()) if part and part != "."
            )
            sources.append(
                SkillSource(
                    source_kind=kind,
                    source_url=url,
                    source_revision=revision,
                    skill_path=relative,
                    name=metadata.get("name") or root.name or "skill",
                    description=metadata.get("description", ""),
                    license=metadata.get("license", "unknown"),
                    manifest_digest=stored.digest,
                    bundle_digest=bundle.digest,
                    file_count=len(selected),
                    size_bytes=sum(path.stat().st_size for path in selected.values()),
                )
            )
    return sources


@lru_cache(maxsize=1)
def _catalog() -> list[dict]:
    """Read the shipped inventory at the same revision as the converter."""
    return json.loads(_CATALOG.read_text(encoding="utf-8"))


def search_skillhub(
    query: str = "", limit: int = 50, offset: int = 0
) -> tuple[list[dict], int]:
    """Search curated source metadata without fetching or executing skill content."""
    if not 1 <= limit <= 100 or offset < 0 or len(query) > 200:
        raise ValueError("invalid SkillHub page")
    search = query.casefold()
    rows = [
        row
        for row in _catalog()
        if search in (row["name"] + " " + row["description"]).casefold()
    ]
    return rows[offset : offset + limit], len(rows)


async def preview_skillhub(storage: ObjectStorage, path: str) -> list[SkillSource]:
    """Fetch one curated skill from the pinned NVIDIA snapshot, preserving licenses."""
    row = next((item for item in _catalog() if item["path"] == path), None)
    if row is None:
        raise ValueError("unknown skill in the pinned SkillHub inventory")
    licenses = {
        "source-licenses/" + name: Path(__file__).parent.joinpath(
            *safe_path(name).parts
        )
        for name in row.get("license_files", [])
    }
    sources = await preview_github(
        storage,
        f"https://github.com/NVlabs/Skill2Env/tree/{UPSTREAM_REVISION}/{path}",
        _license_files=licenses,
    )
    return [
        source.model_copy(update={"source_kind": "skillhub", "license": row["license"]})
        for source in sources
    ]
