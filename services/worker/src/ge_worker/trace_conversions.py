"""Durable zero-polling Cloud Run conversion for uploaded trace groups."""

from __future__ import annotations

import json
import logging
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from temporalio import activity
from temporalio.client import Client
from temporalio.common import WorkflowIDConflictPolicy
from temporalio.exceptions import ApplicationError
from temporalio.service import RPCError

from ge_api.db.tables import (
    TraceFolder,
    TraceGroup,
    TraceGroupStatus,
    TraceLane,
)
from ge_api.services.deleted_analysis_trees import remember_deleted_cas_roots
from ge_api.services.live_changes import notify_trace_folder
from ge_cli_core.scrubber import scrub
from ge_core.adapters.cloud_run_jobs import ExecutionState
from ge_core.gcp_batch.objects import NamedObjectStore
from ge_core.plugin_exec import FINISH_RESERVE_SEC, STAGE_RESERVE_SEC
from ge_core.trace_convert import (
    TRACE_CONVERT_ORDER_ENV,
    ConvertedLane,
    TraceConvertOrder,
    TraceConvertResult,
    result_name,
    result_prefix,
    trace_conversion_workflow_id,
    tree_depths,
)
from ge_worker.lost_launches import launched_execution
from ge_worker.metering import (
    close_cloud_run,
    cloud_run_recorder,
    record_cloud_run_start,
    trace_conversion_attempt_key,
)
from ge_worker.plugin_runs import (
    _PASS_LIMIT,
    STARTED_CANCELLED,
    PluginRunDeps,
    Seen,
    started_failure,
)

logger = logging.getLogger(__name__)

_NO_JOB = "this deployment has no plugin run job (GE_WORKER_PLUGIN_RUN_PROJECT)"
_CONVERSION_TIMEOUT_SECONDS = STAGE_RESERVE_SEC + FINISH_RESERVE_SEC


def _lane_digests(result: TraceConvertResult | None) -> set[str]:
    """Collect every CAS digest published by a conversion result."""
    if result is None:
        return set()
    digests = set(result.published_digests)
    digests.update(
        digest
        for lane in result.lanes
        for digest in (lane.native_digest, lane.atif_digest)
        if digest
    )
    return digests


async def _checkpoint_digests(named: NamedObjectStore, group_id: UUID) -> set[str]:
    """Read create-only per-lane `published-*.json` checkpoints for CAS retirement."""
    prefix = result_prefix(group_id)
    digests: set[str] = set()
    async for name in named.names(prefix):
        tail = name.rsplit("/", 1)[-1]
        if not (tail.startswith("published-") and tail.endswith(".json")):
            continue
        try:
            items = json.loads(await named.read(name))
        except (FileNotFoundError, ValueError):
            continue
        if isinstance(items, list):
            digests.update(item for item in items if isinstance(item, str) and item)
    return digests


def _topological_lanes(lanes: list[ConvertedLane]) -> list[tuple[ConvertedLane, int]]:
    """Validate single-root lane tree and order parents strictly before children."""
    if not lanes:
        raise ValueError("conversion result contains no lanes")
    by_id: dict[UUID, ConvertedLane] = {}
    for lane in lanes:
        if lane.lane_id in by_id:
            raise ValueError(f"duplicate lane id {lane.lane_id}")
        by_id[lane.lane_id] = lane

    roots = [lane for lane in lanes if lane.parent_lane_id is None]
    if len(roots) != 1:
        raise ValueError("conversion result must have exactly one lead lane")

    depths = tree_depths({lane.lane_id: lane.parent_lane_id for lane in lanes})
    ordered = sorted(
        enumerate(lanes),
        key=lambda item: (depths[item[1].lane_id], item[0]),
    )
    return [(lane, depths[lane.lane_id]) for _idx, lane in ordered]


class TraceConversionActivities:
    """Dispatch, launch, follow, and file sandboxed trace-group conversions."""

    def __init__(
        self,
        deps: PluginRunDeps | None,
        client: Client,
        queue: str,
        deployment: str,
        sessions: Any,
    ) -> None:
        """Reuse plugin Cloud Run infrastructure for offline trace conversion."""
        self.deps = deps
        self.client = client
        self.queue = queue
        self.deployment = deployment
        self.sessions = sessions

    def all(self) -> list[Any]:
        """Return every Temporal activity method exposed by this holder."""
        return [self.dispatch, self.launch, self.poll, self.finish]

    @activity.defn(name="dispatch_trace_conversions")
    async def dispatch(self) -> int:
        """Claim uploaded trace groups and start idempotent conversion workflows."""
        pending: list[str] = []
        async with self.sessions() as db, db.begin():
            # Review (PR 3497): keep NULL-deployment rows unclaimed when deps is None
            # so an unconfigured worker does not steal and fail another's jobs.
            if self.deps is not None:
                await db.execute(
                    sa.update(TraceGroup)
                    .where(
                        TraceGroup.status == TraceGroupStatus.UPLOADED,
                        TraceGroup.deployment.is_(None),
                    )
                    .values(deployment=self.deployment)
                )
            rows = list(
                await db.scalars(
                    sa.select(TraceGroup)
                    .where(
                        TraceGroup.deployment == self.deployment,
                        sa.or_(
                            TraceGroup.status == TraceGroupStatus.UPLOADED,
                            sa.and_(
                                TraceGroup.status == TraceGroupStatus.CONVERTING,
                                TraceGroup.execution.is_(None),
                            ),
                        ),
                    )
                    .order_by(TraceGroup.uploaded_at)
                    .limit(_PASS_LIMIT)
                    .with_for_update(skip_locked=True)
                )
            )
            for row in rows:
                if self.deps is None:
                    old_manifest = row.upload_manifest_digest
                    row.status = TraceGroupStatus.FAILED
                    row.failure = _NO_JOB
                    row.upload_manifest_digest = None
                    row.execution = None
                    row.look_at = None
                    if old_manifest:
                        await remember_deleted_cas_roots(db, {old_manifest})
                    await notify_trace_folder(db, row.folder_id)
                    continue
                if row.status == TraceGroupStatus.UPLOADED:
                    row.status = TraceGroupStatus.CONVERTING
                    row.execution = None
                    row.look_at = None
                    await notify_trace_folder(db, row.folder_id)
                pending.append(str(row.group_id))
        started = 0
        for group_id in pending:
            activity.heartbeat()
            try:
                await self.client.start_workflow(
                    "TraceConversionWorkflow",
                    args=[group_id],
                    id=trace_conversion_workflow_id(group_id),
                    task_queue=self.queue,
                    id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
                )
                started += 1
            except RPCError as exc:
                logger.warning(
                    "start trace conversion %s failed: %s", group_id, scrub(str(exc))
                )
        return started

    @activity.defn(name="trace_conversion_launch")
    async def launch(self, group_id: str) -> str:
        """Launch one offline `ge-plugin-run` execution to convert *group_id*."""
        assert self.deps is not None
        deps = self.deps
        gid = UUID(group_id)
        async with deps.sessions() as db, db.begin():
            row = await db.get(TraceGroup, gid, with_for_update=True)
            if (
                row is None
                or row.status != TraceGroupStatus.CONVERTING
                or row.deployment != self.deployment
            ):
                return ""
            if not row.upload_manifest_digest:
                row.status = TraceGroupStatus.FAILED
                row.failure = "trace group upload manifest is missing"
                row.execution = None
                row.look_at = None
                await notify_trace_folder(db, row.folder_id)
                return ""
            folder = await db.get(TraceFolder, row.folder_id)
            # Review, on purpose: "a deleted workflow's upload is given up here, not on
            # its date". It is the unmasked original and may hold secrets, so it isn't
            # kept for 30 days (ruled on 2026-12-24).
            if folder is None or folder.owner_id is None:
                old_manifest = row.upload_manifest_digest
                row.status = TraceGroupStatus.FAILED
                row.failure = "trace folder no longer exists"
                row.upload_manifest_digest = None
                row.execution = None
                row.look_at = None
                if old_manifest:
                    await remember_deleted_cas_roots(db, {old_manifest})
                return ""
            owner_id, organization = folder.owner_id, row.organization_id
            order = TraceConvertOrder(
                group_id=gid,
                source=row.source,
                upload_manifest_digest=row.upload_manifest_digest,
                lead_path=row.lead_path,
                cas_bucket=deps.cas_bucket,
                cas_project=deps.cas_project,
            )
        # A lost `:run` response leaves no handle; finish finds that execution by the
        # attempt key its env carries (`launched_execution`, STA-456) and stops it.
        execution = await deps.jobs.run(
            {TRACE_CONVERT_ORDER_ENV: order.model_dump_json(exclude_defaults=True)},
            timeout_seconds=_CONVERSION_TIMEOUT_SECONDS,
            record=cloud_run_recorder(
                deps.sessions,
                attempt_key=trace_conversion_attempt_key(group_id),
                user_id=owner_id,
                organization_id=str(organization) if organization else None,
                feature="trace_conversion",
                subject_kind="trace_group",
                subject_id=group_id,
            ),
        )
        try:
            async with deps.sessions() as db, db.begin():
                row = await db.get(TraceGroup, gid, with_for_update=True)
                if row is None or row.status != TraceGroupStatus.CONVERTING:
                    await deps.jobs.cancel(execution)
                    # Return execution so workflow finish confirms stop and cleans up.
                    return execution
                row.execution = execution
        except BaseException as exc:
            failure_type, message = started_failure(exc, str(exc) or type(exc).__name__)
            try:
                await deps.jobs.cancel(execution)
            except BaseException as cancel_exc:
                cancel_type, cancelled = started_failure(cancel_exc, str(cancel_exc))
                message += f"; cancellation failed: {cancelled}"
                if cancel_type == STARTED_CANCELLED:
                    failure_type = STARTED_CANCELLED
            raise ApplicationError(
                message, execution, type=failure_type, non_retryable=True
            ) from exc
        return execution

    @activity.defn(name="trace_conversion_poll")
    async def poll(self, group_id: str, execution: str) -> Seen:
        """Check execution status, cancelling if the group was deleted mid-run."""
        assert self.deps is not None
        deps = self.deps
        async with deps.sessions() as db:
            row = await db.get(TraceGroup, UUID(group_id))
        if row is None or row.status != TraceGroupStatus.CONVERTING:
            await deps.jobs.cancel(execution)
            return Seen(state=ExecutionState.CANCELLED)
        view = await deps.jobs.get(execution)
        if view is None:
            return Seen(
                state=ExecutionState.FAILED,
                message="trace conversion execution not found",
            )
        if view.state is ExecutionState.RUNNING and view.start_time is not None:
            await record_cloud_run_start(
                deps.sessions,
                trace_conversion_attempt_key(group_id),
                view.start_time,
            )
        return Seen(state=view.state, message=view.message)

    @activity.defn(name="trace_conversion_finish")
    async def finish(self, group_id: str, seen: Seen, execution: str) -> None:
        """Stop any live execution, file lanes or failure, retire roots, and notify."""
        assert self.deps is not None
        deps = self.deps
        gid = UUID(group_id)
        exec_name = execution
        if not exec_name:
            async with deps.sessions() as db:
                exec_name = (
                    await db.scalar(
                        sa.select(TraceGroup.execution).where(
                            TraceGroup.group_id == gid
                        )
                    )
                    or ""
                )
        if not exec_name:
            # A launch that died before the handle write is found by its attempt key.
            exec_name = await launched_execution(
                deps.sessions,
                deps.jobs,
                subject_kind="trace_group",
                subject_id=group_id,
                attempt_key=trace_conversion_attempt_key(group_id),
            )
        if exec_name and seen.state is not ExecutionState.SUCCEEDED:
            # Stop the execution before reading result.json so no late write slips past.
            await deps.jobs.cancel(exec_name)
            stopped = await deps.jobs.get(exec_name)
            if stopped is not None and stopped.state is ExecutionState.RUNNING:
                raise RuntimeError(
                    "trace conversion execution is still stopping; retry finish"
                )
        object_name = result_name(gid)
        prefix = result_prefix(gid)
        result: TraceConvertResult | None = None
        read_error: str | None = None
        try:
            raw = await deps.named.read(object_name)
            result = TraceConvertResult.model_validate_json(raw)
        except FileNotFoundError:
            read_error = seen.message or "trace conversion produced no result"
        except ValueError as exc:
            read_error = f"invalid trace conversion result: {exc}"
        checkpointed = await _checkpoint_digests(deps.named, gid)

        async with deps.sessions() as db, db.begin():
            row = await db.get(TraceGroup, gid, with_for_update=True)
            if row is None or row.status != TraceGroupStatus.CONVERTING:
                published = _lane_digests(result) | checkpointed
                if published and (row is None or row.status != TraceGroupStatus.READY):
                    await remember_deleted_cas_roots(db, published)
            else:
                old_manifest = row.upload_manifest_digest
                row.upload_manifest_digest = None
                row.execution = None
                row.look_at = None
                try:
                    if seen.state is not ExecutionState.SUCCEEDED:
                        raise ValueError(
                            seen.message or f"conversion {seen.state.value}"
                        )
                    if result is None:
                        raise ValueError(
                            read_error or "trace conversion produced no result"
                        )
                    if not result.ok:
                        raise ValueError(result.error or "trace conversion failed")
                    ordered = _topological_lanes(result.lanes)
                    async with db.begin_nested():
                        await db.execute(
                            sa.delete(TraceLane).where(TraceLane.group_id == gid)
                        )
                        db.add_all(
                            [
                                TraceLane(
                                    lane_id=lane.lane_id,
                                    group_id=gid,
                                    parent_lane_id=lane.parent_lane_id,
                                    agent_id=scrub(lane.agent_id)
                                    if lane.agent_id is not None
                                    else None,
                                    harness=lane.harness,
                                    native_digest=lane.native_digest,
                                    atif_digest=lane.atif_digest,
                                    event_count=lane.event_count,
                                    started_at=lane.started_at,
                                    ended_at=lane.ended_at,
                                    depth=depth,
                                )
                                for lane, depth in ordered
                            ]
                        )
                        await db.flush()
                except (ValueError, sa.exc.IntegrityError, sa.exc.DataError) as exc:
                    row.status = TraceGroupStatus.FAILED
                    row.failure = scrub(str(exc))
                    retire = _lane_digests(result) | checkpointed
                    if old_manifest:
                        retire.add(old_manifest)
                    if retire:
                        await remember_deleted_cas_roots(db, retire)
                else:
                    row.status = TraceGroupStatus.READY
                    row.failure = None
                    row.lane_count = len(ordered)
                    if old_manifest:
                        await remember_deleted_cas_roots(db, {old_manifest})
                await notify_trace_folder(db, row.folder_id)

        # Always close metering even with an empty handle so a rejected :run attempt
        # records NEVER_STARTED rather than staying open as running.
        await close_cloud_run(
            deps.sessions,
            deps.jobs,
            trace_conversion_attempt_key(group_id),
            exec_name,
        )
        await deps.named.delete_prefix(prefix)
