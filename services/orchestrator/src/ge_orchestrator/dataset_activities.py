"""Beast-side activities for the canonical curate/publish/verify pipeline."""

from __future__ import annotations

import asyncio
import functools
import hashlib
import json
import os
import re
import shutil
import stat
import threading
import tomllib
from collections.abc import Awaitable, Callable, Sequence
from contextlib import suppress
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import UTC, datetime, time, timedelta
from pathlib import Path, PurePosixPath
from time import time as _now
from typing import Literal, cast
from uuid import UUID, uuid4

import httpx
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
from ge_api.services.dataset_admission import (
    AdmissionReport,
    AdmissionReportCorrupt,
    admission_report_from_document,
    parse_source_publication_date,
    validate_dataset_admission,
)
from ge_api.services.dataset_catalog import (
    CATALOG_CHECKOUT_REFUSED,
    CatalogCheckoutRefused,
    load_catalog_snapshot,
)
from ge_api.services.dataset_license import LICENSE_EVIDENCE_FILENAMES
from ge_api.services.dataset_pipelines import replace_catalog_snapshot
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
    ImportReport,
    LocalManifestReader,
    ManifestLocation,
)
from ge_api.services.harbor_dataset_publish import (
    PostgresDatasetPublisher,
    read_import_attempts,
)
from ge_api.services.platform_spend import PLATFORM_SPEND_REFUSAL, may_spend_platform
from ge_api.settings import ApiSettings, get_api_settings
from ge_core.adapters.factory import build_object_storage
from ge_core.adapters.openrouter_taxonomy import (
    TAXONOMY_REQUEST_ATTEMPTS,
    InFlightLimiter,
    OpenRouterJevTaxonomyClassifier,
    OpenRouterStructuredTaxonomyClassifier,
)
from ge_core.adapters.subscription_taxonomy import SubscriptionTaxonomyClassifier
from ge_core.config import get_settings
from ge_core.dataset_pipeline import (
    DatasetPipelineDefinition as DatasetPipelineContract,
)
from ge_core.ports.identity import Principal
from ge_core.ports.taxonomy_classifier import TaxonomyClassifier
from ge_core.task_taxonomy import parse_subscription_routes
from ge_core.taxonomy_report import TaskTaxonomyResult

from .dataset_workflow import (
    CatalogSyncResult,
    ClassificationResult,
    CurationResult,
    DatasetCancellationInput,
    DatasetFailureInput,
    DatasetWorkflowInput,
    PublishResult,
)
from .taxonomy_classification import (
    CACHE_DIRNAME,
    PROGRESS_NAME,
    REPORT_NAME,
    ClassificationTally,
    TaxonomyClassificationRefused,
    TaxonomyClassificationRetryable,
    TaxonomyReport,
    build_report,
    cache_path,
    read_progress,
    read_progress_results,
    read_report,
    remove_progress,
    require_report_matches_manifest,
    write_progress,
    write_progress_results,
    write_report,
)

#: Well inside the workflow's heartbeat timeout, so a live attempt never lapses.
_HEARTBEAT_INTERVAL = timedelta(seconds=30)

#: Set when the activity is cancelled, so its thread work stops at a safe point.
_ATTEMPT_CANCELLED: ContextVar[threading.Event | None] = ContextVar(
    "attempt_cancelled", default=None
)

#: Past the 24-hour activity deadline no attempt can still be running.
_STALE_ATTEMPT_AGE = timedelta(hours=25)
#: An attempt whose liveness marker is this stale has missed two heartbeat timeouts.
_STALE_MARKER_AGE = timedelta(minutes=10)
#: Liveness markers of the running attempt's work dirs, touched on every heartbeat.
_ATTEMPT_MARKERS: ContextVar[list[Path] | None] = ContextVar(
    "attempt_markers", default=None
)

#: Curated manifests run about 2 KiB per task; the default 32 MiB bound would
#: refuse a dataset past ~16k tasks at publish, after classification was paid.
_CURATED_MANIFEST_BYTES_PER_TASK = 32 * 1024


def _heartbeating[**P, R](work: Callable[P, Awaitable[R]]) -> Callable[P, Awaitable[R]]:
    """Heartbeat while the activity runs so a lost attempt is retried in minutes."""

    async def beat(markers: list[Path]) -> None:
        """Heartbeat and refresh the work dirs' markers until cancelled."""
        while True:
            activity.heartbeat()
            for marker in markers:
                with suppress(OSError):  # best effort: only the heartbeat call decides
                    os.utime(marker)
            await asyncio.sleep(_HEARTBEAT_INTERVAL.total_seconds())

    @functools.wraps(work)
    async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        """Run the activity beside its heartbeat task."""
        if not activity.in_activity():
            return await work(*args, **kwargs)
        cancelled = threading.Event()
        markers: list[Path] = []
        _ATTEMPT_CANCELLED.set(cancelled)
        _ATTEMPT_MARKERS.set(markers)
        beating = asyncio.create_task(beat(markers))
        try:
            return await work(*args, **kwargs)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        finally:
            beating.cancel()
            with suppress(asyncio.CancelledError):
                await beating

    return wrapper


@dataclass(frozen=True, slots=True)
class _Context:
    request: DatasetWorkflowInput
    definition: DatasetPipelineContract
    run: DatasetPipelineRun
    source_root: Path
    source_tasks_path: PurePosixPath
    envelope_root: Path
    taxonomy_cache_root: Path


def _admission_contract(
    definition: DatasetPipelineDefinition | DatasetPipelineContract,
) -> DatasetPipelineContract:
    if isinstance(definition, DatasetPipelineContract):
        return definition
    values = {
        name: getattr(definition, name) for name in DatasetPipelineContract.model_fields
    }
    for name in (
        "dataset_root",
        "tasks_path",
        "manifest_path",
        "task_index_path",
        "admission_path",
    ):
        value = values[name]
        values[name] = None if value is None else PurePosixPath(str(value))
    return DatasetPipelineContract.model_validate(values)


def _pinned_definition(
    request: DatasetWorkflowInput,
    current: DatasetPipelineDefinition,
) -> DatasetPipelineContract:
    try:
        pinned = DatasetPipelineContract.model_validate_json(
            json.dumps(request.definition, separators=(",", ":"), sort_keys=True)
        )
    except (TypeError, ValueError) as exc:
        raise ApplicationError(
            "catalog_definition_snapshot_invalid",
            type="catalog_definition_snapshot_invalid",
            non_retryable=True,
        ) from exc
    if not current.active or _admission_contract(current) != pinned:
        raise ApplicationError(
            "catalog_definition_drift",
            type="catalog_definition_drift",
            non_retryable=True,
        )
    return pinned


def _retained_report_is_authoritative(
    report_path: Path,
    authoritative: AdmissionReport,
    expected_receipt_digest: str | None,
) -> bool:
    report_fd: int | None = None
    try:
        report_fd = os.open(
            report_path,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC,
        )
        metadata = os.fstat(report_fd)
        expected_size = len(authoritative.report_bytes)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size != expected_size:
            return False
        chunks: list[bytes] = []
        remaining = expected_size
        while remaining:
            chunk = os.read(report_fd, remaining)
            if not chunk:
                return False
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
        document = json.loads(raw)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return False
    finally:
        if report_fd is not None:
            os.close(report_fd)
    return (
        isinstance(document, dict)
        and document.get("decision") == authoritative.decision
        and document.get("receipt_digest") == expected_receipt_digest
        and raw == authoritative.report_bytes
    )


def _report_body_digest(report_bytes: bytes) -> str:
    """The persisted row's own integrity check, independent of the receipt (255)."""
    return f"sha256:{hashlib.sha256(report_bytes).hexdigest()}"


def _write_admission_report(path: Path, report_bytes: bytes) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
    report_fd = os.open(path, flags, 0o600)
    try:
        remaining = memoryview(report_bytes)
        while remaining:
            written = os.write(report_fd, remaining)
            if written <= 0:
                raise OSError("incomplete admission report write")
            remaining = remaining[written:]
        os.fsync(report_fd)
    finally:
        os.close(report_fd)


def _approved_source_published_at(
    admission_report: AdmissionReport, fallback: datetime | None
) -> datetime | None:
    """The receipt's dated source publication, else the upstream-resolved date.

    A run retained dateless before this fallback keeps its envelope's digest.
    """
    metadata = admission_report.product_metadata
    if metadata is None or metadata.source_publication_date is None:
        return fallback
    parsed = parse_source_publication_date(metadata.source_publication_date)
    if parsed is None:
        raise CurationRefused(
            "metadata:source_date_missing", "approved source date is invalid"
        )
    return datetime.combine(parsed, time.min, tzinfo=UTC)


def _curated_task_tree_digests(envelope: CuratedEnvelope) -> dict[str, str]:
    digests: dict[str, str] = {}
    for task in envelope.manifest.tasks:
        files = [
            {"digest": entry.digest, "path": entry.path}
            for entry in envelope.entries[task.bundle_path]
            if entry.digest is not None
        ]
        raw = (
            json.dumps(
                sorted(files, key=lambda item: item["path"]),
                ensure_ascii=False,
                allow_nan=False,
                separators=(",", ":"),
                sort_keys=True,
            ).encode("utf-8")
            + b"\n"
        )
        digests[task.harbor_name] = f"sha256:{hashlib.sha256(raw).hexdigest()}"
    return digests


def _marker(attempt_root: Path) -> Path:
    """The file whose mtime says the attempt owning `attempt_root` is alive."""
    return attempt_root.with_name(f"{attempt_root.name}.alive")


def _attempt_root(final_root: Path, kind: str) -> Path:
    """A work dir no other attempt shares, with a marker the heartbeat keeps fresh."""
    root = final_root.with_name(
        f".{final_root.name}.{kind}-{int(_now())}-{uuid4().hex[:8]}"
    )
    marker = _marker(root)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.touch()
    registered = _ATTEMPT_MARKERS.get()
    if registered is not None:
        registered.append(marker)
    return root


def _drop_attempt(attempt_root: Path) -> None:
    """Remove an attempt's own work dir and marker."""
    if (
        not attempt_root.is_symlink()
        and attempt_root.exists()
        and attempt_root.is_dir()
    ):
        shutil.rmtree(attempt_root)
    _marker(attempt_root).unlink(missing_ok=True)


def _sweep_stale_attempts(parent: Path, pattern: str) -> None:
    """Remove work dirs whose marker is 10 min stale; unmarked ones go after 25 h."""
    for marker in parent.glob(f"{pattern}.alive"):
        work_dir = marker.with_name(marker.name.removesuffix(".alive"))
        with suppress(FileNotFoundError):
            if (
                not work_dir.exists()
                and _now() - marker.stat().st_mtime > _STALE_MARKER_AGE.total_seconds()
            ):
                marker.unlink()
    for stale in parent.glob(pattern):
        if stale.name.endswith(".alive") or stale.is_symlink() or not stale.is_dir():
            continue
        try:
            idle = _now() - _marker(stale).stat().st_mtime
            limit = _STALE_MARKER_AGE
        except FileNotFoundError:
            named = re.search(r"-(\d{10})-[0-9a-f]{8}$", stale.name)
            # An older release's unsuffixed dir has no start stamp in its name.
            try:
                idle = _now() - (int(named[1]) if named else stale.stat().st_mtime)
            except FileNotFoundError:
                continue  # an overlapping sweep took it first
            limit = _STALE_ATTEMPT_AGE
        if idle > limit.total_seconds():
            shutil.rmtree(stale, ignore_errors=True)
            _marker(stale).unlink(missing_ok=True)


def _sweep_finished_run(final_root: Path) -> None:
    """Reclaim this run's lost attempts once its envelope is finished."""
    for kind in ("revalidating", "curating"):
        _sweep_stale_attempts(final_root.parent, f".{final_root.name}.{kind}-*")


def _install_envelope(attempt_root: Path, final_root: Path) -> None:
    """Rename into place; a finished envelope of the same manifest wins."""
    if not (final_root.exists() or final_root.is_symlink()):
        try:
            os.rename(attempt_root, final_root)
            return
        except OSError:
            if not final_root.exists():
                raise
    manifest = "harbor-dataset-manifest.v1.json"
    finished = final_root / manifest
    if (
        final_root.is_symlink()
        or not finished.is_file()
        or finished.read_bytes() != (attempt_root / manifest).read_bytes()
    ):
        raise CurationRefused("incomplete_envelope_requires_operator", final_root.name)


def _curation_relative_license_evidence(
    context: _Context, admission_report: AdmissionReport
) -> dict[str, str]:
    """Rebase admission's `dataset_root`-relative paths onto curation's own root."""
    dataset_root = context.definition.dataset_root
    return {
        PurePosixPath(path).relative_to(dataset_root).as_posix(): digest
        for path, digest in admission_report.license_evidence
    }


def _publication_failure(report: ImportReport) -> ApplicationError:
    """The terminal error for an unpublished report; its message lists the
    diagnostics and becomes the run's `error_detail`, so the app shows why."""
    code = f"publication_{report.status}"
    reasons = "; ".join(f"{item.code}: {item.detail}" for item in report.diagnostics)
    return ApplicationError(reasons or code, type=code, non_retryable=True)


def _curate_candidate(
    context: _Context,
    admission_report: AdmissionReport,
    attempt_root: Path,
    limits: ImportLimits | None = None,
) -> CuratedEnvelope:
    metadata = admission_report.product_metadata
    cancelled = _ATTEMPT_CANCELLED.get()
    envelope = curate_dataset(
        context.source_root,
        attempt_root,
        limits=limits,
        should_stop=cancelled.is_set if cancelled is not None else None,
        source_tasks_path=context.source_tasks_path,
        source_upstream=source_upstream_url(context.definition.source_id),
        source_published_at=_approved_source_published_at(
            admission_report, context.run.source_published_at
        ),
        product_metadata=(
            None
            if metadata is None
            else {
                "title": metadata.title,
                "summary": metadata.summary,
                "domain": metadata.domain,
                "category": metadata.category,
            }
        ),
        # Empty when the receipt declares none -- curate_dataset treats that
        # like omitted evidence and records UNKNOWN (ticket 134 P2-a).
        license_evidence=_curation_relative_license_evidence(context, admission_report),
    )
    expected_trees = {
        task_tree.identity: task_tree.digest
        for task_tree in admission_report.task_trees
    }
    source_revision = envelope.manifest.dataset.source_revision
    curated_manifest_digest = (
        f"sha256:{source_revision.value}" if source_revision.kind == "sha256" else None
    )
    if curated_manifest_digest != admission_report.source_manifest_digest:
        raise CurationRefused(
            "admission_receipt:digest_mismatch",
            "curated dataset manifest differs from the admission report",
        )
    if _curated_task_tree_digests(envelope) != expected_trees:
        raise CurationRefused(
            "conversion_index:coverage_mismatch",
            "curated task tree differs from the admission report",
        )
    return envelope


def _expected_manifest_digest(
    context: _Context,
    admission_report: AdmissionReport,
    limits: ImportLimits | None = None,
) -> str:
    attempt_root = _attempt_root(context.envelope_root, "revalidating")
    _sweep_finished_run(context.envelope_root)
    try:
        return _curate_candidate(
            context, admission_report, attempt_root, limits
        ).manifest_digest
    finally:
        _drop_attempt(attempt_root)


def _curate_atomically(
    context: _Context,
    admission_report: AdmissionReport,
    limits: ImportLimits | None = None,
) -> CuratedEnvelope:
    """Build in a work dir of its own so overlapping attempts never touch each other."""
    final_root = context.envelope_root
    attempt_root = _attempt_root(final_root, "curating")
    for kind in ("revalidating", "curating"):
        _sweep_stale_attempts(final_root.parent, f".*.{kind}-*")
        _sweep_stale_attempts(final_root.parent, f".*.{kind}")
    cancelled = _ATTEMPT_CANCELLED.get()
    try:
        envelope = _curate_candidate(context, admission_report, attempt_root, limits)
        report_path = attempt_root / "admission-report.v1.json"
        _write_admission_report(report_path, admission_report.report_bytes)
        if cancelled is not None and cancelled.is_set():
            raise RuntimeError("curation attempt was cancelled")
        _install_envelope(attempt_root, final_root)
        _sweep_finished_run(final_root)
    finally:
        _drop_attempt(attempt_root)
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
    def __init__(
        self,
        settings: ApiSettings | None = None,
        *,
        taxonomy_primary: TaxonomyClassifier | None = None,
        taxonomy_fallback: TaxonomyClassifier | None = None,
    ) -> None:
        self._settings = settings or get_api_settings()
        if (taxonomy_primary is None) != (taxonomy_fallback is None):
            raise ValueError("both taxonomy classifiers must be provided together")
        self._taxonomy_primary = taxonomy_primary
        self._taxonomy_fallback = taxonomy_fallback
        self._taxonomy_limiter: InFlightLimiter | None = None
        self._taxonomy_subscription: SubscriptionTaxonomyClassifier | None = None

    def _taxonomy_fallback_route(
        self, client: httpx.AsyncClient, secret: str, limiter: InFlightLimiter
    ) -> TaxonomyClassifier | None:
        # `none` keeps Jev's own answer; subscription builds no OpenRouter fallback.
        settings = self._settings
        if settings.taxonomy_fallback_transport == "none":
            return None
        if settings.taxonomy_fallback_transport == "openrouter":
            return OpenRouterStructuredTaxonomyClassifier(
                client,
                api_key=secret,
                limiter=limiter,
                max_attempts=TAXONOMY_REQUEST_ATTEMPTS,
            )
        if self._taxonomy_subscription is None:
            self._taxonomy_subscription = SubscriptionTaxonomyClassifier(
                routes=parse_subscription_routes(
                    settings.taxonomy_subscription_fallback_routes
                ),
                max_concurrency=settings.taxonomy_subscription_max_concurrency,
                timeout_seconds=settings.taxonomy_subscription_timeout_seconds,
            )
        return self._taxonomy_subscription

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
            requester = await session.get(User, run.requested_by)
            if (
                requester is None
                or not Principal(
                    user_id=requester.user_id, role=requester.role
                ).is_admin
            ):
                raise ApplicationError(
                    "dataset_requester_not_admin",
                    type="dataset_requester_not_admin",
                    non_retryable=True,
                )
            # Classification spends the owner's taxonomy key (platform_spend.py).
            if not may_spend_platform(
                Principal(user_id=requester.user_id, role=requester.role),
                get_settings(),
            ):
                raise ApplicationError(
                    PLATFORM_SPEND_REFUSAL,
                    type="dataset_requester_not_owner",
                    non_retryable=True,
                )
            pinned_definition = _pinned_definition(request, definition)
            session.expunge(definition)
            session.expunge(run)

        dataset_root = pinned_definition.dataset_root
        tasks_path = pinned_definition.tasks_path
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
            definition=pinned_definition,
            run=run,
            source_root=_contained(self._settings.dataset_catalog_root, dataset_root),
            source_tasks_path=source_tasks_path,
            envelope_root=_contained(
                self._settings.dataset_envelope_root, PurePosixPath(request.run_id)
            ),
            taxonomy_cache_root=_contained(
                self._settings.dataset_envelope_root, PurePosixPath(CACHE_DIRNAME)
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

    async def _full_admission_report(self, context: _Context) -> AdmissionReport:
        admission_definition = _admission_contract(context.definition)
        report = await asyncio.to_thread(
            validate_dataset_admission,
            self._settings.dataset_catalog_root,
            admission_definition,
            mode="full",
            limits=ImportLimits.from_settings(self._settings),
        )
        force_add = getattr(getattr(context, "run", None), "force_add", False)
        force_eligible = (
            report.product_metadata is not None
            and report.source_manifest_digest is not None
            and len(report.task_trees) == context.definition.task_count
            and all(
                finding.code.startswith("execution_evidence:")
                for finding in report.findings
            )
        )
        if report.decision != "pass" and not (force_add and force_eligible):
            finding = report.findings[0]
            raise ApplicationError(
                finding.detail, type=finding.code, non_retryable=True
            )
        return report

    def _cached_admission_report(self, context: _Context) -> AdmissionReport | None:
        """This run's persisted report (254-F), verified by two independent digests.
        `None` when nothing is persisted, or when either digest check fails.
        """
        run = getattr(context, "run", None)
        raw = getattr(run, "admission_report", None)
        receipt_digest = getattr(run, "admission_report_digest", None)
        body_digest = getattr(run, "admission_report_body_digest", None)
        if raw is None or receipt_digest != context.definition.admission_digest:
            return None
        if body_digest != _report_body_digest(raw.encode("utf-8")):
            return None
        try:
            report = admission_report_from_document(json.loads(raw))
        except (AdmissionReportCorrupt, json.JSONDecodeError):
            return None
        # The body must be the report OF this receipt, not a self-consistent
        # body copied from another: its embedded digest is the third check.
        if report.receipt_digest != receipt_digest:
            return None
        if not self._report_paths_belong(context, report):
            return None
        if not self._report_metadata_valid(report):
            return None
        return report

    @staticmethod
    def _report_paths_belong(context: _Context, report: AdmissionReport) -> bool:
        """License-evidence paths must be exactly where live validation allows them:
        a known filename directly under the dataset root or the tasks path."""
        dataset_root = PurePosixPath(context.definition.dataset_root)
        tasks_path = PurePosixPath(context.definition.tasks_path)
        allowed = {
            (root / name).as_posix()
            for root in (dataset_root, tasks_path)
            for name in LICENSE_EVIDENCE_FILENAMES
        }
        return all(path in allowed for path, _ in report.license_evidence)

    @staticmethod
    def _report_metadata_valid(report: AdmissionReport) -> bool:
        """A cached pass report must carry the metadata live validation insists on;
        a pass with no metadata or an empty title or summary is revalidated instead."""
        if report.decision != "pass":
            return True
        metadata = report.product_metadata
        if metadata is None:
            return False
        return bool(metadata.title.strip()) and bool(metadata.summary.strip())

    async def _persist_admission_report(
        self, run_id: str, report: AdmissionReport
    ) -> None:
        await self._update(
            run_id,
            admission_report=report.report_bytes.decode("utf-8"),
            admission_report_digest=report.receipt_digest,
            admission_report_body_digest=_report_body_digest(report.report_bytes),
        )

    async def _load_admission_report(
        self, context: _Context, run_id: str
    ) -> AdmissionReport:
        """This run's persisted report (254-F), reusing `prepare`'s validation.
        Falls back to, and persists, a fresh full validation when needed.
        """
        cached = self._cached_admission_report(context)
        if cached is not None:
            return cached
        report = await self._full_admission_report(context)
        await self._persist_admission_report(run_id, report)
        return report

    async def _require_retained_report(
        self,
        context: _Context,
        authoritative: AdmissionReport,
    ) -> None:
        report_path = context.envelope_root / "admission-report.v1.json"
        report_is_authoritative = await asyncio.to_thread(
            _retained_report_is_authoritative,
            report_path,
            authoritative,
            context.definition.admission_digest,
        )
        if not report_is_authoritative:
            code = "admission_receipt:digest_mismatch"
            raise ApplicationError(code, type=code, non_retryable=True)

    @activity.defn(name="dataset_prepare")
    @_heartbeating
    async def prepare(self, request: DatasetWorkflowInput) -> int:
        context = await self._context(request)
        # The one full-mode validation for this run (254-F), persisted below;
        # a retried attempt reuses it instead of hashing the tree again.
        admission_report = self._cached_admission_report(context)
        if admission_report is None:
            admission_report = await self._full_admission_report(context)
            # Persist at once: a worker lost between here and the stage update
            # must not cost the retry another full-tree validation.
            await self._persist_admission_report(request.run_id, admission_report)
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
            source_published_at=(
                source_metadata.published_at or context.run.source_published_at
            ),
        )
        return total

    @activity.defn(name="dataset_convert")
    @_heartbeating
    async def convert(self, request: DatasetWorkflowInput) -> int:
        context = await self._context(request)
        await self._update(request.run_id, stage="convert")
        return context.definition.task_count

    @activity.defn(name="dataset_curate")
    @_heartbeating
    async def curate(self, request: DatasetWorkflowInput) -> CurationResult:
        context = await self._context(request)
        admission_report = await self._load_admission_report(context, request.run_id)
        manifest_path = context.envelope_root / "harbor-dataset-manifest.v1.json"
        if manifest_path.is_file():
            await self._require_retained_report(context, admission_report)
            try:
                expected_digest = await asyncio.to_thread(
                    _expected_manifest_digest,
                    context,
                    admission_report,
                    ImportLimits.from_settings(self._settings),
                )
            except CurationRefused as exc:
                raise ApplicationError(
                    exc.code, type=exc.code, non_retryable=True
                ) from exc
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
            if manifest_digest != expected_digest:
                code = "admission_receipt:digest_mismatch"
                raise ApplicationError(code, type=code, non_retryable=True)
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
            envelope = await asyncio.to_thread(
                _curate_atomically,
                context,
                admission_report,
                ImportLimits.from_settings(self._settings),
            )
        except CurationRefused as exc:
            raise ApplicationError(exc.code, type=exc.code, non_retryable=True) from exc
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

    @activity.defn(name="dataset_classify")
    @_heartbeating
    async def classify(self, request: DatasetWorkflowInput) -> ClassificationResult:
        context = await self._context(request)
        manifest_path = context.envelope_root / "harbor-dataset-manifest.v1.json"
        try:
            manifest = json.loads(await asyncio.to_thread(manifest_path.read_bytes))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ApplicationError(
                "taxonomy_manifest_invalid",
                type="taxonomy_manifest_invalid",
                non_retryable=True,
            ) from exc
        if not isinstance(manifest, dict):
            raise ApplicationError(
                "taxonomy_manifest_invalid",
                type="taxonomy_manifest_invalid",
                non_retryable=True,
            )
        tasks = manifest.get("tasks")
        budget = request.taxonomy_task_budget
        if isinstance(budget, bool) or not isinstance(budget, int) or budget < 0:
            raise ApplicationError(
                "taxonomy_task_budget_invalid",
                type="taxonomy_task_budget_invalid",
                non_retryable=True,
            )
        if not isinstance(tasks, list) or len(tasks) > budget:
            raise ApplicationError(
                "taxonomy_task_budget_exceeded",
                type="taxonomy_task_budget_exceeded",
                non_retryable=True,
            )
        report_path = context.envelope_root / REPORT_NAME
        progress_path = context.envelope_root / PROGRESS_NAME
        dataset = manifest.get("dataset")
        cache_dir = cache_path(
            context.taxonomy_cache_root,
            str(dataset.get("name", "")) if isinstance(dataset, dict) else "",
            self._settings.taxonomy_primary_confidence_bar,
        )
        tally = ClassificationTally()
        try:
            try:
                report = await asyncio.to_thread(
                    read_report, report_path, task_total=len(tasks)
                )
            except FileNotFoundError:
                try:
                    resume = await asyncio.to_thread(read_progress, progress_path)
                except FileNotFoundError:
                    resume = None
                except TaxonomyClassificationRefused:
                    await asyncio.to_thread(remove_progress, progress_path)
                    resume = None

                def checkpoint(
                    start: int, partial_report: TaxonomyReport
                ) -> Awaitable[None]:
                    return asyncio.to_thread(
                        write_progress, progress_path, start, partial_report
                    )

                def reset_checkpoint() -> Awaitable[None]:
                    return asyncio.to_thread(remove_progress, progress_path)

                def checkpoint_results(
                    done: Sequence[TaskTaxonomyResult],
                ) -> Awaitable[None]:
                    return asyncio.to_thread(
                        write_progress_results,
                        cache_dir,
                        done,
                        self._settings.taxonomy_primary_confidence_bar,
                    )

                def load_results(
                    digests: Sequence[str],
                ) -> Awaitable[Sequence[TaskTaxonomyResult]]:
                    # Rows a run wrote under its own envelope before the durable cache.
                    return asyncio.to_thread(
                        lambda: (
                            *read_progress_results(cache_dir, digests),
                            *read_progress_results(progress_path, digests),
                        )
                    )

                if self._taxonomy_primary is not None:
                    assert self._taxonomy_fallback is not None
                    report = await build_report(
                        context.envelope_root,
                        manifest,
                        self._taxonomy_primary,
                        self._taxonomy_fallback,
                        resume=resume,
                        checkpoint=checkpoint,
                        reset_checkpoint=reset_checkpoint,
                        load_results=load_results,
                        checkpoint_results=checkpoint_results,
                        confidence_bar=self._settings.taxonomy_primary_confidence_bar,
                        tally=tally,
                    )
                else:
                    key = self._settings.taxonomy_openrouter_api_key
                    if key is None:
                        raise ApplicationError(
                            "taxonomy_classifier_not_configured: set "
                            "GE_API_TAXONOMY_OPENROUTER_API_KEY for the dataset worker",
                            type="taxonomy_classifier_not_configured",
                            non_retryable=True,
                        ) from None
                    async with httpx.AsyncClient() as client:
                        secret = key.get_secret_value()
                        if self._taxonomy_limiter is None:
                            self._taxonomy_limiter = InFlightLimiter(
                                self._settings.taxonomy_openrouter_max_in_flight
                            )
                        limiter = self._taxonomy_limiter
                        fallback = self._taxonomy_fallback_route(
                            client, secret, limiter
                        )
                        report = await build_report(
                            context.envelope_root,
                            manifest,
                            OpenRouterJevTaxonomyClassifier(
                                client,
                                api_key=secret,
                                limiter=limiter,
                                max_attempts=TAXONOMY_REQUEST_ATTEMPTS,
                            ),
                            fallback,
                            resume=resume,
                            checkpoint=checkpoint,
                            reset_checkpoint=reset_checkpoint,
                            load_results=load_results,
                            checkpoint_results=checkpoint_results,
                            confidence_bar=(
                                self._settings.taxonomy_primary_confidence_bar
                            ),
                            tally=tally,
                        )
                await asyncio.to_thread(write_report, report_path, report)
                activity.logger.info(
                    "taxonomy classified %d tasks and reused %d",
                    tally.fresh,
                    tally.reused,
                )
            require_report_matches_manifest(report, manifest)
            await asyncio.to_thread(remove_progress, progress_path)
        except FileExistsError:
            report = await asyncio.to_thread(
                read_report, report_path, task_total=len(tasks)
            )
            require_report_matches_manifest(report, manifest)
            await asyncio.to_thread(remove_progress, progress_path)
        except TaxonomyClassificationRetryable as exc:
            raise ApplicationError(
                str(exc),
                type=exc.code,
                non_retryable=False,
                next_retry_delay=(
                    None
                    if exc.retry_after_seconds is None
                    else timedelta(seconds=exc.retry_after_seconds)
                ),
            ) from exc
        except TaxonomyClassificationRefused as exc:
            raise ApplicationError(
                str(exc),
                type=exc.code,
                non_retryable=True,
            ) from exc
        result = ClassificationResult(
            report_digest=report.digest,
            task_total=len(report.tasks),
            unresolved_total=report.low_confidence_total,
        )
        await self._update(
            request.run_id,
            stage="classify",
            taxonomy_report_digest=result.report_digest,
            classification_total=result.task_total,
            classification_unresolved_total=result.unresolved_total,
        )
        return result

    async def _publish_once(self, context: _Context, run_id: str) -> PublishResult:
        expected_digest = context.run.manifest_digest
        if expected_digest is None:
            raise ApplicationError(
                "pipeline_manifest_missing",
                type="pipeline_manifest_missing",
                non_retryable=True,
            )
        admission_report = await self._load_admission_report(context, run_id)
        await self._require_retained_report(context, admission_report)
        taxonomy_report = None
        if getattr(context.run, "taxonomy_report_digest", None) is not None:
            try:
                taxonomy_report = await asyncio.to_thread(
                    read_report,
                    context.envelope_root / REPORT_NAME,
                    task_total=context.definition.task_count,
                )
                manifest_path = (
                    context.envelope_root / "harbor-dataset-manifest.v1.json"
                )
                manifest = json.loads(await asyncio.to_thread(manifest_path.read_bytes))
                if not isinstance(manifest, dict):
                    raise TaxonomyClassificationRefused("taxonomy_manifest_invalid")
                require_report_matches_manifest(taxonomy_report, manifest)
                if taxonomy_report.digest != context.run.taxonomy_report_digest:
                    raise TaxonomyClassificationRefused("taxonomy_report_invalid")
            except (
                TaxonomyClassificationRefused,
                OSError,
                UnicodeDecodeError,
                json.JSONDecodeError,
            ) as exc:
                code = (
                    exc.code
                    if isinstance(exc, TaxonomyClassificationRefused)
                    else "taxonomy_report_invalid"
                )
                raise ApplicationError(code, type=code, non_retryable=True) from exc
        async with session_scope(self._settings) as session:
            user = await session.get(User, context.run.requested_by)
            if (
                user is None
                or not Principal(user_id=user.user_id, role=user.role).is_admin
            ):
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
            taxonomy_report=(
                None if taxonomy_report is None else taxonomy_report.document
            ),
            taxonomy_report_digest=(
                None if taxonomy_report is None else taxonomy_report.digest
            ),
            allow_legacy_unclassified=taxonomy_report is None,
        )
        # Snapshot copies go next to the envelopes on the big disk, never the
        # quota'd tmpfs tempfile picks by default (apex-agents-v1.1, 2026-09-10:
        # 60 GB logical, EDQUOT, misreported as manifest_schema_invalid).
        snapshot_parent = getattr(
            self._settings, "dataset_import_snapshot_parent", None
        )
        if snapshot_parent is not None:
            await asyncio.to_thread(snapshot_parent.mkdir, parents=True, exist_ok=True)
        default_limits = ImportLimits.from_settings(self._settings)
        importer = HarborDatasetImporter(
            principal=principal,
            reader=LocalManifestReader(),
            publisher=publisher,
            limits=replace(
                default_limits,
                max_manifest_bytes=max(
                    default_limits.max_manifest_bytes,
                    context.definition.task_count * _CURATED_MANIFEST_BYTES_PER_TASK,
                ),
            ),
            snapshot_parent=snapshot_parent,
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
            raise _publication_failure(report)
        async with session_scope(self._settings) as session:
            attempts = await read_import_attempts(session, report.manifest_digest)
        dataset_id = attempts[-1].dataset_id if attempts else None
        if dataset_id is None:
            raise ApplicationError("publication_missing", type="publication_missing")
        publication_status = cast(Literal["accepted", "duplicate"], report.status)
        return PublishResult(status=publication_status, dataset_id=str(dataset_id))

    @activity.defn(name="dataset_publish")
    @_heartbeating
    async def publish(self, request: DatasetWorkflowInput) -> PublishResult:
        context = await self._context(request)
        await self._update(request.run_id, stage="publish")
        result = await self._publish_once(context, request.run_id)
        await self._update(
            request.run_id, publication_dataset_id=UUID(result.dataset_id)
        )
        return result

    @activity.defn(name="dataset_verify")
    @_heartbeating
    async def verify(self, request: DatasetWorkflowInput) -> None:
        context = await self._context(request)
        async with session_scope(self._settings) as session:
            publication = await session.scalar(
                sa.select(CanonicalDatasetPublication).where(
                    CanonicalDatasetPublication.manifest_digest
                    == context.run.manifest_digest
                )
            )
            if publication is None and context.run.publication_dataset_id is not None:
                # A licence-only update keeps the row's first manifest digest (134),
                # so the dataset id the publish stage recorded names the row.
                publication = await session.scalar(
                    sa.select(CanonicalDatasetPublication).where(
                        CanonicalDatasetPublication.dataset_id
                        == context.run.publication_dataset_id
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
    @_heartbeating
    async def replay(self, request: DatasetWorkflowInput) -> None:
        context = await self._context(request)
        replay = await self._publish_once(context, request.run_id)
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
    @_heartbeating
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
    @_heartbeating
    async def mark_failed(self, request: DatasetFailureInput) -> None:
        await self._update(
            request.run_id,
            status="failed",
            error_code=request.error_code,
            error_detail=request.error_detail,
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

    @activity.defn(name="dataset_catalog_sync")
    async def catalog_sync(self) -> CatalogSyncResult:
        try:
            snapshot = await asyncio.to_thread(
                load_catalog_snapshot,
                self._settings.dataset_catalog_root,
                ImportLimits.from_settings(self._settings),
            )
        except CatalogCheckoutRefused as exc:
            raise ApplicationError(
                str(exc),
                exc.code,
                exc.detail,
                type=CATALOG_CHECKOUT_REFUSED,
                non_retryable=True,
            ) from exc
        async with session_scope(self._settings) as session:
            report = await replace_catalog_snapshot(session, snapshot)
        return CatalogSyncResult(report.active, report.blocked, snapshot.catalog_digest)

    def all(self) -> list[Callable[..., object]]:
        return [
            self.catalog_sync,
            self.prepare,
            self.convert,
            self.curate,
            self.classify,
            self.publish,
            self.verify,
            self.replay,
            self.cleanup,
            self.mark_failed,
            self.mark_cancelled,
        ]


__all__ = ["DatasetActivities"]
