"""The run group's placement decision, re-ranked by one sibling's agent phase.

Only the agent phase decides; the grader inherits it (ticket 164 KTD3). Every
phase and solo job records zone stock-outs, which the ranker reads."""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Protocol
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables import JobSubmission
from ge_core.gcp_batch.gpus import gpu_of
from ge_core.gcp_batch.placement import (
    EligibleCandidate,
    PlacementCandidate,
    is_zero_wave,
    quota_paced_payload,
)
from ge_core.ports.runner import SettledPlacement
from ge_worker import store

logger = logging.getLogger(__name__)

#: A region-level stall; the runner has already left this candidate (KTD3).
_STALLED = "stalled"
#: A failed insert marks its zone and shape; a hold there clears the mark.
_STOCKOUT, _HELD = "stockout", "held"
#: Only the agent phase decides placement; the grader inherits it (KTD3).
_AGENT_PHASE = "agent"


class GroupPick(Protocol):
    """The ranked candidate for the group, or `binding_metric`'s verdict on a miss."""

    async def __call__(
        self,
        start: int,
        vm_count: int,
        prefer_index: int | None = None,
        *,
        avoid: int | None = None,
        stockouts: Mapping[tuple[str, str], datetime] | None = None,
    ) -> tuple[EligibleCandidate | None, str | None, float, float]: ...


def _settled(
    decision: store.PlacementDecision, gpu_shapes: frozenset[str]
) -> SettledPlacement:
    """The decision as this job reads it: in a group mixing GPU and CPU tasks, a
    shape this job cannot place on names no shape, so it follows the index only."""
    shape = decision.machine_type
    foreign = (
        shape not in gpu_shapes
        if gpu_shapes
        else shape is not None and gpu_of(shape) is not None
    )
    return SettledPlacement(
        decision.candidate_index, None if foreign else shape, decision.quota_paced
    )


class PlacementDecisionObserver:
    """Read operator intent and settle placement for the group."""

    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        *,
        job_id: UUID,
        placements: Sequence[PlacementCandidate],
        group_eligible_from: GroupPick,
    ) -> None:
        self._sessionmaker = sessionmaker
        self._job_id = job_id
        self._placements = list(placements)
        #: This job's GPU shapes (its candidates are GPU-only); empty for a CPU job.
        #: Agent-phase shapes suffice (review, PR 641): only the agent phase is ever
        #: handed a decision; `attempt_started`/`attempt_ended` answer None to the
        #: grader, and the runner reads `current_placement` in the agent phase only.
        self._gpu_shapes = frozenset(
            m for c in self._placements for m in c.machine_types if gpu_of(m)
        )
        self._group_eligible_from = group_eligible_from
        self._group_id: UUID | None = None
        self._group_resolved = False

    async def cancel_requested(self) -> bool:
        async with self._sessionmaker() as session:
            requested = await session.scalar(
                sa.select(JobSubmission.cancel_requested_at).where(
                    JobSubmission.job_id == self._job_id
                )
            )
        return requested is not None

    async def group_cancelled_at(self) -> datetime | None:
        """Read the current group's cancel without stamping the job."""
        async with self._sessionmaker() as session:
            return await session.scalar(
                sa.select(store.current_group_cancel_at())
                .select_from(JobSubmission)
                .where(JobSubmission.job_id == self._job_id)
            )

    async def group_paused_at(self) -> datetime | None:
        """Read the current pause time for this job's group."""
        async with self._sessionmaker() as session:
            return await session.scalar(
                sa.select(store.current_group_pause_at())
                .select_from(JobSubmission)
                .where(JobSubmission.job_id == self._job_id)
            )

    async def attempt_started(
        self,
        candidate_index: int,
        region: str,
        zone: str | None,
        machine_type: str,
        attempt: int,
        *,
        phase: str,
    ) -> SettledPlacement | None:
        """Re-rank from the group's own decision; answer it when it differs from this
        start in index (either direction) or shape, or is a zero wave (fpFEQ)."""
        if phase != _AGENT_PHASE:
            return None
        settled = await self._decide(candidate_index, left=None, at=(region, zone))
        if settled is None:
            # No fit for the group still leaves the decision where a sibling put
            # it; a start elsewhere must follow it (Greptile r6).
            settled = await self._current()
        if settled is None:
            return None
        if is_zero_wave(settled.quota_paced):
            return settled
        if settled.candidate_index != candidate_index:
            return settled
        if settled.machine_type not in (None, machine_type):
            return settled  # same candidate, refreshed shape: the runner follows it
        return None

    async def attempt_ended(
        self,
        candidate_index: int,
        attempt: int,
        outcome: str,
        reason_code: str | None,
        *,
        phase: str,
        next_candidate_index: int | None = None,
        zone: str | None = None,
        machine_type: str | None = None,
    ) -> SettledPlacement | None:
        """Zone outcomes only mark or clear stock evidence; the agent phase's
        candidate-left report (`stalled`) re-ranks the group away from it."""
        if outcome in (_STOCKOUT, _HELD) and zone and machine_type:
            await self._note_stock(outcome, zone, machine_type, reason_code)
            return None
        if phase != _AGENT_PHASE or outcome != _STALLED:
            return None
        # The declared-order target only matters without capacity data.
        start = (
            candidate_index + 1
            if next_candidate_index is None
            else next_candidate_index
        )
        if not 0 <= start < len(self._placements):
            start = candidate_index
        return await self._decide(start, left=candidate_index)

    async def current_placement(self) -> SettledPlacement | None:
        """The runner re-reads this after every await that precedes a bound create."""
        return await self._current()

    async def _note_stock(
        self, outcome: str, zone: str, machine_type: str, reason_code: str | None
    ) -> None:
        async with self._sessionmaker() as session:
            if outcome == _STOCKOUT:
                await store.record_zone_stockout(
                    session,
                    zone=zone,
                    machine_type=machine_type,
                    reason_code=reason_code or outcome,
                    job_id=self._job_id,
                )
            else:
                await store.clear_zone_stockout(
                    session, zone=zone, machine_type=machine_type
                )
            await session.commit()

    async def _current(self) -> SettledPlacement | None:
        """The group's stored decision as it stands, without moving it."""
        async with self._sessionmaker() as session:
            await self._resolve_group(session)
            if self._group_id is None:
                return None
            current = await store.placement_decision(
                session, self._group_id, for_update=False
            )
        return None if current is None else _settled(current, self._gpu_shapes)

    async def _resolve_group(self, session: AsyncSession) -> None:
        if self._group_resolved:
            return
        membership = await store.run_group_membership(session, self._job_id)
        self._group_id = membership[0] if membership is not None else None
        self._group_resolved = True

    async def _decide(
        self,
        start: int,
        *,
        left: int | None,
        at: tuple[str, str | None] | None = None,
    ) -> SettledPlacement | None:
        """Re-rank, then move the decision by compare-and-swap or refresh it in place
        (180); `left` is a stall's candidate, which must still be the decision."""
        async with self._sessionmaker() as session:
            await self._resolve_group(session)
            if self._group_id is None:
                return None
            seen = await store.placement_decision(
                session, self._group_id, for_update=False
            )
            if seen is None:
                return None
            if left is not None and seen.candidate_index != left:
                return _settled(
                    seen, self._gpu_shapes
                )  # a stale report: the group already moved
            vm_count = await store.run_group_vm_count(session, self._group_id)
            stockouts = await store.recent_zone_stockouts(session)
            # A stall avoids its candidate; a re-check prefers the decision (183).
            # Without capacity data the pick is declared order, forward only (R4).
            (
                fitted,
                unfit_metric,
                unfit_headroom,
                unfit_limit,
            ) = await self._group_eligible_from(
                start if left is not None else max(start, seen.candidate_index),
                vm_count,
                seen.candidate_index if left is None else None,
                avoid=left,
                stockouts=stockouts,
            )
            if fitted is None:
                await self._persist_waiting(
                    session,
                    self._group_id,
                    vm_count,
                    unfit_metric,
                    unfit_headroom,
                    unfit_limit,
                )
                await session.commit()
                return None
            machine_type = fitted.machine_type
            quota_paced = quota_paced_payload(fitted, vm_count)
            # Every write is guarded on the index this locked read returns (fobSs).
            current = await store.placement_decision(
                session, self._group_id, for_update=True
            )
            if current is None or current.candidate_index != seen.candidate_index:
                await session.commit()
                return None if current is None else _settled(current, self._gpu_shapes)
            target, region = fitted.index, fitted.region
            zone = fitted.zones[0] if fitted.zones else None
            if at is not None and target == start:
                region, zone = at  # the runner's own start is where it placed (R4)
            if target == current.candidate_index:
                shape_changed = current.machine_type != machine_type
                pacing_changed = current.quota_paced != quota_paced
                if shape_changed or pacing_changed:
                    await store.update_placement_pacing(
                        session,
                        group_id=self._group_id,
                        candidate_index=target,
                        quota_paced=quota_paced,
                        machine_type=machine_type if shape_changed else None,
                    )
                    current = await store.placement_decision(session, self._group_id)
                await session.commit()
                if (shape_changed or pacing_changed) and current is not None:
                    self._log_pacing(target, region, quota_paced)
                return None if current is None else _settled(current, self._gpu_shapes)
            moved = await store.move_placement_decision(
                session,
                group_id=self._group_id,
                expected_index=current.candidate_index,
                candidate_index=target,
                region=region,
                zone=zone,
                decided_by_job_id=self._job_id,
                machine_type=machine_type,
                quota_paced=quota_paced,
            )
            after = await store.placement_decision(session, self._group_id)
            await session.commit()
        if moved:
            logger.info(
                "run group %s placement moved from candidate %s to %s (%s) after "
                "%s on %s",
                self._group_id,
                current.candidate_index,
                target,
                region,
                "a stall" if left is not None else "a re-rank",
                self._job_id,
            )
            if quota_paced is not None:
                self._log_pacing(target, region, quota_paced)
        return None if after is None else _settled(after, self._gpu_shapes)

    async def _persist_waiting(
        self,
        session: AsyncSession,
        group_id: UUID,
        vm_count: int,
        metric: str | None,
        headroom: float = 0.0,
        limit: float = 0.0,
    ) -> None:
        """Record a confirmed zero wave once (180) with `binding_metric`'s real
        metric, headroom and limit (fobSx, fobSv, fodP3, fpFES)."""
        current = await store.placement_decision(session, group_id, for_update=False)
        if current is None:
            return
        waiting = {
            "metric": metric,
            "headroom": headroom,
            "limit": limit,
            "wave_size": 0,
            "group_size": vm_count,
        }
        if current.quota_paced == waiting:
            return
        await store.update_placement_pacing(
            session,
            group_id=group_id,
            candidate_index=current.candidate_index,
            quota_paced=waiting,
        )
        logger.warning(
            "run group %s: no configured region currently has room for even one "
            "of the %s VMs needed; check the project's CPUS_ALL_REGIONS quota and "
            "each region's CPU/INSTANCES/boot-disk quota, then this group resumes",
            self._group_id,
            vm_count,
        )

    def _log_pacing(
        self, target: int, region: str, quota_paced: dict[str, Any] | None
    ) -> None:
        if quota_paced is None:
            logger.info(
                "run group %s: quota pressure cleared at candidate %s (%s); "
                "placing every VM at once",
                self._group_id,
                target,
                region,
            )
            return
        logger.info(
            "run group %s: quota-paced by %s (limit %.0f, %.0f available "
            "now) in %s; placing %s of %s VMs at a time — raise %s to place more "
            "at once",
            self._group_id,
            quota_paced["metric"],
            quota_paced["limit"],
            quota_paced["headroom"],
            region,
            quota_paced["wave_size"],
            quota_paced["group_size"],
            quota_paced["metric"],
        )
