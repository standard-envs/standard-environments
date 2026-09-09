"""Postgres authority precedes the S3 mirror and all AWS allocation calls."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables.aws_batch import (
    AwsAllocation,
    AwsAllocationInstance,
    AwsAllocationSlot,
)
from ge_api.db.tables.jobs import JobSubmission
from ge_api.db.tables.run_groups import RunGroup
from ge_core.aws_batch.capacity import AllocationJournal
from ge_core.aws_batch.models import AllocationIntent


class PostgresAllocationJournal:
    def __init__(
        self, sessions: async_sessionmaker[AsyncSession], mirror: AllocationJournal
    ):
        self.sessions, self.mirror = sessions, mirror

    async def create(self, intent: AllocationIntent) -> None:
        async with self.sessions() as session:
            group = await session.get(RunGroup, intent.group_id)
            if group is None and intent.slot_ids != [intent.group_id]:
                raise ValueError("allocation scope has no run group or standalone job")
            # Advisory locks serialize competing intents without touching the
            # job row, which the polling worker already holds FOR UPDATE (248).
            for job_id in sorted(intent.slot_ids):
                await session.execute(
                    sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                    {"key": f"aws-allocation/{job_id}"},
                )
            jobs = list(
                await session.scalars(
                    sa.select(JobSubmission.job_id)
                    .where(JobSubmission.job_id.in_(intent.slot_ids))
                    .order_by(JobSubmission.job_id)
                )
            )
            if set(jobs) != set(intent.slot_ids):
                raise ValueError("allocation references missing jobs")
            previous = list(
                await session.scalars(
                    sa.select(AwsAllocation)
                    .join(AwsAllocationSlot)
                    .where(
                        AwsAllocationSlot.job_id.in_(jobs),
                        AwsAllocationSlot.phase == intent.phase,
                        AwsAllocationSlot.active.is_(True),
                    )
                )
            )
            # Superseded (job_id, allocation_id) pairs: demoted to inactive so
            # the partial unique index admits one live intent per job+phase.
            superseded: set[tuple[UUID, UUID]] = set()
            for prior in previous:
                prior_intent = self._intent(prior)
                shared = set(jobs) & set(prior_intent.slot_ids)
                for job_id in shared:
                    if not prior_intent.permits_fallback(job_id, intent.deadline):
                        raise ValueError("execution already has an acquisition intent")
                superseded.update((job_id, prior.allocation_id) for job_id in shared)
            if superseded:
                # Demote superseded rows before staging the new active one; the
                # unique index sees both writes at flush time.
                await session.execute(
                    sa.update(AwsAllocationSlot)
                    .where(
                        sa.tuple_(
                            AwsAllocationSlot.job_id, AwsAllocationSlot.allocation_id
                        ).in_(superseded)
                    )
                    .values(active=False)
                )
            row = AwsAllocation(
                allocation_id=intent.id,
                group_id=group.group_id if group else None,
                standalone_job_id=None if group else intent.group_id,
                phase=intent.phase,
                region=intent.region,
                state=intent.state,
                deadline=intent.deadline,
                settled_at=intent.settled_at,
                vcpus=intent.resources.vcpus,
                memory_mib=intent.resources.memory_mib,
                disk_gib=intent.resources.disk_gib,
                errors=intent.errors,
                slots=[
                    AwsAllocationSlot(job_id=job_id, phase=intent.phase, ordinal=i)
                    for i, job_id in enumerate(intent.slot_ids)
                ],
            )
            session.add(row)
            await session.commit()
        await self.mirror.create(intent)

    async def settle(self, intent: AllocationIntent) -> None:
        async with self.sessions() as session:
            result = await session.execute(
                sa.update(AwsAllocation)
                .where(AwsAllocation.allocation_id == intent.id)
                .values(
                    state=intent.state,
                    settled_at=intent.settled_at,
                    errors=intent.errors,
                )
                .returning(AwsAllocation.allocation_id)
            )
            if result.scalar_one_or_none() is None:
                raise ValueError("allocation has no write-ahead record")
            if intent.instance_ids:
                await session.execute(
                    insert(AwsAllocationInstance)
                    .values(
                        [
                            {
                                "allocation_id": intent.id,
                                "ordinal": i,
                                "instance_id": instance,
                            }
                            for i, instance in enumerate(intent.instance_ids)
                        ]
                    )
                    .on_conflict_do_nothing()
                )
            await session.commit()
        await self.mirror.settle(intent)

    @staticmethod
    def _intent(row: AwsAllocation) -> AllocationIntent:
        return AllocationIntent.model_validate(
            {
                "id": row.allocation_id,
                "group_id": row.group_id or row.standalone_job_id,
                "phase": row.phase,
                "region": row.region,
                "state": row.state,
                "deadline": row.deadline,
                "settled_at": row.settled_at,
                "resources": {
                    "vcpus": row.vcpus,
                    "memory_mib": row.memory_mib,
                    "disk_gib": row.disk_gib,
                },
                "slot_ids": [slot.job_id for slot in row.slots],
                "instance_ids": [instance.instance_id for instance in row.instances],
                "instance_types": [],
                "subnets": {},
                "errors": row.errors,
            }
        )

    async def lookup(self, job_id: UUID, phase: str) -> AllocationIntent | None:
        async with self.sessions() as session:
            row = await session.scalar(
                sa.select(AwsAllocation)
                .join(
                    AwsAllocationSlot,
                    AwsAllocationSlot.allocation_id == AwsAllocation.allocation_id,
                )
                .where(
                    AwsAllocationSlot.job_id == job_id,
                    AwsAllocationSlot.phase == phase,
                    AwsAllocationSlot.active.is_(True),
                )
                .order_by(AwsAllocation.created_at.desc())
                .limit(1)
            )
            return self._intent(row) if row is not None else None

    async def intents(self) -> AsyncIterator[AllocationIntent]:
        offset = 0
        while True:
            async with self.sessions() as session:
                rows = list(
                    await session.scalars(
                        sa.select(AwsAllocation)
                        .order_by(AwsAllocation.created_at, AwsAllocation.allocation_id)
                        .offset(offset)
                        .limit(100)
                    )
                )
                intents = [self._intent(row) for row in rows]
            for intent in intents:
                yield intent
            if len(intents) < 100:
                return
            offset += 100


class RegistryRefreshLock:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]):
        self.sessions = sessions

    @asynccontextmanager
    async def __call__(self):
        async with self.sessions() as session, session.begin():
            await session.execute(
                sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                {"key": "aws-registry-credential-refresh"},
            )
            yield
