"""An admin's publish opens a custom benchmark to every signed-in account: read, run
and fork, never edit; the owner's own changes wait for an admin."""

import sqlalchemy as sa
from skill2env_support import stamp_historical_unapproved_tasks
from test_custom_benchmarks_api import (
    OWNER,
    _benchmark_with_forks,
)

from ge_api.db.tables import (
    LeaderboardModelSettings,
    PublicBenchmark,
    PublicBenchmarkPart,
)
from ge_api.testing import as_user

ADMIN = "dev-admin"
LAB = "dev-lab"


async def _publish(client, benchmark_id, *, user=ADMIN, published=True):
    """Publish or unpublish over the API and return the response."""
    action = "publish" if published else "unpublish"
    return await client.post(
        f"/custom-benchmarks/{benchmark_id}/{action}", headers=as_user(user)
    )


#: The refusal a share, a publish or a published append gives an unapproved member.
UNAPPROVED = "Generated tasks require security approval before sharing this benchmark."


async def _awaiting_review(session, task, job) -> None:
    """Record *task* as a generated version whose security review has not passed."""
    from test_benchmark_sharing_generated import (
        Skill2EnvGeneration,
        Skill2EnvSource,
        Skill2EnvTaskOrigin,
    )

    source = Skill2EnvSource(owner_id=OWNER, manifest_digest=task.digest, snapshot={})
    session.add(source)
    await session.flush()
    generation = Skill2EnvGeneration(
        job_id=job.job_id,
        source_id=source.source_id,
        owner_id=OWNER,
        idempotency_key=str(task.task_id),
        options={},
    )
    session.add(generation)
    await session.flush()
    session.add(
        Skill2EnvTaskOrigin(
            task_id=task.task_id,
            digest=task.digest,
            generation_id=generation.generation_id,
        )
    )
    await stamp_historical_unapproved_tasks(session, task)


async def _published_setup(session, client) -> str:
    """A published benchmark with a saved model setup."""
    benchmark_id, _ = await _benchmark_with_forks(session, client, 1)
    await _publish(client, benchmark_id)
    session.add(
        LeaderboardModelSettings(
            custom_benchmark_id=benchmark_id,
            kind="benchmark",
            created_by=OWNER,
            definition={"task_ids": [], "task_families": {}},
        )
    )
    await session.flush()
    return benchmark_id


async def _list(client, benchmark_id, *, user=ADMIN, listed=True):
    """List or unlist over the API and return the response."""
    action = "list" if listed else "unlist"
    return await client.post(
        f"/custom-benchmarks/{benchmark_id}/{action}", headers=as_user(user)
    )


async def _counts(session) -> tuple[int, int]:
    """How many listings and stored documents exist."""
    listings = await session.scalar(
        sa.select(sa.func.count()).select_from(PublicBenchmark)
    )
    parts = await session.scalar(
        sa.select(sa.func.count()).select_from(PublicBenchmarkPart)
    )
    return listings, parts
