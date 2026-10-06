"""Retained sharing requests stay owner-bounded across concurrent HTTP writes."""

import asyncio
from datetime import UTC, datetime

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_skill2env_portfolio import generated_task

from ge_api.db.tables import Task, User
from ge_api.db.tables.skill2env import Skill2EnvShareRequest
from ge_api.deps import get_session
from ge_api.testing import as_user
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Role


async def test_concurrent_sharing_preserves_retained_owner_quota(
    isolated_engine, api_app, client
):
    """One remaining slot admits one request without blocking other owners."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add_all(
            User(user_id=owner, role=Role.CONTRIBUTOR)
            for owner in ("dev-contributor", "dev-reviewer")
        )
        await seed.flush()
        task = await generated_task(seed, {})
        targets = [
            Task(
                org=task.org,
                name=f"fork-{owner}",
                digest="sha256:" + digest * 64,
                title="Private generated fork",
                contributor_id=owner,
                forked_from_digest=task.digest,
                visibility=TaskVisibility.PRIVATE,
                state=ReviewState.DRAFT,
            )
            for owner, digest in (("dev-contributor", "c"), ("dev-reviewer", "d"))
        ]
        seed.add_all(targets)
        now = datetime.now(UTC)
        seed.add_all(
            Skill2EnvShareRequest(
                owner_id=task.contributor_id,
                task_id=task.task_id,
                digest=task.digest,
                selected_trial_ids=[],
                status="pending" if index % 2 else "withdrawn",
                withdrawn_at=None if index % 2 else now,
            )
            for index in range(255)
        )
        await seed.commit()
    entered, release = asyncio.Event(), asyncio.Event()
    requests = 0

    async def request_session():
        """Pause the first flushed request before its transaction commits."""
        nonlocal requests
        requests += 1
        first = requests == 1
        async with factory() as current:
            try:
                yield current
                if first:
                    entered.set()
                    await asyncio.wait_for(release.wait(), 5)
                await current.commit()
            except BaseException:
                await current.rollback()
                raise

    api_app.dependency_overrides[get_session] = request_session
    path = f"/skill2env/tasks/{targets[0].task_id}/sharing-requests"
    headers = as_user("dev-contributor")
    pending = asyncio.create_task(client.post(path, headers=headers, json={}))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        refused = await asyncio.wait_for(client.post(path, headers=headers, json={}), 2)
        release.set()
        created = await asyncio.wait_for(pending, 5)
        assert [created.status_code, refused.status_code] == [201, 429]
        assert "in progress" in refused.json()["detail"]
        async with factory() as observer:
            retained = list(
                await observer.scalars(
                    sa.select(Skill2EnvShareRequest).where(
                        Skill2EnvShareRequest.owner_id == "dev-contributor"
                    )
                )
            )
            assert len(retained) == 256
            assert {row.status for row in retained} == {"pending", "withdrawn"}
        withdrawn = await client.post(
            f"/skill2env/sharing-requests/{created.json()['request_id']}/withdraw",
            headers=headers,
        )
        assert withdrawn.status_code == 200, withdrawn.text
        capped = await client.post(path, headers=headers, json={})
        assert capped.status_code == 429, capped.text
        assert "quota" in capped.json()["detail"]
        independent = await client.post(
            f"/skill2env/tasks/{targets[1].task_id}/sharing-requests",
            headers=as_user("dev-reviewer"),
            json={},
        )
        assert independent.status_code == 201, independent.text
    finally:
        release.set()
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
