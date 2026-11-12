"""Immutable, bundle-native draft authoring.

A draft is a mutable pointer to an append-only chain of layered CAS manifests.
Editing never creates or updates a ``Task``: promotion into the immutable task
index is a later workflow with its own verification and approval boundary.
"""

from __future__ import annotations

import asyncio
import re
import tomllib
from contextlib import AsyncExitStack
from dataclasses import dataclass
from datetime import datetime
from pathlib import PurePosixPath
from typing import Literal, cast
from uuid import UUID, uuid4

import sqlalchemy as sa
import tomlkit
import tomlkit.exceptions
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.authoring_schemas import AuthoringCompileRequest, DraftConfigPatch
from ge_api.db.tables import (
    DraftQualityCheckRun,
    DraftRevision,
    DraftRevisionGateResult,
    JobSubmission,
    Submission,
    Task,
    TaskDraft,
    TrialCriterionResult,
    ValidityGateRun,
)
from ge_api.services.app_selection import APP_SELECTION_BASE_MARKER
from ge_api.services.benchmark_access import lock_task_benchmark_grants
from ge_api.services.bundle_stream import UploadRefused
from ge_api.services.bundles import (
    BundleError,
    harbor_content_digest,
    harbor_content_digest_from_entries,
    is_harbor_ignored_path,
    lock_task_identity,
    parse_bundle_off_loop,
)
from ge_api.services.forks import ForkRefused, fork_identity, rewrite_task_name
from ge_api.services.orgs import fork_org, org_refusal
from ge_api.services.run_outputs import LiveRelayStore, live_trial_refs
from ge_api.services.upload_secrets import check_written_files
from ge_api.services.visibility import may_edit, runnable_to
from ge_core.bundle import (
    DIGEST_FILES,
    MAX_TREE_ENTRIES,
    CorruptBundleObject,
    LegacyTarballBundle,
    derive_bundle,
    is_instruction_path,
    open_bundle,
    parse_view,
)
from ge_core.harbor.authoring import (
    AuthoringCompileError,
    ConfigOperation,
    compile_task_toml,
)
from ge_core.harbor.authoring_paths import AuthoringPathError, editable_authoring_path
from ge_core.harbor.authoring_schema import task_authoring_schema
from ge_core.harbor.scaffold import (
    TaskScaffold,
    build_task_scaffold,
    scaffold_directories,
)
from ge_core.layer_manifest import (
    CONTENT_TYPE,
    EXECUTABLE_MODE,
    REGULAR_MODE,
    LayerEntry,
    LayerManifestError,
    decode_layer_manifest,
    digest_bytes,
    encode_layer_manifest,
)
from ge_core.models.review import SEALED_STATES
from ge_core.ports.identity import Principal
from ge_core.ports.runner import RunStatus
from ge_core.ports.storage import ObjectStorage, StoredObject
from ge_core.secret_scan import task_toml_refusal
from ge_core.storage_stream import CorruptObject, TooLarge, read_entry
from ge_core.task_tree import ManifestTree

MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_MANIFEST_BYTES = 16 * 1024 * 1024
MAX_AUTHORING_READ_CONCURRENCY = 8
MAX_PATH_BYTES = 1024
MAX_PATH_COMPONENT_BYTES = 255
MAX_COMPILE_TEXT_BYTES = 16 * 1024 * 1024
_SECRET_KEY = re.compile(r"(?:KEY|SECRET|TOKEN|PASSWORD|CREDENTIAL|AUTH)", re.I)
_EMPTY_ENV_REFERENCE = re.compile(r"^\$\{[A-Za-z_][A-Za-z0-9_]*:-\}$")

_EDITABLE_ROOTS = frozenset({"instruction.md", "task.toml"})
_EDITABLE_DIRS = frozenset({"tests", "solution"})
_PRESERVED_AUTHORING_DIRS = frozenset({"environment", "solution", "tests"})
_STORAGE_CAPABILITIES = (
    "get_prefix",
    "put_bytes",
    "put_dir_layered",
    "materialise_dir",
)


class AuthoringError(Exception):
    """Base class for stable service-layer failures."""


class AuthoringNotFound(AuthoringError, LookupError):
    """The caller cannot see the requested task, draft, revision, or file."""


class AuthoringConflict(AuthoringError, RuntimeError):
    """The requested mutation is incompatible with current durable state."""

    status_code = 409

    def __init__(
        self, message: str, *, current_revision_id: UUID | None = None
    ) -> None:
        super().__init__(message)
        self.current_revision_id = current_revision_id


class AuthoringValidationError(AuthoringError, ValueError):
    """Contributor input is outside the bounded text-authoring contract."""


class AuthoringStorageUnavailable(AuthoringError, RuntimeError):
    """The configured object store cannot safely host layered draft revisions."""

    code = "layered_authoring_unavailable"


type AuthoringActionCode = Literal[
    "schema_conflict",
    "spend_refused",
    "credential_conflict",
    "gate_run_refused",
    "platform_revalidation_unavailable",
    "required_app_credentials_unsupported",
    "lane_refused",
]


class AuthoringActionRefused(AuthoringError, RuntimeError):
    """A well-formed private authoring action cannot proceed categorically."""

    def __init__(
        self,
        message: str,
        *,
        code: AuthoringActionCode,
        status_code: int,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code


@dataclass(frozen=True, slots=True)
class AuthoringDraft:
    draft_id: UUID
    base_task_id: UUID | None
    forked_from_digest: str | None
    org: str
    name: str
    current_revision_id: UUID
    sequence: int
    manifest_digest: str
    harbor_digest: str
    contributor_id: str
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class ForkDraftCreation:
    draft: AuthoringDraft
    created: bool


@dataclass(frozen=True, slots=True)
class AuthoringTreeEntry:
    path: str
    directory: bool
    digest: str | None
    size_bytes: int | None


@dataclass(frozen=True, slots=True)
class AuthoringFile:
    revision_id: UUID
    path: str
    content: str


@dataclass(frozen=True, slots=True)
class AuthoringCompilePreview:
    draft: AuthoringDraft
    task_toml: str
    config: dict
    changed: bool


@dataclass(frozen=True, slots=True)
class DraftRevisionGate:
    draft_id: UUID
    revision: DraftRevision
    gate: DraftRevisionGateResult | None
    quality_check_status: RunStatus | None = None
    quality_failed_criteria: tuple[str, ...] = ()
    active_job: ActiveDraftGateJob | None = None


@dataclass(frozen=True, slots=True)
class ActiveDraftGateJob:
    job_id: UUID
    status: RunStatus
    live_trial_ids: tuple[str, ...] = ()


async def _quality_state(
    session: AsyncSession, gate: DraftRevisionGateResult | None
) -> tuple[RunStatus | None, tuple[str, ...]]:
    if gate is None or gate.quality_check_job_id is None:
        return None, ()
    job = await session.get(JobSubmission, gate.quality_check_job_id)
    quality = await session.get(DraftQualityCheckRun, gate.quality_check_job_id)
    failed: tuple[str, ...] = ()
    if (
        quality is not None
        and quality.result_recorded_at is not None
        and quality.trial_id is not None
    ):
        failed = tuple(
            await session.scalars(
                sa.select(TrialCriterionResult.criterion_id)
                .where(
                    TrialCriterionResult.trial_id == quality.trial_id,
                    TrialCriterionResult.dimension == "quality",
                    TrialCriterionResult.status == "scored",
                    TrialCriterionResult.score == 0.0,
                )
                .order_by(TrialCriterionResult.criterion_id)
            )
        )
    return (job.status if job is not None else None), failed


async def _active_draft_gate_job(
    session: AsyncSession,
    revision_id: UUID,
    live_relay_store: LiveRelayStore | None = None,
) -> ActiveDraftGateJob | None:
    associated_jobs = sa.union_all(
        sa.select(ValidityGateRun.job_id).where(
            ValidityGateRun.draft_revision_id == revision_id
        ),
        sa.select(DraftQualityCheckRun.job_id).where(
            DraftQualityCheckRun.revision_id == revision_id
        ),
    )
    rows = (
        await session.execute(
            sa.select(JobSubmission)
            .where(
                JobSubmission.job_id.in_(associated_jobs),
                JobSubmission.status.in_((RunStatus.PENDING, RunStatus.RUNNING)),
            )
            .order_by(JobSubmission.submitted_at.desc(), JobSubmission.job_id.desc())
            .limit(2)
        )
    ).all()
    if len(rows) > 1:
        raise AuthoringConflict(
            "multiple active gate jobs exist for this draft revision"
        )
    if not rows:
        return None
    job = rows[0][0]
    live_trial_ids = tuple(await live_trial_refs(job, live_relay_store))
    return ActiveDraftGateJob(job.job_id, job.status, live_trial_ids)


def _require_layered_storage(storage: object) -> ObjectStorage:
    missing = [
        name
        for name in _STORAGE_CAPABILITIES
        if not callable(getattr(storage, name, None))
    ]
    if missing:
        raise AuthoringStorageUnavailable(
            "draft authoring requires layered object storage capabilities: "
            + ", ".join(missing)
        )
    return cast(ObjectStorage, storage)


def _snapshot(draft: TaskDraft, revision: DraftRevision) -> AuthoringDraft:
    return AuthoringDraft(
        draft_id=draft.draft_id,
        base_task_id=draft.base_task_id,
        forked_from_digest=draft.forked_from_digest,
        org=draft.org,
        name=draft.name,
        current_revision_id=revision.revision_id,
        sequence=revision.sequence,
        manifest_digest=revision.manifest_digest,
        harbor_digest=revision.harbor_digest,
        contributor_id=draft.contributor_id,
        updated_at=revision.created_at,
    )


def _canonical_path(raw: str) -> str:
    if not raw or "\\" in raw:
        raise AuthoringValidationError("bundle path must be a non-empty POSIX path")
    try:
        encoded = raw.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise AuthoringValidationError("bundle path must be valid UTF-8") from exc
    path = PurePosixPath(raw)
    if (
        "\x00" in raw
        or path.is_absolute()
        or raw != path.as_posix()
        or any(part in {"", ".", ".."} for part in path.parts)
        or len(encoded) > MAX_PATH_BYTES
        or any(
            len(part.encode("utf-8")) > MAX_PATH_COMPONENT_BYTES for part in path.parts
        )
    ):
        raise AuthoringValidationError(f"unsafe noncanonical bundle path: {raw!r}")
    return raw


def _editable_path(raw: str) -> str:
    """Allow task authoring files and the instructions executed by each step."""
    path = _canonical_path(raw)
    if (
        path not in _EDITABLE_ROOTS
        and not is_instruction_path(path)
        and PurePosixPath(path).parts[0] not in _EDITABLE_DIRS
    ):
        raise AuthoringValidationError(
            "authoring may edit instruction.md, task.toml, tests/**, or solution/**"
        )
    if path in _EDITABLE_DIRS:
        raise AuthoringValidationError(f"{path} is a directory, not an editable file")
    return path


def _batch_editable_path(raw: str) -> str:
    if raw == "task.toml":
        return raw
    try:
        return editable_authoring_path(raw)
    except AuthoringPathError as exc:
        raise AuthoringValidationError(str(exc)) from exc


def _prune_empty_parent_directories(
    entries: list[LayerEntry], deleted_paths: set[str]
) -> list[LayerEntry]:
    updated = entries
    for path in deleted_paths:
        for parent in PurePosixPath(path).parents:
            relative = parent.as_posix()
            if relative == "." or relative in _PRESERVED_AUTHORING_DIRS:
                break
            prefix = f"{relative}/"
            if not any(entry.path.startswith(prefix) for entry in updated):
                updated = [entry for entry in updated if entry.path != relative]
    return updated


def _reads_outright(principal: Principal, contributor_id: str) -> bool:
    """Whether *principal* reads a draft by *contributor_id* without asking its base
    task: an operator, or the draft's own author."""
    return principal.is_admin or contributor_id == principal.user_id


async def readable_drafts(
    session: AsyncSession, principal: Principal, ids: set[UUID]
) -> set[UUID]:
    """The drafts among *ids* that *principal* may read: their own (any, for operators)
    in one query, and another author's only through `_draft_row`'s base-task rule."""
    rows = (
        await session.execute(
            sa.select(TaskDraft.draft_id, TaskDraft.contributor_id).where(
                TaskDraft.draft_id.in_(ids)
            )
        )
    ).all()
    readable = {draft for draft, owner in rows if _reads_outright(principal, owner)}
    # Review finding shown invalid: a stream names the drafts its pages show, and
    # another author's draft reaches here only when the viewer edits its base task, so
    # no measured batch pays this per-draft check; batching it is unmeasured (PR 1779).
    for draft_id, _ in rows:
        if draft_id in readable:
            continue
        try:
            await _draft_row(session, principal, draft_id)
        except AuthoringNotFound:
            continue
        readable.add(draft_id)
    return readable


async def _draft_row(
    session: AsyncSession,
    principal: Principal,
    draft_id: UUID,
    *,
    for_update: bool = False,
) -> TaskDraft:
    """Read an authorized draft, locking its task and benchmark grants for writes."""

    async def base_task(draft: TaskDraft, *, lock: bool = False) -> Task | None:
        """Load the base, optionally locking it without blocking launch FKs."""
        if draft.base_task_id is None:
            return None
        statement = sa.select(Task).where(Task.task_id == draft.base_task_id)
        if lock:
            statement = statement.with_for_update(key_share=True)
        return await session.scalar(statement.execution_options(populate_existing=True))

    async def visible(draft: TaskDraft, task: Task | None) -> bool:
        """Admit draft owners, operators or callers authorized to edit its base task."""
        if _reads_outright(principal, draft.contributor_id):
            return True
        if task is None:
            return False
        return await may_edit(session, task, principal)

    draft = await session.get(TaskDraft, draft_id)
    task = await base_task(draft) if draft is not None else None
    if draft is None or not await visible(draft, task):
        raise AuthoringNotFound(f"no draft {draft_id}")
    if not for_update:
        return draft

    # Identity precedes row locks as in save/deletion; NO KEY UPDATE permits launch FKs.
    # Benchmark grants remain locked through the fresh authorization check and write.
    if task is not None:
        await lock_task_identity(session, task.org, task.name)
    task = await base_task(draft, lock=True)
    draft = await session.scalar(
        sa.select(TaskDraft)
        .where(TaskDraft.draft_id == draft_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if task is not None:
        await lock_task_benchmark_grants(session, task, principal)
    if draft is None or not await visible(draft, task):
        raise AuthoringNotFound(f"no draft {draft_id}")
    return draft


async def _current_revision(session: AsyncSession, draft: TaskDraft) -> DraftRevision:
    revision = await session.get(DraftRevision, draft.current_revision_id)
    if revision is None or revision.draft_id != draft.draft_id:
        raise RuntimeError(f"draft {draft.draft_id} has no valid current revision")
    return revision


async def _locked_revision(
    session: AsyncSession,
    principal: Principal,
    draft_id: UUID,
    expected_revision: UUID,
) -> tuple[TaskDraft, DraftRevision]:
    draft = await _draft_row(session, principal, draft_id, for_update=True)
    current = await _current_revision(session, draft)
    if current.revision_id != expected_revision:
        raise AuthoringConflict(
            "draft changed since it was read; reload before saving",
            current_revision_id=current.revision_id,
        )
    return draft, current


async def revision_sealed(session: AsyncSession, revision_id: UUID) -> bool:
    """Whether a submission in review, or past it, seals *revision_id* from change."""
    return (
        await session.scalar(
            sa.select(Submission.submission_id).where(
                Submission.draft_revision_id == revision_id,
                Submission.state.in_(SEALED_STATES),
            )
        )
    ) is not None


async def _require_editable_revision(session: AsyncSession, revision_id: UUID) -> None:
    if await revision_sealed(session, revision_id):
        raise AuthoringConflict("submitted draft revisions are sealed from editing")


async def _manifest_entries(
    storage: ObjectStorage, revision: DraftRevision
) -> tuple[LayerEntry, ...]:
    """The entries of a draft revision's manifest, checked and decoded."""
    return await manifest_entries_at(storage, revision.manifest_digest)


async def manifest_entries_at(
    storage: ObjectStorage, manifest_digest: str
) -> tuple[LayerEntry, ...]:
    """The entries of the stored manifest at *manifest_digest*, checked and decoded."""
    raw = await storage.get_prefix(manifest_digest, MAX_MANIFEST_BYTES + 1)

    return await asyncio.to_thread(_decode_manifest_entries, raw, manifest_digest)


def _decode_manifest_entries(
    raw: bytes, manifest_digest: str
) -> tuple[LayerEntry, ...]:
    if len(raw) > MAX_MANIFEST_BYTES:
        raise AuthoringValidationError("draft manifest exceeds 16 MiB")
    if digest_bytes(raw) != manifest_digest:
        raise AuthoringValidationError(
            "draft manifest does not match its content address"
        )
    try:
        entries = decode_layer_manifest(raw)
    except LayerManifestError as exc:
        raise AuthoringValidationError(str(exc)) from exc
    if len(entries) > MAX_TREE_ENTRIES:
        raise AuthoringValidationError("draft tree has too many entries")
    return entries


async def _read_entry(
    storage: ObjectStorage, entries: tuple[LayerEntry, ...], path: str
) -> bytes:
    """The verified bytes of the file at *path* in *entries*."""
    if any(item.path == path and item.directory for item in entries):
        raise AuthoringValidationError(f"{path} is a directory, not a text file")
    entry = next(
        (item for item in entries if item.path == path and not item.directory), None
    )
    if entry is None or entry.digest is None or entry.size is None:
        raise AuthoringNotFound(f"draft has no file {path}")
    return await _read_draft_file(storage, entry, f"draft file {path}")


async def _read_draft_file(
    storage: ObjectStorage, entry: LayerEntry, label: str
) -> bytes:
    """*entry*'s verified bytes under the 2 MiB authoring cap; *label* names it."""
    try:
        return await read_entry(storage, entry, cap=MAX_FILE_BYTES)
    except TooLarge as exc:
        raise AuthoringValidationError(f"{label} exceeds 2 MiB") from exc
    except CorruptObject as exc:
        raise AuthoringValidationError(
            f"{label} does not match its content address"
        ) from exc


async def _reject_ignored(
    storage: ObjectStorage, entries: tuple[LayerEntry, ...], path: str
) -> None:
    """Refuse *path* when the draft's .gitignore makes Harbor ignore it."""
    gitignore = next(
        (item for item in entries if item.path == ".gitignore" and not item.directory),
        None,
    )
    lines: list[str] | None = None
    if gitignore is not None:
        raw = await _read_draft_file(storage, gitignore, "draft .gitignore")
        try:
            lines = raw.decode("utf-8").splitlines()
        except UnicodeDecodeError as exc:
            raise AuthoringValidationError("draft .gitignore is not UTF-8") from exc
    if is_harbor_ignored_path(path, gitignore_lines=lines):
        raise AuthoringValidationError(f"draft file {path} is ignored by Harbor")


def is_rubric_toml_path(path: str) -> bool:
    """A TOML RewardKit reads as a rubric: tests/reward.toml, or one in a dimension
    folder under tests/ or one rubric folder down (as `rewardkit tests/rubric`)."""
    parts = PurePosixPath(path).parts
    if parts[:1] != ("tests",) or not path.endswith(".toml"):
        return False
    return path == "tests/reward.toml" or (
        len(parts) in (3, 4)
        and not any(part.startswith((".", "__")) for part in parts[1:-1])
    )


def _enforce_rewardkit_policy(entries: tuple[LayerEntry, ...], path: str) -> None:
    """Allow a tests/ TOML only where RewardKit reads a rubric, one per folder."""
    target = PurePosixPath(path)
    if target.parts[0] != "tests" or target.suffix.lower() != ".toml":
        return
    canonical = is_rubric_toml_path(path)
    siblings = [
        entry.path
        for entry in entries
        if not entry.directory
        and entry.path != path
        and PurePosixPath(entry.path).parent == target.parent
        and PurePosixPath(entry.path).suffix.lower() == ".toml"
    ]
    if not canonical or siblings:
        raise AuthoringValidationError(
            "this editor's RewardKit authoring policy allows tests/reward.toml "
            "and one TOML per dimension folder (tests/<dimension>/ or "
            "tests/<rubric>/<dimension>/); other TOML layouts are ambiguous here"
        )


def _bounded_task_toml(data: bytes) -> None:
    """Refuse a task.toml past the upload bound on size or nesting before any parse,
    which could otherwise spend unbounded memory on it."""
    if refusal := task_toml_refusal(len(data), data):
        raise AuthoringValidationError(refusal)


def _enforce_task_identity(data: bytes, draft: TaskDraft) -> None:
    """Refuse a task.toml past the size or nesting bound before parsing it, then one
    that does not parse or renames the draft's `[task].name`."""
    _bounded_task_toml(data)
    try:
        raw = tomllib.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise AuthoringValidationError(
            "task.toml must remain valid UTF-8 TOML"
        ) from exc
    expected = f"{draft.org}/{draft.name}"
    task = raw.get("task")
    if not isinstance(task, dict) or task.get("name") != expected:
        raise AuthoringValidationError(
            f"task.toml identity [task].name must remain {expected!r}"
        )


async def create_or_resume_draft(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    base_task_id: UUID,
) -> AuthoringDraft:
    """Create or resume an editable task draft under identity and grant locks."""
    storage = _require_layered_storage(storage)
    task = await session.get(Task, base_task_id)
    if task is None:
        raise AuthoringNotFound(f"no task {base_task_id}")
    await lock_task_identity(session, task.org, task.name)
    task = await session.scalar(
        sa.select(Task)
        .where(Task.task_id == base_task_id)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    )
    if task is not None:
        await lock_task_benchmark_grants(session, task, principal)
    if task is None or not await may_edit(session, task, principal):
        raise AuthoringNotFound(f"no task {base_task_id}")
    if task.superseded_by_task_id is not None:
        raise AuthoringConflict("only the current immutable task version is editable")
    existing = await session.scalar(
        sa.select(TaskDraft).where(TaskDraft.base_task_id == task.task_id)
    )
    if existing is not None:
        return _snapshot(existing, await _current_revision(session, existing))
    if task.archive_digest is None:
        raise AuthoringValidationError(
            "task bundle is indexed but absent from object storage"
        )

    # The stored manifest is the draft's first revision: nothing is re-stored.
    if await _stored_harbor_digest(storage, task.archive_digest) != task.digest:
        raise AuthoringValidationError(
            "stored task bundle does not match its Harbor digest"
        )
    seed_manifest = task.archive_digest

    draft_id, revision_id = uuid4(), uuid4()
    draft = TaskDraft(
        draft_id=draft_id,
        contributor_id=task.contributor_id,
        org=task.org,
        name=task.name,
        base_task_id=task.task_id,
        current_revision_id=revision_id,
    )
    revision = DraftRevision(
        revision_id=revision_id,
        draft_id=draft_id,
        parent_revision_id=None,
        sequence=1,
        manifest_digest=seed_manifest,
        harbor_digest=task.digest,
        created_by=principal.user_id,
    )
    session.add_all([draft, revision])
    await session.flush()
    return _snapshot(draft, revision)


async def create_or_resume_new_draft(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    *,
    org: str,
    name: str,
    description: str = "",
) -> AuthoringDraft:
    """Create one private, unminted draft from the shared Harbor scaffold."""
    storage = _require_layered_storage(storage)
    try:
        scaffold = build_task_scaffold(
            org=org,
            name=name,
            description=description,
        )
    except ValueError as exc:
        raise AuthoringValidationError(str(exc)) from exc

    await lock_task_identity(session, scaffold.org, scaffold.name)
    task_exists = await session.scalar(
        sa.select(sa.literal(True)).where(
            sa.exists().where(
                Task.org == scaffold.org,
                Task.name == scaffold.name,
            )
        )
    )
    if task_exists:
        raise AuthoringConflict("task identity is unavailable for new-task authoring")
    # Review note (PR 811): the org lock is held through the scaffold write below. Draft
    # creation is rare and the lock covers one org, so other orgs never wait on it.
    refusal = await org_refusal(session, principal.user_id, scaffold.org, scaffold.name)
    if refusal is not None:
        raise AuthoringConflict(refusal)

    existing = await session.scalar(
        sa.select(TaskDraft).where(
            TaskDraft.contributor_id == principal.user_id,
            TaskDraft.org == scaffold.org,
            TaskDraft.name == scaffold.name,
            TaskDraft.base_task_id.is_(None),
        )
    )
    if existing is not None:
        if existing.forked_from_digest is not None:
            raise AuthoringConflict(
                "task identity is unavailable for new-task authoring"
            )
        return _snapshot(existing, await _current_revision(session, existing))

    try:
        stored, harbor_digest = await _store_scaffold(storage, scaffold)
    except OSError as exc:
        raise AuthoringStorageUnavailable(
            "layered authoring storage could not persist the new task scaffold"
        ) from exc

    draft_id, revision_id = uuid4(), uuid4()
    draft = TaskDraft(
        draft_id=draft_id,
        contributor_id=principal.user_id,
        org=scaffold.org,
        name=scaffold.name,
        base_task_id=None,
        current_revision_id=revision_id,
    )
    revision = DraftRevision(
        revision_id=revision_id,
        draft_id=draft_id,
        parent_revision_id=None,
        sequence=1,
        manifest_digest=stored.digest,
        harbor_digest=harbor_digest,
        created_by=principal.user_id,
    )
    session.add_all([draft, revision])
    await session.flush()
    return _snapshot(draft, revision)


async def _runnable_fork_parent(
    session: AsyncSession,
    principal: Principal,
    parent_task_id: UUID,
    *,
    for_update: bool = False,
) -> Task:
    """Require execution access, rechecked under source and granting-benchmark locks."""
    statement = sa.select(Task).where(Task.task_id == parent_task_id)
    if not for_update:
        statement = statement.where(runnable_to(principal))
    else:
        statement = statement.with_for_update(read=True).execution_options(
            populate_existing=True
        )
    parent = await session.scalar(statement)
    if parent is None:
        raise AuthoringNotFound(f"no task {parent_task_id}")
    if for_update:
        await lock_task_benchmark_grants(session, parent, principal)
    if for_update and not await session.scalar(
        sa.select(sa.literal(True)).where(
            sa.exists().where(
                Task.task_id == parent_task_id,
                runnable_to(principal),
            )
        )
    ):
        raise AuthoringNotFound(f"no task {parent_task_id}")
    return parent


async def _store_scaffold(
    storage: ObjectStorage, scaffold: TaskScaffold
) -> tuple[StoredObject, str]:
    """Store a new task's scaffold file by file from memory; return its manifest
    and Harbor digest, as `put_dir_layered` of the written tree would."""
    directories = tuple(
        LayerEntry(path, directory=True) for path in scaffold_directories(scaffold)
    )
    files = {file.path: file.data for file in scaffold.files}
    modes = {
        file.path: EXECUTABLE_MODE if file.mode & 0o111 else REGULAR_MODE
        for file in scaffold.files
    }
    stored, entries = await derive_bundle(storage, directories, files, modes=modes)
    tree = ManifestTree(entries, files)
    return stored, harbor_content_digest(tree.root)


async def _stored_harbor_digest(storage: ObjectStorage, archive_digest: str) -> str:
    """A stored bundle's Harbor digest from its manifest, reading `DIGEST_FILES`."""
    try:
        async with open_bundle(storage, archive_digest, DIGEST_FILES) as opened:
            return harbor_content_digest_from_entries(opened.root, opened.entries)
    except (CorruptBundleObject, LegacyTarballBundle) as exc:
        raise AuthoringValidationError(str(exc)) from exc


async def _derive_fork_bundle(
    storage: ObjectStorage,
    archive_digest: str,
    *,
    parent_digest: str,
    qualified_name: str,
) -> tuple[StoredObject, str]:
    """The fork's manifest: the parent's entries with only `task.toml` renamed."""
    try:
        async with open_bundle(
            storage, archive_digest, ("task.toml", *DIGEST_FILES)
        ) as opened:
            parent = harbor_content_digest_from_entries(opened.root, opened.entries)
            if parent != parent_digest:
                raise AuthoringValidationError(
                    "stored parent bundle does not match its Harbor digest"
                )
            try:
                rewrite_task_name(opened.root / "task.toml", qualified_name)
            except ForkRefused as exc:
                raise AuthoringValidationError(str(exc)) from exc
            stored, entries = await derive_bundle(
                storage, opened.entries, opened.changes()
            )
            return stored, harbor_content_digest_from_entries(opened.root, entries)
    except (CorruptBundleObject, LegacyTarballBundle) as exc:
        raise AuthoringValidationError(str(exc)) from exc


async def create_or_resume_fork_draft(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    parent_task_id: UUID,
    *,
    name: str,
    org: str | None = None,
) -> ForkDraftCreation:
    """Create one private draft whose only initial content delta is its identity."""
    storage = _require_layered_storage(storage)
    parent = await _runnable_fork_parent(session, principal, parent_task_id)
    if parent.archive_digest is None:
        raise AuthoringValidationError("parent bundle is absent from object storage")
    parent_digest = parent.digest
    parent_archive_digest = parent.archive_digest
    try:
        resolved_org, resolved_name = fork_identity(
            parent,
            name=name,
            org=org or await fork_org(session, principal.user_id, parent.org),
        )
    except ForkRefused as exc:
        raise AuthoringValidationError(str(exc)) from exc

    existing_query = sa.select(TaskDraft).where(
        TaskDraft.contributor_id == principal.user_id,
        TaskDraft.org == resolved_org,
        TaskDraft.name == resolved_name,
        TaskDraft.base_task_id.is_(None),
    )
    existing = await session.scalar(existing_query)
    if existing is not None:
        for identity in sorted(
            {(parent.org, parent.name), (resolved_org, resolved_name)}
        ):
            await lock_task_identity(session, *identity)
        parent = await _runnable_fork_parent(
            session, principal, parent_task_id, for_update=True
        )
        if await session.scalar(
            sa.select(sa.literal(True)).where(
                sa.exists().where(Task.org == resolved_org, Task.name == resolved_name)
            )
        ):
            raise AuthoringConflict("task identity is unavailable for fork authoring")
        existing = await session.scalar(existing_query)
        if existing is None or existing.forked_from_digest != parent.digest:
            raise AuthoringConflict("task identity is unavailable for fork authoring")
        return ForkDraftCreation(
            draft=_snapshot(existing, await _current_revision(session, existing)),
            created=False,
        )

    try:
        stored, harbor_digest = await _derive_fork_bundle(
            storage,
            parent_archive_digest,
            parent_digest=parent_digest,
            qualified_name=f"{resolved_org}/{resolved_name}",
        )
    except OSError as exc:
        raise AuthoringStorageUnavailable(
            "parent bundle is unavailable for fork authoring"
        ) from exc

    for identity in sorted({(parent.org, parent.name), (resolved_org, resolved_name)}):
        await lock_task_identity(session, *identity)
    parent = await _runnable_fork_parent(
        session, principal, parent_task_id, for_update=True
    )
    if (parent.digest, parent.archive_digest) != (
        parent_digest,
        parent_archive_digest,
    ):
        raise AuthoringConflict("fork parent changed while its bundle was prepared")
    if await session.scalar(
        sa.select(sa.literal(True)).where(
            sa.exists().where(Task.org == resolved_org, Task.name == resolved_name)
        )
    ):
        raise AuthoringConflict("task identity is unavailable for fork authoring")
    refusal = await org_refusal(
        session,
        principal.user_id,
        resolved_org,
        resolved_name,
        fork=parent.org == resolved_org,
    )
    if refusal is not None:
        raise AuthoringConflict(refusal)
    existing = await session.scalar(existing_query)
    if existing is not None:
        if existing.forked_from_digest != parent_digest:
            raise AuthoringConflict("task identity is unavailable for fork authoring")
        return ForkDraftCreation(
            draft=_snapshot(existing, await _current_revision(session, existing)),
            created=False,
        )

    draft_id, revision_id = uuid4(), uuid4()
    draft = TaskDraft(
        draft_id=draft_id,
        contributor_id=principal.user_id,
        org=resolved_org,
        name=resolved_name,
        base_task_id=None,
        forked_from_digest=parent_digest,
        current_revision_id=revision_id,
    )
    revision = DraftRevision(
        revision_id=revision_id,
        draft_id=draft_id,
        parent_revision_id=None,
        sequence=1,
        manifest_digest=stored.digest,
        harbor_digest=harbor_digest,
        created_by=principal.user_id,
    )
    session.add_all([draft, revision])
    await session.flush()
    return ForkDraftCreation(draft=_snapshot(draft, revision), created=True)


async def get_draft(
    session: AsyncSession,
    principal: Principal,
    draft_id: UUID,
    for_update: bool = False,
) -> AuthoringDraft:
    draft = await _draft_row(session, principal, draft_id, for_update=for_update)
    return _snapshot(draft, await _current_revision(session, draft))


async def list_drafts(
    session: AsyncSession, principal: Principal
) -> list[AuthoringDraft]:
    """The caller's own in-progress drafts, newest first.

    Ownership only, deliberately -- a draft is private authoring state, so
    even an admin lists just their own here. Visibility of the underlying
    base task is not consulted: the contributor already holds the draft.
    """
    rows = (
        await session.execute(
            sa.select(TaskDraft, DraftRevision)
            .join(
                DraftRevision,
                sa.and_(
                    DraftRevision.draft_id == TaskDraft.draft_id,
                    DraftRevision.revision_id == TaskDraft.current_revision_id,
                ),
            )
            .where(TaskDraft.contributor_id == principal.user_id)
            .order_by(DraftRevision.created_at.desc(), TaskDraft.draft_id)
        )
    ).all()
    return [_snapshot(draft, revision) for draft, revision in rows]


async def seed_draft_gate_projection(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    draft_id: UUID,
    expected_revision_id: UUID,
) -> DraftRevisionGate:
    """Record only static checks proven from one locked immutable revision."""
    storage = _require_layered_storage(storage)
    try:
        draft, revision = await _locked_revision(
            session,
            principal,
            draft_id,
            expected_revision_id,
        )
    except AuthoringConflict as exc:
        raise AuthoringConflict(
            "draft changed since it was read; reload before gating",
            current_revision_id=exc.current_revision_id,
        ) from exc

    async with AsyncExitStack() as stack:
        try:
            opened = await stack.enter_async_context(
                parse_view(storage, revision.manifest_digest)
            )
        except OSError as exc:
            raise AuthoringStorageUnavailable(
                "layered authoring storage could not read the draft revision"
            ) from exc
        except CorruptBundleObject as exc:
            raise AuthoringConflict(
                "draft revision digest no longer matches its bytes"
            ) from exc
        digest = harbor_content_digest_from_entries(opened.root, opened.entries)
        if digest != revision.harbor_digest:
            raise AuthoringConflict("draft revision digest no longer matches its bytes")
        try:
            metadata = await parse_bundle_off_loop(
                opened.root, allow_unresolved_review_defaults=True
            )
        except BundleError as exc:
            raise AuthoringValidationError(
                "draft revision is not a valid Harbor bundle"
            ) from exc

    if (metadata.org, metadata.name) != (draft.org, draft.name):
        raise AuthoringConflict("draft revision task identity no longer matches")
    notes = "; ".join(metadata.schema_errors) if metadata.schema_errors else None
    await session.execute(
        pg_insert(DraftRevisionGateResult)
        .values(
            revision_id=revision.revision_id,
            digest=revision.harbor_digest,
            canary_present=metadata.canary_present,
            schema_valid=metadata.schema_valid,
            quality_check_passed=False,
            quality_check_notes=notes,
        )
        .on_conflict_do_update(
            index_elements=[DraftRevisionGateResult.revision_id],
            set_={
                "canary_present": metadata.canary_present,
                "schema_valid": metadata.schema_valid,
                "quality_check_notes": notes,
            },
        )
    )
    gate = await session.scalar(
        sa.select(DraftRevisionGateResult)
        .where(DraftRevisionGateResult.revision_id == revision.revision_id)
        .execution_options(populate_existing=True)
    )
    if gate is None:  # pragma: no cover - INSERT .. RETURNING is not needed here
        raise RuntimeError("draft gate projection was not persisted")
    quality_status, failed = await _quality_state(session, gate)
    return DraftRevisionGate(
        draft_id=draft.draft_id,
        revision=revision,
        gate=gate,
        quality_check_status=quality_status,
        quality_failed_criteria=failed,
    )


async def read_draft_revision_gate(
    session: AsyncSession,
    principal: Principal,
    draft_id: UUID,
    revision_id: UUID,
    *,
    live_relay_store: LiveRelayStore | None = None,
) -> DraftRevisionGate:
    """Read gate state for exactly one visible immutable draft revision."""
    draft = await _draft_row(session, principal, draft_id)
    revision = await session.scalar(
        sa.select(DraftRevision).where(
            DraftRevision.draft_id == draft.draft_id,
            DraftRevision.revision_id == revision_id,
        )
    )
    if revision is None:
        raise AuthoringNotFound(f"draft has no revision {revision_id}")
    gate = await session.get(DraftRevisionGateResult, revision.revision_id)
    quality_status, failed = await _quality_state(session, gate)
    active_job = await _active_draft_gate_job(
        session, revision.revision_id, live_relay_store
    )
    return DraftRevisionGate(
        draft_id=draft.draft_id,
        revision=revision,
        gate=gate,
        quality_check_status=quality_status,
        quality_failed_criteria=failed,
        active_job=active_job,
    )


async def list_draft_tree(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    draft_id: UUID,
) -> tuple[AuthoringTreeEntry, ...]:
    storage = _require_layered_storage(storage)
    draft = await _draft_row(session, principal, draft_id)
    revision = await _current_revision(session, draft)
    entries = await _manifest_entries(storage, revision)
    return tuple(
        AuthoringTreeEntry(
            path=entry.path,
            directory=entry.directory,
            digest=entry.digest,
            size_bytes=entry.size,
        )
        for entry in sorted(entries, key=lambda item: item.path)
    )


async def list_draft_revision_tree(
    storage: ObjectStorage, revision: DraftRevision
) -> tuple[AuthoringTreeEntry, ...]:
    """Read one immutable revision; callers must authorize before invoking."""
    storage = _require_layered_storage(storage)
    entries = await _manifest_entries(storage, revision)
    return await asyncio.to_thread(
        lambda: tuple(
            AuthoringTreeEntry(
                path=entry.path,
                directory=entry.directory,
                digest=entry.digest,
                size_bytes=entry.size,
            )
            for entry in sorted(entries, key=lambda item: item.path)
        )
    )


async def read_draft_file(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    draft_id: UUID,
    raw_path: str,
) -> AuthoringFile:
    storage = _require_layered_storage(storage)
    path = _canonical_path(raw_path)
    draft = await _draft_row(session, principal, draft_id)
    revision = await _current_revision(session, draft)
    data = await _read_entry(storage, await _manifest_entries(storage, revision), path)
    try:
        content = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise AuthoringValidationError(f"draft file {path} is not UTF-8 text") from exc
    return AuthoringFile(revision_id=revision.revision_id, path=path, content=content)


async def read_draft_revision_file(
    storage: ObjectStorage, revision: DraftRevision, raw_path: str
) -> AuthoringFile:
    storage = _require_layered_storage(storage)
    path = _canonical_path(raw_path)
    data = await _read_entry(storage, await _manifest_entries(storage, revision), path)
    try:
        content = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise AuthoringValidationError(f"draft file {path} is not UTF-8 text") from exc
    return AuthoringFile(revision_id=revision.revision_id, path=path, content=content)


async def read_bundle_text(
    storage: ObjectStorage, manifest_digest: str, raw_path: str
) -> str:
    """The UTF-8 text of *raw_path* in the stored bundle at *manifest_digest*, such as
    a task version's `archive_digest`."""
    storage = _require_layered_storage(storage)
    path = _canonical_path(raw_path)
    raw = await storage.get_prefix(manifest_digest, MAX_MANIFEST_BYTES + 1)
    entries = await asyncio.to_thread(_decode_manifest_entries, raw, manifest_digest)
    data = await _read_entry(storage, entries, path)
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise AuthoringValidationError(f"draft file {path} is not UTF-8 text") from exc


async def read_draft_revision_texts(
    storage: ObjectStorage,
    entries: tuple[AuthoringTreeEntry, ...],
    paths: list[str],
) -> dict[str, str]:
    """Read selected UTF-8 files from one immutable revision manifest."""
    storage = _require_layered_storage(storage)
    by_path = await asyncio.to_thread(lambda: {entry.path: entry for entry in entries})
    semaphore = asyncio.Semaphore(MAX_AUTHORING_READ_CONCURRENCY)

    async def read_text(raw_path: str) -> tuple[str, str]:
        """The text of one draft file and its canonical path."""
        path = _canonical_path(raw_path)
        entry = by_path.get(path)
        if entry is None or entry.directory or entry.digest is None:
            if entry is not None and entry.directory:
                raise AuthoringValidationError(
                    f"{path} is a directory, not a text file"
                )
            raise AuthoringNotFound(f"draft has no file {path}")
        if entry.size_bytes is None:
            raise AuthoringValidationError(f"draft file {path} has no size")
        if entry.size_bytes > MAX_FILE_BYTES:
            raise AuthoringValidationError(f"draft file {path} exceeds 2 MiB")
        async with semaphore:
            data = await storage.get_prefix(entry.digest, entry.size_bytes + 1)
        if len(data) != entry.size_bytes or digest_bytes(data) != entry.digest:
            raise AuthoringValidationError(
                f"draft file {path} does not match its content address"
            )
        try:
            return path, data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise AuthoringValidationError(
                f"draft file {path} is not UTF-8 text"
            ) from exc

    return dict(await asyncio.gather(*(read_text(path) for path in paths)))


async def _append_manifest_revision(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    draft: TaskDraft,
    current: DraftRevision,
    entries: list[LayerEntry],
) -> DraftRevision:
    manifest = encode_layer_manifest(entries)
    manifest_digest = digest_bytes(manifest)
    if manifest_digest == current.manifest_digest:
        return current
    stored = await storage.put_bytes(manifest, content_type=CONTENT_TYPE)
    if stored.digest != manifest_digest:
        raise AuthoringValidationError(
            "object storage returned the wrong manifest digest"
        )
    harbor_digest = await _stored_harbor_digest(storage, manifest_digest)
    revision = DraftRevision(
        revision_id=uuid4(),
        draft_id=draft.draft_id,
        parent_revision_id=current.revision_id,
        sequence=current.sequence + 1,
        manifest_digest=manifest_digest,
        harbor_digest=harbor_digest,
        created_by=principal.user_id,
    )
    session.add(revision)
    draft.current_revision_id = revision.revision_id
    await session.flush()
    return revision


async def write_draft_file(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    draft_id: UUID,
    raw_path: str,
    content: str,
    *,
    expected_revision: UUID,
) -> AuthoringDraft:
    """Write one editable file as the draft's next revision; refused (validation error)
    for a bad path, oversize or ignored file, or a file holding a credential."""
    storage = _require_layered_storage(storage)
    path = _editable_path(raw_path)
    try:
        data = content.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise AuthoringValidationError("draft content must be valid UTF-8") from exc
    if len(data) > MAX_FILE_BYTES:
        raise AuthoringValidationError("draft file exceeds 2 MiB")
    draft, current = await _locked_revision(
        session, principal, draft_id, expected_revision
    )
    await _require_editable_revision(session, current.revision_id)
    if path == "task.toml":
        _enforce_task_identity(data, draft)
    entries = await _manifest_entries(storage, current)
    await _reject_ignored(storage, entries, path)
    _enforce_rewardkit_policy(entries, path)
    from ge_api.services.authoring_criteria import reward_mean_refusal

    if PurePosixPath(path).name == "reward.toml" and (
        refusal := reward_mean_refusal(path, content)
    ):
        raise AuthoringValidationError(refusal)
    if any(entry.path == path and entry.directory for entry in entries):
        raise AuthoringValidationError(f"{path} is a directory, not an editable file")
    parents = {parent.as_posix() for parent in PurePosixPath(path).parents}
    if any(not entry.directory and entry.path in parents for entry in entries):
        raise AuthoringValidationError(f"{path} is nested below a bundle file")

    digest = digest_bytes(data)
    old = next(
        (entry for entry in entries if entry.path == path and not entry.directory),
        None,
    )
    if old is not None and old.digest == digest and old.size == len(data):
        return _snapshot(draft, current)
    stored = await storage.put_bytes(data)
    if stored.digest != digest:
        raise AuthoringValidationError("object storage returned the wrong file digest")
    try:
        await check_written_files(storage, [LayerEntry(path, digest, len(data))])
    except UploadRefused as exc:
        raise AuthoringValidationError(str(exc)) from exc

    updated = [entry for entry in entries if entry.path != path]
    for parent in PurePosixPath(path).parents:
        relative = parent.as_posix()
        if relative != "." and not any(entry.path == relative for entry in updated):
            updated.append(LayerEntry(path=relative, directory=True))
    updated.append(
        LayerEntry(
            path=path,
            digest=digest,
            size=len(data),
            mode=old.mode if old is not None else REGULAR_MODE,
        )
    )
    revision = await _append_manifest_revision(
        session, storage, principal, draft, current, updated
    )
    return _snapshot(draft, revision)


def _config_table(doc: tomlkit.TOMLDocument, name: str) -> object:
    if name not in doc:
        doc[name] = tomlkit.table()
    table = doc[name]
    if not isinstance(table, dict):
        raise AuthoringValidationError(f"task.toml [{name}] is not a table")
    return table


async def patch_draft_config(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    draft_id: UUID,
    patch: DraftConfigPatch,
) -> AuthoringDraft:
    """Apply one structured edit to the draft's task.toml.

    tomlkit round-trips comments and ordering, so a form save never clobbers
    what an author wrote in the raw file. The result lands through
    ``write_draft_file`` -- same identity enforcement, same optimistic
    concurrency, same revision semantics as any other task.toml edit. Only
    fields the patch carries are touched; ``metadata`` replaces its whole
    table (the form owns it), everything else merges per key.
    """
    file = await read_draft_file(session, storage, principal, draft_id, "task.toml")
    if APP_SELECTION_BASE_MARKER in file.content:
        # Same rule as the raw write path: while an app selection is active,
        # task.toml is machine-generated content carrying a snapshot of the
        # pre-selection base. Editing over it would be silently discarded
        # when apps are deselected and the stale base is restored.
        raise AuthoringValidationError(
            "task.toml contains reserved app-selection metadata; deselect apps first"
        )
    _bounded_task_toml(file.content.encode("utf-8"))
    try:
        doc = tomlkit.parse(file.content)
    except tomlkit.exceptions.ParseError as exc:
        raise AuthoringValidationError(f"task.toml does not parse: {exc}") from exc

    if patch.description is not None or patch.keywords is not None:
        task_table = _config_table(doc, "task")
        if patch.description is not None:
            task_table["description"] = patch.description  # type: ignore[index]
        if patch.keywords is not None:
            task_table["keywords"] = patch.keywords  # type: ignore[index]
    if patch.metadata is not None:
        metadata = tomlkit.table()
        for key, value in patch.metadata.items():
            metadata[key] = value
        doc["metadata"] = metadata
    if patch.environment is not None:
        environment = _config_table(doc, "environment")
        updates = patch.environment.model_dump(exclude_none=True)
        for key, value in updates.items():
            environment[key] = value  # type: ignore[index]
    if patch.agent_timeout_sec is not None:
        agent_table = _config_table(doc, "agent")
        agent_table["timeout_sec"] = patch.agent_timeout_sec  # type: ignore[index]
    if patch.verifier_timeout_sec is not None:
        verifier_table = _config_table(doc, "verifier")
        verifier_table["timeout_sec"] = patch.verifier_timeout_sec  # type: ignore[index]

    environment_result = doc.get("environment")
    if (
        isinstance(environment_result, dict)
        and environment_result.get("network_mode") == "allowlist"
        and not environment_result.get("allowed_hosts")
    ):
        # Harbor's own schema accepts this combination (verified empirically);
        # at runtime it means an egress allowlist that allows nothing, which
        # no author asks for on purpose.
        raise AuthoringValidationError(
            "network_mode 'allowlist' requires at least one allowed host"
        )

    updated = tomlkit.dumps(doc)
    # Validate the RESULT against Harbor's own TaskConfig before writing, so
    # a bad combination (an allowlist with no hosts, a key Harbor refuses)
    # fails the PATCH with a named error instead of surfacing at gate time.
    # The [ge] profile table is ours and unknown to Harbor; TaskConfig
    # tolerates extra tables, and tomllib re-parse guarantees the dump is
    # well-formed TOML independent of tomlkit.
    try:
        await asyncio.to_thread(_validate_against_harbor_schema, tomllib.loads(updated))
    except tomllib.TOMLDecodeError as exc:  # pragma: no cover - tomlkit bug
        raise AuthoringValidationError(
            f"patched task.toml does not re-parse: {exc}"
        ) from exc

    return await write_draft_file(
        session,
        storage,
        principal,
        draft_id,
        "task.toml",
        updated,
        expected_revision=patch.expected_revision_id,
    )


def _validate_secret_references(value: object) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "env" and isinstance(item, dict):
                for env_key, env_value in item.items():
                    if _SECRET_KEY.search(str(env_key)) and not (
                        isinstance(env_value, str)
                        and _EMPTY_ENV_REFERENCE.fullmatch(env_value)
                    ):
                        raise AuthoringValidationError(
                            f"secret-like environment key {env_key!r} must use "
                            "an empty env reference"
                        )
            _validate_secret_references(item)
    elif isinstance(value, list):
        for item in value:
            _validate_secret_references(item)


def _validate_candidate_entries(entries: list[LayerEntry]) -> None:
    if len(entries) > MAX_TREE_ENTRIES:
        raise AuthoringValidationError("draft tree has too many entries")
    by_path: dict[str, LayerEntry] = {}
    by_case: dict[str, str] = {}
    for entry in entries:
        if entry.path in by_path:
            raise AuthoringValidationError(f"duplicate bundle path: {entry.path}")
        folded = entry.path.casefold()
        if folded in by_case and by_case[folded] != entry.path:
            raise AuthoringValidationError(
                f"case-colliding bundle paths: {by_case[folded]} and {entry.path}"
            )
        by_path[entry.path] = entry
        by_case[folded] = entry.path
    for path in by_path:
        for parent in PurePosixPath(path).parents:
            relative = parent.as_posix()
            if relative == ".":
                break
            ancestor = by_path.get(relative)
            if ancestor is not None and not ancestor.directory:
                raise AuthoringValidationError(
                    f"{path} is nested below bundle file {relative}"
                )


async def _candidate_gitignore_lines(
    storage: ObjectStorage,
    entries: list[LayerEntry],
    replacements: dict[str, tuple[bytes, int]],
    removals: set[str],
) -> list[str] | None:
    if ".gitignore" in removals:
        return None
    replacement = replacements.get(".gitignore")
    if replacement is not None:
        return replacement[0].decode("utf-8").splitlines()
    entry = next(
        (item for item in entries if item.path == ".gitignore" and not item.directory),
        None,
    )
    if entry is None:
        return None
    data = await _read_entry(storage, tuple(entries), ".gitignore")
    try:
        return data.decode("utf-8").splitlines()
    except UnicodeDecodeError as exc:
        raise AuthoringValidationError("draft .gitignore is not UTF-8") from exc


async def compile_draft(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    draft_id: UUID,
    request: AuthoringCompileRequest,
    *,
    persist: bool,
) -> AuthoringCompilePreview:
    """Apply config and file edits to the draft and preview the result; with *persist*,
    store it as the next revision, refusing any written file that holds a credential."""
    storage = _require_layered_storage(storage)
    current_schema = task_authoring_schema()["schema_digest"]
    if request.schema_digest != current_schema:
        raise AuthoringActionRefused(
            "authoring schema changed; reload before saving",
            code="schema_conflict",
            status_code=409,
        )
    config_paths = [tuple(operation.path) for operation in request.config_operations]
    if any(
        len(path) > 32
        or sum(len(str(part).encode("utf-8")) for part in path) > MAX_PATH_BYTES
        or any(
            len(str(part).encode("utf-8")) > MAX_PATH_COMPONENT_BYTES for part in path
        )
        for path in config_paths
    ):
        raise AuthoringValidationError("config operation path is too long")
    if len(config_paths) != len(set(config_paths)):
        raise AuthoringValidationError("config operations contain duplicate paths")
    if any(
        left != right and (left[: len(right)] == right or right[: len(left)] == left)
        for index, left in enumerate(config_paths)
        for right in config_paths[index + 1 :]
    ):
        raise AuthoringValidationError("config operations contain overlapping paths")
    file_paths = [mutation.path for mutation in request.file_mutations]
    if len(file_paths) != len(set(file_paths)):
        raise AuthoringValidationError("file mutations contain duplicate paths")
    text_bytes = sum(
        len((mutation.content or "").encode("utf-8"))
        for mutation in request.file_mutations
    )
    if text_bytes > MAX_COMPILE_TEXT_BYTES:
        raise AuthoringValidationError("compile text exceeds 16 MiB")
    draft_row = await _draft_row(session, principal, draft_id)
    current = await _current_revision(session, draft_row)
    if current.revision_id != request.expected_revision_id:
        raise AuthoringConflict(
            "draft changed since it was read; reload before saving",
            current_revision_id=current.revision_id,
        )
    entries = list(await _manifest_entries(storage, current))
    task_data = await _read_entry(storage, tuple(entries), "task.toml")
    _bounded_task_toml(task_data)
    if APP_SELECTION_BASE_MARKER in task_data.decode("utf-8"):
        raise AuthoringValidationError(
            "task.toml contains reserved app-selection metadata; deselect apps first"
        )
    try:
        compiled = await asyncio.to_thread(
            compile_task_toml,
            task_data.decode("utf-8"),
            [
                ConfigOperation(
                    operation.op,
                    tuple(operation.path),
                    operation.value,
                    operation.index,
                    operation.from_index,
                )
                for operation in request.config_operations
            ],
        )
    except (UnicodeDecodeError, AuthoringCompileError) as exc:
        raise AuthoringValidationError(str(exc)) from exc
    expected_name = f"{draft_row.org}/{draft_row.name}"
    if compiled.config.get("task", {}).get("name") != expected_name:
        raise AuthoringValidationError(
            f"task.toml identity [task].name must remain {expected_name!r}"
        )
    _validate_secret_references(compiled.config)
    replacements: dict[str, tuple[bytes, int]] = {}
    removals: set[str] = set()
    if compiled.changed:
        rendered = compiled.task_toml.encode("utf-8")
        if len(rendered) > MAX_FILE_BYTES:
            raise AuthoringValidationError("rendered task.toml exceeds 2 MiB")
        replacements["task.toml"] = (rendered, REGULAR_MODE)
    existing_files = {entry.path for entry in entries if not entry.directory}
    for mutation in request.file_mutations:
        path = _batch_editable_path(mutation.path)
        if path == "task.toml":
            raise AuthoringValidationError(
                "task.toml is edited through config operations"
            )
        if mutation.op == "delete":
            if path in {"instruction.md"}:
                raise AuthoringValidationError(f"draft file {path} is required")
            if path in existing_files:
                removals.add(path)
            continue
        if mutation.content is None:
            raise AuthoringValidationError("write_text requires content")
        data = mutation.content.encode("utf-8")
        if len(data) > MAX_FILE_BYTES:
            raise AuthoringValidationError("draft file exceeds 2 MiB")
        old = next((entry for entry in entries if entry.path == path), None)
        mode = (
            int(mutation.mode, 8)
            if mutation.mode
            else (old.mode if old and old.mode is not None else REGULAR_MODE)
        )
        replacements[path] = (data, mode)
    candidate_ignore = await _candidate_gitignore_lines(
        storage, entries, replacements, removals
    )
    changed_paths = set(replacements) | removals
    updated = [entry for entry in entries if entry.path not in changed_paths]
    updated = _prune_empty_parent_directories(updated, removals)
    for path, (data, mode) in replacements.items():
        for parent in PurePosixPath(path).parents:
            relative = parent.as_posix()
            if relative != "." and not any(entry.path == relative for entry in updated):
                updated.append(LayerEntry(path=relative, directory=True))
        updated.append(
            LayerEntry(
                path=path,
                digest=digest_bytes(data),
                size=len(data),
                mode=mode,
            )
        )
    _validate_candidate_entries(updated)
    for entry in updated:
        if (
            not entry.directory
            and entry.path != ".gitignore"
            and is_harbor_ignored_path(entry.path, gitignore_lines=candidate_ignore)
        ):
            raise AuthoringValidationError(
                f"candidate .gitignore excludes bundle file {entry.path}"
            )
    manifest = encode_layer_manifest(updated)
    if len(manifest) > MAX_MANIFEST_BYTES:
        raise AuthoringValidationError("draft manifest exceeds 16 MiB")
    changed = digest_bytes(manifest) != current.manifest_digest
    snapshot = _snapshot(draft_row, current)
    if not persist or not changed:
        return AuthoringCompilePreview(
            snapshot, compiled.task_toml, compiled.config, changed
        )
    for data, _mode in replacements.values():
        stored = await storage.put_bytes(data)
        digest = digest_bytes(data)
        if stored.digest != digest:
            raise AuthoringValidationError(
                "object storage returned the wrong file digest"
            )
    try:
        await check_written_files(
            storage,
            [
                LayerEntry(path, digest_bytes(data), len(data))
                for path, (data, _mode) in replacements.items()
            ],
        )
    except UploadRefused as exc:
        raise AuthoringValidationError(str(exc)) from exc
    stored_manifest = await storage.put_bytes(manifest, content_type=CONTENT_TYPE)
    manifest_digest = digest_bytes(manifest)
    if stored_manifest.digest != manifest_digest:
        raise AuthoringValidationError(
            "object storage returned the wrong manifest digest"
        )
    harbor_digest = await _stored_harbor_digest(storage, manifest_digest)
    locked_draft, locked_current = await _locked_revision(
        session, principal, draft_id, request.expected_revision_id
    )
    await _require_editable_revision(session, locked_current.revision_id)
    revision = DraftRevision(
        revision_id=uuid4(),
        draft_id=locked_draft.draft_id,
        parent_revision_id=locked_current.revision_id,
        sequence=locked_current.sequence + 1,
        manifest_digest=manifest_digest,
        harbor_digest=harbor_digest,
        created_by=principal.user_id,
    )
    session.add(revision)
    locked_draft.current_revision_id = revision.revision_id
    await session.flush()
    return AuthoringCompilePreview(
        _snapshot(locked_draft, revision), compiled.task_toml, compiled.config, True
    )


def _validate_against_harbor_schema(raw: dict) -> None:
    from harbor.models.task.config import TaskConfig
    from pydantic import ValidationError

    try:
        TaskConfig.model_validate(raw)
    except ValidationError as exc:
        first = exc.errors()[0]
        location = ".".join(str(part) for part in first.get("loc", ()))
        raise AuthoringValidationError(
            f"patched task.toml fails Harbor's schema at {location}: "
            f"{first.get('msg', 'invalid')}"
        ) from exc


async def delete_draft_file(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    draft_id: UUID,
    raw_path: str,
    *,
    expected_revision: UUID,
    allow_missing_base_root: bool = False,
) -> AuthoringDraft:
    """Delete editable files, preserving roots required by a task's base."""
    storage = _require_layered_storage(storage)
    path = _editable_path(raw_path)
    if path == "task.toml" or (
        path == "instruction.md" and not allow_missing_base_root
    ):
        raise AuthoringValidationError(f"draft file {path} is required")
    draft, current = await _locked_revision(
        session, principal, draft_id, expected_revision
    )
    if path == "instruction.md":
        base_digest = await session.scalar(
            sa.select(Task.archive_digest).where(Task.task_id == draft.base_task_id)
        )
        if base_digest is None or any(
            entry.path == path
            for entry in await manifest_entries_at(storage, base_digest)
        ):
            raise AuthoringValidationError(f"draft file {path} is required")
    await _require_editable_revision(session, current.revision_id)
    entries = await _manifest_entries(storage, current)
    await _reject_ignored(storage, entries, path)
    existing = next(
        (entry for entry in entries if entry.path == path and not entry.directory),
        None,
    )
    if existing is None:
        raise AuthoringNotFound(f"draft has no file {path}")
    updated = [entry for entry in entries if entry.path != path]
    updated = _prune_empty_parent_directories(updated, {path})
    revision = await _append_manifest_revision(
        session,
        storage,
        principal,
        draft,
        current,
        updated,
    )
    return _snapshot(draft, revision)


async def revert_draft(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    draft_id: UUID,
    revision_id: UUID,
    *,
    expected_revision: UUID,
) -> AuthoringDraft:
    storage = _require_layered_storage(storage)
    draft, current = await _locked_revision(
        session, principal, draft_id, expected_revision
    )
    await _require_editable_revision(session, current.revision_id)
    target = await session.scalar(
        sa.select(DraftRevision).where(
            DraftRevision.draft_id == draft.draft_id,
            DraftRevision.revision_id == revision_id,
        )
    )
    if target is None:
        raise AuthoringNotFound(f"draft has no revision {revision_id}")
    if target.manifest_digest == current.manifest_digest:
        return _snapshot(draft, current)

    await _manifest_entries(storage, target)
    if await _stored_harbor_digest(storage, target.manifest_digest) != (
        target.harbor_digest
    ):
        raise AuthoringValidationError(
            "target revision does not match its Harbor digest"
        )
    revision = DraftRevision(
        revision_id=uuid4(),
        draft_id=draft.draft_id,
        parent_revision_id=current.revision_id,
        sequence=current.sequence + 1,
        manifest_digest=target.manifest_digest,
        harbor_digest=target.harbor_digest,
        created_by=principal.user_id,
    )
    session.add(revision)
    draft.current_revision_id = revision.revision_id
    await session.flush()
    return _snapshot(draft, revision)
