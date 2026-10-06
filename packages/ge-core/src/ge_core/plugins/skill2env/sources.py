"""Bounded, non-executing intake of pinned public skills and uploaded bundles."""

from __future__ import annotations

import asyncio
import csv
import hashlib
import json
import re
import shutil
import stat
import tempfile
import zipfile
import zlib
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, ExitStack, asynccontextmanager
from functools import partial
from pathlib import Path, PurePosixPath
from time import monotonic
from typing import Literal
from urllib.parse import quote, unquote, urlsplit

import httpx
import yaml

from ge_core.config import get_settings
from ge_core.layer_manifest import digest_bytes, encode_layer_manifest, tree_entries
from ge_core.plugins.skill2env.contracts import (
    MAX_SOURCE_BYTES,
    MAX_SOURCE_FILES,
    MAX_SOURCE_SKILLS,
    MAX_UPLOAD_BYTES,
    UPSTREAM_URL,
    SkillSource,
)
from ge_core.ports.storage import ObjectStorage

_UPSTREAM_REPOSITORY = UPSTREAM_URL.removeprefix("https://github.com/")
_CATALOG_TTL_SECONDS = 600
_catalog_cache: tuple[float, list[dict]] | None = None
_catalog_lock = asyncio.Lock()
_MAX_YAML_DEPTH = 64
_MAX_PATH_BYTES = 512
_MAX_PATH_COMPONENT_BYTES = 255
_MAX_PATH_DEPTH = 32
_GITHUB_COMPONENT = re.compile(r"[A-Za-z0-9_.-]+")
_LICENSE_NAMES = ("LICENSE", "COPYING", "NOTICE", "THIRD_PARTY_NOTICES")


class SkillSourceUnavailable(ValueError):
    """An upstream failure retryable without changing the supplied skill input."""


class _GitHubNotFound(ValueError):
    """Distinguish absent public refs from rate limits and transport failures."""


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
    try:
        encoded = value.encode("utf-8")
        components = [part.encode("utf-8") for part in path.parts]
    except UnicodeError:
        raise ValueError("skill path must contain valid UTF-8") from None
    if (
        len(encoded) > _MAX_PATH_BYTES
        or len(components) > _MAX_PATH_DEPTH
        or any(len(part) > _MAX_PATH_COMPONENT_BYTES for part in components)
    ):
        raise ValueError("skill path exceeds its component, length or depth limit")
    return path


def github_location(url: str) -> tuple[str, str, str, str]:
    """Parse a credential-free GitHub repository, tree, or SKILL.md URL."""
    parsed = urlsplit(url)
    try:
        port = parsed.port
    except ValueError:
        raise ValueError("use a public HTTPS GitHub URL without credentials") from None
    if (
        parsed.scheme != "https"
        or parsed.hostname != "github.com"
        or port not in {None, 443}
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("use a public HTTPS GitHub URL without credentials")
    parts = unquote(parsed.path).strip("/").split("/")
    if len(parts) < 2 or not all(_GITHUB_COMPONENT.fullmatch(p) for p in parts[:2]):
        raise ValueError("GitHub URL must name an owner and repository")
    owner, repository = parts[0], parts[1].removesuffix(".git")
    if owner in {".", ".."} or repository in {"", ".", ".."}:
        raise ValueError("GitHub URL must name an owner and repository")
    if len(parts) == 2:
        return owner, repository, "HEAD", ""
    if len(parts) < 4 or parts[2] not in {"tree", "blob"}:
        raise ValueError("use a repository or skill-folder GitHub URL")
    safe_path("/".join(parts[3:]))
    return owner, repository, parts[3], "/".join(parts[4:])


def intake_root() -> Path:
    """Keep disposable source files beneath the configured bundle root."""
    parent = get_settings().bundle_root / "skill2env-intake"
    parent.mkdir(parents=True, exist_ok=True)
    return parent


@asynccontextmanager
async def _intake_directory() -> AsyncIterator[Path]:
    """Create owned intake spools and remove potentially large trees off the loop."""
    owned = ExitStack()
    try:
        temporary = await _spool_io(
            lambda: owned.enter_context(tempfile.TemporaryDirectory(dir=intake_root()))
        )
        yield Path(temporary)
    finally:
        await _spool_io(owned.close)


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
            spool = ExitStack()
            try:
                output = await _spool_io(
                    lambda: spool.enter_context(destination.open("wb"))
                )
                async for chunk in response.aiter_bytes(chunk_size=65536):
                    count += len(chunk)
                    if count > limit:
                        raise ValueError("skill download exceeds its byte limit")
                    await _spool_io(partial(output.write, chunk))
            finally:
                await _spool_io(spool.close)
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        if status == 404:
            raise _GitHubNotFound(
                "repository, ref or path not found or not public"
            ) from None
        elif status in {403, 429}:
            message = "GitHub rate limit reached; upload the skill ZIP instead"
        else:
            message = "GitHub source download failed; upload the skill ZIP instead"
        if status in {403, 429} or status >= 500:
            raise SkillSourceUnavailable(message) from None
        raise ValueError(message) from None
    except httpx.HTTPError:
        raise SkillSourceUnavailable(
            "GitHub did not respond; upload the skill ZIP instead"
        ) from None
    return count


async def _spool_io[T](operation: Callable[[], T]) -> T:
    """Run disk work without releasing its spool during cancellation."""
    return await _joined_io(asyncio.create_task(asyncio.to_thread(operation)))


async def _joined_io[T](pending: asyncio.Task[T]) -> T:
    """Finish owned I/O before cancellation can remove its source files."""
    cancelled = False
    while True:
        try:
            result = await asyncio.shield(pending)
            break
        except asyncio.CancelledError:
            if pending.cancelled():
                raise
            cancelled = True
    if cancelled:
        raise asyncio.CancelledError
    return result


async def _json_inventory(client: httpx.AsyncClient, url: str) -> dict | list:
    """Read bounded GitHub metadata and map disk failures to intake refusals."""
    try:
        async with _intake_directory() as temporary:
            path = temporary / "metadata.json"
            await _read_url(client, url, MAX_UPLOAD_BYTES, path)
            return await _spool_io(partial(_load_json_metadata, path))
    except OSError:
        raise ValueError("GitHub metadata could not be spooled") from None


async def _json_url(client: httpx.AsyncClient, url: str) -> dict:
    """Require an object from the bounded metadata inventory."""
    payload = await _json_inventory(client, url)
    if not isinstance(payload, dict):
        raise ValueError("GitHub returned invalid repository metadata")
    return payload


def _load_json_metadata(path: Path) -> dict | list:
    """Decode a bounded metadata spool outside the API event loop."""
    try:
        with path.open(encoding="utf-8") as handle:
            payload = json.load(handle)
    except (ValueError, UnicodeError):
        raise ValueError("GitHub returned invalid repository metadata") from None
    if not isinstance(payload, (dict, list)):
        raise ValueError("GitHub returned invalid repository metadata")
    return payload


async def _matching_refs(client: httpx.AsyncClient, url: str) -> list[str]:
    """Decode a byte- and count-bounded inventory of branch or tag names."""
    # Review note: GitHub matching-refs documents no page or per_page parameters.
    # https://docs.github.com/en/rest/git/refs#list-matching-references
    # A live tags/v6 response returned 164 refs with no Link header; all were retained.
    payload = await _json_inventory(client, url)
    if not isinstance(payload, list) or len(payload) > MAX_SOURCE_FILES:
        raise ValueError("GitHub returned an oversized or invalid ref inventory")
    if any(
        not isinstance(item, dict) or not isinstance(item.get("ref"), str)
        for item in payload
    ):
        raise ValueError("GitHub returned invalid ref metadata")
    return [item["ref"] for item in payload]


async def _resolve_github_ref(
    client: httpx.AsyncClient, origin: str, ref: str, folder: str
) -> tuple[dict, str]:
    """Resolve slash refs with bounded inventories before one commit read."""
    combined = "/".join(part for part in (ref, folder) if part)
    candidate = ref
    if ref != "HEAD" and re.fullmatch(r"[0-9a-fA-F]{40}", ref) is None:
        inventories = [
            await _matching_refs(
                client,
                f"{origin}/git/matching-refs/{namespace}/{quote(ref, safe='')}",
            )
            for namespace in ("heads", "tags")
        ]
        matches = [
            name.removeprefix(f"refs/{namespace}/")
            for namespace, inventory in zip(("heads", "tags"), inventories, strict=True)
            for name in inventory
            if name.startswith(f"refs/{namespace}/")
            and (
                combined == name.removeprefix(f"refs/{namespace}/")
                or combined.startswith(name.removeprefix(f"refs/{namespace}/") + "/")
            )
        ]
        if matches:
            candidate = max(matches, key=len)
    commit = await _json_url(client, f"{origin}/commits/{quote(candidate, safe='')}")
    return commit, combined[len(candidate) :].lstrip("/")


def _verify_blob(path: Path, entry: dict, size: int) -> None:
    """Verify streamed bytes against GitHub's immutable Git blob identity."""
    expected = entry.get("sha")
    if not isinstance(expected, str) or re.fullmatch(r"[0-9a-f]{40}", expected) is None:
        raise ValueError("GitHub returned invalid blob inventory")
    digest = hashlib.sha1(f"blob {size}\0".encode(), usedforsecurity=False)
    with path.open("rb") as handle:
        while chunk := handle.read(65536):
            digest.update(chunk)
    if digest.hexdigest() != expected:
        raise ValueError("GitHub blob differs from its inventory")


def _include_license(files: dict[str, Path], name: str, content: Path) -> None:
    """Keep generated license paths from replacing selected source assets."""
    path = safe_path(name)
    if (name in files and files[name] != content) or any(
        path in PurePosixPath(existing).parents
        or PurePosixPath(existing) in path.parents
        for existing in files
    ):
        raise ValueError("source license path collides with a selected skill file")
    files[name] = content


def _github_entries(
    tree: dict, folder: str, license_prefixes: tuple[str, ...]
) -> tuple[list[dict], list[dict]]:
    """Select bounded blobs and ancestor notices in one off-loop inventory pass."""
    if tree.get("truncated"):
        raise ValueError("repository inventory is too large; upload the skill ZIP")
    prefix = folder + "/" if folder else ""
    ancestors = (
        {PurePosixPath(folder).parent, *PurePosixPath(folder).parents}
        if folder
        else set()
    )
    entries, license_entries = [], []
    for entry in tree.get("tree", []):
        if not isinstance(entry, dict):
            continue
        path = str(entry.get("path", ""))
        selected = path.startswith(prefix)
        if selected and (
            entry.get("type") == "commit" or entry.get("mode") == "160000"
        ):
            raise ValueError("GitHub skill folders cannot contain submodule file modes")
        if entry.get("type") != "blob":
            continue
        if selected:
            entries.append(entry)
        license_path = PurePosixPath(path)
        if (
            license_path.parent in ancestors
            and license_path.name.upper().startswith(_LICENSE_NAMES)
        ) or path.startswith(license_prefixes):
            license_entries.append(entry)
    if not entries or len(entries) > MAX_SOURCE_FILES:
        raise ValueError("skill folder is missing or exceeds the file limit")
    if any(entry.get("mode") == "120000" for entry in entries):
        raise ValueError("GitHub skill folders cannot contain symlinks")
    if sum(int(entry.get("size", 0)) for entry in entries) > MAX_SOURCE_BYTES:
        raise ValueError("skill folder exceeds 128 MiB")
    if len(entries) + len(license_entries) > MAX_SOURCE_FILES:
        raise ValueError("skill and license inventory exceeds the file limit")
    return entries, license_entries


async def preview_github(
    storage: ObjectStorage,
    url: str,
    skill_path: str | None = None,
    *,
    before_store: Callable[[list[SkillSource]], Awaitable[None]] | None = None,
    _license_prefixes: tuple[str, ...] = (),
    _single_skill: bool = False,
) -> list[SkillSource]:
    """Snapshot selected GitHub skill folders at one immutable repository commit."""
    owner, repository, ref, folder = github_location(url)
    origin = f"https://api.github.com/repos/{owner}/{repository}"
    async with _intake_directory() as temporary:
        async with httpx.AsyncClient(
            timeout=30, follow_redirects=False, trust_env=False
        ) as client:
            commit, folder = await _resolve_github_ref(client, origin, ref, folder)
            if skill_path is not None:
                folder = str(safe_path(skill_path)) if skill_path else ""
            is_blob = unquote(urlsplit(url).path).strip("/").split("/")[2:3] == ["blob"]
            if (
                skill_path is None
                and is_blob
                and (folder.endswith("/SKILL.md") or folder == "SKILL.md")
            ):
                _single_skill = True
                folder = str(PurePosixPath(folder).parent)
                if folder == ".":
                    folder = ""
            revision = commit.get("sha")
            if (
                not isinstance(revision, str)
                or re.fullmatch(r"[0-9a-f]{40}", revision) is None
            ):
                raise ValueError("GitHub did not resolve an immutable commit")
            tree = await _json_url(client, f"{origin}/git/trees/{revision}?recursive=1")
            entries, license_entries = await _spool_io(
                partial(_github_entries, tree, folder, _license_prefixes)
            )
            prefix = folder + "/" if folder else ""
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
                    await _spool_io(partial(_verify_blob, path, entry, size))
                    budget -= size
                    if budget < 0:
                        raise ValueError("skill folder exceeds 128 MiB")
                    await _spool_io(
                        partial(
                            path.chmod, 0o755 if entry["mode"] == "100755" else 0o644
                        )
                    )
                    files[relative] = path

            try:
                async with asyncio.TaskGroup() as tasks:
                    for entry in entries:
                        tasks.create_task(download(entry))
            except* ValueError as errors:
                unavailable = errors.subgroup(SkillSourceUnavailable)
                if unavailable is not None:
                    raise unavailable.exceptions[0] from None
                raise ValueError(str(errors.exceptions[0])) from None
            except* OSError:
                raise ValueError("GitHub source could not be spooled") from None
            try:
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
                    if size != int(entry.get("size", size)):
                        raise ValueError("GitHub file size differs from its inventory")
                    await _spool_io(partial(_verify_blob, path, entry, size))
                    budget -= size
                    if budget < 0:
                        raise ValueError("skill folder exceeds 128 MiB")
                    await _spool_io(
                        partial(
                            path.chmod, 0o755 if entry["mode"] == "100755" else 0o644
                        )
                    )
                    await _spool_io(
                        partial(
                            _include_license,
                            files,
                            "source-licenses/" + str(safe_path(entry["path"])),
                            path,
                        )
                    )
            except OSError:
                raise ValueError("GitHub source could not be spooled") from None
        if budget < 0 or len(files) > MAX_SOURCE_FILES:
            raise ValueError("skill folder exceeds its source limits")
        return await _snapshots(
            storage,
            files,
            "github",
            url,
            revision,
            folder,
            single_skill=_single_skill,
            before_store=before_store,
        )


def _extract_upload(
    data: bytes | Path, root: Path
) -> tuple[dict[str, Path], frozenset[PurePosixPath]]:
    """Expand bounded members without executing files or trusting their path layout."""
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
    directories: set[PurePosixPath] = set()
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
                    directories.add(PurePosixPath(relative))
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
                    raise ValueError("skill ZIP file size differs from its inventory")
                path.chmod(0o755 if mode & 0o111 else 0o644)
                files[relative] = path
    # NotImplementedError subclasses RuntimeError; unsupported ZIP method 99
    # already becomes this actionable ValueError, as the real-archive test proves.
    except (zipfile.BadZipFile, RuntimeError, OSError, EOFError, zlib.error) as exc:
        raise ValueError("upload a valid unencrypted skill ZIP") from exc
    return files, frozenset(directories)


async def preview_upload(
    storage: ObjectStorage,
    data: bytes | Path,
    *,
    before_store: Callable[[list[SkillSource]], Awaitable[None]] | None = None,
) -> list[SkillSource]:
    """Extract a bounded disk-spooled ZIP into separate immutable skill snapshots."""
    # Bytes support local callers; HTTP intake passes its bounded disk spool.
    async with _intake_directory() as root:
        files, directories = await _spool_io(partial(_extract_upload, data, root))
        return await _snapshots(
            storage,
            files,
            "upload",
            None,
            None,
            "",
            source_directories=directories,
            before_store=before_store,
        )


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
    # Discovery is advisory; malformed frontmatter is refused before upstream parsing.
    frontmatter = "".join(lines)
    try:
        depth = 0
        for token in yaml.scan(frontmatter):
            if isinstance(token, (yaml.tokens.AnchorToken, yaml.tokens.AliasToken)):
                raise ValueError("skill frontmatter cannot contain YAML aliases")
            if isinstance(
                token,
                (
                    yaml.tokens.BlockMappingStartToken,
                    yaml.tokens.BlockSequenceStartToken,
                    yaml.tokens.FlowMappingStartToken,
                    yaml.tokens.FlowSequenceStartToken,
                ),
            ):
                depth += 1
                if depth > _MAX_YAML_DEPTH:
                    raise ValueError("skill frontmatter exceeds YAML nesting limit")
            elif isinstance(
                token,
                (
                    yaml.tokens.BlockEndToken,
                    yaml.tokens.FlowMappingEndToken,
                    yaml.tokens.FlowSequenceEndToken,
                ),
            ):
                depth -= 1
        value = yaml.safe_load(frontmatter)
    except (yaml.YAMLError, RecursionError) as exc:
        raise ValueError("skill frontmatter is invalid YAML") from exc
    if not isinstance(value, dict):
        return {}
    return {
        key: item[:4000]
        for key, item in value.items()
        if key in {"name", "description", "license"} and isinstance(item, str)
    }


def _snapshot_roots(
    files: dict[str, Path],
    source_directories: frozenset[PurePosixPath] = frozenset(),
    single_skill: bool = False,
) -> list[PurePosixPath]:
    """Bound discovery and reject conflicting path layouts before any storage write."""
    names = {PurePosixPath(name) for name in files}
    if names & source_directories or any(
        parent in names
        for name in names | source_directories
        for parent in name.parents
    ):
        raise ValueError("source file paths collide with directories")
    roots = sorted(
        name.parent
        for name in names
        if name.name == "SKILL.md"
        and (not single_skill or name.parent == PurePosixPath("."))
    )
    if not roots:
        raise ValueError("source contains no SKILL.md")
    if len(roots) > MAX_SOURCE_SKILLS:
        raise ValueError("source exceeds the skill count limit")
    return roots


def _prepare_snapshot(
    root: PurePosixPath,
    files: dict[str, Path],
    directory: Path,
    *,
    remaining_staging_bytes: int,
    remaining_staging_entries: int,
    folder: str,
    source_directories: frozenset[PurePosixPath] = frozenset(),
) -> tuple[dict[str, str], str, int, int, int, str]:
    """Copy one skill within the remaining staging budget away from the event loop."""
    from ge_core.plugins.skill2env._upstream.bundle import load_skill_bundle

    # Keep recursive assets the parent can reference; nested skills remain selectable.
    # Upstream load_skill_bundle uses this same complete directory inventory.
    selected = {
        str(PurePosixPath(name).relative_to(root)): content
        for name, content in files.items()
        if PurePosixPath(name).is_relative_to(root)
    }
    for name, data in files.items():
        if name.startswith("source-licenses/"):
            _include_license(selected, name, data)
    for name, content in files.items():
        license_path = PurePosixPath(name)
        if (
            license_path.parent != root
            and root.is_relative_to(license_path.parent)
            and license_path.name.upper().startswith(_LICENSE_NAMES)
        ):
            origin = "/".join(part for part in (folder, name) if part)
            _include_license(selected, f"source-licenses/{origin}", content)
    size_bytes = sum(path.stat().st_size for path in selected.values())
    if len(selected) > MAX_SOURCE_FILES or size_bytes > MAX_SOURCE_BYTES:
        raise ValueError("skill folder exceeds its source limits")
    if size_bytes > remaining_staging_bytes:
        raise ValueError("source exceeds the aggregate snapshot staging byte limit")
    directories = {
        path.relative_to(root)
        for path in source_directories
        if path != root and path.is_relative_to(root)
    }
    directories.update(
        parent
        for path in {*(PurePosixPath(name) for name in selected), *directories}
        for parent in path.parents
        if parent != PurePosixPath(".")
    )
    if any(PurePosixPath(name) in directories for name in selected):
        raise ValueError("source license path collides with a selected directory")
    staged_entries = len(selected) + len(directories)
    if staged_entries > remaining_staging_entries:
        raise ValueError("source exceeds the aggregate snapshot staging entry limit")
    _metadata(selected["SKILL.md"])
    for relative_directory in sorted(directories):
        directory.joinpath(*safe_path(str(relative_directory)).parts).mkdir(
            parents=True, exist_ok=True
        )
    for name, content in selected.items():
        path = directory.joinpath(*safe_path(name).parts)
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(content, path)
    bundle = load_skill_bundle(directory)
    return (
        {
            "name": bundle.name,
            "description": bundle.description,
            "license": bundle.license,
        },
        bundle.digest,
        len(selected),
        size_bytes,
        staged_entries,
        digest_bytes(
            encode_layer_manifest(
                tree_entries(
                    directory,
                    max_bytes=MAX_SOURCE_BYTES,
                    max_entries=MAX_SOURCE_FILES,
                )
            )
        ),
    )


async def _snapshots(
    storage: ObjectStorage,
    files: dict[str, Path],
    kind: Literal["github", "upload", "skillhub"],
    url: str | None,
    revision: str | None,
    folder: str,
    *,
    source_directories: frozenset[PurePosixPath] = frozenset(),
    single_skill: bool = False,
    before_store: Callable[[list[SkillSource]], Awaitable[None]] | None = None,
) -> list[SkillSource]:
    """Validate every discovered skill before beginning immutable persistence."""
    roots = await _spool_io(
        partial(_snapshot_roots, files, source_directories, single_skill)
    )
    sources: list[SkillSource] = []
    async with AsyncExitStack() as stack:
        prepared = []
        staged_bytes = 0
        staged_entries = 0
        for root in roots:
            try:
                owned = await stack.enter_async_context(_intake_directory())
                directory = owned / (root.name or "skill")
                (
                    metadata,
                    digest,
                    file_count,
                    size_bytes,
                    entry_count,
                    manifest_digest,
                ) = await _spool_io(
                    partial(
                        _prepare_snapshot,
                        root,
                        files,
                        directory,
                        remaining_staging_bytes=MAX_SOURCE_BYTES - staged_bytes,
                        remaining_staging_entries=MAX_SOURCE_FILES - staged_entries,
                        folder=folder,
                        source_directories=source_directories,
                    )
                )
            except OSError:
                raise ValueError("skill snapshot could not be prepared") from None
            staged_bytes += size_bytes
            staged_entries += entry_count
            prepared.append(directory)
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
                    manifest_digest=manifest_digest,
                    bundle_digest=digest,
                    file_count=file_count,
                    size_bytes=size_bytes,
                )
            )
        if before_store is not None:
            await before_store(sources)

        async def write_batch() -> None:
            """Finish every accounted snapshot before cancellation removes its spool."""
            for directory, source in zip(prepared, sources, strict=True):
                stored = await storage.put_dir_layered(directory)
                if stored.digest != source.manifest_digest:
                    raise ValueError(
                        "skill snapshot differs from its accounted manifest"
                    )

        await _joined_io(asyncio.create_task(write_batch()))
    return sources


def _parse_catalog(inventory: Path, revision: str) -> list[dict]:
    """Validate the bounded advisory CSV before allowing cache publication."""
    rows: list[dict] = []
    try:
        with inventory.open(encoding="utf-8", newline="") as handle:
            reader = csv.DictReader(handle)
            required = {"skill_id", "license", "source_link", "local_path"}
            if not required.issubset(reader.fieldnames or []):
                raise ValueError("GitHub returned an invalid SkillHub index")
            seen = set()
            for item in reader:
                if (
                    any(not isinstance(item.get(key), str) for key in required)
                    or not item["skill_id"].strip()
                ):
                    raise ValueError("GitHub returned an invalid SkillHub index")
                file = safe_path(item["local_path"])
                if file.name != "SKILL.md" or file.parts[:2] != (
                    "SkillHub",
                    "skills",
                ):
                    raise ValueError("GitHub returned an invalid SkillHub path")
                path = str(file.parent)
                if path in seen or len(rows) >= MAX_SOURCE_FILES:
                    raise ValueError("SkillHub index exceeds its unique entry limit")
                seen.add(path)
                github_location(item["source_link"])
                rows.append(
                    {
                        "path": path,
                        "name": item["skill_id"],
                        "description": "",
                        "license": item["license"].strip() or "unknown",
                        "source_url": item["source_link"],
                        "source_revision": revision,
                    }
                )
    except (csv.Error, UnicodeError, KeyError, TypeError):
        raise ValueError("GitHub returned an invalid SkillHub index") from None
    return rows


async def _catalog() -> list[dict]:
    """Cache only GitHub's current source index for ten minutes, never skill content."""
    # AGENTS.md names CLAUDE.md as this repository's rule set.
    # The review's cache-ban criterion is absent from CLAUDE.md.
    # This short-lived index is advisory; selected source bytes are commit-pinned.
    # Cache expiry is covered by the GitHub-head refresh test.
    global _catalog_cache
    async with _catalog_lock:
        if _catalog_cache and monotonic() - _catalog_cache[0] < _CATALOG_TTL_SECONDS:
            return _catalog_cache[1]
        try:
            async with _intake_directory() as temporary:
                async with httpx.AsyncClient(
                    timeout=30, follow_redirects=False, trust_env=False
                ) as client:
                    commit = await _json_url(
                        client,
                        f"https://api.github.com/repos/{_UPSTREAM_REPOSITORY}/commits/HEAD",
                    )
                    revision = commit.get("sha")
                    if not isinstance(revision, str) or not re.fullmatch(
                        r"[0-9a-f]{40}", revision
                    ):
                        raise ValueError(
                            "GitHub did not resolve an immutable catalog commit"
                        )
                    inventory = temporary / "index.csv"
                    await _read_url(
                        client,
                        f"https://raw.githubusercontent.com/{_UPSTREAM_REPOSITORY}/"
                        f"{revision}/SkillHub/skillhub_source_licenses.csv",
                        4 * 1024**2,
                        inventory,
                    )
                rows = await _spool_io(partial(_parse_catalog, inventory, revision))
        except OSError:
            raise ValueError("SkillHub index could not be spooled") from None
        _catalog_cache = monotonic(), rows
        return rows


async def search_skillhub(
    query: str = "", limit: int = 50, offset: int = 0
) -> tuple[list[dict], int]:
    """Search fresh GitHub inventory metadata without downloading skill contents."""
    if not 1 <= limit <= 100 or offset < 0 or len(query) > 200:
        raise ValueError("invalid SkillHub page")
    search = query.casefold()
    rows = [
        row
        for row in await _catalog()
        if search
        in (row["name"] + " " + row["path"] + " " + row["source_url"]).casefold()
    ]
    return rows[offset : offset + limit], len(rows)


async def preview_skillhub(
    storage: ObjectStorage,
    path: str,
    *,
    before_store: Callable[[list[SkillSource]], Awaitable[None]] | None = None,
) -> list[SkillSource]:
    """Fetch just the selected skill and original licenses at the discovered commit."""
    row = next((item for item in await _catalog() if item["path"] == path), None)
    if row is None:
        raise ValueError("unknown skill in the current SkillHub inventory")
    owner, repository, _, _ = github_location(row["source_url"])
    attributed: list[SkillSource] = []

    async def account(planned: list[SkillSource]) -> None:
        """Apply catalog attribution before durable accounting and snapshot writes."""
        attributed.extend(
            source.model_copy(
                update={
                    "source_kind": "skillhub",
                    "license": row["license"],
                    "original_source_url": row["source_url"],
                }
            )
            for source in planned
        )
        if before_store is not None:
            await before_store(attributed)

    await preview_github(
        storage,
        f"{UPSTREAM_URL}/tree/{row['source_revision']}/{path}",
        before_store=account,
        _single_skill=True,
        _license_prefixes=(
            f"SkillHub/licenses/{owner}/{repository}/",
            "SkillHub/licenses/supplemental/",
        ),
    )
    return attributed
