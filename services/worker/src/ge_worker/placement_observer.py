"""The run group's placement decision, advanced by one sibling's agent phase.

Only the agent phase decides; the grader inherits it (ticket 164 KTD3)."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Sequence
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables import JobSubmission
from ge_core.gcp_batch.placement import (
    EligibleCandidate,
    PlacementCandidate,
    is_zero_wave,
    quota_paced_payload,
)
from ge_core.ports.runner import SettledPlacement
from ge_worker import store

logger = logging.getLogger(__name__)

#: Zone-level outcomes: the candidate is exhausted only once the runner leaves it.
_ZONE_OUTCOMES = frozenset({"stockout", "not_offered", "stalled_zone"})
#: A region-level stall; the runner has already left this candidate (KTD3).
_STALLED = "stalled"
#: Only the agent phase decides placement; the grader inherits it (KTD3).
_AGENT_PHASE = "agent"


class PlacementDecisionObserver:
    """The worker's `PlacementObserver`: cancel intent in, group advancement out."""

    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        *,
        job_id: UUID,
        placements: Sequence[PlacementCandidate],
        group_eligible_from: (
            Callable[
                [int, int, int | None],
                Awaitable[tuple[EligibleCandidate | None, str | None, float, float]],
            ]
            | None
        ) = None,
    ) -> None:
        self._sessionmaker = sessionmaker
        self._job_id = job_id
        self._placements = list(placements)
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
        """An agent start beyond the durable decision moves the group there (R4); a
        start behind it learns the settled candidate under the decision's row lock.
        A confirmed zero wave is always returned too, vetoing creation (fpFEQ)."""
        if phase != _AGENT_PHASE:
            return None
        # Forward-only in the store: a start at or behind the decision is a no-op.
        settled = await self._advance(candidate_index, region, zone, left_after=None)
        if settled is None:
            # No fit for the group from here still leaves the decision where a
            # sibling put it; a start behind that must follow it (Greptile r6).
            settled = await self._current()
        if settled is None:
            return None
        if is_zero_wave(settled.quota_paced):
            return settled
        if settled.candidate_index <= candidate_index:
            return None
        return settled

    async def attempt_ended(
        self,
        candidate_index: int,
        attempt: int,
        outcome: str,
        reason_code: str | None,
        *,
        phase: str,
        next_candidate_index: int | None = None,
    ) -> SettledPlacement | None:
        """The runner proposes; the group's sized decision (index and machine type)
        is returned so the proposing runner follows it instead of splitting."""
        if phase != _AGENT_PHASE:
            return None
        if outcome in _ZONE_OUTCOMES:
            return None
        if outcome != _STALLED:
            return None
        target = (
            candidate_index + 1
            if next_candidate_index is None
            else next_candidate_index
        )
        if not 0 <= target < len(self._placements):
            return None
        candidate = self._placements[target]
        zone = candidate.zones[0] if candidate.zones else None
        return await self._advance(target, candidate.region, zone, left_after=outcome)

    async def current_placement(self) -> SettledPlacement | None:
        """The runner re-reads this after every await that precedes a bound create."""
        return await self._current()

    async def _current(self) -> SettledPlacement | None:
        """The group's stored decision as it stands, without moving it."""
        async with self._sessionmaker() as session:
            await self._resolve_group(session)
            if self._group_id is None:
                return None
            current = await store.placement_decision(
                session, self._group_id, for_update=False
            )
        if current is None:
            return None
        return SettledPlacement(
            current.candidate_index, current.machine_type, current.quota_paced
        )

    async def _resolve_group(self, session: AsyncSession) -> None:
        if self._group_resolved:
            return
        membership = await store.run_group_membership(session, self._job_id)
        self._group_id = membership[0] if membership is not None else None
        self._group_resolved = True

    async def _advance(
        self, target: int, region: str, zone: str | None, *, left_after: str | None
    ) -> SettledPlacement | None:
        """Move the group forward, or refresh its wave pacing in place (180);
        returns where the group now sits, or None when nothing currently fits."""
        async with self._sessionmaker() as session:
            await self._resolve_group(session)
            if self._group_id is None:
                return None
            machine_type: str | None = None
            quota_paced: dict[str, Any] | None = None
            if self._group_eligible_from is not None:
                # The runner sized its target for one VM; the group needs room for all.
                vm_count = await store.run_group_vm_count(session, self._group_id)
                # A routine re-check (no stall) keeps the current candidate if it
                # still has any room; only a real stall goes hunting elsewhere (183).
                prefer_index = target if left_after is None else None
                (
                    fitted,
                    unfit_metric,
                    unfit_headroom,
                    unfit_limit,
                ) = await self._group_eligible_from(target, vm_count, prefer_index)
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
                if fitted.index != target:
                    target = fitted.index
                    region = fitted.region
                    zone = fitted.zones[0] if fitted.zones else None
                # A wave whose region hasn't changed still needs its shape and
                # pacing refreshed atomically (fo7jA); `advance_placement_decision`
                # below never touches a same-or-lower index, so this has its own call.
                # Locked (fobSs): an unlocked read here raced a sibling's own
                # advance and returned a decision this transaction then stomped.
                current = await store.placement_decision(
                    session, self._group_id, for_update=True
                )
                if current is not None and current.candidate_index == target:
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
                        current = await store.placement_decision(
                            session, self._group_id
                        )
                    await session.commit()
                    if (shape_changed or pacing_changed) and current is not None:
                        self._log_pacing(target, region, quota_paced)
                    return (
                        SettledPlacement(
                            current.candidate_index,
                            current.machine_type,
                            current.quota_paced,
                        )
                        if current is not None
                        else None
                    )
            moved = await store.advance_placement_decision(
                session,
                group_id=self._group_id,
                candidate_index=target,
                region=region,
                zone=zone,
                decided_by_job_id=self._job_id,
                machine_type=machine_type,
                quota_paced=quota_paced,
            )
            current = await store.placement_decision(session, self._group_id)
            await session.commit()
        settled = (
            SettledPlacement(
                current.candidate_index, current.machine_type, current.quota_paced
            )
            if current is not None
            else SettledPlacement(target, machine_type, quota_paced)
        )
        if moved:
            logger.info(
                "run group %s placement moved to candidate %s (%s) after %s on %s",
                self._group_id,
                target,
                region,
                left_after or "zone exhaustion",
                self._job_id,
            )
            if quota_paced is not None:
                self._log_pacing(target, region, quota_paced)
        return settled

    async def _persist_waiting(
        self,
        session: AsyncSession,
        group_id: UUID,
        vm_count: int,
        metric: str | None,
        headroom: float = 0.0,
        limit: float = 0.0,
    ) -> None:
        """No candidate fits even one VM: record it once so the log and the UI
        badge don't spin every ~25s while the group waits (180). `metric` is
        whatever `binding_metric` confirmed (or `UNKNOWN_METRIC` for an
        inconclusive sweep) — never a bare None standing in for either
        (fobSx, fobSv, fodP3). `headroom`/`limit` are that same binding row's
        real numbers, not a fabricated zero (fpFES)."""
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
