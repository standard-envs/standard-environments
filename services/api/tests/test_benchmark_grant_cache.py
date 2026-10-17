"""Granting a benchmark refreshes an already cached task authorization denial."""

import sqlalchemy as sa
from test_custom_benchmarks_api import OWNER, STRANGER, _benchmark_with_forks

from ge_api.db.tables import Task, User
from ge_api.services import task_share_invalidation
from ge_api.services.trial_stream_auth_cache import TrialStreamAuthorizationCache
from ge_api.services.visibility import visible_to
from ge_api.testing import as_user
from ge_core.ports.identity import Principal, Role


async def test_grant_refreshes_cached_task_denial(client, session, users, monkeypatch):
    """A successful share immediately replaces a cached denial with real DB access."""
    benchmark_id, tasks = await _benchmark_with_forks(session, client, 1)
    task_id = tasks[0].task_id
    await session.execute(
        sa.update(User)
        .where(User.user_id == STRANGER)
        .values(email="recipient@example.com")
    )
    cache = TrialStreamAuthorizationCache(ttl_seconds=3600)
    monkeypatch.setattr(
        task_share_invalidation, "trial_stream_authorization_cache", cache
    )
    principal = Principal(user_id=STRANGER, role=Role.CONTRIBUTOR)
    checks = 0

    async def check():
        """Query the actual task visibility rule for the prospective recipient."""
        nonlocal checks
        checks += 1
        return bool(
            await session.scalar(
                sa.select(
                    sa.exists().where(Task.task_id == task_id, visible_to(principal))
                )
            )
        )

    key = (STRANGER, task_id)
    assert await cache.authorize(key, check) is False
    assert await cache.authorize(key, check) is False
    assert checks == 1
    response = await client.put(
        f"/custom-benchmarks/{benchmark_id}/shares",
        headers=as_user(OWNER),
        json={"email": "recipient@example.com", "can_edit": False},
    )
    assert response.status_code == 204, response.text
    assert await check() is True
    assert checks == 2
    assert await cache.authorize(key, check) is True
    assert checks == 3
    assert await cache.authorize(key, check) is True
    assert checks == 3
