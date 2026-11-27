"""A benchmark Harbor-checks sweep: one enqueue per ended job, and who may press."""

from __future__ import annotations

from uuid import UUID, uuid4

import sqlalchemy as sa
from run_groups_api_support import _digest
from test_harbor_checks_api import _claude

from ge_api.db.tables import (
    CustomBenchmark,
    CustomBenchmarkTask,
    JobSubmission,
    PluginSettings,
    Task,
)
from ge_api.services.gate import GATE_KIND
from ge_core.models.task import TaskProvenance


def _patch_lane(monkeypatch) -> None:
    """Admit every sweep task on a fixed lane, as the single-task press tests do."""

    async def admit(selection, *, task, gateway=None, **_kwargs):
        """Return the lane the press asked for, with the estate a Batch job stores."""
        return selection.provider, {"project_id": "p", "region": "r"}

    monkeypatch.setattr("ge_api.services.harbor_check_sweeps.resolve_sandbox", admit)


async def _admin_pick(session, user_id: str) -> None:
    """The admin-saved Harbor checks pick, not the presser's own row."""
    credential = await _claude(session, user_id, pick=False)
    session.add(
        PluginSettings(
            plugin="harbor-checks",
            launch="admins",
            agent="claude-code",
            model="anthropic/claude-sonnet-5-5",
            picked_model="claude-sonnet-5-5",
            credential_id=credential.credential_id,
            agent_options={},
        )
    )
    await session.flush()


async def _jobs(session) -> list[JobSubmission]:
    """Every gate job this test has queued."""
    return list(
        await session.scalars(
            sa.select(JobSubmission).where(JobSubmission.kind == GATE_KIND)
        )
    )


async def _return_async(value):
    """Return *value* from an async stub."""
    return value


async def _attach_members(session, benchmark_id: UUID, tasks: list[Task]) -> None:
    """Attach *tasks* in order as current members of *benchmark_id*."""
    await session.flush()
    for ordinal, task in enumerate(tasks):
        session.add(
            CustomBenchmarkTask(
                benchmark_id=benchmark_id,
                ordinal=ordinal,
                task_id=task.task_id,
                task_digest=task.digest,
            )
        )


async def _custom_benchmark(
    session, owner_id: str, name: str, *, count: int = 2
) -> tuple[UUID, list[Task]]:
    """A custom benchmark owned by *owner_id* holding *count* tasks."""
    tasks = []
    for index in range(count):
        task = Task(
            task_id=uuid4(),
            org=f"bench-{name}",
            name=f"task-{index}",
            version=1,
            digest=_digest(f"{name}-task-{index}"),
            archive_digest=_digest(f"{name}-bundle-{index}"),
            contributor_id=owner_id,
            title=f"{name} {index}",
            domain="testing",
            visibility="private",
            provenance=TaskProvenance.CONTRIBUTED,
            difficulty="medium",
            category="coding",
        )
        session.add(task)
        tasks.append(task)
    benchmark = CustomBenchmark(
        benchmark_id=uuid4(),
        owner_id=owner_id,
        name=name,
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        taxonomy_version="v1",
    )
    session.add(benchmark)
    await _attach_members(session, benchmark.benchmark_id, tasks)
    return benchmark.benchmark_id, tasks
