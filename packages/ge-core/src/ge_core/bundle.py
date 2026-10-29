"""Task bundles on disk: where a digest is materialised, and how.

Shared by the API (gate, authoring, forks) and by execution sites that hold a
store but no API -- the GCP Batch runner materialises the same digest inside
its VM through exactly this function (ticket 121).
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import shutil
import tempfile
import tomllib
from collections.abc import AsyncIterator, Callable, Iterable, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from ge_core.gcp_batch.manifest import TASK_PATH_SCHEME
from ge_core.harbor.image_sources import (
    EXECUTED_COMPOSE_FILE,
    POLICY,
    declared_build_files,
    image_policy,
    parse_compose,
    prebuilt_role_images,
)
from ge_core.harbor.task_instruction import declared_step_names, is_step_name
from ge_core.layer_manifest import (
    CONTENT_TYPE,
    REGULAR_MODE,
    LayerEntry,
    decode_layer_manifest,
    encode_layer_manifest,
    read_layer_manifest,
)
from ge_core.ports.storage import ObjectStorage, StoredObject
from ge_core.storage_stream import CorruptObject
from ge_core.task_tree import ManifestPath, ManifestTree, load_manifest_tree

logger = logging.getLogger(__name__)

#: Compose stacks a bundle may ship; every `services.*.image` must be staged on
#: the VM too (hil-bench, 2026-09-03: sql-tools and business-info were not).
COMPOSE_FILES: tuple[str, ...] = (
    "environment/docker-compose.yaml",
    "environment/docker-compose.yml",
    "tests/docker-compose.yaml",
    "tests/docker-compose.yml",
)
COMPOSE_FILENAMES: tuple[str, ...] = tuple(
    dict.fromkeys(PurePosixPath(path).name for path in COMPOSE_FILES)
)
#: A step's own verifier directory, which Harbor starts in place of `tests/` (globs
#: for existence only; `step_compose_files` names the ones a view reads).
STEP_COMPOSE_FILES: tuple[str, ...] = tuple(
    f"steps/*/tests/{name}" for name in COMPOSE_FILENAMES
)
#: The Dockerfile Harbor builds a separate step verifier from (`step_files` names them).
STEP_BUILD_FILES: tuple[str, ...] = ("steps/*/tests/Dockerfile",)
#: Refused before reading the body into memory. Bundles are source trees plus
#: seed data; anything past this is either a mistake or an image that should
#: have been a registry component (SPEC 8.4). The API and the `ge` CLI both use it.
MAX_BUNDLE_BYTES = 256 * 1024 * 1024
#: The most an upload may unpack to; a gzip bomb stops here.
MAX_BUNDLE_DECOMPRESSED_BYTES = 2 * 1024**3
#: The most entries an upload may hold, the per-task limit dataset import applies.
MAX_BUNDLE_ENTRIES = 100_000
#: The most entries a stored task tree may list, its folders included.
MAX_TREE_ENTRIES = 100_000
#: Declared steps whose Compose a view reads; a task past this ships none.
MAX_STEP_COMPOSE_STEPS = 32
#: Bytes one step Compose file may hold (the largest published Compose is 6.7 KB),
#: which bounds all 64 a view may read to 4 MiB.
MAX_STEP_COMPOSE_BYTES = 64 * 1024
_STEP_COMPOSE_CAPS = dict.fromkeys(
    (*STEP_COMPOSE_FILES, *STEP_BUILD_FILES), MAX_STEP_COMPOSE_BYTES
)
#: The small files admission, runtime indexing and image publish read; the next
#: file a check needs is a row here, never another whole-bundle copy.
ADMISSION_FILES: tuple[str, ...] = (
    "task.toml",
    "environment/Dockerfile",
    "tests/Dockerfile",
    *COMPOSE_FILES,
)
#: Files stock Harbor requires of every task folder.
REQUIRED_TASK_FILES: tuple[str, ...] = ("task.toml", "instruction.md")
#: What taxonomy evidence reads (`taxonomy_evidence_from_bundle`), as globs.
TAXONOMY_FILES: tuple[str, ...] = (
    "task.toml",
    "instruction.md",
    "README.md",
    "steps/*/instruction.md",
)
#: What the Harbor digest reads beyond each file's own digest (its ignore rules).
DIGEST_FILES: tuple[str, ...] = (".gitignore",)
#: What `parse_bundle` reads; every other file of a skeleton view is an empty
#: placeholder that only answers "does it exist".
PARSE_FILES: tuple[str, ...] = (
    *ADMISSION_FILES,
    *DIGEST_FILES,
    "instruction.md",
    "steps/*/instruction.md",
    "README*",
)


class LegacyTarballBundle(ValueError):
    """The digest is a `put_dir` tarball, which cannot be read file by file."""

    def __init__(self, archive_digest: str) -> None:
        super().__init__(
            f"{archive_digest} is a legacy tarball bundle; re-store it as a layer "
            "manifest with `ge-ingest restore-layered`"
        )


class CorruptBundleObject(ValueError):
    """A stored file's bytes do not hash to the digest its manifest names."""

    def __init__(self, path: str, digest: str) -> None:
        super().__init__(f"{path} does not match its digest {digest}")


async def _manifest_bytes(storage: ObjectStorage, archive_digest: str) -> bytes:
    """A bundle's manifest, read under its cap; a legacy tarball is refused by name."""
    if await storage.get_prefix(archive_digest, 1) != b"{":
        raise LegacyTarballBundle(archive_digest)
    return await read_layer_manifest(storage, archive_digest)


async def bundle_entries(
    storage: ObjectStorage, archive_digest: str
) -> tuple[LayerEntry, ...]:
    """A stored bundle's layer manifest, refusing a legacy tarball by name."""
    return decode_layer_manifest(await _manifest_bytes(storage, archive_digest))


async def read_bundle_files(
    storage: ObjectStorage, archive_digest: str, patterns: Iterable[str]
) -> dict[str, bytes]:
    """The files of a stored bundle matching *patterns*, each capped before
    transfer; a path the bundle lacks is absent."""
    async with open_bundle(storage, archive_digest, patterns) as opened:
        return dict(opened.files)


@dataclass(frozen=True)
class OpenedBundle:
    """A bundle read into memory: its entries, fetched files, and edits."""

    tree: ManifestTree

    @property
    def root(self) -> ManifestPath:
        """The tree's root, read and edited like a directory."""
        return self.tree.root

    @property
    def entries(self) -> tuple[LayerEntry, ...]:
        """The stored manifest's entries."""
        return self.tree.entries

    @property
    def files(self) -> Mapping[str, bytes]:
        """The bytes of every fetched file."""
        return self.tree.files

    def changes(self) -> dict[str, bytes]:
        """Edited files whose bytes now differ from the store's."""
        return self.tree.changes()


@asynccontextmanager
async def open_bundle(
    storage: ObjectStorage,
    archive_digest: str,
    patterns: Iterable[str],
    *,
    expand: Callable[[dict[str, bytes]], set[str]] | None = None,
) -> AsyncIterator[OpenedBundle]:
    """The bundle as an in-memory tree with the files matching *patterns* (plus
    the exact paths *expand* names) fetched, each under its cap (a step Compose
    file's is `MAX_STEP_COMPOSE_BYTES`)."""
    if await storage.get_prefix(archive_digest, 1) != b"{":
        raise LegacyTarballBundle(archive_digest)
    try:
        tree = await load_manifest_tree(
            storage, archive_digest, patterns, caps=_STEP_COMPOSE_CAPS, expand=expand
        )
    except CorruptObject as exc:
        raise CorruptBundleObject(archive_digest, str(exc)) from exc
    yield OpenedBundle(tree)


@asynccontextmanager
async def bundle_view(
    storage: ObjectStorage,
    archive_digest: str,
    patterns: Iterable[str],
    *,
    expand: Callable[[dict[str, bytes]], set[str]] | None = None,
) -> AsyncIterator[ManifestPath]:
    """`open_bundle`'s tree alone."""
    async with open_bundle(storage, archive_digest, patterns, expand=expand) as opened:
        yield opened.root


def admission_view(
    storage: ObjectStorage, archive_digest: str
) -> AbstractAsyncContextManager[ManifestPath]:
    """`ADMISSION_FILES`, plus the Dockerfiles Compose builds and
    each declared step's own Compose."""
    return bundle_view(storage, archive_digest, ADMISSION_FILES, expand=_named_files)


def parse_view(
    storage: ObjectStorage, archive_digest: str
) -> AbstractAsyncContextManager[OpenedBundle]:
    """`PARSE_FILES` (with Compose Dockerfiles and declared steps' Compose); every
    other file only exists."""
    return open_bundle(storage, archive_digest, PARSE_FILES, expand=_named_files)


def step_compose_files(task_toml: bytes) -> tuple[str, ...] | None:
    """The Compose paths of each step `task.toml` declares, by exact name; None
    when its step list is malformed or longer than `MAX_STEP_COMPOSE_STEPS`, so
    none is read."""
    return step_files(task_toml, STEP_COMPOSE_FILES)


def step_files(task_toml: bytes, patterns: Iterable[str]) -> tuple[str, ...] | None:
    """*patterns* with each declared step's exact name for `*`; None under the same
    malformed or too-long step list `step_compose_files` refuses."""
    try:
        names = declared_step_names(tomllib.loads(task_toml.decode("utf-8")))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError):
        return ()
    if len(names) > MAX_STEP_COMPOSE_STEPS or not all(map(is_step_name, names)):
        return None
    return tuple(pattern.replace("*", name) for name in names for pattern in patterns)


def _named_files(files: dict[str, bytes]) -> set[str]:
    """What a view reads beyond its patterns, named by the files already read."""
    steps = step_files(
        files.get("task.toml", b""), (*STEP_COMPOSE_FILES, *STEP_BUILD_FILES)
    )
    try:
        raw = tomllib.loads(files.get("task.toml", b"").decode("utf-8"))
        prebuilt = (
            frozenset()
            if image_policy(raw) == POLICY
            else frozenset(prebuilt_role_images(raw))
        )
    except (tomllib.TOMLDecodeError, UnicodeDecodeError, ValueError, AttributeError):
        prebuilt = frozenset()
    return source_build_files(files, skip_main_roles=prebuilt) | set(steps or ())


def source_build_files(
    files: dict[str, bytes], *, skip_main_roles: frozenset[str] = frozenset()
) -> set[str]:
    """The Dockerfiles task Compose files name, from the files already read."""
    paths: set[str] = set()
    for path, data in files.items():
        if PurePosixPath(path).name == EXECUTED_COMPOSE_FILE:
            # Apply the shared YAML bounds before inspecting any build options.
            document = parse_compose(data.decode("utf-8", errors="replace"))
            if not document:
                continue  # task-wide admission reports the actual Compose refusal
            paths.update(
                declared_build_files(
                    {path.rsplit("/", 1)[0]: document},
                    skip_main_roles=skip_main_roles,
                )
            )
    return paths


async def derive_bundle(
    storage: ObjectStorage,
    entries: Iterable[LayerEntry],
    changes: Mapping[str, bytes],
    *,
    modes: Mapping[str, int] | None = None,
) -> tuple[StoredObject, tuple[LayerEntry, ...]]:
    """A new layer manifest: *entries* with *changes* stored and swapped in, so
    no unchanged file is read or uploaded again; *modes* sets a changed file's mode."""
    derived = {entry.path: entry for entry in entries}
    for path, data in changes.items():
        previous = derived.get(path)
        if previous is not None and previous.directory:
            raise ValueError(f"{path} is a directory in the parent bundle")
        stored = await storage.put_bytes(data)
        mode = (modes or {}).get(path) or (
            previous.mode if previous is not None else REGULAR_MODE
        )
        derived[path] = LayerEntry(path, stored.digest, len(data), mode=mode)
        for parent in list(PurePosixPath(path).parents)[:-1]:
            derived.setdefault(
                parent.as_posix(), LayerEntry(parent.as_posix(), directory=True)
            )
    manifest = await storage.put_bytes(
        encode_layer_manifest(list(derived.values())), content_type=CONTENT_TYPE
    )
    return (
        StoredObject(
            digest=manifest.digest,
            size_bytes=sum(len(data) for data in changes.values()),
            content_type=CONTENT_TYPE,
        ),
        tuple(sorted(derived.values(), key=lambda entry: entry.path)),
    )


def bundle_path(bundle_root: Path, archive_digest: str) -> Path:
    """Where a bundle is materialised for a runner to read.

    Keyed by `archive_digest`, which addresses the stored bytes, so the path is
    a pure function of content: an existing directory is already the right one
    and re-materialising is a no-op rather than a correctness question.
    """
    return Path(bundle_root) / archive_digest.replace(":", "-")


#: `sha256-<64 hex>`, the on-disk spelling `bundle_path` produces. Anchored, so
#: a directory that merely starts with a digest is not mistaken for one.
_BUNDLE_DIR = re.compile(r"^(?P<algorithm>[a-z0-9]+)-(?P<hex>[0-9a-f]{32,128})$")
#: `cas:<algorithm>:<hex>` exactly; `cas:<digest>:<job_id>` names a job's output.
_TASK_DIGEST = re.compile(r"^(?P<algorithm>[a-z0-9]+):(?P<hex>[0-9a-f]{32,128})$")
#: A wrapper task the local worker assembles at claim under its own `bundle_root`.
LOCAL_TASK_SCHEME = "local:"
_WRAPPER_NAME = re.compile(
    r"^(?:quality|analysis)-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$"
)


def task_reference(archive_digest: str) -> str:
    """How a control-plane row names a task: by content, never by a host path."""
    if _TASK_DIGEST.match(archive_digest) is None:
        raise ValueError(f"not a digest: {archive_digest!r}")
    return f"{TASK_PATH_SCHEME}{archive_digest}"


def wrapper_reference(name: str) -> str:
    """How a control-plane row names a wrapper task the local worker builds."""
    if _WRAPPER_NAME.match(name) is None:
        raise ValueError(f"not a wrapper name: {name!r}")
    return f"{LOCAL_TASK_SCHEME}{name}"


def task_reference_digest(value: Path | str) -> str | None:
    """The archive digest a task reference names: `cas:<digest>`, or the legacy
    `bundle_path` directory older rows hold; None for anything else."""
    text = str(value)
    if text.startswith(TASK_PATH_SCHEME):
        match = _TASK_DIGEST.match(text[len(TASK_PATH_SCHEME) :])
        return None if match is None else f"{match['algorithm']}:{match['hex']}"
    if text.startswith(LOCAL_TASK_SCHEME):
        return None
    match = _BUNDLE_DIR.match(Path(text).name)
    return None if match is None else f"{match['algorithm']}:{match['hex']}"


def resolve_task_path(value: Path | str, bundle_root: Path) -> Path:
    """Where a task reference lives on this execution host; a legacy row's path
    is already a host path and is returned unchanged."""
    text = str(value)
    if text.startswith(TASK_PATH_SCHEME):
        digest = task_reference_digest(text)
        if digest is None:
            raise ValueError(f"task reference names no digest: {text!r}")
        return bundle_path(bundle_root, digest)
    if text.startswith(LOCAL_TASK_SCHEME):
        name = text[len(LOCAL_TASK_SCHEME) :]
        if _WRAPPER_NAME.match(name) is None:
            raise ValueError(f"task reference names no wrapper: {text!r}")
        return Path(bundle_root) / name
    return Path(text)


def resolve_task_references(
    config: Mapping[str, object], bundle_root: Path
) -> dict[str, object]:
    """A copy of a Harbor job config whose task references and skill overlay entries
    are host paths under *bundle_root*; what the local lane hands Harbor."""
    resolved = dict(config)
    tasks = config.get("tasks")
    if isinstance(tasks, list):
        resolved["tasks"] = [
            {**task, "path": str(resolve_task_path(task["path"], bundle_root))}
            if isinstance(task, dict) and isinstance(task.get("path"), str)
            else task
            for task in tasks
        ]
    agents = config.get("agents")
    if isinstance(agents, list):
        resolved["agents"] = [
            _with_resolved_skills(agent, bundle_root) for agent in agents
        ]
    return resolved


#: The job config key recording which skill overlay a run injected; Harbor ignores it.
SKILL_OVERLAY_CONFIG_KEY = "skill_overlay"
#: Harbor injects a folder only when it holds this file (`harbor/skills.py`).
SKILL_FILE = "SKILL.md"
#: An overlay's cap, packed or unpacked; a code-review plugin's nine folders are 2 MiB.
MAX_SKILL_OVERLAY_BYTES = 64 * 1024 * 1024
#: One plain folder name of a skill overlay: no separators, no leading dot.
_SKILL_FOLDER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def is_skill_folder(name: str) -> bool:
    """Whether *name* is one plain folder name a skill overlay may hold."""
    return _SKILL_FOLDER.fullmatch(name) is not None and ".." not in name


def skill_reference(overlay_digest: str, folder: str) -> str:
    """How a job config names one folder of a stored skill overlay, by content."""
    if not is_skill_folder(folder):
        raise ValueError(f"not a skill folder name: {folder!r}")
    return f"{task_reference(overlay_digest)}/{folder}"


def skill_reference_parts(value: object) -> tuple[str, str] | None:
    """The overlay digest and folder a `cas:<digest>/<folder>` skill entry names;
    None for any other entry, which stays Harbor's to resolve."""
    if not isinstance(value, str) or not value.startswith(TASK_PATH_SCHEME):
        return None
    digest, separator, folder = value[len(TASK_PATH_SCHEME) :].partition("/")
    match = _TASK_DIGEST.match(digest)
    if not separator or match is None or not is_skill_folder(folder):
        return None
    return f"{match['algorithm']}:{match['hex']}", folder


def skill_reference_digests(config: Mapping[str, object]) -> list[str]:
    """Every skill overlay a job config names, in its agents' skills or its frozen
    record (a regrade keeps only the record), once each, in first-seen order."""
    digests: list[str] = []
    record = config.get(SKILL_OVERLAY_CONFIG_KEY)
    if isinstance(record, Mapping):
        match = _TASK_DIGEST.match(str(record.get("manifest_digest") or ""))
        if match is not None:
            digests.append(f"{match['algorithm']}:{match['hex']}")
    agents = config.get("agents")
    for agent in agents if isinstance(agents, list) else []:
        skills = agent.get("skills") if isinstance(agent, Mapping) else None
        for entry in skills if isinstance(skills, list) else []:
            parts = skill_reference_parts(entry)
            if parts is not None and parts[0] not in digests:
                digests.append(parts[0])
    return digests


def materialised_skill_parts(path: str) -> tuple[str, str] | None:
    """The overlay digest and folder of a skill path a host materialised, read
    from its `bundle_path` directory name; None for any other path."""
    # Review note (PR 792): only a launch's `overlay_skills` writes agents' skills, and
    # the directory is named by its content's digest. Lanes place it under different
    # roots (the VM's WORK_DIR, a host's bundle root), so a root check breaks parity.
    candidate = Path(path)
    match = _BUNDLE_DIR.match(candidate.parent.name)
    if match is None or not is_skill_folder(candidate.name):
        return None
    return f"{match['algorithm']}:{match['hex']}", candidate.name


def _with_resolved_skills(agent: object, bundle_root: Path) -> object:
    """*agent* with each overlay skill entry rewritten to its folder on this host."""
    if not isinstance(agent, Mapping) or not isinstance(agent.get("skills"), list):
        return agent
    resolved: list[object] = []
    for entry in agent["skills"]:
        parts = skill_reference_parts(entry)
        resolved.append(
            entry
            if parts is None
            else str(bundle_path(bundle_root, parts[0]) / parts[1])
        )
    return {**agent, "skills": resolved}


async def materialise_bundle(
    storage: ObjectStorage, archive_digest: str, bundle_root: Path
) -> Path:
    """Rebuild a task bundle on disk from the store, and return its root.

    `harbor run` needs a directory tree; the store holds either a tarball
    (`put_dir`) or a layer manifest (`put_dir_layered`), and `archive_digest` is
    documented as an address rather than a format -- so a store holding a mix
    can only be read by something that knows which is which. This is that
    something, and it works it out by trying the manifest form first and falling
    back, rather than by a column that would have to be backfilled across every
    row 005 and 006 already wrote.

    Materialisation lands in a sibling temp directory and is renamed into place,
    so a crash halfway through cannot leave a partial tree sitting at a path the
    digest promises is complete.
    """
    target = bundle_path(bundle_root, archive_digest)
    with contextlib.suppress(FileNotFoundError):  # evicted mid-check: rebuild it
        if target.is_dir() and any(target.iterdir()):
            os.utime(target)  # a hit is a use: `evict_bundles` goes oldest first
            return target

    target.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(dir=target.parent, prefix=".materialising-"))
    try:
        await _materialise_into(storage, archive_digest, staging)
        try:
            staging.replace(target)
        except OSError:
            # Another worker won the race and materialised the same digest.
            # Content-addressed, so their copy is ours: keep theirs.
            if not target.is_dir():
                raise
    finally:
        if staging.exists():
            _rmtree(staging)
    return target


async def _materialise_into(
    storage: ObjectStorage, archive_digest: str, target: Path
) -> None:
    """Layer manifest first, tarball second."""
    if hasattr(storage, "materialise_dir"):
        try:
            await storage.materialise_dir(archive_digest, target)
            return
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError, KeyError):
            # Not a manifest. `put_dir` stored a gzip tarball under this digest
            # and the JSON parse is how that announces itself.
            logger.debug("%s is not a layer manifest; extracting", archive_digest)
    await storage.extract_dir(archive_digest, target)


_EVICTING = ".evicting-"


def evict_bundles(
    bundle_root: Path, *, protected: set[str], max_bytes: int, max_files: int
) -> list[str]:
    """Remove least recently used bundle directories until the cache fits both
    caps; a digest in *protected* (an active job's) is never removed."""
    usage: list[tuple[int, Path, str, int, int]] = []
    for candidate in Path(bundle_root).iterdir() if Path(bundle_root).is_dir() else ():
        if candidate.name.startswith(_EVICTING):
            _rmtree(candidate)  # a sweep that crashed mid-delete
            continue
        digest = task_reference_digest(candidate)
        if digest is None or candidate.is_symlink() or not candidate.is_dir():
            continue
        files = [item for item in candidate.rglob("*") if item.is_file()]
        size = sum(item.stat().st_size for item in files)
        usage.append(
            (candidate.stat().st_mtime_ns, candidate, digest, size, len(files))
        )
    total_bytes = sum(entry[3] for entry in usage)
    total_files = sum(entry[4] for entry in usage)
    evicted: list[str] = []
    for _used, candidate, digest, size, count in sorted(usage):
        if total_bytes <= max_bytes and total_files <= max_files:
            break
        if digest in protected:
            continue
        # Moved aside first: a launch that reused it after the scan touched it.
        evicting = candidate.with_name(f"{_EVICTING}{candidate.name}")
        try:
            candidate.rename(evicting)
        except OSError:
            continue
        if evicting.stat().st_mtime_ns != _used:
            with contextlib.suppress(OSError):
                evicting.rename(candidate)
                continue
        _rmtree(evicting)
        total_bytes, total_files = total_bytes - size, total_files - count
        evicted.append(digest)
    return evicted


def _rmtree(path: Path) -> None:

    shutil.rmtree(path, ignore_errors=True)


def is_instruction_path(path: str) -> bool:
    """Only top-level and single-step instructions are executable prompt paths."""
    parts = path.split("/")
    return path == "instruction.md" or (
        len(parts) == 3
        and parts[0] == "steps"
        and parts[1] not in ("", ".", "..")
        and parts[2] == "instruction.md"
    )
