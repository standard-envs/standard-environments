"""Owner-scoped conversion records and trusted, idempotent portfolio import.
Worker admission is supplied by the subsequent plugin lifecycle layer."""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import UTC, datetime
from hashlib import sha256
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    DraftRevision,
    JobCredential,
    JobSubmission,
    Task,
    TaskDraft,
    User,
    UserCredential,
)
from ge_api.db.tables.skill2env import (
    Skill2EnvGeneration,
    Skill2EnvSource,
    Skill2EnvTaskOrigin,
)
from ge_api.services.bundles import _write_gate
from ge_api.services.credentials import credential_health
from ge_api.services.model_catalogs import selected_account_catalog
from ge_api.services.review import mint_task_from_revision
from ge_api.services.task_storage import task_storage_reachable
from ge_core.adapters.model_catalogs import ModelCatalogService
from ge_core.config import Settings
from ge_core.layer_manifest import LayerEntry
from ge_core.models.credential import (
    RUNNABLE_HEALTH,
    CredentialKind,
    CredentialProvider,
    CredentialRole,
)
from ge_core.models.review import ReviewState
from ge_core.plugins.skill2env.contracts import (
    GENERATION_KIND,
    MAX_SOURCE_BYTES,
    MAX_SOURCE_SKILLS,
    PASSING_VALIDATION_SUMMARY,
    UPSTREAM_REVISION,
    CandidateResult,
    GenerationInput,
    GenerationOptions,
    GenerationResult,
    SkillSource,
    is_creation_evidence,
)
from ge_core.ports.runner import RunStatus
from ge_core.ports.secrets import SecretStore
from ge_core.ports.storage import ObjectStorage
from ge_core.storage_stream import read_entry

_MAX_OWNER_SOURCE_BYTES = 1024**3
_MAX_OWNER_SOURCE_ROWS = 256


class Skill2EnvRefused(ValueError):
    """A source, conversion, or trusted import cannot satisfy its contract."""


async def admit_source_intake(session: AsyncSession, owner_id: str) -> None:
    """Reserve one maximum-sized intake against retained roots until transaction end."""
    key = int.from_bytes(
        sha256(f"skill2env-intake:{owner_id}".encode()).digest()[:8], signed=True
    )
    if not await session.scalar(sa.select(sa.func.pg_try_advisory_xact_lock(key))):
        raise Skill2EnvRefused(
            "Another source intake is in progress for this owner; "
            "retry after it finishes"
        )
    size = Skill2EnvSource.snapshot["size_bytes"].astext
    valid_size = sa.case(
        (
            sa.and_(
                sa.func.jsonb_typeof(Skill2EnvSource.snapshot["size_bytes"])
                == "number",
                size.op("~")(r"^[0-9]{1,10}$"),
            ),
            sa.cast(size, sa.BigInteger),
        ),
        else_=MAX_SOURCE_BYTES,
    )
    charged_size = sa.case(
        (valid_size <= MAX_SOURCE_BYTES, valid_size), else_=MAX_SOURCE_BYTES
    )
    count, used_bytes = (
        await session.execute(
            sa.select(
                sa.func.count(), sa.func.coalesce(sa.func.sum(charged_size), 0)
            ).where(Skill2EnvSource.owner_id == owner_id)
        )
    ).one()
    if (
        count + MAX_SOURCE_SKILLS > _MAX_OWNER_SOURCE_ROWS
        or used_bytes + MAX_SOURCE_BYTES > _MAX_OWNER_SOURCE_BYTES
    ):
        raise Skill2EnvRefused(
            "Source intake quota reached (256 source records / 1 GiB); "
            "an operator must review retained sources before retrying"
        )


async def store_sources(
    session: AsyncSession, owner_id: str, sources: list[SkillSource]
) -> list[Skill2EnvSource]:
    """Persist immutable intake snapshots without exposing another owner's bytes."""
    rows = [
        Skill2EnvSource(
            owner_id=owner_id,
            manifest_digest=source.manifest_digest,
            snapshot=source.model_dump(mode="json"),
        )
        for source in sources
    ]
    session.add_all(rows)
    await session.flush()
    return rows


async def submit_generation(
    session: AsyncSession,
    *,
    settings: Settings,
    catalogs: ModelCatalogService,
    secrets: SecretStore,
    owner_id: str,
    source_id: UUID,
    credential_id: UUID,
    options: GenerationOptions,
    idempotency_key: str,
) -> Skill2EnvGeneration:
    """Validate the actual selected Codex catalog before reserving one conversion."""
    source = await session.scalar(
        sa.select(Skill2EnvSource).where(
            Skill2EnvSource.source_id == source_id, Skill2EnvSource.owner_id == owner_id
        )
    )
    if source is None:
        raise LookupError("skill source not found")
    old = await session.scalar(
        sa.select(Skill2EnvGeneration).where(
            Skill2EnvGeneration.owner_id == owner_id,
            Skill2EnvGeneration.idempotency_key == idempotency_key,
        )
    )
    if old is not None:
        job = await session.get(JobSubmission, old.job_id)
        assert job is not None
        bindings = {row.credential_id for row in job.credentials}
        if (
            old.source_id != source_id
            or GenerationOptions.model_validate(old.options) != options
            or credential_id not in bindings
        ):
            raise Skill2EnvRefused(
                "idempotency key already describes a different request"
            )
        return old
    cfg = settings.skill2env
    if not cfg.enabled:
        raise Skill2EnvRefused("Skill2Env generation is not enabled")
    missing = settings.skill2env_missing()
    if missing:
        raise Skill2EnvRefused(
            "Skill2Env deployment is not ready: " + "; ".join(missing)
        )
    credential = await session.scalar(
        sa.select(UserCredential).where(
            UserCredential.credential_id == credential_id,
            UserCredential.user_id == owner_id,
        )
    )
    if (
        credential is None
        or credential.provider is not CredentialProvider.OPENAI
        or credential.kind is not CredentialKind.OAUTH_SUBSCRIPTION
        or credential_health(credential) not in RUNNABLE_HEALTH
    ):
        raise Skill2EnvRefused("select your usable saved Codex subscription credential")
    provider = catalogs.providers["codex"]
    catalog = await selected_account_catalog(session, catalogs, provider, credential)
    model = next(
        (item for item in catalog.models if item.provider_model_id == options.model),
        None,
    )
    if model is None:
        raise Skill2EnvRefused(
            f"model {options.model!r} is unavailable for the selected credential"
        )
    if options.reasoning_effort not in model.efforts:
        raise Skill2EnvRefused(
            "selected model does not support the requested reasoning effort"
        )
    from ge_api.services.credentials import (
        CredentialUnusable,
        lock_credential_admission_scope,
        preflight_refresh,
    )

    await session.scalar(
        sa.select(User.user_id).where(User.user_id == owner_id).with_for_update()
    )
    old = await session.scalar(
        sa.select(Skill2EnvGeneration).where(
            Skill2EnvGeneration.owner_id == owner_id,
            Skill2EnvGeneration.idempotency_key == idempotency_key,
        )
    )
    if old is not None:
        prior_job = await session.get(JobSubmission, old.job_id)
        assert prior_job is not None
        if (
            old.source_id != source_id
            or GenerationOptions.model_validate(old.options) != options
            or credential_id
            not in {binding.credential_id for binding in prior_job.credentials}
        ):
            raise Skill2EnvRefused(
                "idempotency key already describes a different request"
            )
        return old
    await _assert_no_active_generation(session, owner_id)
    try:
        await preflight_refresh(
            session, secrets, user_id=owner_id, credential_ids=[credential_id]
        )
    except CredentialUnusable as exc:
        raise Skill2EnvRefused(str(exc)) from exc
    await lock_credential_admission_scope(session, credential_id=credential_id)
    await session.execute(
        sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"),
        {"scope": f"ge:credential-refresh:{credential_id}"},
    )
    await session.refresh(credential)
    if credential_health(credential) not in RUNNABLE_HEALTH:
        raise Skill2EnvRefused("selected credential became unavailable")
    request = GenerationInput(
        job_id=uuid4(),
        owner_id=owner_id,
        source=SkillSource.model_validate(source.snapshot),
        options=options,
    )
    return await _enqueue_generation(
        session, request, source_id, idempotency_key, cfg.backend, credential_id
    )


async def _assert_no_active_generation(session: AsyncSession, owner_id: str) -> None:
    """Refuse parallel conversion admission while the caller holds the owner lock."""
    active = await session.scalar(
        sa.select(JobSubmission.job_id).where(
            JobSubmission.kind == GENERATION_KIND,
            JobSubmission.submitted_by == owner_id,
            JobSubmission.status.in_((RunStatus.PENDING, RunStatus.RUNNING)),
        )
    )
    if active:
        raise Skill2EnvRefused("one Skill2Env conversion is already active")


async def _enqueue_generation(
    session: AsyncSession,
    request: GenerationInput,
    source_id: UUID,
    idempotency_key: str,
    environment: str,
    credential_id: UUID | None = None,
) -> Skill2EnvGeneration:
    """Persist one frozen request and its queued generation in the same transaction."""
    config = {"skill2env": request.model_dump(mode="json")}
    if request.revalidate_task_id is not None:
        config["skill2env_revalidate"] = {
            "task_id": str(request.revalidate_task_id),
            "digest": request.revalidate_task_digest,
            "archive_digest": request.revalidate_archive_digest,
            "owner_id": request.owner_id,
            "variant": 0,
        }
    job = JobSubmission(
        job_id=request.job_id,
        kind=GENERATION_KIND,
        submitted_by=request.owner_id,
        status=RunStatus.PENDING,
        environment=environment,
        harbor_job_config=config,
        credentials=(
            [JobCredential(role=CredentialRole.AGENT, credential_id=credential_id)]
            if credential_id is not None
            else []
        ),
        max_attempts=1,
    )
    session.add(job)
    await session.flush()
    generation = Skill2EnvGeneration(
        job_id=request.job_id,
        source_id=source_id,
        owner_id=request.owner_id,
        idempotency_key=idempotency_key,
        options=request.options.model_dump(mode="json"),
        candidates=[],
        stage="queued",
    )
    session.add(generation)
    await session.flush()
    return generation


async def submit_revalidation(
    session: AsyncSession, task: Task, settings: Settings
) -> Skill2EnvGeneration:
    """Admit credential-free validation of an owned generated task's exact bundle."""
    if not task.archive_digest:
        raise Skill2EnvRefused("task bundle unavailable")
    origin = await session.get(Skill2EnvTaskOrigin, task.task_id)
    assert origin is not None
    parent = await session.get(Skill2EnvGeneration, origin.generation_id)
    assert parent is not None
    source = await session.get(Skill2EnvSource, parent.source_id)
    assert source is not None
    if source.owner_id != task.contributor_id:
        raise Skill2EnvRefused("revalidation source belongs to another owner")
    await session.scalar(
        sa.select(User.user_id)
        .where(User.user_id == task.contributor_id)
        .with_for_update()
    )
    await _assert_no_active_generation(session, task.contributor_id)
    request = GenerationInput(
        job_id=uuid4(),
        owner_id=task.contributor_id,
        source=SkillSource.model_validate(source.snapshot),
        options=GenerationOptions.model_validate(parent.options),
        revalidate_task_id=task.task_id,
        revalidate_task_digest=task.digest,
        revalidate_archive_digest=task.archive_digest,
    )
    return await _enqueue_generation(
        session,
        request,
        parent.source_id,
        f"revalidate:{request.job_id}",
        settings.skill2env.backend,
    )


async def prepare_generation(
    session: AsyncSession, storage: ObjectStorage, job: JobSubmission
) -> GenerationInput:
    """Recover the frozen conversion request from its admitted durable job."""
    del storage
    request = GenerationInput.model_validate(job.harbor_job_config["skill2env"])
    generation = await session.scalar(
        sa.select(Skill2EnvGeneration).where(Skill2EnvGeneration.job_id == job.job_id)
    )
    if (
        generation is None
        or request.job_id != job.job_id
        or request.owner_id != job.submitted_by
        or generation.owner_id != request.owner_id
    ):
        raise Skill2EnvRefused("conversion job identity mismatch")
    generation.stage = "generating"
    generation.updated_at = datetime.now(UTC)
    await session.flush()
    return request


async def _read_evidence(storage: ObjectStorage, digest: str) -> dict:
    """Read a bounded trusted validation receipt from CAS."""
    size = await storage.stat(digest)
    if size > 1024 * 1024:
        raise Skill2EnvRefused("validation evidence exceeds one MiB")
    entry = LayerEntry(path="validation-evidence.json", digest=digest, size=size)
    return json.loads(await read_entry(storage, entry, cap=1024 * 1024))


async def complete_generation(
    session: AsyncSession,
    storage: ObjectStorage,
    job: JobSubmission,
    result: GenerationResult,
) -> GenerationResult:
    """Import all retained candidates atomically without mutating a refused result."""
    async with session.begin_nested():
        return await _complete_generation(
            session, storage, job, result.model_copy(deep=True)
        )


async def _complete_generation(
    session: AsyncSession,
    storage: ObjectStorage,
    job: JobSubmission,
    result: GenerationResult,
) -> GenerationResult:
    """Import trusted exact-version candidates once; HTTP callers cannot
    supply receipts."""
    # test_skill2env_review exercises receipt refusal and nested rollback.
    # test_skill2env_portfolio exercises exact-version replay and private import.
    generation = await session.scalar(
        sa.select(Skill2EnvGeneration)
        .where(Skill2EnvGeneration.job_id == job.job_id)
        .with_for_update()
    )
    if generation is None:
        raise Skill2EnvRefused("conversion job is not registered")
    request = GenerationInput.model_validate(job.harbor_job_config["skill2env"])
    if (
        request.job_id != job.job_id
        or request.owner_id != job.submitted_by
        or result.job_id != job.job_id
        or result.owner_id != job.submitted_by
        or result.source_bundle_digest != request.source.bundle_digest
        or result.converter_revision != UPSTREAM_REVISION
    ):
        raise Skill2EnvRefused("conversion result does not match its frozen request")
    source = await session.get(Skill2EnvSource, generation.source_id)
    if (
        source is None
        or source.owner_id != result.owner_id
        or generation.owner_id != result.owner_id
        or source.snapshot != request.source.model_dump(mode="json")
        or GenerationOptions.model_validate(generation.options) != request.options
    ):
        raise Skill2EnvRefused(
            "conversion result differs from its source and options snapshot"
        )
    if generation.completed_at is not None:
        return result.model_copy(
            update={
                "candidates": [
                    CandidateResult.model_validate(row) for row in generation.candidates
                ]
            }
        )
    variants = [candidate.variant for candidate in result.candidates]
    if len(set(variants)) != len(variants):
        raise Skill2EnvRefused("duplicate candidate variant")
    revalidation = job.harbor_job_config.get("skill2env_revalidate")
    if bool(revalidation) != bool(request.revalidate_task_id) or (
        revalidation is not None
        and (
            len(result.candidates) != 1
            or result.candidates[0].variant != revalidation.get("variant")
            or str(request.revalidate_task_id) != revalidation.get("task_id")
            or request.revalidate_task_digest != revalidation.get("digest")
            or request.revalidate_archive_digest != revalidation.get("archive_digest")
            or revalidation.get("owner_id") != result.owner_id
        )
    ):
        raise Skill2EnvRefused("revalidation differs from its frozen exact version")
    runtime_validated_variants = set()
    for candidate in result.candidates:
        if candidate.status != "retained":
            continue
        if (
            not candidate.archive_digest
            or not candidate.task_digest
            or not candidate.evidence_digest
        ):
            raise Skill2EnvRefused(
                "retained candidate lacks immutable validation evidence"
            )
        evidence = await _read_evidence(storage, candidate.evidence_digest)
        binding = {
            "task_digest": candidate.task_digest,
            "archive_digest": candidate.archive_digest,
            "job_id": str(job.job_id),
            "variant": candidate.variant,
        }
        if not isinstance(evidence, dict) or any(
            evidence.get(key) != value for key, value in binding.items()
        ):
            raise Skill2EnvRefused(
                "candidate validation evidence does not match its exact bytes"
            )
        runtime_validated = all(
            evidence.get(key) == value
            for key, value in PASSING_VALIDATION_SUMMARY.items()
        )
        created = is_creation_evidence(evidence)
        if not runtime_validated and (revalidation is not None or not created):
            raise Skill2EnvRefused(
                "candidate validation evidence does not match its exact bytes"
            )
        if runtime_validated:
            runtime_validated_variants.add(candidate.variant)
    for candidate in result.candidates:
        if candidate.status != "retained":
            continue
        revalidation = job.harbor_job_config.get("skill2env_revalidate")
        if revalidation is not None:
            if (
                request.revalidate_task_id is None
                or candidate.task_digest != request.revalidate_task_digest
                or candidate.archive_digest != request.revalidate_archive_digest
            ):
                raise Skill2EnvRefused(
                    "revalidation differs from its frozen exact version"
                )
            task_id = request.revalidate_task_id
            origin = await session.get(Skill2EnvTaskOrigin, task_id)
            task = await session.get(Task, task_id)
            if (
                origin is None
                or task is None
                or task.contributor_id != result.owner_id
                or task.digest != candidate.task_digest
                or task.archive_digest != candidate.archive_digest
            ):
                raise Skill2EnvRefused(
                    "revalidation bytes differ from the pinned owned version"
                )
            origin.evidence_digest = candidate.evidence_digest
            origin.validated_at = datetime.now(UTC)
            candidate.task_id = task_id
            continue
        org = f"skill2env-{sha256(result.owner_id.encode()).hexdigest()[:16]}"
        name = f"generation-{job.job_id.hex}-v{candidate.variant}"
        revision_id, draft_id = uuid4(), uuid4()
        draft = TaskDraft(
            draft_id=draft_id,
            contributor_id=result.owner_id,
            org=org,
            name=name,
            current_revision_id=revision_id,
        )
        revision = DraftRevision(
            revision_id=revision_id,
            draft_id=draft_id,
            sequence=1,
            manifest_digest=candidate.archive_digest,
            harbor_digest=candidate.task_digest,
            created_by=result.owner_id,
        )
        session.add_all([draft, revision])
        await session.flush()
        task, metadata = await mint_task_from_revision(
            session,
            storage,
            draft,
            revision,
            base_task=None,
            fork_parent=None,
            state=ReviewState.DRAFT,
            refused_from=ReviewState.DRAFT,
        )
        await _write_gate(session, task, metadata)
        session.add(
            Skill2EnvTaskOrigin(
                task_id=task.task_id,
                digest=task.digest,
                generation_id=generation.generation_id,
                evidence_digest=candidate.evidence_digest,
                validated_at=(
                    datetime.now(UTC)
                    if candidate.variant in runtime_validated_variants
                    else None
                ),
            )
        )
        draft.base_task_id = task.task_id
        candidate.task_id = task.task_id
    generation.candidates = [
        candidate.model_dump(mode="json") for candidate in result.candidates
    ]
    generation.stage = "completed"
    generation.completed_at = generation.updated_at = datetime.now(UTC)
    await session.flush()
    return result


async def runtime_validated_tasks(
    session: AsyncSession, tasks: Sequence[tuple[UUID, str | None]]
) -> dict[tuple[UUID, str | None], bool]:
    """Read generated origins once and apply exact receipts to every subject."""
    if not tasks:
        return {}
    origins = {
        origin.task_id: origin
        for origin in await session.scalars(
            sa.select(Skill2EnvTaskOrigin).where(
                Skill2EnvTaskOrigin.task_id.in_({task_id for task_id, _ in tasks})
            )
        )
    }
    return {
        (task_id, digest): (
            origin.digest == digest
            and origin.validated_at is not None
            and origin.evidence_digest is not None
        )
        for task_id, digest in tasks
        if (origin := origins.get(task_id)) is not None
    }


async def runnable_generated_tasks(
    session: AsyncSession,
    storage: ObjectStorage | None,
    tasks: Sequence[tuple[UUID, str | None]],
) -> dict[tuple[UUID, str | None], bool]:
    """Admit unchanged creations for first trials without claiming validation."""
    admitted = await runtime_validated_tasks(session, tasks)
    pending = {key for key, ready in admitted.items() if not ready}
    if storage is None or not pending:
        return admitted
    rows = await session.execute(
        sa.select(Skill2EnvTaskOrigin, Task.archive_digest, Skill2EnvGeneration.job_id)
        .join(Task, Task.task_id == Skill2EnvTaskOrigin.task_id)
        .join(
            Skill2EnvGeneration,
            Skill2EnvGeneration.generation_id == Skill2EnvTaskOrigin.generation_id,
        )
        .where(Skill2EnvTaskOrigin.task_id.in_({task_id for task_id, _ in pending}))
    )
    origins = {
        origin.task_id: (origin, archive, job_id) for origin, archive, job_id in rows
    }
    for task_id, digest in pending:
        if task_id not in origins:
            continue
        origin, archive, job_id = origins[task_id]
        ready = False
        if (
            origin.digest == digest
            and origin.evidence_digest is not None
            and origin.validated_at is None
        ):
            try:
                with task_storage_reachable(storage):
                    evidence = await _read_evidence(storage, origin.evidence_digest)
                ready = (
                    isinstance(evidence, dict)
                    and is_creation_evidence(evidence)
                    and evidence.get("job_id") == str(job_id)
                    and evidence.get("task_digest") == digest
                    and evidence.get("archive_digest") == archive
                )
            except (ValueError, FileNotFoundError):
                ready = False
        admitted[task_id, digest] = ready
    return admitted


async def runtime_validated(session: AsyncSession, task_id: UUID, digest: str) -> bool:
    """Read exact persisted validation for later launch integration."""
    receipts = await runtime_validated_tasks(session, [(task_id, digest)])
    return receipts.get((task_id, digest), False)


async def reconcile_generation_credential(
    session: AsyncSession, secrets, job: JobSubmission, original: str, rotated: str
) -> bool:
    """Publish Codex refresh rotation only while the selected vault material
    is unchanged."""
    from ge_api.services.credentials import (
        _reject_inadmissible_secret,
        lock_credential_admission_scope,
        lock_secret_registry,
    )
    from ge_core.credentials.oauth_refresh import codex_auth_expiry

    if job.kind != GENERATION_KIND or job.harbor_job_config.get("skill2env_revalidate"):
        return False
    binding = await session.scalar(
        sa.select(JobCredential).where(
            JobCredential.job_id == job.job_id,
            JobCredential.role == CredentialRole.AGENT,
        )
    )
    if binding is None:
        return False
    await lock_credential_admission_scope(session, credential_id=binding.credential_id)
    await session.execute(
        sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"),
        {"scope": f"ge:credential-refresh:{binding.credential_id}"},
    )
    await lock_secret_registry(session)
    credential = await session.scalar(
        sa.select(UserCredential)
        .where(
            UserCredential.credential_id == binding.credential_id,
            UserCredential.user_id == job.submitted_by,
            UserCredential.provider == CredentialProvider.OPENAI,
            UserCredential.kind == CredentialKind.OAUTH_SUBSCRIPTION,
            UserCredential.revoked_at.is_(None),
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if credential is None:
        return False
    _reject_inadmissible_secret(credential.provider, credential.kind, rotated)
    try:
        before, after = json.loads(original), json.loads(rotated)
        current = json.loads(await secrets.get(credential.secret_ref))
    except (ValueError, TypeError):
        raise Skill2EnvRefused(
            "conversion returned invalid credential rotation"
        ) from None
    if any(
        not isinstance(value, dict) or not isinstance(value.get("tokens"), dict)
        for value in (before, after, current)
    ):
        raise Skill2EnvRefused("conversion returned invalid credential rotation")
    if current != before or before == after:
        return False
    if before.get("tokens", {}).get("account_id") != after.get("tokens", {}).get(
        "account_id"
    ):
        raise Skill2EnvRefused(
            "conversion credential rotation changed account identity"
        )
    credential.secret_ref = await secrets.put(rotated)
    credential.expires_at = codex_auth_expiry(rotated)
    await session.flush()
    return True
