"""Bounded, non-executing intake of pinned public skills and uploaded bundles."""

from __future__ import annotations

import asyncio
import io
import json
import re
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


async def _read_url(client: httpx.AsyncClient, url: str, limit: int) -> bytes:
    """Fetch a bounded fixed-origin object without ambient proxy or redirects."""
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.hostname not in {
        "api.github.com",
        "raw.githubusercontent.com",
    }:
        raise ValueError("unsupported skill download origin")
    chunks: list[bytes] = []
    count = 0
    async with client.stream("GET", url) as response:
        response.raise_for_status()
        for value in [response.headers.get("content-length")]:
            if value is not None and int(value) > limit:
                raise ValueError("skill download exceeds its byte limit")
        async for chunk in response.aiter_bytes():
            count += len(chunk)
            if count > limit:
                raise ValueError("skill download exceeds its byte limit")
            chunks.append(chunk)
    return b"".join(chunks)


async def _json_url(client: httpx.AsyncClient, url: str) -> dict:
    """Read bounded GitHub metadata, requiring the expected object shape."""
    payload = json.loads(await _read_url(client, url, MAX_UPLOAD_BYTES))
    if not isinstance(payload, dict):
        raise ValueError("GitHub returned invalid repository metadata")
    return payload


async def preview_github(
    storage: ObjectStorage,
    url: str,
    skill_path: str | None = None,
    *,
    _license_files: dict[str, bytes] | None = None,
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
            raise ValueError("repository inventory is too large; upload the skill ZIP")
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
        files: dict[str, bytes] = {}
        budget = MAX_SOURCE_BYTES
        semaphore = asyncio.Semaphore(4)

        async def download(entry: dict) -> None:
            """Fetch a regular blob at the frozen commit within the shared budget."""
            nonlocal budget
            relative = str(safe_path(str(entry["path"])[len(prefix) :]))
            if entry.get("mode") not in {"100644", "100755"}:
                raise ValueError("unsupported GitHub file mode")
            remote = (
                f"https://raw.githubusercontent.com/{owner}/{repository}/{revision}/"
                + quote(entry["path"], safe="/")
            )
            async with semaphore:
                data = await _read_url(
                    client,
                    remote,
                    min(MAX_SOURCE_BYTES, int(entry.get("size", MAX_SOURCE_BYTES)) + 1),
                )
                budget -= len(data)
                if budget < 0:
                    raise ValueError("skill folder exceeds 128 MiB")
                files[relative] = data

        await asyncio.gather(*(download(entry) for entry in entries))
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
            data = await _read_url(client, remote, 1024**2)
            budget -= len(data)
            if budget < 0:
                raise ValueError("skill folder exceeds 128 MiB")
            files["source-licenses/" + str(safe_path(entry["path"]))] = data
    if _license_files:
        files.update(_license_files)
    return await _snapshots(storage, files, "github", url, revision, folder)


async def preview_upload(storage: ObjectStorage, data: bytes) -> list[SkillSource]:
    """Inspect a bounded ZIP and store separate self-contained skill snapshots."""
    if len(data) > MAX_UPLOAD_BYTES:
        raise ValueError("skill ZIP exceeds 32 MiB")
    files: dict[str, bytes] = {}
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            entries = archive.infolist()
            if len(entries) > MAX_SOURCE_FILES:
                raise ValueError("skill ZIP exceeds 10,000 entries")
            total = 0
            seen: set[str] = set()
            for entry in entries:
                relative = str(safe_path(entry.filename.rstrip("/")))
                if relative in seen:
                    raise ValueError("skill ZIP contains duplicate paths")
                seen.add(relative)
                mode = entry.external_attr >> 16
                if stat.S_ISLNK(mode) or (
                    stat.S_IFMT(mode) not in {0, stat.S_IFREG, stat.S_IFDIR}
                ):
                    raise ValueError("skill ZIP contains a symlink or special file")
                if entry.flag_bits & 1:
                    raise ValueError("encrypted skill ZIPs are unsupported")
                if entry.is_dir():
                    continue
                total += entry.file_size
                if total > MAX_SOURCE_BYTES:
                    raise ValueError("expanded skill ZIP exceeds 128 MiB")
                with archive.open(entry) as handle:
                    content = handle.read(entry.file_size + 1)
                if len(content) != entry.file_size:
                    raise ValueError("skill ZIP file size differs from its inventory")
                files[relative] = content
    except (zipfile.BadZipFile, RuntimeError) as exc:
        raise ValueError("upload a valid unencrypted skill ZIP") from exc
    return await _snapshots(storage, files, "upload", None, None, "")


def _metadata(data: bytes) -> dict[str, str]:
    """Parse bounded skill frontmatter without executing its scripts or instructions."""
    if len(data) > 1024**2:
        raise ValueError("SKILL.md exceeds 1 MiB")
    text = data.decode("utf-8")
    if not text.startswith("---\n"):
        return {}
    frontmatter = text.split("\n---", 1)[0][4:]
    if len(frontmatter) > 16_384:
        raise ValueError("skill frontmatter cannot contain aliases or exceed 16 KiB")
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
    files: dict[str, bytes],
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
    parent = get_settings().bundle_root / "skill2env-intake"
    parent.mkdir(parents=True, exist_ok=True)
    sources: list[SkillSource] = []
    with tempfile.TemporaryDirectory(dir=parent) as temporary:
        for index, root in enumerate(roots):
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
            directory = Path(temporary) / str(index)
            directory.mkdir()
            for name, content in selected.items():
                path = directory.joinpath(*safe_path(name).parts)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(content)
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
                    size_bytes=sum(map(len, selected.values())),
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
        "source-licenses/" + name: Path(__file__)
        .parent.joinpath(*safe_path(name).parts)
        .read_bytes()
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
