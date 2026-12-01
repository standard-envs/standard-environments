"""A campaign's open task finishes on a counted score its setup ran outside it, and a
campaign keeps one judge."""

from __future__ import annotations

from uuid import UUID

from campaigns_custom_api_support import (
    _publish,
)
from run_groups_api_support import USER, _children

from ge_api.db.tables import (
    CustomBenchmark,
    CustomBenchmarkTask,
    JobSubmission,
    SkillOverlay,
    Task,
    Trial,
)
from ge_api.testing import as_user

#: A judge record as a trial keeps one, other than the fixtures' task default.
OPUS_JUDGE = {"backend": "claude-code", "model": "claude-opus-5-5", "effort": "medium"}


async def _outside(
    client, session, source: dict, run: dict, task_ids, *, key: str = "outside"
) -> list[JobSubmission]:
    """A run group over `task_ids` launched on the benchmark outside any campaign, as
    Complete this round or a plain launch makes one; its jobs in that order."""
    created = await client.post(
        "/run-groups",
        json={
            **source,
            "selection": {
                "mode": "subset",
                "task_ids": [str(task_id) for task_id in task_ids],
            },
            "idempotency_key": key,
            "run": run,
        },
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    jobs = {job.task_id: job for job in await _children(session, created)}
    return [jobs[task_id] for task_id in task_ids]


async def _recorded(session, trial: Trial, **changes: object) -> None:
    """Rewrite what `trial` recorded about its setup, as another setup's run would."""
    trial.evaluation_config = {**trial.evaluation_config, **changes}
    await session.commit()


async def _other_benchmark(client, session, benchmark_id: str, task_id: UUID) -> str:
    """Publish a second Community benchmark containing the same task."""
    original = await session.get_one(CustomBenchmark, UUID(benchmark_id))
    task = await session.get_one(Task, task_id)
    another = CustomBenchmark(
        owner_id=original.owner_id,
        name="Outside score on another benchmark",
        domain_keys=original.domain_keys,
        capability_keys=original.capability_keys,
        taxonomy_version=original.taxonomy_version,
    )
    session.add(another)
    await session.flush()
    session.add(
        CustomBenchmarkTask(
            benchmark_id=another.benchmark_id,
            ordinal=0,
            task_id=task_id,
            task_digest=task.digest,
        )
    )
    await session.commit()
    result = str(another.benchmark_id)
    await _publish(client, result)
    return result


async def _private_overlay(session) -> str:
    """Store an owner-only overlay so the real launch freezes group privacy."""
    overlay = SkillOverlay(
        owner_id=USER,
        manifest_digest="sha256:" + "d" * 64,
        folders=["benchmark-skill"],
        file_count=1,
        unpacked_bytes=80,
        label="Private benchmark skill",
        owner_only=True,
    )
    session.add(overlay)
    await session.commit()
    return str(overlay.overlay_id)
