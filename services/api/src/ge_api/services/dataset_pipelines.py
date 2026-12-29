"""Persistence and dispatch for catalog-backed dataset publication pipelines."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Literal, NoReturn, Protocol, cast
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, defer

from ge_api.db.tables import (
    CanonicalDatasetPublication,
    CliJobImport,
    DatasetPipelineDefinition,
    DatasetPipelineRun,
)
from ge_api.db.tables.dataset_pipelines import run_write_rule
from ge_api.services.cli_run_artifacts import DatasetPublicationTarget
from ge_api.services.dataset_catalog import ParsedCatalogSnapshot, readiness_blocker
from ge_core.dataset_pipeline import DatasetPipelineDefinition as PipelineContract
from ge_core.dataset_pipeline import SourceIdentity, conversion_identity

logger = logging.getLogger(__name__)
_GIT_COMMIT = re.compile(r"^[0-9a-f]{40}$")
_TERMINAL_RUN_STATUSES = frozenset({"succeeded", "failed", "cancelled"})
_RUNNABLE_READINESS = frozenset({"runnable", "benchmark-faithful"})


@dataclass(frozen=True, slots=True)
class CatalogSyncReport:
    active: int
    blocked: int


@dataclass(frozen=True, slots=True)
class SyncedCatalog:
    active: int
    blocked: int
    catalog_digest: str


class CatalogSyncClient(Protocol):
    async def sync_catalog(self) -> SyncedCatalog: ...


class DatasetWorkflowClient(Protocol):
    async def start(
        self,
        *,
        run_id: UUID,
        definition_id: UUID,
        definition: PipelineContract,
        resume: dict[str, str | int] | None = None,
    ) -> str:
        """Start the run's workflow or attach to its running execution; raises
        `PipelineWorkflowClosed` once closed, `PipelineWorkflowRefused` if refused."""

    async def cancel(self, *, workflow_id: str) -> None:
        """Ask Temporal to cancel; raises `PipelineWorkflowMissing` when it holds no
        execution under the id."""

    async def closed_status(self, *, workflow_id: str) -> str | None:
        """One describe of the execution: its close status in lower case, or None while
        it runs."""


class PipelineNotFound(LookupError):
    pass


class PipelineBlocked(RuntimeError):
    def __init__(self, reasons: list[str]) -> None:
        self.reasons = reasons
        super().__init__("dataset pipeline is blocked")


class PipelineRunNotFound(LookupError):
    pass


class PipelineRunTerminal(RuntimeError):
    def __init__(self, status: str) -> None:
        self.status = status
        super().__init__(f"dataset pipeline run is already {status}")


class PipelineCancellationDispatchFailed(RuntimeError):
    pass


class PipelineWorkflowRefused(RuntimeError):
    """Temporal refused a start for good: it has no execution and none can land."""


class PipelineWorkflowClosed(LookupError):
    """The run id's one execution has already closed, so a start runs nothing."""


class PipelineWorkflowMissing(LookupError):
    """Temporal holds no execution under the workflow id a cancel named."""


class PipelineRunActive(RuntimeError):
    """The definition holds an unfinished run that this start cannot re-drive."""

    def __init__(self, run_id: UUID) -> None:
        """Name the run that holds the definition."""
        super().__init__(f"dataset pipeline run {run_id} is unfinished")
        self.run_id = run_id


class PipelineWorkflowDispatchFailed(RuntimeError):
    """A workflow could not take a start or sync; `run_id` names the run it left."""

    def __init__(self, message: str, *, run_id: UUID | None = None) -> None:
        """Keep the message, and the run the failure left behind when it is a run's."""
        super().__init__(message)
        self.run_id = run_id


def _definition_id(catalog_dataset_id: str, manifest_path: str) -> UUID:
    return uuid5(
        NAMESPACE_URL,
        f"ge:dataset-pipeline:{catalog_dataset_id}:{manifest_path}",
    )


def _definition_contract(
    definition: DatasetPipelineDefinition,
) -> PipelineContract:
    values = {name: getattr(definition, name) for name in PipelineContract.model_fields}
    for name in (
        "dataset_root",
        "tasks_path",
        "manifest_path",
        "task_index_path",
        "admission_path",
    ):
        value = values[name]
        values[name] = None if value is None else PurePosixPath(str(value))
    return PipelineContract.model_validate(values)


async def replace_catalog_snapshot(
    session: AsyncSession, snapshot: ParsedCatalogSnapshot
) -> CatalogSyncReport:
    """Upsert one clean snapshot and retain absent rows as inactive history."""

    await session.execute(sa.update(DatasetPipelineDefinition).values(active=False))
    blocked = 0
    for entry in snapshot.entries:
        contract = entry.definition
        values: dict[str, object] = {
            "catalog_dataset_id": contract.catalog_dataset_id,
            "dataset_root": contract.dataset_root.as_posix(),
            "tasks_path": contract.tasks_path.as_posix(),
            "manifest_path": contract.manifest_path.as_posix(),
            "task_index_path": contract.task_index_path.as_posix(),
            "source_id": contract.source_id,
            "source_revision": contract.source_revision,
            "family": contract.family,
            "readiness": contract.readiness,
            "task_count": contract.task_count,
            "adapter_name": contract.adapter_name,
            "adapter_version": contract.adapter_version,
            "mapping_digest": contract.mapping_digest,
            "admission_path": (
                None
                if contract.admission_path is None
                else contract.admission_path.as_posix()
            ),
            "admission_digest": contract.admission_digest,
            "admission_decision": contract.admission_decision,
            "catalog_commit": None,
            "catalog_digest": snapshot.catalog_digest,
            "plugin_commit": None,
            "blocked_reasons": list(entry.blockers),
            "active": True,
            "observed_at": sa.func.now(),
        }
        definition_id = _definition_id(*contract.logical_key)
        existing = await session.get(DatasetPipelineDefinition, definition_id)
        if existing is None:
            session.add(
                DatasetPipelineDefinition(definition_id=definition_id, **values)
            )
        else:
            for key, value in values.items():
                setattr(existing, key, value)
        blocked += bool(entry.blockers)
    await session.flush()
    return CatalogSyncReport(active=len(snapshot.entries), blocked=blocked)


async def list_definitions(
    session: AsyncSession, *, limit: int, offset: int
) -> tuple[list[DatasetPipelineDefinition], int]:
    """List active definitions in stable order and return their total count."""
    where = DatasetPipelineDefinition.active.is_(True)
    total = await session.scalar(
        sa.select(sa.func.count()).select_from(DatasetPipelineDefinition).where(where)
    )
    rows = (
        await session.scalars(
            sa.select(DatasetPipelineDefinition)
            .where(where)
            .order_by(
                DatasetPipelineDefinition.catalog_dataset_id,
                DatasetPipelineDefinition.manifest_path,
                DatasetPipelineDefinition.definition_id.asc(),
            )
            .limit(limit)
            .offset(offset)
        )
    ).all()
    return list(rows), int(total or 0)


async def list_runs(
    session: AsyncSession, *, limit: int, offset: int
) -> tuple[list[DatasetPipelineRun], int]:
    total = await session.scalar(
        sa.select(sa.func.count()).select_from(DatasetPipelineRun)
    )
    rows = (
        await session.scalars(
            sa.select(DatasetPipelineRun)
            # Deferred: DatasetPipelineRunRead never exposes these, and the
            # persisted report (255) can run megabytes per row (#255-review).
            .options(
                defer(DatasetPipelineRun.admission_report),
                defer(DatasetPipelineRun.admission_report_digest),
                defer(DatasetPipelineRun.admission_report_body_digest),
            )
            .order_by(DatasetPipelineRun.created_at.desc(), DatasetPipelineRun.run_id)
            .limit(limit)
            .offset(offset)
        )
    ).all()
    return list(rows), int(total or 0)


async def list_cli_run_followup_candidates(
    session: AsyncSession,
) -> tuple[DatasetPublicationTarget, ...]:
    """Return one newest provenance anchor per unimported catalog dataset.
    An existing import on any publication suppresses the catalog dataset.
    """
    candidate_definition = aliased(DatasetPipelineDefinition)
    candidate_run = aliased(DatasetPipelineRun)
    candidate_publication = aliased(CanonicalDatasetPublication)
    imported_publication = aliased(CanonicalDatasetPublication)
    # By design a partial import also suppresses the dataset: skipped tasks are reported
    # and finished with an explicit `cli-runs --dataset` run, not by this discovery.
    already_imported = sa.exists(
        sa.select(CliJobImport.job_id)
        .join(
            imported_publication,
            imported_publication.dataset_id == CliJobImport.dataset_id,
        )
        .where(imported_publication.name == candidate_definition.catalog_dataset_id)
    )
    rows = await session.execute(
        sa.select(
            candidate_definition.catalog_dataset_id,
            candidate_run.publication_dataset_id,
        )
        .join(
            candidate_run,
            candidate_run.definition_id == candidate_definition.definition_id,
        )
        .join(
            candidate_publication,
            candidate_publication.dataset_id == candidate_run.publication_dataset_id,
        )
        .where(
            candidate_definition.active.is_(True),
            candidate_run.status == "succeeded",
            candidate_run.stage == "complete",
            candidate_run.replay_verified.is_(True),
            candidate_run.publication_dataset_id.is_not(None),
            ~already_imported,
        )
        .distinct(candidate_definition.catalog_dataset_id)
        .order_by(
            candidate_definition.catalog_dataset_id,
            candidate_publication.created_at.desc(),
            candidate_publication.dataset_id.desc(),
        )
    )
    return tuple(
        DatasetPublicationTarget(name, cast(UUID, dataset_id))
        for name, dataset_id in rows
    )


def definition_digest(definition: PipelineContract) -> str:
    """Pin all admission, source and mapping inputs across workflow executions."""
    encoded = json.dumps(
        definition.model_dump(mode="json"), sort_keys=True, separators=(",", ":")
    )
    return "sha256:" + hashlib.sha256(encoded.encode()).hexdigest()


async def start_run(
    session: AsyncSession,
    workflow: DatasetWorkflowClient,
    *,
    definition_id: UUID,
    requested_by: str,
    force_add: bool = False,
) -> DatasetPipelineRun:
    """Insert a queued run, or take the definition's identical unstarted one, and start
    it; another unfinished run raises PipelineRunActive. A lost reply is resent once."""
    definition = await session.get(DatasetPipelineDefinition, definition_id)
    if definition is None or not definition.active:
        raise PipelineNotFound(definition_id)
    # No task-count or spend ceiling, by owner decision (2026-09-28). Every dataset
    # activity's _context re-checks may_spend_owner_keys before any model call, so a
    # non-owner run started through the CLI is refused before it spends.
    reasons = list(definition.blocked_reasons)
    if definition.admission_path is None or definition.admission_digest is None:
        reasons.append("admission_receipt:missing")
    elif definition.admission_decision != "pass":
        reasons.append("admission_receipt:identity_mismatch")
    if definition.readiness not in _RUNNABLE_READINESS:
        blocker = readiness_blocker(definition.readiness)
        if blocker is not None:
            reasons.insert(0, blocker)
    if reasons and not force_add:
        raise PipelineBlocked(list(dict.fromkeys(reasons)))

    definition_snapshot = _definition_contract(definition)

    source_kind: Literal["git_commit", "opaque"] = (
        "git_commit" if _GIT_COMMIT.fullmatch(definition.source_revision) else "opaque"
    )
    identity = conversion_identity(
        source=SourceIdentity(kind=source_kind, value=definition.source_revision),
        adapter_name=definition.adapter_name,
        adapter_version=definition.adapter_version,
        mapping_digest=definition.mapping_digest,
        task_identity=f"catalog:{definition.catalog_dataset_id}",
        destination_identity=f"manifest:{definition.manifest_path}",
    )
    run_id = uuid4()
    run = await session.scalar(
        pg_insert(DatasetPipelineRun)
        .values(
            run_id=run_id,
            definition_id=definition.definition_id,
            workflow_id=f"dataset-publish-{run_id}",
            requested_by=requested_by,
            force_add=force_add,
            conversion_identity=identity,
            definition_digest=definition_digest(definition_snapshot),
            status="queued",
            stage="queued",
        )
        .on_conflict_do_nothing(
            index_elements=[DatasetPipelineRun.definition_id],
            index_where=DatasetPipelineRun.finished_at.is_(None),
        )
        .returning(DatasetPipelineRun)
    )
    # Persist both identities and the queued state before dispatch. The worker
    # may start immediately; writing `queued` after dispatch could otherwise
    # overwrite the worker's first `running` transition.
    await session.commit()
    if run is None:
        run = await _redrivable_run(
            session, definition_id, requested_by, force_add, identity
        )
        await session.commit()
        return await _redrive(session, workflow, run, definition_snapshot)
    workflow_id = run.workflow_id
    try:
        started_workflow_id = await workflow.start(
            run_id=run.run_id,
            definition_id=definition.definition_id,
            definition=definition_snapshot,
        )
    except PipelineWorkflowRefused as exc:
        await _fail_refused_start(session, run, exc)
    except PipelineWorkflowClosed:
        # A cancel's own start made and closed the execution first: nothing to start.
        return run
    except Exception as exc:
        # The reply is lost, not refused: one id has one execution, so this attaches.
        try:
            await workflow.start(
                run_id=run.run_id,
                definition_id=definition.definition_id,
                definition=definition_snapshot,
            )
        except PipelineWorkflowClosed:
            pass
        except Exception:
            # No answer, or a refusal that says nothing of the first start: the row
            # stays queued; only the worker's start write (started_at) proves a landing.
            await session.refresh(run)
            logger.warning(
                "dataset run %s: the second start failed after a start error",
                run.run_id,
                exc_info=True,
            )
            if run.started_at is not None:
                return run
            raise PipelineWorkflowDispatchFailed(str(exc), run_id=run.run_id) from exc
        logger.warning(
            "dataset run %s: start reply failed, workflow exists",
            run.run_id,
            exc_info=True,
        )
        return run
    if started_workflow_id != workflow_id:
        # Nothing started under the run's own id: fail the run, then cancel the stray.
        await _write_run(
            session,
            run,
            unstarted_only=True,
            status="failed",
            error_code="workflow_dispatch_failed",
            finished_at=sa.func.now(),
        )
        await workflow.cancel(workflow_id=started_workflow_id)
        raise RuntimeError("workflow identity mismatch")
    return run


async def _redrivable_run(
    session: AsyncSession,
    definition_id: UUID,
    requested_by: str,
    force_add: bool,
    identity: str,
) -> DatasetPipelineRun:
    """The run whose insert conflicted, when it is the same request still queued and
    unstarted; else raise its id. One that finished since the conflict is named too."""
    run = await session.scalar(
        sa.select(DatasetPipelineRun)
        .where(DatasetPipelineRun.definition_id == definition_id)
        .order_by(DatasetPipelineRun.finished_at.desc().nulls_first())
        .limit(1)
        .execution_options(populate_existing=True)
    )
    assert run is not None, "a conflicting insert leaves its run in place"
    state = (run.finished_at, run.started_at, run.status)
    asked = (run.requested_by, run.force_add, run.conversion_identity)
    if (
        run.resume_of is None
        and state == (None, None, "queued")
        and asked == (requested_by, force_add, identity)
    ):
        return run
    # A run whose execution closed with the row unfinished holds the definition until a
    # cancel, which finds the execution closed and finishes the row.
    raise PipelineRunActive(run.run_id)


async def _redrive(
    session: AsyncSession,
    workflow: DatasetWorkflowClient,
    run: DatasetPipelineRun,
    definition: PipelineContract,
) -> DatasetPipelineRun:
    """Send a queued run's own start again. An earlier start may have landed, so no
    failure here writes the row, and a closed execution left unfinished is named."""
    try:
        started_workflow_id = await workflow.start(
            run_id=run.run_id, definition_id=run.definition_id, definition=definition
        )
    except PipelineWorkflowClosed:
        await session.refresh(run)
        if run.finished_at is None:
            raise PipelineRunActive(run.run_id) from None
        return run
    except Exception as exc:
        await session.refresh(run)
        if run.started_at is not None:
            return run
        raise PipelineWorkflowDispatchFailed(str(exc), run_id=run.run_id) from exc
    if started_workflow_id != run.workflow_id:
        try:
            await workflow.cancel(workflow_id=started_workflow_id)
        except Exception:
            # The run's dispatch failure stays the answer; a surviving stray is logged.
            logger.warning(
                "stray dataset workflow %s was not cancelled",
                started_workflow_id,
                exc_info=True,
            )
        raise PipelineWorkflowDispatchFailed(
            "workflow identity mismatch", run_id=run.run_id
        )
    return run


async def _fail_refused_start(
    session: AsyncSession, run: DatasetPipelineRun, exc: PipelineWorkflowRefused
) -> NoReturn:
    """Fail a never-started run whose start Temporal refused, then raise the 503."""
    await _write_run(
        session,
        run,
        unstarted_only=True,
        status="failed",
        error_code="workflow_dispatch_failed",
        finished_at=sa.func.now(),
    )
    raise PipelineWorkflowDispatchFailed(str(exc), run_id=run.run_id) from exc


async def _write_run(
    session: AsyncSession,
    run: DatasetPipelineRun,
    *,
    unstarted_only: bool = False,
    **values: object,
) -> bool:
    """One UPDATE under `run_write_rule`, then reload and commit, so no transaction
    stays open; False when the rule refused the write."""
    statement = sa.update(DatasetPipelineRun).where(
        DatasetPipelineRun.run_id == run.run_id
    )
    rule = run_write_rule(values)
    if unstarted_only:
        # Only a run the worker never started, still queued and unfinished, takes this.
        unstarted = sa.and_(
            DatasetPipelineRun.started_at.is_(None),
            DatasetPipelineRun.stage == "queued",
            DatasetPipelineRun.finished_at.is_(None),
        )
        rule = unstarted if rule is None else sa.and_(rule, unstarted)
    if rule is not None:
        statement = statement.where(rule)
    result = await session.execute(
        statement.values(**values).execution_options(synchronize_session=False)
    )
    await session.refresh(run)
    await session.commit()
    return getattr(result, "rowcount", None) == 1


async def request_cancel(
    session: AsyncSession,
    workflow: DatasetWorkflowClient,
    *,
    run_id: UUID,
) -> DatasetPipelineRun:
    """Record the cancel intent under `run_write_rule`, then ask Temporal to cancel; a
    run that finished first, even between the read and the write, is refused."""
    run = await session.get(DatasetPipelineRun, run_id)
    if run is None:
        raise PipelineRunNotFound(run_id)
    if run.status in _TERMINAL_RUN_STATUSES:
        if run.retry_at is not None:
            cancelled = await session.scalar(
                sa.update(DatasetPipelineRun)
                .where(
                    DatasetPipelineRun.run_id == run_id,
                    DatasetPipelineRun.retry_at.is_not(None),
                )
                .values(retry_at=None, error_code="dataset_retry_cancelled")
                .returning(DatasetPipelineRun)
                .execution_options(populate_existing=True)
            )
            if cancelled is not None:
                await session.commit()
                return cancelled
        raise PipelineRunTerminal(run.status)
    # Intent precedes the fallible network dispatch. A process crash therefore
    # leaves an observable, retryable state rather than losing the request.
    if not await _write_run(
        session, run, status="cancel_requested", error_code=None, error_detail=None
    ):
        raise PipelineRunTerminal(run.status)

    workflow_id = run.workflow_id or f"dataset-publish-{run.run_id}"
    try:
        await workflow.cancel(workflow_id=workflow_id)
        closed = await workflow.closed_status(workflow_id=workflow_id)
    except Exception as exc:
        # The worker may have won the race and completed while Temporal was
        # answering. Its terminal projection remains authoritative.
        await session.refresh(run)
        if run.status in _TERMINAL_RUN_STATUSES:
            return run
        snapshot = None
        if isinstance(exc, PipelineWorkflowMissing):
            definition = await session.get(DatasetPipelineDefinition, run.definition_id)
            snapshot = None if definition is None else _definition_contract(definition)
        # End the transaction the reads opened, so no connection waits on Temporal.
        await session.commit()
        if snapshot is not None and await _cancel_missing_workflow(
            session, workflow, run, workflow_id, snapshot
        ):
            return run
        if not await _write_run(
            session,
            run,
            status="cancel_requested",
            error_code="cancellation_dispatch_failed",
            error_detail="Temporal cancellation could not be dispatched",
        ):
            return run
        raise PipelineCancellationDispatchFailed from exc
    if closed is not None:
        await _finish_closed_run(session, run, closed)
    return run


async def _finish_closed_run(
    session: AsyncSession, run: DatasetPipelineRun, closed: str
) -> None:
    """Finish a run whose execution closed, which writes no more, as Temporal closed it;
    `run_write_rule` leaves a run finished meanwhile alone."""
    # A late publish cannot commit after this finishes the run row.
    # Its transaction takes FOR SHARE and refuses a finished run.
    if closed == "canceled":
        await _write_run(
            session,
            run,
            stage="complete",
            status="cancelled",
            finished_at=sa.func.now(),
            error_code=None,
            error_detail=None,
        )
        return
    await _write_run(
        session,
        run,
        status="failed",
        error_code=f"workflow_{closed}",
        error_detail=f"Temporal execution closed {closed} with the run unfinished",
        finished_at=sa.func.now(),
    )


async def _cancel_missing_workflow(
    session: AsyncSession,
    workflow: DatasetWorkflowClient,
    run: DatasetPipelineRun,
    workflow_id: str,
    snapshot: PipelineContract,
) -> bool:
    """Start or attach to the run's one execution, which reads the recorded cancel, and
    cancel it; True once delivered, the run finished, or a never-started run refused."""
    try:
        await workflow.start(
            run_id=run.run_id, definition_id=run.definition_id, definition=snapshot
        )
    except PipelineWorkflowRefused:
        # A never-started run ends here; a started one has an execution to cancel below.
        if await _write_run(
            session,
            run,
            unstarted_only=True,
            status="cancelled",
            finished_at=sa.func.now(),
        ):
            return True
    except PipelineWorkflowClosed:
        # The execution closed without finishing the row, so no other writer remains.
        try:
            closed = await workflow.closed_status(workflow_id=workflow_id)
        except Exception:
            logger.warning(
                "dataset run %s: the closed execution could not be described",
                run.run_id,
                exc_info=True,
            )
            closed = None
        if closed is None:
            return False
        await _finish_closed_run(session, run, closed)
        return run.status in _TERMINAL_RUN_STATUSES
    except Exception:
        # The start may have landed with its reply lost, so the cancel is still sent:
        # it reaches that execution even on a worker that predates the row check.
        pass
    try:
        await workflow.cancel(workflow_id=workflow_id)
    except Exception:
        await session.refresh(run)
        await session.commit()
        return run.status in _TERMINAL_RUN_STATUSES
    return True


__all__ = [
    "CatalogSyncReport",
    "DatasetWorkflowClient",
    "PipelineCancellationDispatchFailed",
    "PipelineBlocked",
    "PipelineNotFound",
    "PipelineRunActive",
    "PipelineRunNotFound",
    "PipelineWorkflowClosed",
    "PipelineRunTerminal",
    "PipelineWorkflowDispatchFailed",
    "PipelineWorkflowMissing",
    "PipelineWorkflowRefused",
    "list_definitions",
    "list_cli_run_followup_candidates",
    "list_runs",
    "replace_catalog_snapshot",
    "request_cancel",
    "start_run",
]


async def resume_run(
    session: AsyncSession,
    workflow: DatasetWorkflowClient,
    *,
    run_id: UUID,
    requested_by: str | None,
) -> DatasetPipelineRun:
    """Serialize automatic and manual requests on the failed attempt's row."""
    prior = await session.get(DatasetPipelineRun, run_id, with_for_update=True)
    if prior is None:
        raise PipelineRunNotFound(run_id)
    if prior.error_code == "dataset_retry_cancelled":
        raise PipelineBlocked(["retry_cancelled"])
    if (
        prior.status != "failed"
        or prior.error_code != "dataset_upload_deferred"
        or prior.stage != "publish"
        or not prior.manifest_digest
        or prior.task_total is None
        or prior.finished_at is None
        or prior.publication_dataset_id is not None
    ):
        raise PipelineBlocked(["not_resumable"])
    if requested_by is not None and requested_by != prior.requested_by:
        raise PipelineBlocked(["requester_changed"])
    definition = await session.get(
        DatasetPipelineDefinition, prior.definition_id, with_for_update=True
    )
    snapshot = (
        _definition_contract(definition)
        if definition is not None and definition.active
        else None
    )
    model = DatasetPipelineRun
    if snapshot is None or definition_digest(snapshot) != prior.definition_digest:
        # Dispatch may have lost its reply after the queued successor committed.
        # A late worker observes a finished run before publishing.
        await session.execute(
            sa.update(model)
            .where(
                model.resume_of == run_id,
                model.stage == "queued",
                model.status == "queued",
                model.started_at.is_(None),
                model.finished_at.is_(None),
            )
            .values(
                status="failed",
                error_code="catalog_definition_drift",
                finished_at=sa.func.now(),
            )
        )
        prior.retry_at = None
        await session.commit()
        raise PipelineBlocked(["catalog_definition_drift"])
    child = await session.scalar(sa.select(model).where(model.resume_of == run_id))
    if child is None:
        if prior.retry_at is None:
            raise PipelineBlocked(["retry_cancelled"])
        latest = await session.scalar(
            sa.select(model.run_id)
            .where(model.definition_id == prior.definition_id)
            .order_by(model.created_at.desc(), model.run_id.desc())
            .limit(1)
        )
        if latest != run_id:
            raise PipelineBlocked(["superseded"])
        new_id = uuid4()
        facts = {
            field: getattr(prior, field)
            for field in (
                "definition_id",
                "definition_digest",
                "requested_by",
                "force_add",
                "conversion_identity",
                "manifest_digest",
                "admission_report",
                "admission_report_digest",
                "admission_report_body_digest",
                "taxonomy_report_digest",
                "task_total",
                "failure_total",
                "classification_total",
                "classification_unresolved_total",
                "source_published_at",
                "source_published_at_source",
                "source_published_at_kind",
                "logical_bytes",
                "unique_bytes",
                "dedup_ratio",
                "walk_seconds",
                "reuse_base_decided",
                "reuse_base_dataset_id",
                "reuse_base_manifest_digest",
                "upload_progress",
            )
        }
        child = await session.scalar(
            pg_insert(model)
            .values(
                **facts,
                run_id=new_id,
                workflow_id=f"dataset-publish-{new_id}",
                resume_of=run_id,
                envelope_run_id=prior.envelope_run_id or run_id,
                retry_attempt=(prior.retry_attempt or 0) + 1,
                status="queued",
                stage="queued",
            )
            .on_conflict_do_nothing()
            .returning(model)
        )
        if child is None:
            raise PipelineBlocked(["superseded"])
        prior.retry_at = None
    await session.commit()
    if child.status in ("failed", "cancelled"):
        raise PipelineBlocked([f"successor_{child.status}"])
    if child.status != "queued" or child.started_at is not None:
        return child
    try:
        await workflow.start(
            run_id=child.run_id,
            definition_id=child.definition_id,
            definition=snapshot,
            resume={
                "manifest_digest": prior.manifest_digest,
                "task_total": prior.task_total,
                "attempt": child.retry_attempt,
            },
        )
    except PipelineWorkflowClosed:
        await session.refresh(child)
        if child.finished_at is None:
            raise PipelineBlocked(["successor_closed_without_result"]) from None
        if child.status in ("failed", "cancelled"):
            raise PipelineBlocked([f"successor_{child.status}"]) from None
    except PipelineWorkflowRefused as exc:
        await _fail_refused_start(session, child, exc)
    except Exception as exc:
        raise PipelineWorkflowDispatchFailed(str(exc), run_id=child.run_id) from exc
    return child
