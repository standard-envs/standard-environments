"""Durable execution of content-addressed app-selection image builds."""

from __future__ import annotations

from contextlib import suppress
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
from ge_api.services.image_compose import record_composition
from ge_api.services.image_spec import SPEC_SCHEMA, BuildSpec, resolve_catalog_component
from ge_core.models.catalog import (
    ComponentKind,
    ImageBuildStatus,
    McpSourceKind,
    SecurityReviewState,
)
from ge_core.ports.runner import RunStatus
from ge_worker import store

IMAGE_BUILD_KIND = "image_build"


class ImageBuildJobError(RuntimeError):
    """An image-build queue row cannot safely be executed."""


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
    session: AsyncSession, job: JobSubmission, *, catalog_root: Path
) -> None:
    """Resolve, compose, record, and acknowledge one leased image-build job."""
    if job.kind != IMAGE_BUILD_KIND:
        raise ImageBuildJobError(
            f"cannot process job kind {job.kind!r} as an image build"
        )
    lease_token = job.lease_token
    if lease_token is None:
        raise store.StaleLease(f"image_build job {job.job_id} is not leased")

    row: ImageBuildSpec | None = None
    try:
        row = await _load_spec_row(session, job)
        spec = await _resolve_spec(session, row, catalog_root=catalog_root)
        if row.status is ImageBuildStatus.BUILT:
            await store.ack(session, job)
            return
        if row.status is ImageBuildStatus.FAILED:
            await store.ack(session, job, status=RunStatus.FAILED)
            return

        # Docker and certification can take minutes. The independent reservation
        # heartbeat owns the lease while no database transaction is held here.
        await session.commit()
        result = await image_compose.compose_build_spec(spec)
        if result.spec.digest != row.spec_digest:
            raise ImageBuildJobError(
                "composer returned a result for a different content address"
            )

        await session.refresh(job, attribute_names=["lease_token", "status"])
        if job.lease_token != lease_token or job.status is not RunStatus.RUNNING:
            raise store.StaleLease(
                f"image_build job {job.job_id} lost its lease while composing"
            )

        await record_composition(session, result, author_id=job.submitted_by)
        await store.ack(
            session,
            job,
            status=(RunStatus.SUCCEEDED if result.usable else RunStatus.FAILED),
        )
    except store.StaleLease:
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
