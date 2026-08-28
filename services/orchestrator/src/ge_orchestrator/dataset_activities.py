"""Beast-side activities for the canonical curate/publish/verify pipeline."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Literal, cast
from uuid import UUID

import sqlalchemy as sa
from temporalio import activity
from temporalio.exceptions import ApplicationError

from ge_api.db.session import session_scope
from ge_api.db.tables import (
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    Dataset,
    DatasetPipelineDefinition,
    DatasetPipelineRun,
    User,
)
from ge_api.services.dataset_catalog import CatalogCheckoutRefused, clean_git_revision
from ge_api.services.dataset_source_metadata import (
    resolve_source_metadata,
    source_upstream_url,
)
from ge_api.services.harbor_dataset_curate import (
    CuratedEnvelope,
    CurationRefused,
    curate_dataset,
)
from ge_api.services.harbor_dataset_import import (
    HarborDatasetImporter,
    ImportLimits,
    LocalManifestReader,
    ManifestLocation,
)
from ge_api.services.harbor_dataset_publish import (
    PostgresDatasetPublisher,
    read_import_attempts,
)
from ge_api.settings import ApiSettings, get_api_settings
from ge_core.adapters.factory import build_object_storage
from ge_core.config import get_settings
from ge_core.ports.identity import Principal

from .dataset_workflow import (
    CurationResult,
    DatasetCancellationInput,
    DatasetFailureInput,
    DatasetWorkflowInput,
    PublishResult,
)


@dataclass(frozen=True, slots=True)
class _Context:
    request: DatasetWorkflowInput
    definition: DatasetPipelineDefinition
    run: DatasetPipelineRun
    source_root: Path
    source_tasks_path: PurePosixPath
    envelope_root: Path


def _curate_atomically(context: _Context) -> CuratedEnvelope:
    """Build outside the final path so a retry never adopts partial output."""
    final_root = context.envelope_root
    attempt_root = final_root.with_name(f".{final_root.name}.curating")
    if attempt_root.exists() or attempt_root.is_symlink():
        if attempt_root.is_symlink() or not attempt_root.is_dir():
            raise CurationRefused(
                "incomplete_envelope_requires_operator", attempt_root.name
            )
        # This exact sibling is private to the UUID-named run. Ticket 124 owns
        # completed envelope reclamation; an interrupted pre-promotion attempt
        # is transaction scratch and must not poison Temporal's next attempt.
        shutil.rmtree(attempt_root)
    try:
        envelope = curate_dataset(
            context.source_root,
            attempt_root,
            source_tasks_path=context.source_tasks_path,
            source_upstream=source_upstream_url(context.definition.source_id),
            source_published_at=context.run.source_published_at,
        )
        if final_root.exists() or final_root.is_symlink():
            raise CurationRefused(
                "incomplete_envelope_requires_operator", final_root.name
            )
        os.rename(attempt_root, final_root)
    except BaseException:
        if (
            not attempt_root.is_symlink()
            and attempt_root.exists()
            and attempt_root.is_dir()
        ):
            shutil.rmtree(attempt_root)
        raise
    return CuratedEnvelope(
        root=final_root,
        manifest=envelope.manifest,
        manifest_digest=envelope.manifest_digest,
        entries=envelope.entries,
        metrics=envelope.metrics,
    )


def _contained(root: Path, relative: PurePosixPath) -> Path:
    """Resolve a logical path below a configured root without trusting text."""
    if relative.is_absolute() or any(part == ".." for part in relative.parts):
        raise ApplicationError(
            "catalog_path_forbidden", type="catalog_path_forbidden", non_retryable=True
        )
    resolved_root = root.resolve()
    candidate = (resolved_root / relative.as_posix()).resolve()
    if not candidate.is_relative_to(resolved_root):
        raise ApplicationError(
            "catalog_path_forbidden", type="catalog_path_forbidden", non_retryable=True
        )
    return candidate


def _task_total(manifest: Path) -> int:
    try:
        document = tomllib.loads(manifest.read_text())
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ApplicationError(
            "dataset_manifest_unreadable",
            type="dataset_manifest_unreadable",
            non_retryable=True,
        ) from exc
    tasks = document.get("tasks")
    if not isinstance(tasks, list):
        raise ApplicationError(
            "dataset_manifest_invalid",
            type="dataset_manifest_invalid",
            non_retryable=True,
        )
    return len(tasks)


class DatasetActivities:
    def __init__(self, settings: ApiSettings | None = None) -> None:
        self._settings = settings or get_api_settings()

    async def _context(self, request: DatasetWorkflowInput) -> _Context:
        try:
            run_id = UUID(request.run_id)
            definition_id = UUID(request.definition_id)
        except ValueError as exc:
            raise ApplicationError(
                "pipeline_identity_invalid",
                type="pipeline_identity_invalid",
                non_retryable=True,
            ) from exc
        async with session_scope(self._settings) as session:
            definition = await session.get(DatasetPipelineDefinition, definition_id)
            run = await session.get(DatasetPipelineRun, run_id)
            if definition is None or run is None or run.definition_id != definition_id:
                raise ApplicationError(
                    "pipeline_registration_missing",
                    type="pipeline_registration_missing",
                    non_retryable=True,
                )
            session.expunge(definition)
            session.expunge(run)

        dataset_root = PurePosixPath(definition.dataset_root)
        tasks_path = PurePosixPath(definition.tasks_path)
        try:
            source_tasks_path = tasks_path.relative_to(dataset_root)
        except ValueError as exc:
            raise ApplicationError(
                "catalog_path_incoherent",
                type="catalog_path_incoherent",
                non_retryable=True,
            ) from exc
        return _Context(
            request=request,
            definition=definition,
            run=run,
            source_root=_contained(self._settings.dataset_catalog_root, dataset_root),
            source_tasks_path=source_tasks_path,
            envelope_root=_contained(
                self._settings.dataset_envelope_root, PurePosixPath(request.run_id)
            ),
        )

    async def _update(
        self,
        run_id: str,
        *,
        preserve_cancel_requested: bool = False,
        **values: object,
    ) -> None:
        if preserve_cancel_requested and "status" in values:
            desired_status = values["status"]
            values["status"] = sa.case(
                (
                    DatasetPipelineRun.status == "cancel_requested",
                    DatasetPipelineRun.status,
                ),
                else_=desired_status,
            )
        async with session_scope(self._settings) as session:
            result = await session.execute(
                sa.update(DatasetPipelineRun)
                .where(DatasetPipelineRun.run_id == UUID(run_id))
                .values(**values)
            )
            if getattr(result, "rowcount", None) != 1:
                raise ApplicationError(
                    "pipeline_run_missing",
                    type="pipeline_run_missing",
                    non_retryable=True,
                )

    def _assert_revisions(self, context: _Context) -> None:
        try:
            catalog_commit = clean_git_revision(self._settings.dataset_catalog_root)
            plugin_commit = clean_git_revision(self._settings.dataset_converter_root)
        except CatalogCheckoutRefused as exc:
            raise ApplicationError(exc.code, type=exc.code, non_retryable=True) from exc
        if (
            catalog_commit != context.definition.catalog_commit
            or plugin_commit != context.definition.plugin_commit
        ):
            raise ApplicationError(
                "checkout_revision_drift",
                type="checkout_revision_drift",
                non_retryable=True,
            )

    @activity.defn(name="dataset_prepare")
    async def prepare(self, request: DatasetWorkflowInput) -> int:
        context = await self._context(request)
        self._assert_revisions(context)
        manifest = context.source_root / context.source_tasks_path / "dataset.toml"
        total = await asyncio.to_thread(_task_total, manifest)
        if total != context.definition.task_count:
            raise ApplicationError(
                "catalog_task_count_drift",
                type="catalog_task_count_drift",
                non_retryable=True,
            )
        source_metadata = await resolve_source_metadata(
            context.definition.source_id,
            context.definition.source_revision,
        )
        await self._update(
            request.run_id,
            preserve_cancel_requested=True,
            status="running",
            stage="prepare",
            started_at=datetime.now(UTC),
            source_published_at=source_metadata.published_at,
        )
        return total

    @activity.defn(name="dataset_convert")
    async def convert(self, request: DatasetWorkflowInput) -> int:
        """Adopt the exact generated tree pinned by the clean catalog snapshot."""
        context = await self._context(request)
        self._assert_revisions(context)
        manifest = context.source_root / context.source_tasks_path / "dataset.toml"
        total = await asyncio.to_thread(_task_total, manifest)
        await self._update(request.run_id, stage="convert")
        return total

    @activity.defn(name="dataset_curate")
    async def curate(self, request: DatasetWorkflowInput) -> CurationResult:
        context = await self._context(request)
        self._assert_revisions(context)
        manifest_path = context.envelope_root / "harbor-dataset-manifest.v1.json"
        if manifest_path.is_file():
            raw = await asyncio.to_thread(manifest_path.read_bytes)
            try:
                document = json.loads(raw)
                tasks = document["tasks"]
                failures = document["conversion_failures"]
                if not isinstance(tasks, list) or not isinstance(failures, list):
                    raise TypeError
            except (KeyError, TypeError, ValueError) as exc:
                raise ApplicationError(
                    "incomplete_envelope_requires_operator",
                    type="incomplete_envelope_requires_operator",
                    non_retryable=True,
                ) from exc
            manifest_digest = f"sha256:{hashlib.sha256(raw).hexdigest()}"
            await self._update(
                request.run_id,
                stage="curate",
                manifest_digest=manifest_digest,
                task_total=len(tasks),
                failure_total=len(failures),
            )
            return CurationResult(
                manifest_digest=manifest_digest,
                task_total=len(tasks),
                failure_total=len(failures),
            )
        if context.envelope_root.exists():
            raise ApplicationError(
                "incomplete_envelope_requires_operator",
                type="incomplete_envelope_requires_operator",
                non_retryable=True,
            )
        try:
            envelope = await asyncio.to_thread(_curate_atomically, context)
        except CurationRefused as exc:
            raise ApplicationError(exc.code, type=exc.code, non_retryable=True) from exc
        # Bind the finished envelope to the same clean revisions checked before
        # the walk. A checkout change during a long curation must not be
        # published under the earlier commit identities.
        self._assert_revisions(context)
        metrics = envelope.metrics
        failures = len(envelope.manifest.conversion_failures)
        await self._update(
            request.run_id,
            stage="curate",
            manifest_digest=envelope.manifest_digest,
            task_total=len(envelope.manifest.tasks),
            failure_total=failures,
            logical_bytes=metrics.logical_bytes,
            unique_bytes=metrics.unique_bytes,
            dedup_ratio=metrics.dedup_ratio,
            walk_seconds=metrics.walk_seconds,
        )
        return CurationResult(
            manifest_digest=envelope.manifest_digest,
            task_total=len(envelope.manifest.tasks),
            failure_total=failures,
        )

    async def _publish_once(self, context: _Context) -> PublishResult:
        expected_digest = context.run.manifest_digest
        if expected_digest is None:
            raise ApplicationError(
                "pipeline_manifest_missing",
                type="pipeline_manifest_missing",
                non_retryable=True,
            )
        async with session_scope(self._settings) as session:
            user = await session.get(User, context.run.requested_by)
            if user is None or not user.role.value == "admin":
                raise ApplicationError(
                    "publisher_not_admin",
                    type="publisher_not_admin",
                    non_retryable=True,
                )
            principal = Principal(
                user_id=user.user_id,
                role=user.role,
                display_name=user.display_name,
            )
        storage = build_object_storage(get_settings())
        publisher = PostgresDatasetPublisher(
            principal=principal,
            storage=storage,
            session_scope=lambda: session_scope(self._settings),
        )
        importer = HarborDatasetImporter(
            principal=principal,
            reader=LocalManifestReader(),
            publisher=publisher,
            limits=ImportLimits(),
        )
        report = await importer.import_harbor_dataset(
            ManifestLocation(root=context.envelope_root),
            expected_digest,
        )
        if report.status not in {"accepted", "duplicate"}:
            if not publisher.publish_reached and report.manifest_digest.startswith(
                "sha256:"
            ):
                await publisher.record_terminal(report)
            raise ApplicationError(
                f"publication_{report.status}",
                type=f"publication_{report.status}",
                non_retryable=True,
            )
        async with session_scope(self._settings) as session:
            attempts = await read_import_attempts(session, report.manifest_digest)
        dataset_id = attempts[-1].dataset_id if attempts else None
        if dataset_id is None:
            raise ApplicationError("publication_missing", type="publication_missing")
        publication_status = cast(Literal["accepted", "duplicate"], report.status)
        return PublishResult(status=publication_status, dataset_id=str(dataset_id))

    @activity.defn(name="dataset_publish")
    async def publish(self, request: DatasetWorkflowInput) -> PublishResult:
        context = await self._context(request)
        await self._update(request.run_id, stage="publish")
        result = await self._publish_once(context)
        await self._update(
            request.run_id, publication_dataset_id=UUID(result.dataset_id)
        )
        return result

    @activity.defn(name="dataset_verify")
    async def verify(self, request: DatasetWorkflowInput) -> None:
        context = await self._context(request)
        async with session_scope(self._settings) as session:
            publication = await session.scalar(
                sa.select(CanonicalDatasetPublication).where(
                    CanonicalDatasetPublication.manifest_digest
                    == context.run.manifest_digest
                )
            )
            if publication is None:
                raise ApplicationError(
                    "publication_missing", type="publication_missing"
                )
            membership_total = await session.scalar(
                sa.select(sa.func.count())
                .select_from(CanonicalDatasetTask)
                .where(CanonicalDatasetTask.dataset_id == publication.dataset_id)
            )
            legacy_total = await session.scalar(
                sa.select(Dataset.task_count).where(
                    Dataset.dataset_id == publication.dataset_id
                )
            )
        expected_total = context.run.task_total
        if membership_total != expected_total or legacy_total != expected_total:
            raise ApplicationError(
                "publication_count_mismatch",
                type="publication_count_mismatch",
                non_retryable=True,
            )
        await self._update(request.run_id, stage="verify")

    @activity.defn(name="dataset_replay")
    async def replay(self, request: DatasetWorkflowInput) -> None:
        context = await self._context(request)
        replay = await self._publish_once(context)
        if replay.status != "duplicate" or replay.dataset_id != str(
            context.run.publication_dataset_id
        ):
            raise ApplicationError(
                "publication_replay_mismatch",
                type="publication_replay_mismatch",
                non_retryable=True,
            )
        await self._update(request.run_id, stage="replay", replay_verified=True)

    @activity.defn(name="dataset_cleanup")
    async def cleanup(self, request: DatasetWorkflowInput) -> None:
        # Ticket 124 owns envelope reclamation. Retaining successful evidence is
        # safer than teaching this worker a recursive delete operation.
        await self._update(
            request.run_id,
            stage="complete",
            status="succeeded",
            finished_at=datetime.now(UTC),
        )

    @activity.defn(name="dataset_mark_failed")
    async def mark_failed(self, request: DatasetFailureInput) -> None:
        await self._update(
            request.run_id,
            status="failed",
            error_code=request.error_code,
            finished_at=datetime.now(UTC),
        )

    @activity.defn(name="dataset_mark_cancelled")
    async def mark_cancelled(self, request: DatasetCancellationInput) -> None:
        # Ticket 124 owns envelope reclamation. Cancellation retains evidence
        # and only finalizes the durable run projection.
        await self._update(
            request.run_id,
            stage="complete",
            status="cancelled",
            finished_at=datetime.now(UTC),
        )

    def all(self) -> list[Callable[..., object]]:
        return [
            self.prepare,
            self.convert,
            self.curate,
            self.publish,
            self.verify,
            self.replay,
            self.cleanup,
            self.mark_failed,
            self.mark_cancelled,
        ]


__all__ = ["DatasetActivities"]
