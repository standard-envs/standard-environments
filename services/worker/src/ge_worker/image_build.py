"""Durable execution of content-addressed app-selection image builds."""

from __future__ import annotations

import json
import logging
import os
import stat
from collections.abc import Awaitable, Callable
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    ImageBuildSpec,
    ImageBuildSpecMcp,
    JobSubmission,
    RegistryComponent,
)
from ge_api.services import image_compose
from ge_api.services.image_compose import ComposeCancelled, record_composition
from ge_api.services.image_spec import SPEC_SCHEMA, BuildSpec, resolve_catalog_component
from ge_api.services.worker_wakes import WorkerWakesUnavailable
from ge_cli_core.scrubber import scrub as shape_scrub
from ge_core.live.native_tail import MAX_SOURCE_BYTES
from ge_core.live.watcher import TrialWatcher
from ge_core.live_trajectory import LiveStreamState, read_meta, read_steps
from ge_core.models.catalog import (
    ComponentKind,
    ImageBuildStatus,
    McpSourceKind,
    SecurityReviewState,
)
from ge_core.ports.runner import RunStatus
from ge_worker import store

IMAGE_BUILD_KIND = "image_build"
_STREAM_NAME = "image-build"
_MAX_TERMINAL_RECOVERIES = 100
logger = logging.getLogger(__name__)


class ImageBuildJobError(RuntimeError):
    """An image-build queue row cannot safely be executed."""


class _ImageBuildProgressStream:
    """Feed build bytes into the platform's durable raw-tail stream."""

    def __init__(
        self, *, job: JobSubmission, output_dir: Path, watcher: TrialWatcher
    ) -> None:
        self._job = job
        self._output_dir = output_dir
        self._trial_dir = output_dir / _STREAM_NAME
        self._watcher = watcher
        self._transcript = self._trial_dir / "agent" / f"{_STREAM_NAME}.txt"

    def start(self) -> None:
        self._output_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        _require_owned_directory(self._output_dir)
        self._trial_dir.mkdir(exist_ok=True, mode=0o700)
        _require_owned_directory(self._trial_dir)
        self._transcript.parent.mkdir(exist_ok=True, mode=0o700)
        _require_owned_directory(self._transcript.parent)
        config = self._trial_dir / "config.json"
        if not config.exists():
            payload = json.dumps(
                {"agent": {"name": _STREAM_NAME, "model_name": None}}
            ).encode()
            descriptor = os.open(
                config,
                os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
                0o600,
            )
            try:
                _write_all(descriptor, payload)
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        _require_owned_file(config)
        if not self._transcript.exists():
            descriptor = os.open(
                self._transcript,
                os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
                0o600,
            )
            os.close(descriptor)
        _require_owned_file(self._transcript)
        self._job.output_dir = str(self._output_dir)
        self._watcher.watch_job(
            self._output_dir, job_id=self._job.job_id, scrub=shape_scrub
        )

    def publish(self, chunk: bytes) -> None:
        if not chunk:
            return
        descriptor = os.open(
            self._transcript,
            os.O_APPEND | os.O_WRONLY | os.O_NOFOLLOW,
        )
        try:
            info = os.fstat(descriptor)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid()
                or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) & 0o077
            ):
                raise OSError("unsafe image-build progress transcript")
            remaining = max(0, MAX_SOURCE_BYTES - info.st_size)
            _write_all(descriptor, chunk[:remaining])
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        self._watcher.watch_job(
            self._output_dir, job_id=self._job.job_id, scrub=shape_scrub
        )

    def finish(self, state: LiveStreamState) -> None:
        self._watcher.reconcile_job(
            self._output_dir,
            job_id=self._job.job_id,
            trial_ids={},
            state=state,
            scrub=shape_scrub,
            prepare_terminal=self._write_authoritative,
        )

    def _write_authoritative(self, trial_dir: Path) -> None:
        steps = read_steps(trial_dir)
        trajectory = {
            "schema_version": "ATIF-v1.7",
            "session_id": str(self._job.job_id),
            "agent": {
                "name": _STREAM_NAME,
                "version": "platform",
                "model_name": None,
                "extra": {},
            },
            "steps": steps,
            "final_metrics": {
                "total_steps": len(steps),
                "extra": {"job_kind": IMAGE_BUILD_KIND},
            },
        }
        _write_owned_file(
            trial_dir / "agent" / "trajectory.json",
            json.dumps(trajectory, ensure_ascii=False, separators=(",", ":")).encode(),
        )


def finish_image_build_progress(
    job: JobSubmission,
    *,
    watcher: TrialWatcher,
    state: LiveStreamState,
) -> bool:
    if job.output_dir is None:
        return False
    try:
        _ImageBuildProgressStream(
            job=job,
            output_dir=Path(job.output_dir),
            watcher=watcher,
        ).finish(state)
        meta = read_meta(Path(job.output_dir) / _STREAM_NAME)
        return meta is not None and meta.state is state
    except Exception:  # noqa: BLE001 -- telemetry cannot sink a durable result
        logger.warning("image-build terminal publication failed safely")
        return False


async def recover_terminal_image_build_progress(
    session: AsyncSession,
    *,
    watcher: TrialWatcher,
    retry_in_seconds: int,
    deployment: str | None = None,
) -> int:
    now = datetime.now(UTC)
    # The build's output tree is on the disk of the stack that ran it.
    scope = [] if deployment is None else [JobSubmission.deployment == deployment]
    jobs = list(
        await session.scalars(
            sa.select(JobSubmission)
            .where(
                JobSubmission.kind == IMAGE_BUILD_KIND,
                JobSubmission.status.in_(
                    [RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED]
                ),
                JobSubmission.output_dir.is_not(None),
                JobSubmission.image_build_progress_terminalized_at.is_(None),
                JobSubmission.available_at <= now,
                *scope,
            )
            .order_by(
                JobSubmission.available_at.asc(),
                JobSubmission.finished_at.asc().nulls_first(),
                JobSubmission.job_id,
            )
            .limit(_MAX_TERMINAL_RECOVERIES)
            .with_for_update(key_share=True, skip_locked=True)
        )
    )
    recovered = 0
    states = {
        RunStatus.SUCCEEDED: LiveStreamState.COMPLETE,
        RunStatus.FAILED: LiveStreamState.FAILED,
        RunStatus.CANCELLED: LiveStreamState.CANCELLED,
    }
    for job in jobs:
        if job.output_dir is None:
            continue
        target = states[job.status]
        trial_dir = Path(job.output_dir) / _STREAM_NAME
        current = read_meta(trial_dir)
        sealed = current is not None and current.state is target
        if not sealed:
            sealed = finish_image_build_progress(job, watcher=watcher, state=target)
        if sealed:
            job.image_build_progress_terminalized_at = now
            recovered += 1
        else:
            job.available_at = now + timedelta(seconds=max(1, retry_in_seconds))
    await session.flush()
    return recovered


def _require_owned_directory(path: Path) -> None:
    info = path.stat(follow_symlinks=False)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
        raise OSError("unsafe image-build progress directory")
    os.chmod(path, 0o700, follow_symlinks=False)


def _require_owned_file(path: Path) -> None:
    info = path.stat(follow_symlinks=False)
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.geteuid()
        or info.st_nlink != 1
        or stat.S_IMODE(info.st_mode) & 0o077
    ):
        raise OSError("unsafe image-build progress file")


def _write_all(descriptor: int, payload: bytes) -> None:
    view = memoryview(payload)
    while view:
        written = os.write(descriptor, view)
        if written == 0:
            raise OSError("short image-build progress write")
        view = view[written:]


def _write_owned_file(path: Path, payload: bytes) -> None:
    descriptor = os.open(
        path,
        os.O_CREAT | os.O_TRUNC | os.O_WRONLY | os.O_NOFOLLOW,
        0o600,
    )
    try:
        info = os.fstat(descriptor)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_nlink != 1
            or stat.S_IMODE(info.st_mode) & 0o077
        ):
            raise OSError("unsafe image-build progress file")
        _write_all(descriptor, payload)
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _spec_id(job: JobSubmission) -> UUID:
    try:
        return UUID(str(job.harbor_job_config["image_build_spec_id"]))
    except (KeyError, TypeError, ValueError) as exc:
        raise ImageBuildJobError(
            "image_build job has an invalid persisted spec reference"
        ) from exc


async def _load_referenced_spec_row(
    session: AsyncSession, job: JobSubmission
) -> ImageBuildSpec:
    row = await session.get(ImageBuildSpec, _spec_id(job))
    if row is None:
        raise ImageBuildJobError("image_build job references a missing persisted spec")
    return row


async def _load_spec_row(session: AsyncSession, job: JobSubmission) -> ImageBuildSpec:
    row = await _load_referenced_spec_row(session, job)
    try:
        queued_digest = str(job.harbor_job_config["spec_digest"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ImageBuildJobError(
            "image_build job has an invalid persisted spec reference"
        ) from exc
    if row.spec_digest != queued_digest:
        raise ImageBuildJobError("image_build job does not match its persisted spec")
    return row


async def _resolve_spec(
    session: AsyncSession, row: ImageBuildSpec, *, catalog_root: Path
) -> BuildSpec:
    if row.schema_version != SPEC_SCHEMA:
        raise ImageBuildJobError(
            f"image_build spec uses unsupported schema {row.schema_version!r}"
        )
    if row.base_digest is None:
        raise ImageBuildJobError("image_build spec has no resolved base digest")

    selections = list(
        await session.scalars(
            sa.select(ImageBuildSpecMcp)
            .where(ImageBuildSpecMcp.spec_id == row.spec_id)
            .order_by(ImageBuildSpecMcp.position)
        )
    )
    resolved = []
    for selection in selections:
        if selection.source_kind is not McpSourceKind.CATALOG:
            raise ImageBuildJobError(
                "app-selection image_build jobs require reviewed catalog components"
            )
        if selection.source_path is None or selection.content_digest is None:
            raise ImageBuildJobError(f"component {selection.name!r} has no content pin")

        reviewed = await session.scalar(
            sa.select(RegistryComponent.component_id).where(
                RegistryComponent.kind == ComponentKind.CATALOG_APP,
                RegistryComponent.name == selection.name,
                RegistryComponent.version == selection.version,
                RegistryComponent.digest == selection.content_digest,
                RegistryComponent.review_state == SecurityReviewState.APPROVED,
                RegistryComponent.superseded_by_component_id.is_(None),
            )
        )
        if reviewed is None:
            raise ImageBuildJobError(
                f"component {selection.name!r} is no longer an approved "
                "current catalog component"
            )

        component = resolve_catalog_component(
            selection.name,
            catalog_root=catalog_root,
            version=selection.version,
        )
        if component.source.content_digest != selection.content_digest:
            raise ImageBuildJobError(
                f"component {selection.name!r} no longer matches its "
                "reviewed content digest"
            )
        resolved.append(component)

    spec = BuildSpec(
        base_reference=row.base_reference,
        base_digest=row.base_digest,
        mcps=tuple(resolved),
        system_packages=tuple(row.system_packages),
    )
    if spec.digest != row.spec_digest or spec.tag != row.tag:
        raise ImageBuildJobError(
            "persisted image_build spec does not match its content address"
        )
    return spec


async def fail_exhausted_image_build(
    session: AsyncSession, job: JobSubmission, *, error: str
) -> None:
    """Keep a terminally expired queue row and its build spec in one state."""
    if job.kind != IMAGE_BUILD_KIND or job.attempts < job.max_attempts:
        return
    await _fail_pending_image_build_spec(session, job, error=error)


async def _fail_pending_image_build_spec(
    session: AsyncSession, job: JobSubmission, *, error: str
) -> None:
    try:
        row = await _load_spec_row(session, job)
    except ImageBuildJobError:
        try:
            row = await _load_referenced_spec_row(session, job)
        except ImageBuildJobError:
            return
    if row.status is ImageBuildStatus.PENDING:
        row.status = ImageBuildStatus.FAILED
        row.build_error = error
        await session.flush()


async def process_image_build(
    session: AsyncSession,
    job: JobSubmission,
    *,
    catalog_root: Path,
    output_root: Path,
    watcher: TrialWatcher,
    cancel_requested: Callable[[], Awaitable[bool]],
    wait_cancelled: Callable[[], Awaitable[None]],
) -> LiveStreamState | None:
    """Resolve, compose, record, and acknowledge one admitted image-build job."""
    if job.kind != IMAGE_BUILD_KIND:
        raise ImageBuildJobError(
            f"cannot process job kind {job.kind!r} as an image build"
        )
    run_id = job.workflow_run_id
    if run_id is None:
        raise store.StaleRun(f"image_build job {job.job_id} has no workflow run")

    row: ImageBuildSpec | None = None
    progress = _ImageBuildProgressStream(
        job=job,
        output_dir=output_root / str(job.job_id),
        watcher=watcher,
    )
    stream_started = False

    def publish_progress(chunk: bytes) -> None:
        if not stream_started:
            return
        try:
            progress.publish(chunk)
        except Exception:  # noqa: BLE001 -- telemetry cannot sink a build
            logger.warning("image-build progress publication failed safely")

    try:
        row = await _load_spec_row(session, job)
        spec = await _resolve_spec(session, row, catalog_root=catalog_root)
        if row.status is ImageBuildStatus.BUILT:
            await store.ack(session, job)
            return None
        if row.status is ImageBuildStatus.FAILED:
            await store.ack(session, job, status=RunStatus.FAILED)
            return None

        try:
            progress.start()
            stream_started = True
        except Exception:  # noqa: BLE001 -- telemetry cannot sink a build
            logger.warning("image-build progress initialization failed safely")
        # Docker and certification can take minutes; the launch activity
        # heartbeats Temporal while no database transaction is held here.
        await session.commit()
        try:
            result = await image_compose.compose_build_spec(
                spec,
                progress=publish_progress,
                wait_cancelled=wait_cancelled,
            )
        except WorkerWakesUnavailable as exc:
            # key_share without read=True emits FOR NO KEY UPDATE: it fences writes
            # while allowing foreign-key references to the job.
            await session.refresh(
                job,
                attribute_names=["workflow_run_id", "status", "cancel_requested_at"],
                with_for_update={"key_share": True},
            )
            if job.workflow_run_id != run_id or job.status is not RunStatus.RUNNING:
                raise store.StaleRun(
                    f"image_build job {job.job_id} changed run after listener loss"
                ) from None
            if job.cancel_requested_at is not None or await cancel_requested():
                await store.ack(session, job, status=RunStatus.CANCELLED)
                return LiveStreamState.CANCELLED
            raise ImageBuildJobError(f"WorkerWakesUnavailable: {exc}") from exc
        if result.spec.digest != row.spec_digest:
            raise ImageBuildJobError(
                "composer returned a result for a different content address"
            )

        await session.refresh(
            job, attribute_names=["workflow_run_id", "status", "cancel_requested_at"]
        )
        if job.workflow_run_id != run_id or job.status is not RunStatus.RUNNING:
            raise store.StaleRun(
                f"image_build job {job.job_id} changed workflow run while composing"
            )
        if job.cancel_requested_at is not None or await cancel_requested():
            await store.ack(session, job, status=RunStatus.CANCELLED)
            return LiveStreamState.CANCELLED

        await record_composition(session, result, author_id=job.submitted_by)
        await store.ack(
            session,
            job,
            status=(RunStatus.SUCCEEDED if result.usable else RunStatus.FAILED),
        )
        return LiveStreamState.COMPLETE if result.usable else LiveStreamState.FAILED
    except ComposeCancelled:
        await session.refresh(
            job, attribute_names=["workflow_run_id", "status", "cancel_requested_at"]
        )
        if job.workflow_run_id != run_id or job.status is not RunStatus.RUNNING:
            raise store.StaleRun(
                f"image_build job {job.job_id} changed workflow run while cancelling"
            ) from None
        # The composer also stops for a suspended submitter (Codex, PR 239).
        if job.cancel_requested_at is None and not await cancel_requested():
            raise
        await store.ack(session, job, status=RunStatus.CANCELLED)
        return LiveStreamState.CANCELLED
    except store.StaleRun:
        raise
    except Exception as exc:
        if row is None and job.is_exhausted:
            with suppress(ImageBuildJobError):
                row = await _load_referenced_spec_row(session, job)
        if row is not None and job.is_exhausted:
            row.status = ImageBuildStatus.FAILED
            row.build_error = f"{type(exc).__name__}: {exc}"
            await session.flush()
        raise
