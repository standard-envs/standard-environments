"""Side-effect-free authoring projection for one visible immutable task."""

from __future__ import annotations

import asyncio
import shutil
import tempfile
from collections import OrderedDict
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from threading import Lock
from uuid import UUID
from weakref import WeakKeyDictionary

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import Task, ValidityGateResult
from ge_api.services.authoring import (
    MAX_FILE_BYTES,
    MAX_MANIFEST_BYTES,
    MAX_TREE_ENTRIES,
    AuthoringNotFound,
    AuthoringStorageUnavailable,
    AuthoringValidationError,
)
from ge_api.services.authoring_criteria import (
    CriteriaProjection,
    project_criteria_sources,
)
from ge_api.services.bundles import harbor_content_digest
from ge_api.services.gate import materialise_bundle
from ge_api.services.visibility import may_edit, visible_to
from ge_core.harbor.task_instruction import resolve_instruction_path
from ge_core.layer_manifest import (
    LayerEntry,
    LayerManifestError,
    decode_layer_manifest,
    digest_bytes,
)
from ge_core.ports.identity import Principal
from ge_core.ports.storage import ObjectStorage

MAX_CRITERION_FILES = 512
MAX_CACHED_PROJECTIONS = 8
MAX_CONCURRENT_PROJECTIONS = 2

type WorkspaceProjection = tuple[str, str, CriteriaProjection]
type ProjectionCacheKey = tuple[UUID, str, str]

_projection_cache: OrderedDict[ProjectionCacheKey, WorkspaceProjection] = OrderedDict()
_projection_tasks: dict[
    tuple[asyncio.AbstractEventLoop, ProjectionCacheKey],
    asyncio.Task[WorkspaceProjection],
] = {}
_projection_state_lock = Lock()
_projection_semaphores: WeakKeyDictionary[
    asyncio.AbstractEventLoop, asyncio.Semaphore
] = WeakKeyDictionary()
_projection_semaphore_lock = Lock()


@dataclass(frozen=True, slots=True)
class TaskWorkspace:
    task: Task
    validity_gate: ValidityGateResult | None
    instruction: str
    task_toml: str
    criteria: CriteriaProjection
    can_edit: bool


def _read_text(path: Path, *, label: str) -> str:
    if path.is_symlink() or not path.is_file():
        raise AuthoringValidationError(f"task bundle has no regular {label}")
    try:
        size = path.stat().st_size
        if size > MAX_FILE_BYTES:
            raise AuthoringValidationError(f"task {label} exceeds 2 MiB")
        raw = path.read_bytes()
    except OSError as exc:
        raise AuthoringStorageUnavailable(f"task {label} is unavailable") from exc
    if len(raw) != size:
        raise AuthoringValidationError(f"task {label} changed while it was read")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise AuthoringValidationError(f"task {label} is not UTF-8") from exc


def _criteria_sources(root: Path) -> list[tuple[str, str]]:
    tests = root / "tests"
    if not tests.is_dir() or tests.is_symlink():
        return []
    candidates: list[Path] = []
    for candidate in tests.rglob("*"):
        candidates.append(candidate)
        if len(candidates) > MAX_TREE_ENTRIES:
            raise AuthoringValidationError("task tests contain too many entries")
    candidates.sort(key=lambda candidate: candidate.relative_to(tests).as_posix())
    if any(candidate.is_symlink() for candidate in candidates):
        raise AuthoringValidationError("task tests contain a symbolic link")
    dimensions = {
        candidate.name
        for candidate in candidates
        if candidate.parent == tests
        and candidate.is_dir()
        and not candidate.name.startswith((".", "__"))
    }
    sources: list[tuple[str, str]] = []
    total = 0
    for candidate in candidates:
        if not candidate.is_file():
            continue
        path = candidate.relative_to(root).as_posix()
        parts = PurePosixPath(path).parts
        is_python = path.endswith(".py") and (
            (not dimensions and len(parts) == 2)
            or (len(parts) == 3 and parts[1] in dimensions)
        )
        is_toml = path == "tests/reward.toml" or (
            len(parts) == 3 and parts[1] in dimensions and parts[2] == "rubric.toml"
        )
        if not (is_python or is_toml):
            continue
        if len(sources) >= MAX_CRITERION_FILES:
            raise AuthoringValidationError("task has too many criterion files")
        source = _read_text(candidate, label=path)
        total += len(source.encode("utf-8"))
        if total > MAX_MANIFEST_BYTES:
            raise AuthoringValidationError("task criteria sources exceed 16 MiB")
        sources.append((path, source))
    return sources


def _project_workspace(
    root: Path,
    expected_digest: str,
) -> WorkspaceProjection:
    instruction_path = resolve_instruction_path(root)
    if instruction_path is None:
        raise AuthoringValidationError("task bundle has no regular instruction.md")
    instruction = _read_text(instruction_path, label="instruction.md")
    task_toml = _read_text(root / "task.toml", label="task.toml")
    sources = _criteria_sources(root)
    criteria = project_criteria_sources(sources)
    captured_files = {
        instruction_path.relative_to(root).as_posix(): instruction.encode("utf-8"),
        "task.toml": task_toml.encode("utf-8"),
        **{path: source.encode("utf-8") for path, source in sources},
    }
    if harbor_content_digest(root, captured_files=captured_files) != expected_digest:
        raise AuthoringValidationError(
            "stored task bundle does not match its Harbor digest"
        )
    return instruction, task_toml, criteria


def _wanted_manifest_paths(
    entries: tuple[LayerEntry, ...],
) -> list[LayerEntry] | None:
    """The files the projection displays, selected from the manifest alone.

    Mirrors `_criteria_sources`' filesystem rules over manifest paths:
    dimension dirs are the directories directly under tests/; python sources
    sit at tests/*.py when there are no dimensions, else tests/<dim>/*.py;
    criteria config is tests/reward.toml or tests/<dim>/rubric.toml. Returns
    None when the manifest cannot satisfy the projection (no instruction or
    task.toml entry), which sends the caller down the materialise path.
    """
    by_path = {entry.path: entry for entry in entries if not entry.directory}
    instruction = by_path.get("instruction.md")
    task_toml = by_path.get("task.toml")
    if instruction is None or task_toml is None:
        return None

    # Dimensions from explicit directory rows UNION file parents, so a
    # manifest producer that omits directory entries still selects the same
    # criteria set as the filesystem walk. Same dot/dunder exclusion as
    # _criteria_sources: tests/.lib/ and __pycache__/ are plumbing, not
    # dimensions — apex bundles ship tests/.lib/, and counting it suppressed
    # every top-level tests/*.py criterion.
    dimensions: set[str] = set()
    for entry in entries:
        parts = PurePosixPath(entry.path).parts
        if parts[0] != "tests":
            continue
        is_dimension_dir = entry.directory and len(parts) == 2
        has_dimension_parent = not entry.directory and len(parts) >= 3
        if (is_dimension_dir or has_dimension_parent) and not parts[1].startswith(
            (".", "__")
        ):
            dimensions.add(parts[1])

    wanted = [instruction, task_toml]
    for entry in sorted(by_path.values(), key=lambda item: item.path):
        parts = PurePosixPath(entry.path).parts
        if parts[0] != "tests":
            continue
        is_python = entry.path.endswith(".py") and (
            (not dimensions and len(parts) == 2)
            or (len(parts) == 3 and parts[1] in dimensions)
        )
        is_toml = entry.path == "tests/reward.toml" or (
            len(parts) == 3 and parts[1] in dimensions and parts[2] == "rubric.toml"
        )
        if is_python or is_toml:
            wanted.append(entry)
    if len(wanted) - 2 > MAX_CRITERION_FILES:
        raise AuthoringValidationError("task has too many criterion files")
    return wanted


def _decode_manifest_text(raw: bytes, entry: LayerEntry) -> str:
    if len(raw) > MAX_FILE_BYTES:
        raise AuthoringValidationError(f"task {entry.path} exceeds 2 MiB")
    if digest_bytes(raw) != entry.digest:
        raise AuthoringValidationError(
            f"task {entry.path} does not match its manifest digest"
        )
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise AuthoringValidationError(f"task {entry.path} is not UTF-8") from exc


async def _project_from_manifest(
    storage: ObjectStorage,
    archive_digest: str,
) -> WorkspaceProjection | None:
    """Fast path: read only the displayed files, each verified by its digest.

    The materialise path pulls the whole bundle to check the tree against the
    task's Harbor digest -- right for anything that will RUN the task, and
    gigabytes of transfer to display kilobytes of text when browsing.
    Every blob here is content-addressed and individually verified; what this
    path forgoes is only the cross-file completeness check, which reading
    does not need. Returns None (fall back to materialising) when the bundle
    predates layer manifests or the manifest lacks the projection's files.
    """
    get_bytes = getattr(storage, "get_bytes", None)
    if not callable(get_bytes):
        return None
    try:
        raw_manifest = await get_bytes(archive_digest)
    except (FileNotFoundError, OSError):
        return None
    if len(raw_manifest) > MAX_MANIFEST_BYTES:
        return None
    try:
        entries = tuple(decode_layer_manifest(raw_manifest))
    except (LayerManifestError, ValueError):
        # A tarball-era bundle: its archive digest names an archive, not a
        # manifest. The materialise path knows what to do with it.
        return None
    wanted = _wanted_manifest_paths(entries)
    if wanted is None or any(entry.digest is None for entry in wanted):
        return None
    total = 0
    contents: list[str] = []
    for index, entry in enumerate(wanted):
        try:
            raw = await get_bytes(entry.digest)
        except (FileNotFoundError, OSError):
            return None
        text = _decode_manifest_text(raw, entry)
        # Budget criteria sources only, matching _criteria_sources — counting
        # instruction/task.toml would reject on this path what the slow path
        # accepts.
        if index >= 2:
            total += len(raw)
        if total > MAX_MANIFEST_BYTES:
            raise AuthoringValidationError("task criteria sources exceed 16 MiB")
        contents.append(text)
    instruction, task_toml = contents[0], contents[1]
    sources = [
        (entry.path, text) for entry, text in zip(wanted[2:], contents[2:], strict=True)
    ]
    criteria = project_criteria_sources(sources)
    return instruction, task_toml, criteria


def _cache_projection(key: ProjectionCacheKey, projection: WorkspaceProjection) -> None:
    with _projection_state_lock:
        _projection_cache.pop(key, None)
        _projection_cache[key] = projection
        while len(_projection_cache) > MAX_CACHED_PROJECTIONS:
            _projection_cache.popitem(last=False)


def _temporary_snapshot_root(bundle_root: Path, task_id: UUID) -> Path:
    bundle_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix=f".workspace-{task_id}-", dir=bundle_root))


async def _remove_snapshot(root: Path) -> None:
    cleanup = asyncio.create_task(asyncio.to_thread(shutil.rmtree, root))
    try:
        await asyncio.shield(cleanup)
    except asyncio.CancelledError:
        await cleanup
        raise


def _projection_semaphore() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    with _projection_semaphore_lock:
        semaphore = _projection_semaphores.get(loop)
        if semaphore is None:
            semaphore = asyncio.Semaphore(MAX_CONCURRENT_PROJECTIONS)
            _projection_semaphores[loop] = semaphore
        return semaphore


async def _await_without_cancelling[Result](
    task: asyncio.Task[Result],
) -> Result:
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError as cancelled:
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except BaseException:
                break
        with suppress(BaseException):
            task.result()
        raise cancelled


async def _produce_projection(
    storage: ObjectStorage,
    bundle_root: Path,
    task_id: UUID,
    archive_digest: str,
    expected_digest: str,
    cache_key: ProjectionCacheKey,
) -> WorkspaceProjection:
    async with _projection_semaphore():
        fast = await _project_from_manifest(storage, archive_digest)
        if fast is not None:
            _cache_projection(cache_key, fast)
            return fast
        snapshot_root: Path | None = None
        try:
            try:
                snapshot_worker = asyncio.create_task(
                    asyncio.to_thread(_temporary_snapshot_root, bundle_root, task_id)
                )
                snapshot_root = await _await_without_cancelling(snapshot_worker)
                materialisation = asyncio.create_task(
                    materialise_bundle(storage, archive_digest, snapshot_root)
                )
                root = await _await_without_cancelling(materialisation)
                projection_worker = asyncio.create_task(
                    asyncio.to_thread(_project_workspace, root, expected_digest)
                )
                projection = await _await_without_cancelling(projection_worker)
            finally:
                if snapshot_root is not None:
                    await _remove_snapshot(snapshot_root)
        except OSError as exc:
            raise AuthoringStorageUnavailable("task bundle is unavailable") from exc
        _cache_projection(cache_key, projection)
        return projection


def _projection_task(
    storage: ObjectStorage,
    bundle_root: Path,
    task_id: UUID,
    archive_digest: str,
    expected_digest: str,
    cache_key: ProjectionCacheKey,
) -> WorkspaceProjection | asyncio.Task[WorkspaceProjection]:
    loop = asyncio.get_running_loop()
    flight_key = (loop, cache_key)
    with _projection_state_lock:
        projection = _projection_cache.pop(cache_key, None)
        if projection is not None:
            _projection_cache[cache_key] = projection
            return projection
        task = _projection_tasks.get(flight_key)
        if task is None:
            task = loop.create_task(
                _produce_projection(
                    storage,
                    bundle_root,
                    task_id,
                    archive_digest,
                    expected_digest,
                    cache_key,
                )
            )
            _projection_tasks[flight_key] = task

            def remove(completed: asyncio.Task[WorkspaceProjection]) -> None:
                with _projection_state_lock:
                    if _projection_tasks.get(flight_key) is completed:
                        _projection_tasks.pop(flight_key, None)

            task.add_done_callback(remove)
        return task


async def read_task_workspace(
    session: AsyncSession,
    storage: ObjectStorage,
    bundle_root: Path,
    principal: Principal,
    task_id: UUID,
) -> TaskWorkspace:
    task = await session.scalar(
        sa.select(Task).where(Task.task_id == task_id, visible_to(principal))
    )
    if task is None:
        raise AuthoringNotFound(f"no task {task_id}")
    if task.archive_digest is None:
        raise AuthoringValidationError("task bundle is absent from object storage")
    cache_key = (task.task_id, task.archive_digest, task.digest)
    projection_or_task = _projection_task(
        storage,
        bundle_root,
        task.task_id,
        task.archive_digest,
        task.digest,
        cache_key,
    )
    projection = (
        await _await_without_cancelling(projection_or_task)
        if isinstance(projection_or_task, asyncio.Task)
        else projection_or_task
    )
    instruction, task_toml, criteria = projection
    return TaskWorkspace(
        task=task,
        validity_gate=await session.get(ValidityGateResult, task.task_id),
        instruction=instruction,
        task_toml=task_toml,
        criteria=criteria,
        can_edit=(
            task.superseded_by_task_id is None
            and await may_edit(session, task, principal)
        ),
    )
