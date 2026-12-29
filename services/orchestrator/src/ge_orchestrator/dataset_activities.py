"""Beast-side activities for the canonical curate/publish/verify pipeline."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import hashlib
import json
import os
import shutil
import signal
import stat
import tomllib
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from pathlib import Path, PurePosixPath
from typing import Literal, cast
from uuid import UUID, uuid4

import httpx
import sqlalchemy as sa
from temporalio import activity
from temporalio.exceptions import ApplicationError

from ge_api.activity_heartbeat import heartbeating
from ge_api.db.session import session_scope
from ge_api.db.tables import (
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    Dataset,
    DatasetPipelineDefinition,
    DatasetPipelineRun,
    User,
)
from ge_api.db.tables.dataset_pipelines import run_write_rule
from ge_api.services.controlled_taxonomy_rollout import (
    TaxonomyRouteNotConfigured,
    taxonomy_openrouter_route,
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
from ge_api.services.dataset_pipelines import (
    PipelineBlocked,
    PipelineRunNotFound,
    replace_catalog_snapshot,
    resume_run,
)
from ge_api.services.dataset_source_metadata import (
    SourcePublishedAtKind,
    resolve_source_metadata,
    source_upstream_url,
)
from ge_api.services.dataset_transfers import DeferredUploads
from ge_api.services.dataset_upload_inventory import RETRY_DELAY, InventoryUnavailable
from ge_api.services.harbor_dataset_curate import (
    CuratedEnvelope,
    CurationRefused,
    curate_dataset,
)
from ge_api.services.harbor_dataset_import import (
    MANIFEST_NAME,
    HarborDatasetImporter,
    ImportLimits,
    ImportReport,
    LocalManifestReader,
    ManifestLocation,
)
from ge_api.services.harbor_dataset_publish import (
    PostgresDatasetPublisher,
    read_run_publication_id,
)
from ge_api.services.mcp_catalog import sync_catalog
from ge_api.services.owner_key_spend import (
    OWNER_KEYS_SPEND_REFUSAL,
    may_spend_owner_keys,
)
from ge_api.services.temporal_control import TemporalDatasetWorkflowClient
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
from ge_core.ports.storage import InventoryStorage
from ge_core.ports.taxonomy_classifier import TaxonomyClassifier
from ge_core.publish_progress import end_pass, label_run, record_run, start_pass
from ge_core.runner_contract import repo_root
from ge_core.task_taxonomy import parse_subscription_routes
from ge_core.taxonomy_report import TaskTaxonomyResult

from .dataset_predecessor import PredecessorCheckingPublisher
from .dataset_workflow import (
    CLI_RUN_FOLLOWUP_SUBPROCESS_TIMEOUT,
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
    report_evidence_is_current,
    require_report_matches_manifest,
    write_progress,
    write_progress_results,
    write_report,
)

# Matches scripts/cli-run-followup.sh and ge-cli-run-followup.service.
_DEFAULT_CLI_RUN_FOLLOWUP_REPORT_DIR = Path(
    "/mnt/HDD14TB/datasets/reports/cli-run-followup"
)


def _followup_report_path(run_id: str) -> Path:
    """Build a unique per-attempt report path under the follow-up report dir."""
    report_dir = Path(
        os.environ.get("GE_CLI_RUN_FOLLOWUP_REPORT_DIR")
        or _DEFAULT_CLI_RUN_FOLLOWUP_REPORT_DIR
    )
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    safe_run_id = (
        "".join(ch if ch.isalnum() or ch in {"-", "_"} else "_" for ch in run_id)
        or "run"
    )
    return report_dir / f"{stamp}-{safe_run_id}-{uuid4().hex}.json"


def _followup_report_detail(report_path: Path) -> str:
    """Describe whether the follow-up script wrote its expected report."""
    try:
        exists = report_path.is_file()
    except OSError as exc:
        return f"report path {report_path} unavailable: {exc}"
    if exists:
        return f"report: {report_path}"
    return f"no report written at {report_path}"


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


def _approved_source_published_provenance(
    admission_report: AdmissionReport,
    run: object,
) -> tuple[str | None, SourcePublishedAtKind | None]:
    """Return `(source, kind)` matching `_approved_source_published_at`."""
    metadata = admission_report.product_metadata
    if metadata is not None and metadata.source_publication_date is not None:
        return (None, "manual_verified")
    if getattr(run, "source_published_at", None) is None:
        return (None, None)
    return (
        getattr(run, "source_published_at_source", None),
        getattr(run, "source_published_at_kind", None),
    )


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


def _prepare_attempt_root(attempt_root: Path) -> None:
    if not (attempt_root.exists() or attempt_root.is_symlink()):
        return
    if attempt_root.is_symlink() or not attempt_root.is_dir():
        raise CurationRefused(
            "incomplete_envelope_requires_operator", attempt_root.name
        )
    shutil.rmtree(attempt_root)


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
    definition = context.definition
    name = definition.catalog_dataset_id
    start_pass("dataset_curate", name, tasks=definition.task_count)
    source_published_at = _approved_source_published_at(
        admission_report, context.run.source_published_at
    )
    source_published_at_source, source_published_at_kind = (
        _approved_source_published_provenance(admission_report, context.run)
    )
    envelope = curate_dataset(
        context.source_root,
        attempt_root,
        limits=limits,
        source_tasks_path=context.source_tasks_path,
        source_upstream=source_upstream_url(context.definition.source_id),
        source_published_at=source_published_at,
        source_published_at_source=source_published_at_source,
        source_published_at_kind=source_published_at_kind,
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
    end_pass()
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
    attempt: int = 1,
) -> str:
    """Recurate in the attempt's own staging to learn the digest a landed manifest
    must have."""
    attempt_root = context.envelope_root.with_name(
        f".{context.envelope_root.name}.revalidating.{attempt}"
    )
    _prepare_attempt_root(attempt_root)
    try:
        return _curate_candidate(
            context, admission_report, attempt_root, limits
        ).manifest_digest
    finally:
        end_pass("stopped")  # a no-op unless the curate pass failed
        if (
            not attempt_root.is_symlink()
            and attempt_root.exists()
            and attempt_root.is_dir()
        ):
            shutil.rmtree(attempt_root)


class _EnvelopeLanded(Exception):
    """Another attempt of this run renamed its envelope into place first."""


def _envelope_state(final_root: Path) -> Literal["landed", "partial", "absent"]:
    """Read the root before its manifest, so a rename landing between the two reads
    shows as landed and never as a partial root."""
    present = final_root.exists()
    if (final_root / MANIFEST_NAME).is_file():
        return "landed"
    return "partial" if present else "absent"


def _refuse_unless_landed(final_root: Path) -> None:
    """Raise the outcome for a final path some other writer filled."""
    if _envelope_state(final_root) == "landed":
        raise _EnvelopeLanded(final_root.name)
    raise CurationRefused("incomplete_envelope_requires_operator", final_root.name)


def _sweep_earlier_attempts(final_root: Path, attempt: int) -> None:
    """Remove earlier attempts' staging, numbered or unnumbered from older workers, once
    the envelope has landed; a zombie writing there fails and cannot replace it."""
    kinds = ("curating", "revalidating")
    names = [f".{final_root.name}.{kind}" for kind in kinds]
    names += [f".{final_root.name}.{k}.{n}" for n in range(1, attempt) for k in kinds]
    for name in names:
        path = final_root.with_name(name)
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path, ignore_errors=True)


def _curate_atomically(
    context: _Context,
    admission_report: AdmissionReport,
    limits: ImportLimits | None = None,
    attempt: int = 1,
) -> CuratedEnvelope:
    """Build in the attempt's own staging, so a timed-out attempt still writing never
    shares a directory with its retry; the atomic rename picks one envelope."""
    final_root = context.envelope_root
    attempt_root = final_root.with_name(f".{final_root.name}.curating.{attempt}")
    _prepare_attempt_root(attempt_root)
    try:
        envelope = _curate_candidate(context, admission_report, attempt_root, limits)
        report_path = attempt_root / "admission-report.v1.json"
        _write_admission_report(report_path, admission_report.report_bytes)
        if _envelope_state(final_root) != "absent":
            _refuse_unless_landed(final_root)
        try:
            os.rename(attempt_root, final_root)
        except OSError:
            if _envelope_state(final_root) != "absent":
                _refuse_unless_landed(final_root)
            raise
    except BaseException:
        end_pass("stopped")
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


def _pulsed[**P, R](
    body: Callable[P, Awaitable[R]],
) -> Callable[P, Awaitable[R]]:
    """Run a long stage inside the shared heartbeat, so a dead worker's attempt is
    retried on the workflow's heartbeat timeout instead of its start-to-close."""

    @functools.wraps(body)
    async def pulsed(*args: P.args, **kwargs: P.kwargs) -> R:
        """Run the stage body with the pulse beating."""
        async with heartbeating():
            return await body(*args, **kwargs)

    return pulsed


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
        self,
        client: httpx.AsyncClient,
        secret: str,
        limiter: InFlightLimiter,
        gateway_url: str | None = None,
    ) -> TaxonomyClassifier | None:
        """`none` keeps Jev's own answer; subscription builds no OpenRouter fallback."""
        settings = self._settings
        if settings.taxonomy_fallback_transport == "none":
            return None
        if settings.taxonomy_fallback_transport == "openrouter":
            return OpenRouterStructuredTaxonomyClassifier(
                client,
                api_key=secret,
                gateway_url=gateway_url,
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
        label_run(request.run_id)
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
            # Classification spends the owner's taxonomy key (owner_key_spend.py).
            if not may_spend_owner_keys(
                Principal(user_id=requester.user_id, role=requester.role),
                get_settings(),
            ):
                raise ApplicationError(
                    OWNER_KEYS_SPEND_REFUSAL,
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
                self._settings.dataset_envelope_root,
                PurePosixPath(
                    str(getattr(run, "envelope_run_id", None) or request.run_id)
                ),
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
        """Write the run's projection under `run_write_rule`; a refused terminal write
        is a no-op, and any other refused write fails non-retryably with its reason."""
        if preserve_cancel_requested and "status" in values:
            desired_status = values["status"]
            values["status"] = sa.case(
                (
                    DatasetPipelineRun.status == "cancel_requested",
                    DatasetPipelineRun.status,
                ),
                else_=desired_status,
            )
        this_run = DatasetPipelineRun.run_id == UUID(run_id)
        statement = sa.update(DatasetPipelineRun).where(this_run)
        rule = run_write_rule(values)
        if rule is not None:
            statement = statement.where(rule)
        async with session_scope(self._settings) as session:
            result = await session.execute(statement.values(**values))
            if getattr(result, "rowcount", None) != 1:
                finished = None
                if rule is not None:
                    finished = await session.scalar(
                        sa.select(DatasetPipelineRun.finished_at.is_not(None)).where(
                            this_run
                        )
                    )
                if finished and "finished_at" in values:
                    # The run's first terminal write already landed, maybe this one's.
                    return
                code = {
                    None: "pipeline_run_missing",
                    True: "pipeline_run_finished",
                    False: "pipeline_run_stage_passed",
                }[finished]
                raise ApplicationError(code, type=code, non_retryable=True)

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

    @activity.defn(name="dataset_stop_before_prepare")
    async def stop_before_prepare(self, request: DatasetWorkflowInput) -> bool:
        """Whether the run must not begin: its row holds a cancel or is finished, read
        before its first stage runs."""
        async with session_scope(self._settings) as session:
            row = (
                await session.execute(
                    sa.select(
                        DatasetPipelineRun.status, DatasetPipelineRun.finished_at
                    ).where(DatasetPipelineRun.run_id == UUID(request.run_id))
                )
            ).one_or_none()
        return row is not None and (
            row.status == "cancel_requested" or row.finished_at is not None
        )

    @activity.defn(name="dataset_prepare")
    @_pulsed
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
        published_at: datetime | None
        if source_metadata.published_at is not None:
            published_at = source_metadata.published_at
            published_at_source = getattr(source_metadata, "published_at_source", None)
            published_at_kind = getattr(source_metadata, "published_at_kind", None)
        else:
            published_at = context.run.source_published_at
            published_at_source = getattr(
                context.run, "source_published_at_source", None
            )
            published_at_kind = getattr(context.run, "source_published_at_kind", None)
        await self._update(
            request.run_id,
            preserve_cancel_requested=True,
            status="running",
            stage="prepare",
            started_at=datetime.now(UTC),
            source_published_at=published_at,
            source_published_at_source=published_at_source,
            source_published_at_kind=published_at_kind,
        )
        return total

    @activity.defn(name="dataset_convert")
    async def convert(self, request: DatasetWorkflowInput) -> int:
        context = await self._context(request)
        await self._update(request.run_id, stage="convert")
        return context.definition.task_count

    async def _adopt_landed(
        self,
        request: DatasetWorkflowInput,
        context: _Context,
        admission_report: AdmissionReport,
        attempt: int,
    ) -> CurationResult:
        """Accept an envelope already in place once its manifest matches the digest a
        fresh curation of the pinned source yields."""
        manifest_path = context.envelope_root / MANIFEST_NAME
        await self._require_retained_report(context, admission_report)
        try:
            expected_digest = await asyncio.to_thread(
                _expected_manifest_digest,
                context,
                admission_report,
                ImportLimits.from_settings(self._settings),
                attempt,
            )
        except CurationRefused as exc:
            raise ApplicationError(exc.code, type=exc.code, non_retryable=True) from exc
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
        await asyncio.to_thread(_sweep_earlier_attempts, context.envelope_root, attempt)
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

    @activity.defn(name="dataset_curate")
    @_pulsed
    async def curate(self, request: DatasetWorkflowInput) -> CurationResult:
        context = await self._context(request)
        attempt = activity.info().attempt if activity.in_activity() else 1
        admission_report = await self._load_admission_report(context, request.run_id)
        # Off the loop: a stat on the envelope disk can stall while the pulse must beat.
        state = await asyncio.to_thread(_envelope_state, context.envelope_root)
        if state == "landed":
            return await self._adopt_landed(request, context, admission_report, attempt)
        if state == "partial":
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
                attempt,
            )
        except _EnvelopeLanded:
            # Validated here, not on a retry: this may be the last attempt.
            return await self._adopt_landed(request, context, admission_report, attempt)
        except CurationRefused as exc:
            raise ApplicationError(exc.code, type=exc.code, non_retryable=True) from exc
        await asyncio.to_thread(_sweep_earlier_attempts, context.envelope_root, attempt)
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
    @_pulsed
    async def classify(self, request: DatasetWorkflowInput) -> ClassificationResult:
        context = await self._context(request)
        manifest_path = context.envelope_root / MANIFEST_NAME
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
                # A report from before an evidence change would fail the publish check.
                if not await asyncio.to_thread(
                    report_evidence_is_current, context.envelope_root, manifest, report
                ):
                    await asyncio.to_thread(report_path.unlink)
                    raise FileNotFoundError(report_path)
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
                    try:
                        secret, gateway_url = taxonomy_openrouter_route(self._settings)
                    except TaxonomyRouteNotConfigured as exc:
                        raise ApplicationError(
                            f"taxonomy_classifier_not_configured: set {exc} "
                            "for the dataset worker",
                            type="taxonomy_classifier_not_configured",
                            non_retryable=True,
                        ) from None
                    async with httpx.AsyncClient() as client:
                        if self._taxonomy_limiter is None:
                            self._taxonomy_limiter = InFlightLimiter(
                                self._settings.taxonomy_openrouter_max_in_flight
                            )
                        limiter = self._taxonomy_limiter
                        fallback = self._taxonomy_fallback_route(
                            client, secret, limiter, gateway_url
                        )
                        report = await build_report(
                            context.envelope_root,
                            manifest,
                            OpenRouterJevTaxonomyClassifier(
                                client,
                                api_key=secret,
                                gateway_url=gateway_url,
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
            if not await asyncio.to_thread(
                report_evidence_is_current, context.envelope_root, manifest, report
            ):
                # The retry's first read deletes this report and classifies again.
                raise ApplicationError(
                    "taxonomy_report_stale",
                    type="taxonomy_report_stale",
                    non_retryable=False,
                ) from None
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

    async def _publish_once(
        self, context: _Context, run_id: str, *, replay: bool = False
    ) -> PublishResult:
        """Import the curated envelope and read the accepted publication receipt."""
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
                manifest_path = context.envelope_root / MANIFEST_NAME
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
            if not replay and context.run.publication_dataset_id is not None:
                linked = await read_run_publication_id(
                    session, UUID(run_id), expected_digest
                )
                if linked != context.run.publication_dataset_id:
                    raise ApplicationError(
                        "publication_link_mismatch",
                        type="publication_link_mismatch",
                        non_retryable=True,
                    )
                return PublishResult(status="duplicate", dataset_id=str(linked))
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
            run_id=UUID(run_id),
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
        predecessor = PredecessorCheckingPublisher(
            publisher=publisher,
            sessions=lambda: session_scope(self._settings),
            storage=storage,
            limits=default_limits,
            run=context.run,
            replay=replay,
        )
        use_predecessor = getattr(self._settings, "dataset_reuse_predecessor", False)
        importer = HarborDatasetImporter(
            principal=principal,
            reader=LocalManifestReader(),
            publisher=predecessor,
            limits=default_limits.for_curated_dataset(context.definition.task_count),
            snapshot_parent=snapshot_parent,
            prepare_reuse=(
                functools.partial(
                    predecessor.prepare_reuse,
                    taxonomy_required=taxonomy_report is not None,
                    use_predecessor=use_predecessor,
                )
                if use_predecessor
                or (not replay and isinstance(storage, InventoryStorage))
                else None
            ),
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
            dataset_id = await read_run_publication_id(
                session, UUID(run_id), expected_digest
            )
        if dataset_id is None:
            raise ApplicationError("publication_missing", type="publication_missing")
        publication_status = cast(Literal["accepted", "duplicate"], report.status)
        return PublishResult(status=publication_status, dataset_id=str(dataset_id))

    @activity.defn(name="dataset_publish")
    @_pulsed
    async def publish(self, request: DatasetWorkflowInput) -> PublishResult:
        context = await self._context(request)
        if request.resume is not None:
            if (
                context.run.resume_of is None
                or context.run.manifest_digest != request.resume["manifest_digest"]
                or context.run.task_total != request.resume["task_total"]
            ):
                raise ApplicationError("resume_identity_mismatch", non_retryable=True)
            await self._update(
                request.run_id,
                stage="publish",
                status="running",
                preserve_cancel_requested=True,
                started_at=context.run.started_at or datetime.now(UTC),
            )
        else:
            await self._update(request.run_id, stage="publish")
        with record_run(request.run_id) as elapsed:
            try:
                result = await self._publish_once(context, request.run_id)
            except (DeferredUploads, InventoryUnavailable) as exc:
                raise ApplicationError(
                    str(exc),
                    type="dataset_upload_deferred",
                    next_retry_delay=RETRY_DELAY,
                ) from exc
        if (upload_seconds := elapsed.get("object_upload")) is not None:
            await self._update(request.run_id, upload_seconds=upload_seconds)
        return result

    @activity.defn(name="dataset_verify")
    async def verify(self, request: DatasetWorkflowInput) -> None:
        context = await self._context(request)
        async with session_scope(self._settings) as session:
            # A license update keeps the publication's original digest. Old runs
            # without a committed link still verify by their original manifest.
            dataset_id = context.run.publication_dataset_id
            publication = await session.scalar(
                sa.select(CanonicalDatasetPublication).where(
                    CanonicalDatasetPublication.dataset_id == dataset_id
                    if dataset_id is not None
                    else CanonicalDatasetPublication.manifest_digest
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
    @_pulsed
    async def replay(self, request: DatasetWorkflowInput) -> None:
        context = await self._context(request)
        replay = await self._publish_once(context, request.run_id, replay=True)
        if replay.status != "duplicate" or replay.dataset_id != str(
            context.run.publication_dataset_id
        ):
            raise ApplicationError(
                "publication_replay_mismatch",
                type="publication_replay_mismatch",
                non_retryable=True,
            )
        await self._update(request.run_id, stage="replay", replay_verified=True)

    @activity.defn(name="dataset_cli_run_followup")
    @_pulsed
    async def cli_run_followup(self, run_id: str) -> None:
        """Run the retained-run import the publication just made possible."""
        root = repo_root(Path(__file__))
        if root is None:
            raise ApplicationError("checkout root not found", non_retryable=True)
        script = root / "scripts" / "cli-run-followup.sh"
        report_path = _followup_report_path(run_id)
        env = {**os.environ, "GE_CLI_RUN_FOLLOWUP_REPORT_PATH": str(report_path)}
        try:
            process = await asyncio.create_subprocess_exec(
                str(script),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                env=env,
                start_new_session=True,
            )
        except OSError as exc:
            raise ApplicationError(
                f"cli run follow-up could not start for {run_id}: {exc}",
                non_retryable=True,
            ) from exc
        try:
            async with asyncio.timeout(
                CLI_RUN_FOLLOWUP_SUBPROCESS_TIMEOUT.total_seconds()
            ):
                await process.wait()
        except TimeoutError as exc:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            await process.wait()
            detail = await asyncio.to_thread(_followup_report_detail, report_path)
            raise ApplicationError(
                f"cli run follow-up for {run_id} timed out after "
                f"{CLI_RUN_FOLLOWUP_SUBPROCESS_TIMEOUT}; {detail}",
                non_retryable=True,
            ) from exc
        except BaseException:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            await process.wait()
            raise
        if process.returncode:
            detail = await asyncio.to_thread(_followup_report_detail, report_path)
            raise ApplicationError(
                f"cli run follow-up for {run_id} exited {process.returncode}; {detail}",
                non_retryable=True,
            )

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
        retry_at = None
        if request.retry_at is not None:
            retry_at = sa.case(
                (
                    DatasetPipelineRun.status != "cancel_requested",
                    datetime.fromtimestamp(request.retry_at, UTC),
                ),
            )
        await self._update(
            request.run_id,
            status="failed",
            error_code=request.error_code,
            error_detail=request.error_detail,
            finished_at=datetime.now(UTC),
            retry_at=retry_at,
        )

    @activity.defn(name="dataset_resume_upload")
    async def resume_upload(self, run_id: str) -> None:
        """Recheck the durable request after the timer fires or a reply is lost."""
        client = TemporalDatasetWorkflowClient(get_settings().temporal)
        async with session_scope(self._settings) as session:
            try:
                await resume_run(
                    session, client, run_id=UUID(run_id), requested_by=None
                )
            except (PipelineBlocked, PipelineRunNotFound):
                await session.execute(
                    sa.update(DatasetPipelineRun)
                    .where(
                        DatasetPipelineRun.run_id == UUID(run_id),
                        DatasetPipelineRun.retry_at.is_not(None),
                    )
                    .values(retry_at=None)
                )

    @activity.defn(name="dataset_mark_cancelled")
    async def mark_cancelled(self, request: DatasetCancellationInput) -> None:
        """Finish the run cancelled and clear a dispatch failure the cancel overtook."""
        # Ticket 124 owns envelope reclamation. Cancellation retains evidence
        # and only finalizes the durable run projection.
        await self._update(
            request.run_id,
            stage="complete",
            status="cancelled",
            finished_at=datetime.now(UTC),
            error_code=None,
            error_detail=None,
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

    @activity.defn(name="mcp_catalog_sync")
    async def mcp_catalog_sync(self) -> dict:
        """Run M1's one catalogue sync loop on this worker's configured root."""
        root = get_api_settings().mcp_catalog_index_root
        if root is None:
            raise ApplicationError(
                "GE_API_MCP_CATALOG_INDEX_ROOT is unset",
                non_retryable=True,
            )
        core = get_settings()
        tally = await sync_catalog(
            root,
            storage=build_object_storage(core),
            platform_key_prefix=core.identity.api_key_prefix,
        )
        if tally.failed:
            failed = "; ".join(f"{slug}: {reason}" for slug, reason in tally.failed)
            count = len(tally.failed)
            raise ApplicationError(
                f"MCP catalogue sync failed for {count} server(s): {failed}",
                non_retryable=True,
            )
        return {
            "stored": tally.stored,
            "unchanged": tally.unchanged,
            "refused": [list(item) for item in tally.refused],
            "failed": [list(item) for item in tally.failed],
        }

    def all(self) -> list[Callable[..., object]]:
        return [
            self.catalog_sync,
            self.mcp_catalog_sync,
            self.stop_before_prepare,
            self.prepare,
            self.convert,
            self.curate,
            self.classify,
            self.publish,
            self.verify,
            self.replay,
            self.cli_run_followup,
            self.cleanup,
            self.mark_failed,
            self.resume_upload,
            self.mark_cancelled,
        ]


__all__ = ["DatasetActivities"]
