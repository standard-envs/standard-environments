"""Observe and retain a verified predecessor for a registered dataset run."""

from __future__ import annotations

import asyncio
import io
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import cast
from uuid import UUID

import sqlalchemy as sa
from temporalio import activity
from temporalio.exceptions import ApplicationError

from ge_api.db.tables import CanonicalDatasetPublication, Dataset, DatasetPipelineRun
from ge_api.services.dataset_upload_inventory import UploadInventory
from ge_api.services.harbor_dataset_import import (
    DatasetPublisher,
    DatasetReusePlan,
    HarborDatasetManifestV1,
    ImportLimits,
    ImportReport,
    ValidatedDatasetImport,
    verify_stored_manifest,
)
from ge_api.services.harbor_dataset_publish import SessionScope
from ge_core.ports.storage import InventoryStorage, ObjectStorage
from ge_core.storage_stream import CorruptObject, TooLarge, read_exactly

_RELEASE = re.compile(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)")
_Release = tuple[tuple[int, str], ...]


@dataclass(frozen=True, slots=True)
class _Pin:
    """The canonical publication and its verified manifest digest."""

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
    """Resolve the run's durable predecessor for import and publication."""

    publisher: DatasetPublisher
    sessions: SessionScope
    storage: ObjectStorage
    limits: ImportLimits
    run: DatasetPipelineRun
    replay: bool = False

    def _publications(
        self, target: HarborDatasetManifestV1
    ) -> sa.Select[tuple[CanonicalDatasetPublication, int]]:
        """Scope older publications and read their canonical task counts."""
        row = CanonicalDatasetPublication
        return (
            sa.select(row, Dataset.task_count)
            .join(Dataset, Dataset.dataset_id == row.dataset_id)
            .where(
                row.name == target.dataset.name,
                # Review note: old and new forms of a corrected source link are not
                # both matched: that release takes no predecessor, one full pass.
                row.source_upstream == target.provenance.upstream,
                row.created_at < self.run.created_at,
            )
        )

    async def _candidate(
        self, target: HarborDatasetManifestV1
    ) -> tuple[CanonicalDatasetPublication, int] | None:
        """Read the candidate metadata in a short session before CAS verification."""
        if target.apps or _release(target.dataset.version) is None:
            return None
        async with self.sessions() as session:
            rows = (await session.execute(self._publications(target))).all()
            candidate = _select_predecessor([row for row, _ in rows], target)
            if candidate is None:
                return None
            task_count = next(count for row, count in rows if row is candidate)
            session.expunge(candidate)
            return candidate, task_count

    def _read_stored_manifest(
        self, digest: str, size: int, limits: ImportLimits
    ) -> HarborDatasetManifestV1:
        """Verify the recorded stream and reject bytes past its reported end."""
        source = self.storage.open_reader(digest, expected_size=size)
        with io.BufferedReader(cast(io.RawIOBase, source)) as reader:
            raw = read_exactly(reader, size)
        if self.storage.read_range(digest, size, size):
            raise CorruptObject("predecessor manifest exceeds its recorded size")
        try:
            return verify_stored_manifest(raw, digest, limits)
        except ValueError as exc:
            raise _invalid() from exc

    async def _read_base(
        self, row: CanonicalDatasetPublication, task_count: int
    ) -> HarborDatasetManifestV1:
        """Authenticate the stored manifest against the publication metadata."""
        digest = row.manifest_digest
        limits = self.limits.for_curated_dataset(task_count)
        try:
            size = await self.storage.stat(digest)
            if size > limits.max_manifest_bytes:
                raise TooLarge("predecessor manifest exceeds its admission allowance")
            base = await asyncio.to_thread(
                self._read_stored_manifest, digest, size, limits
            )
        except (CorruptObject, TooLarge) as exc:
            raise _invalid() from exc
        if (
            base.dataset.name != row.name
            or base.dataset.version != row.version
            or base.dataset.source_revision.kind != row.source_revision_kind
            or base.dataset.source_revision.value != row.source_revision_value
            or base.provenance.upstream != row.source_upstream
            or len(base.tasks) != task_count
            or not _compatible(row, base)
        ):
            raise _invalid()
        return base

    async def _proposal(
        self, target: HarborDatasetManifestV1
    ) -> tuple[_Pin, HarborDatasetManifestV1] | None:
        """Select a candidate only when its stored manifest verifies."""
        candidate = await self._candidate(target)
        if candidate is None:
            return None
        row, task_count = candidate
        try:
            base = await self._read_base(row, task_count)
        except Exception as exc:
            invalid = isinstance(exc, ApplicationError) and (
                exc.type == "pipeline_reuse_base_invalid"
            )
            expected = invalid or isinstance(exc, FileNotFoundError)
            reason = exc.__cause__ if invalid and exc.__cause__ is not None else exc
            activity.logger.log(
                logging.INFO if expected else logging.WARNING,
                "dataset_publish_predecessor_ineligible run_id=%s "
                "base_dataset_id=%s reason=%s",
                self.run.run_id,
                row.dataset_id,
                type(reason).__name__,
                exc_info=not expected,
            )
            return None
        if base.apps:
            return None
        return _Pin(row.dataset_id, row.manifest_digest), base

    async def _verify_pin(
        self, pin: _Pin, target: HarborDatasetManifestV1
    ) -> HarborDatasetManifestV1:
        """Reopen this pin without testing any alternative candidate."""
        async with self.sessions() as session:
            result = await session.execute(
                self._publications(target).where(
                    CanonicalDatasetPublication.dataset_id == pin.dataset_id
                )
            )
            found = result.one_or_none()
            if found is None:
                raise _invalid()
            row, task_count = found
            if row.manifest_digest != pin.manifest_digest:
                raise _invalid()
            if _select_predecessor([row], target) is None:
                raise _invalid()
            session.expunge(row)
        try:
            base = await self._read_base(row, task_count)
        except FileNotFoundError as exc:
            raise _invalid("pipeline_reuse_base_missing") from exc
        if base.apps:
            raise _invalid()
        return base

    async def _resolve(
        self, target: HarborDatasetManifestV1, target_digest: str
    ) -> HarborDatasetManifestV1 | None:
        """Use the committed decision and authenticate that exact base."""
        if target_digest != self.run.manifest_digest:
            raise _invalid("pipeline_manifest_changed")
        pin = _run_pin(self.run)
        base = None
        decision = "retained" if self.run.reuse_base_decided else "legacy"
        if (
            not self.run.reuse_base_decided
            and not self.replay
            and self.run.publication_dataset_id is None
        ):
            proposal = await self._proposal(target)
            pin, decision = await _remember_predecessor(
                self.sessions,
                self.run.run_id,
                target_digest,
                None if proposal is None else proposal[0],
            )
            if decision == "recorded" and proposal is not None:
                base = proposal[1]
        if pin is not None and base is None:
            base = await self._verify_pin(pin, target)
        activity.logger.info(
            "dataset_publish_predecessor run_id=%s decision=%s selection=%s "
            "base_dataset_id=%s base_manifest_digest=%s",
            self.run.run_id,
            decision,
            "full" if pin is None else "pinned",
            None if pin is None else pin.dataset_id,
            None if pin is None else pin.manifest_digest,
        )
        return base

    async def prepare_reuse(
        self,
        target: HarborDatasetManifestV1,
        target_digest: str,
        *,
        taxonomy_required: bool = False,
        use_predecessor: bool = True,
    ) -> DatasetReusePlan:
        """Resolve after header authentication and before object validation."""
        if target_digest != self.run.manifest_digest:
            raise _invalid("pipeline_manifest_changed")
        # Replay must authenticate the same pin. Skipping it here could commit
        # a publication whose mandatory replay already fails, even on a full hit.
        base = await self._resolve(target, target_digest) if use_predecessor else None
        publisher = self.publisher if use_predecessor else self
        stream = False
        if not self.replay and isinstance(self.storage, InventoryStorage):
            stream = True
            try:
                recovered = await UploadInventory(
                    self.storage, self.sessions, target_digest
                ).recover(target)
            except CorruptObject as exc:
                raise _invalid("publication_conflict") from exc
            if recovered is not None:
                # The live listing supersedes any matches from the older release.
                # A deleted object must be staged again even if the base listed it.
                return DatasetReusePlan(
                    None,
                    self.storage,
                    publisher,
                    taxonomy_required,
                    recovered,
                    stream=True,
                )
        return DatasetReusePlan(
            base, self.storage, publisher, taxonomy_required, stream=stream
        )

    async def publish(self, validated: ValidatedDatasetImport) -> ImportReport:
        """Observe the durable decision on the full import path."""
        await self._resolve(validated.manifest, validated.manifest_digest)
        return await self.publisher.publish(validated)
