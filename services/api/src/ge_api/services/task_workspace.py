"""Side-effect-free authoring projection for one visible immutable task."""

from __future__ import annotations

import asyncio
import copy
import tomllib
from dataclasses import dataclass
from threading import Lock
from typing import Any
from uuid import UUID
from weakref import WeakKeyDictionary

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.async_tasks import await_without_cancelling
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
    NATIVE_RUBRIC_READERS,
    RUBRIC_DOCUMENT_NAMES,
    CriteriaProjection,
    criteria_dimensions,
    is_criteria_source,
    project_criteria_sources,
)
from ge_api.services.bundles import harbor_content_digest
from ge_api.services.task_capabilities import read_task_capabilities
from ge_api.services.task_display import (
    store_task_display,
    stored_task_display,
    task_source_revision,
)
from ge_api.services.visibility import may_edit, visible_to
from ge_core.bundle import (
    DIGEST_FILES,
    CorruptBundleObject,
    LegacyTarballBundle,
    open_bundle,
)
from ge_core.harbor.task_instruction import resolve_instruction_path
from ge_core.layer_manifest import LayerManifestError
from ge_core.ports.identity import Principal
from ge_core.ports.storage import ObjectStorage
from ge_core.storage_stream import TooLarge
from ge_core.task_tree import TaskPath

MAX_CRITERION_FILES = 512
MAX_CONCURRENT_PROJECTIONS = 2

type WorkspaceProjection = tuple[str, str, CriteriaProjection]
type ProjectionCacheKey = tuple[UUID, str, str]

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
    """Task content with the caller’s edit, private-save and execution capabilities."""

    task: Task
    validity_gate: ValidityGateResult | None
    instruction: str
    task_toml: str
    criteria: CriteriaProjection
    can_edit: bool
    can_save_private: bool = False
    can_run: bool = False


def parsed_task_toml(
    task_toml: str,
) -> tuple[dict[str, Any] | None, dict[str, object] | None]:
    """The parsed task.toml and Harbor's verifier modes; each None when a stored file no
    longer parses or no longer passes the pinned Harbor's validation."""
    try:
        config = tomllib.loads(task_toml)
    except tomllib.TOMLDecodeError:
        return None, None
    try:
        return config, effective_verifier_modes(config)
    except ValueError:
        return config, None


def effective_verifier_modes(config: dict[str, object]) -> dict[str, object]:
    """Harbor's verifier mode for the task and for each step, as a run resolves them;
    a step with no mode of its own inherits the task's."""
    from harbor.models.task.config import TaskConfig
    from harbor.models.task.verifier_mode import (
        resolve_step_verifier_mode,
        resolve_task_verifier_mode,
    )

    # Harbor's before-validators rewrite the mapping they get; keep the caller's intact.
    task = TaskConfig.model_validate(copy.deepcopy(config))
    return {
        "task": resolve_task_verifier_mode(task).value,
        "steps": [resolve_step_verifier_mode(task, s).value for s in task.steps or []],
    }


def _read_text(path: TaskPath, *, label: str) -> str:
    """The UTF-8 text of a regular file, refused past its cap."""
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


def _criteria_sources(root: TaskPath) -> list[tuple[str, str]]:
    """The criteria source files under tests/ and each steps/<step>/tests/, as
    (path, text)."""
    roots = [root / "tests"]
    steps = root / "steps"
    if steps.is_symlink():
        raise AuthoringValidationError("task steps contain a symbolic link")
    if steps.is_dir():
        folders = sorted(steps.iterdir(), key=lambda step: step.as_posix())
        # A linked step or step tests/ would lead the scan out of the task tree.
        if any(step.is_symlink() or (step / "tests").is_symlink() for step in folders):
            raise AuthoringValidationError("task steps contain a symbolic link")
        roots.extend(step / "tests" for step in folders if step.is_dir())
    candidates: list[TaskPath] = []
    for tests in roots:
        if not tests.is_dir() or tests.is_symlink():
            continue
        for candidate in tests.rglob("*"):
            candidates.append(candidate)
            if len(candidates) > MAX_TREE_ENTRIES:
                raise AuthoringValidationError("task tests contain too many entries")
    candidates.sort(key=lambda candidate: candidate.relative_to(root).as_posix())
    if any(candidate.is_symlink() for candidate in candidates):
        raise AuthoringValidationError("task tests contain a symbolic link")
    dimensions = criteria_dimensions(
        candidate.relative_to(root).as_posix()
        for candidate in candidates
        if candidate.is_dir()
    )
    sources: list[tuple[str, str]] = []
    total = 0
    for candidate in candidates:
        if not candidate.is_file():
            continue
        path = candidate.relative_to(root).as_posix()
        if not is_criteria_source(path, dimensions):
            continue
        if len(sources) >= MAX_CRITERION_FILES:
            raise AuthoringValidationError("task has too many criterion files")
        try:
            source = _read_text(candidate, label=path)
        except AuthoringValidationError as exc:
            if candidate.name not in RUBRIC_DOCUMENT_NAMES:
                raise
            source = f"Rubric could not be read: {exc}"
        total += len(source.encode("utf-8"))
        if total > MAX_MANIFEST_BYTES:
            raise AuthoringValidationError("task criteria sources exceed 16 MiB")
        sources.append((path, source))
    return sources


def _project_workspace(
    root: TaskPath,
    expected_digest: str,
) -> WorkspaceProjection:
    """The workspace view of a task tree, checked against its digest."""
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


#: What the workspace projection reads: the instruction (root or per step), the
#: task, the criteria sources `_criteria_sources` selects, and the digest's ignore file.
WORKSPACE_FILES: tuple[str, ...] = (
    "task.toml",
    "instruction.md",
    "steps/*/instruction.md",
    "tests/*.py",
    "tests/*/*.py",
    "tests/reward.toml",
    "tests/*/*.toml",
    "tests/*/*/*.toml",
    "steps/*/tests/*.py",
    "steps/*/tests/*/*.py",
    "steps/*/tests/reward.toml",
    "steps/*/tests/*/*.toml",
    "steps/*/tests/*/*/*.toml",
    *(
        pattern
        for path in NATIVE_RUBRIC_READERS
        for pattern in (path, f"steps/*/{path}")
    ),
    *(
        f"{prefix}/{name}"
        for prefix in ("tests", "tests/**", "steps/*/tests", "steps/*/tests/**")
        for name in RUBRIC_DOCUMENT_NAMES
    ),
    *DIGEST_FILES,
)


def _projection_semaphore() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    with _projection_semaphore_lock:
        semaphore = _projection_semaphores.get(loop)
        if semaphore is None:
            semaphore = asyncio.Semaphore(MAX_CONCURRENT_PROJECTIONS)
            _projection_semaphores[loop] = semaphore
        return semaphore


async def _produce_projection(
    storage: ObjectStorage,
    archive_digest: str,
    expected_digest: str,
) -> WorkspaceProjection:
    """Read the displayed files into memory, each capped, and project them."""
    async with _projection_semaphore():
        try:
            async with open_bundle(storage, archive_digest, WORKSPACE_FILES) as opened:
                return await asyncio.to_thread(
                    _project_workspace, opened.root, expected_digest
                )
        except (FileNotFoundError, OSError) as exc:
            raise AuthoringStorageUnavailable("task bundle is unavailable") from exc
        except (LegacyTarballBundle, CorruptBundleObject, LayerManifestError) as exc:
            raise AuthoringValidationError(str(exc)) from exc
        except TooLarge as exc:
            raise AuthoringValidationError(f"task file exceeds 2 MiB ({exc})") from exc


def _projection_task(
    storage: ObjectStorage,
    archive_digest: str,
    expected_digest: str,
    cache_key: ProjectionCacheKey,
) -> asyncio.Task[WorkspaceProjection]:
    """One in-flight projection per task revision; concurrent requests share it."""
    loop = asyncio.get_running_loop()
    flight_key = (loop, cache_key)
    with _projection_state_lock:
        task = _projection_tasks.get(flight_key)
        if task is None:
            task = loop.create_task(
                _produce_projection(storage, archive_digest, expected_digest)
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
    principal: Principal,
    task_id: UUID,
) -> TaskWorkspace:
    """A task's workspace, read from its stored manifest."""
    task = await session.scalar(
        sa.select(Task).where(Task.task_id == task_id, visible_to(principal))
    )
    if task is None:
        raise AuthoringNotFound(f"no task {task_id}")
    if task.archive_digest is None:
        raise AuthoringValidationError("task bundle is absent from object storage")
    cache_key = (task.task_id, task.archive_digest, task.digest)
    projection = await stored_task_display(session, task)
    if projection is None:
        revision = task_source_revision(task)
        projection = await await_without_cancelling(
            _projection_task(storage, task.archive_digest, task.digest, cache_key)
        )
        current = await session.scalar(
            sa.select(Task)
            .where(Task.task_id == task_id, visible_to(principal))
            .with_for_update(read=True)
            .execution_options(populate_existing=True)
        )
        if current is None:
            raise AuthoringNotFound(f"no task {task_id}")
        if task_source_revision(current) != revision:
            raise AuthoringStorageUnavailable(
                "task source changed during preparation; retry"
            )
        task = current
        await store_task_display(session, task, projection)
    instruction, task_toml, criteria = projection
    validity_gate = await session.get(ValidityGateResult, task.task_id)
    capabilities = await read_task_capabilities(session, task, principal)
    return TaskWorkspace(
        task=task,
        validity_gate=validity_gate,
        instruction=instruction,
        task_toml=task_toml,
        criteria=criteria,
        can_run=capabilities.can_run,
        can_save_private=capabilities.can_save_private,
        can_edit=(
            task.superseded_by_task_id is None
            and await may_edit(session, task, principal)
        ),
    )
