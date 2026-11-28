"""Observe and retain a verified predecessor for a registered dataset run."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Sequence
from dataclasses import dataclass
from uuid import UUID

import sqlalchemy as sa
from temporalio import activity
from temporalio.exceptions import ApplicationError

from ge_api.db.tables import CanonicalDatasetPublication, DatasetPipelineRun
from ge_api.services.harbor_dataset_import import (
    DatasetPublisher,
    HarborDatasetManifestV1,
    ImportLimits,
    ImportReport,
    ValidatedDatasetImport,
    verify_stored_manifest,
)
from ge_api.services.harbor_dataset_publish import SessionScope
from ge_core.ports.storage import ObjectStorage

_RELEASE = re.compile(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)")
_Release = tuple[tuple[int, str], ...]


@dataclass(frozen=True, slots=True)
class _Pin:
    dataset_id: UUID
    manifest_digest: str


def _release(version: str) -> _Release | None:
    """Order decimal components without a fixed bound on their length."""
    if _RELEASE.fullmatch(version) is None:
        return None
    return tuple((len(part), part) for part in version.split("."))


def _compatible(
    row: CanonicalDatasetPublication, manifest: HarborDatasetManifestV1
) -> bool:
    """Match all the converter and Harbor inputs that shape a task layer."""
    return (
        row.manifest_format == manifest.format_version
        and row.converter_name == manifest.converter.name
        and row.converter_version == manifest.converter.version
        and row.converter_source_commit == manifest.converter.source_commit
        and row.converter_mapping_digest == manifest.converter.mapping_digest
        and row.harbor_version == manifest.harbor.version
        and row.harbor_source_commit == manifest.harbor.source_commit
    )


def _select_predecessor(
    rows: Sequence[CanonicalDatasetPublication], target: HarborDatasetManifestV1
) -> CanonicalDatasetPublication | None:
    """Choose the highest compatible older release only if it has one revision."""
    target_release = _release(target.dataset.version)
    if target_release is None or target.apps:
        return None
    releases: dict[_Release, list[CanonicalDatasetPublication]] = {}
    for row in rows:
        release = _release(row.version)
        if release is not None and release < target_release:
            releases.setdefault(release, []).append(row)
    for release in sorted(releases, reverse=True):
        candidates = releases[release]
        if any(_compatible(candidate, target) for candidate in candidates):
            return candidates[0] if len(candidates) == 1 else None
    return None


def _invalid(code: str = "pipeline_reuse_base_invalid") -> ApplicationError:
    """Refuse inconsistent publication facts through the activity boundary."""
    return ApplicationError(code, type=code, non_retryable=True)


def _run_pin(run: DatasetPipelineRun) -> _Pin | None:
    """Read the pair guaranteed by the run constraint."""
    if run.reuse_base_dataset_id is None or run.reuse_base_manifest_digest is None:
        return None
    return _Pin(run.reuse_base_dataset_id, run.reuse_base_manifest_digest)


async def _remember_predecessor(
    sessions: SessionScope, run_id: UUID, target_digest: str, proposal: _Pin | None
) -> tuple[_Pin | None, str]:
    """Store a proposal once or read the decision that beat it."""
    run = DatasetPipelineRun
    statement = (
        sa.update(run)
        .where(
            run.run_id == run_id,
            run.reuse_base_decided.is_(False),
            run.manifest_digest == target_digest,
            run.publication_dataset_id.is_(None),
            run.finished_at.is_(None),
        )
        .values(
            reuse_base_decided=True,
            reuse_base_dataset_id=None if proposal is None else proposal.dataset_id,
            reuse_base_manifest_digest=None
            if proposal is None
            else proposal.manifest_digest,
        )
        .returning(run.reuse_base_dataset_id, run.reuse_base_manifest_digest)
    )
    async with sessions() as session:
        stored = (await session.execute(statement)).one_or_none()
        if stored is not None:
            dataset_id, digest = stored
            return (
                _Pin(dataset_id, digest) if dataset_id is not None else None
            ), "recorded"
        current = await session.get(run, run_id, populate_existing=True)
        if current is None:
            raise _invalid("pipeline_run_missing")
        if current.manifest_digest != target_digest:
            raise _invalid("pipeline_manifest_changed")
        if current.reuse_base_decided:
            return _run_pin(current), "retained"
        if current.finished_at is not None:
            raise _invalid("pipeline_run_finished")
        return None, "legacy"


@dataclass(frozen=True, slots=True)
class PredecessorCheckingPublisher:
    """Resolve the run's pin before passing the full import to the publisher."""

    publisher: DatasetPublisher
    sessions: SessionScope
    storage: ObjectStorage
    limits: ImportLimits
    run: DatasetPipelineRun
    replay: bool = False

    def _scope(
        self, target: HarborDatasetManifestV1
    ) -> tuple[sa.ColumnElement[bool], ...]:
        """Limit candidates to prior publications of the same canonical dataset."""
        row = CanonicalDatasetPublication
        return (
            row.name == target.dataset.name,
            row.source_upstream == target.provenance.upstream,
            row.created_at < self.run.created_at,
        )

    async def _candidate(
        self, target: HarborDatasetManifestV1
    ) -> CanonicalDatasetPublication | None:
        """Read the candidate row in a short session before CAS verification."""
        if target.apps or _release(target.dataset.version) is None:
            return None
        row = CanonicalDatasetPublication
        async with self.sessions() as session:
            rows = await session.scalars(sa.select(row).where(*self._scope(target)))
            candidate = _select_predecessor(rows.all(), target)
            if candidate is not None:
                session.expunge(candidate)
        return candidate

    async def _read_base(
        self, row: CanonicalDatasetPublication
    ) -> HarborDatasetManifestV1:
        """Read bounded CAS bytes and authenticate the row against the manifest."""
        try:
            raw = await self.storage.get_prefix(
                row.manifest_digest, self.limits.max_manifest_bytes + 1
            )
            base = await asyncio.to_thread(
                verify_stored_manifest, raw, row.manifest_digest, self.limits
            )
        except ValueError as exc:
            raise _invalid() from exc
        if (
            base.dataset.name != row.name
            or base.dataset.version != row.version
            or base.dataset.source_revision.kind != row.source_revision_kind
            or base.dataset.source_revision.value != row.source_revision_value
            or base.provenance.upstream != row.source_upstream
            or not _compatible(row, base)
        ):
            raise _invalid()
        return base

    async def _proposal(self, target: HarborDatasetManifestV1) -> _Pin | None:
        """An absent predecessor manifest before selection permits the full path."""
        candidate = await self._candidate(target)
        if candidate is None:
            return None
        try:
            base = await self._read_base(candidate)
        except FileNotFoundError:
            return None
        if base.apps:
            return None
        return _Pin(candidate.dataset_id, candidate.manifest_digest)

    async def _verify_pin(self, pin: _Pin, target: HarborDatasetManifestV1) -> None:
        """Reopen this pin without testing any alternative candidate."""
        publication = CanonicalDatasetPublication
        async with self.sessions() as session:
            row = await session.scalar(
                sa.select(publication).where(
                    *self._scope(target), publication.dataset_id == pin.dataset_id
                )
            )
            if row is None or row.manifest_digest != pin.manifest_digest:
                raise _invalid()
            if _select_predecessor([row], target) is None:
                raise _invalid()
            session.expunge(row)
        try:
            base = await self._read_base(row)
        except FileNotFoundError as exc:
            raise _invalid("pipeline_reuse_base_missing") from exc
        if base.apps:
            raise _invalid()

    async def publish(self, validated: ValidatedDatasetImport) -> ImportReport:
        """Record the decision and publish the same validated import."""
        pin = _run_pin(self.run)
        decision = "retained" if self.run.reuse_base_decided else "legacy"
        if (
            not self.run.reuse_base_decided
            and not self.replay
            and self.run.publication_dataset_id is None
        ):
            proposal = await self._proposal(validated.manifest)
            pin, decision = await _remember_predecessor(
                self.sessions, self.run.run_id, validated.manifest_digest, proposal
            )
        if pin is not None and decision != "recorded":
            await self._verify_pin(pin, validated.manifest)
        activity.logger.info(
            "dataset_publish_predecessor run_id=%s decision=%s selection=%s "
            "base_dataset_id=%s base_manifest_digest=%s",
            self.run.run_id,
            decision,
            "full" if pin is None else "pinned",
            None if pin is None else pin.dataset_id,
            None if pin is None else pin.manifest_digest,
        )
        return await self.publisher.publish(validated)
