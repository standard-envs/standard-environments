"""Bounded regional acquisition; a quota observation is never an allocation."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Protocol
from uuid import UUID

from ge_core.aws_batch.models import (
    AdmissionResult,
    AllocationIntent,
    FleetResult,
    RegionalCapacity,
    Resources,
)

logger = logging.getLogger(__name__)


def error_code(exc: BaseException) -> str:
    """botocore's ClientError carries the AWS code under response.Error.Code."""
    error = getattr(exc, "response", {}).get("Error", {})
    return error.get("Code") or type(exc).__name__


class AllocationJournal(Protocol):
    async def create(self, intent: AllocationIntent) -> None: ...
    async def settle(self, intent: AllocationIntent) -> None: ...
    async def lookup(self, job_id: UUID, phase: str) -> AllocationIntent | None: ...
    def intents(self) -> AsyncIterator[AllocationIntent]: ...


class FleetClient(Protocol):
    async def acquire(self, intent: AllocationIntent) -> FleetResult: ...
    async def terminate(self, region: str, instance_ids: list[str]) -> None: ...


def ranked_candidates(
    candidates: Sequence[RegionalCapacity],
    home_region: str,
) -> list[RegionalCapacity]:
    return sorted(
        (
            c
            for c in candidates
            if c.available_instances and c.instance_types and c.subnets
        ),
        key=lambda c: (
            -c.recent_success_rate,
            c.startup_seconds,
            -c.available_instances,
            c.region != home_region,
            c.region,
        ),
    )


def split_demand(
    slots: Sequence[UUID],
    candidates: Sequence[RegionalCapacity],
) -> list[tuple[RegionalCapacity, list[UUID]]]:
    remaining = list(slots)
    slices = []
    for index, candidate in enumerate(candidates):
        if not remaining:
            break
        capacity = sum(c.available_instances for c in candidates[index:])
        share = max(
            1,
            (len(remaining) * candidate.available_instances + capacity - 1) // capacity,
        )
        count = min(share, candidate.available_instances, len(remaining))
        slices.append((candidate, remaining[:count]))
        remaining = remaining[count:]
    return slices


class CapacityAcquirer:
    def __init__(
        self,
        fleet: FleetClient,
        journal: AllocationJournal,
        *,
        seconds: float = 30,
        home_region: str = "us-east-2",
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.fleet, self.journal = fleet, journal
        self.seconds, self.home_region, self.clock = seconds, home_region, clock
        self._pending: set[asyncio.Task[FleetResult]] = set()

    async def _request(self, intent: AllocationIntent) -> FleetResult:
        try:
            result = await self.fleet.acquire(intent)
        except Exception as exc:
            intent.state, intent.errors = "unknown", [error_code(exc)]
            logger.error(
                "acquisition %s in %s failed: %s: %s",
                intent.id,
                intent.region,
                intent.errors[0],
                exc,
            )
            await self.journal.settle(intent)
            raise
        intent.instance_ids = result.instance_ids
        intent.settled_at = self.clock()
        intent.errors = result.errors
        intent.state = (
            "acquired"
            if len(result.instance_ids) >= len(intent.slot_ids)
            else "partial"
        )
        await self.journal.settle(intent)
        if self.clock() >= intent.deadline:
            await self.fleet.terminate(intent.region, result.instance_ids)
            intent.state = "released"
            await self.journal.settle(intent)
            return FleetResult(errors=["acquisition_deadline"])
        return result

    def _retain(self, task: asyncio.Task[FleetResult]) -> None:
        self._pending.add(task)

        def done(completed: asyncio.Task[FleetResult]) -> None:
            self._pending.discard(completed)
            if not completed.cancelled():
                completed.exception()

        task.add_done_callback(done)

    async def acquire(
        self,
        group_id: UUID,
        slots: Sequence[UUID],
        resources: Resources,
        candidates: Sequence[RegionalCapacity],
        *,
        phase: str = "agent",
        deadline: datetime | None = None,
    ) -> AdmissionResult:
        if len(set(slots)) != len(slots):
            raise ValueError("execution slots must be unique")
        if phase not in ("agent", "grader"):
            raise ValueError("invalid execution phase")
        latest = self.clock() + timedelta(seconds=min(30, self.seconds))
        deadline = min(deadline, latest) if deadline is not None else latest
        outstanding = list(slots)
        result = AdmissionResult()
        eligible = ranked_candidates(candidates, self.home_region)
        while outstanding and eligible and self.clock() < deadline:
            requests = {}
            for candidate, selected in split_demand(outstanding, eligible):
                intent = AllocationIntent(
                    group_id=group_id,
                    phase="agent" if phase == "agent" else "grader",
                    region=candidate.region,
                    slot_ids=selected,
                    resources=resources,
                    deadline=deadline,
                    instance_types=candidate.instance_types,
                    subnets=candidate.subnets,
                    offerings=candidate.offerings,
                )
                for slot in selected:
                    result.allocation_ids[slot] = intent.id
                try:
                    async with asyncio.timeout(
                        max(0, (deadline - self.clock()).total_seconds())
                    ):
                        await self.journal.create(intent)
                except Exception:
                    result.unknown.extend(selected)
                    continue
                if self.clock() >= deadline:
                    intent.state = "released"
                    await self.journal.settle(intent)
                    break
                task = asyncio.create_task(self._request(intent))
                self._retain(task)
                requests[task] = intent
            if not requests:
                break
            done, pending = await asyncio.wait(
                requests,
                timeout=max(0, (deadline - self.clock()).total_seconds()),
            )
            remaining_capacity = {c.region: c.available_instances for c in eligible}
            for task, intent in requests.items():
                for slot in intent.slot_ids:
                    result.allocation_ids[slot] = intent.id
                remaining_capacity[intent.region] = 0
                if task in pending:
                    result.unknown.extend(intent.slot_ids)
                    continue
                try:
                    response = task.result()
                except Exception as exc:
                    result.unknown.extend(intent.slot_ids)
                    for slot in intent.slot_ids:
                        result.unknown_reasons[slot] = error_code(exc)
                    continue
                if len(response.instance_ids) >= len(intent.slot_ids):
                    candidate = next(c for c in eligible if c.region == intent.region)
                    remaining_capacity[intent.region] = (
                        candidate.available_instances - len(intent.slot_ids)
                    )
                for slot, instance in zip(
                    intent.slot_ids, response.instance_ids, strict=False
                ):
                    result.assignments[slot] = (intent.region, instance)
                excess = response.instance_ids[len(intent.slot_ids) :]
                if excess:
                    await self.fleet.terminate(intent.region, excess)
            outstanding = [
                s
                for s in outstanding
                if s not in result.assignments and s not in result.unknown
            ]
            eligible = [
                c.model_copy(
                    update={"available_instances": remaining_capacity[c.region]}
                )
                for c in eligible
                if remaining_capacity[c.region] > 0
            ]
        result.refused = [slot for slot in outstanding if slot not in result.unknown]
        return result
