"""Confirmation admission leaves database capacity for unrelated API requests."""

import asyncio
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from ge_api.db.tables import Analysis
from ge_api.deps import get_api_config, get_current_user, get_session
from ge_api.routers import analyses
from ge_api.settings import get_api_settings
from ge_core.models.user import Role
from ge_core.ports.identity import Principal


@pytest.mark.parametrize("fail_cleanup", [False, True])
async def test_confirmation_capacity_is_checked_before_auth_or_db(
    api_app, client, isolated_engine, monkeypatch, fail_cleanup
):
    """Blocked deletions leave one connection; excess requests never authenticate."""
    engine = create_async_engine(
        isolated_engine.url, pool_size=3, max_overflow=0, pool_timeout=0.2
    )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    ready, release = asyncio.Event(), asyncio.Event()
    calls = {"auth": 0, "session": 0, "delete": 0}
    row = Analysis(
        analysis_id=uuid4(),
        target_kind="jobs",
        producer="run-analysis@0.4.0",
        status="failed",
    )

    async def principal():
        """Record admission to identity resolution."""
        calls["auth"] += 1
        return Principal(user_id="operator", role=Role.ADMIN)

    async def session():
        """Use the actual bounded pool for admitted confirmations."""
        calls["session"] += 1
        async with factory() as db:
            yield db

    async def lookup(*args):
        """An already-authorized finished row isolates confirmation admission."""
        return row, None

    async def cleanup(db, *args):
        """Hold the deletion transaction across slow remote file cleanup."""
        calls["delete"] += 1
        ordinal = calls["delete"]
        if ordinal <= 2:
            await db.execute(sa.text("SELECT 1"))
            if ordinal == 2:
                ready.set()
            await release.wait()
            if fail_cleanup and ordinal == 1:
                raise RuntimeError("file cleanup failed")
        return [row.analysis_id]

    api_app.dependency_overrides[get_current_user] = principal
    api_app.dependency_overrides[get_session] = session
    api_app.dependency_overrides[get_api_config] = lambda: (
        get_api_settings().model_copy(
            update={"database_pool_size": 3, "database_max_overflow": 0}
        )
    )
    monkeypatch.setattr(analyses, "_analysis", lookup)
    monkeypatch.setattr(analyses, "delete_analysis", cleanup)
    path = f"/analyses/{row.analysis_id}/delete"
    pending = [
        asyncio.create_task(client.post(path, json={"preview_token": "t"}))
        for _ in range(2)
    ]
    try:
        await asyncio.wait_for(ready.wait(), 5)
        refused = await client.post(path, json={"preview_token": "t"})
        assert refused.status_code == 429
        assert refused.headers["retry-after"] == "30"
        assert calls == {"auth": 2, "session": 2, "delete": 2}
        async with factory() as unrelated:
            assert await unrelated.scalar(sa.text("SELECT 42")) == 42
    finally:
        release.set()
        await asyncio.gather(*pending, return_exceptions=True)
        await engine.dispose()
    retried = await client.post(path, json={"preview_token": "t"})
    assert retried.status_code == 200


async def test_single_connection_configuration_refuses_before_auth(api_app, client):
    """A finite pool must leave capacity for traffic outside deletion."""

    async def forbidden_auth():
        """Admission must fail before any identity database lookup."""
        pytest.fail("authentication ran despite unavailable deletion capacity")

    api_app.dependency_overrides[get_current_user] = forbidden_auth
    api_app.dependency_overrides[get_api_config] = lambda: (
        get_api_settings().model_copy(
            update={"database_pool_size": 1, "database_max_overflow": 0}
        )
    )
    response = await client.post(
        f"/analyses/{uuid4()}/delete", json={"preview_token": "t"}
    )
    assert response.status_code == 503
