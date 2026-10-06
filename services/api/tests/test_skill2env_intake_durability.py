"""Aborted source writes stay durably owner-charged across request rollback."""

import asyncio
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_skill2env_intake_feedback import _configure, _zip

from ge_api.db.tables import User
from ge_api.db.tables.skill2env import Skill2EnvSource
from ge_api.deps import get_session
from ge_api.services import skill2env as intake
from ge_api.testing import as_user
from ge_core.plugins.skill2env import sources
from ge_core.ports.identity import Role


@pytest.mark.parametrize("failure", ["cancelled", "storage", "request-commit"])
async def test_aborted_snapshot_remains_durably_owner_charged(
    isolated_engine, api_app, client, bundle_storage, tmp_path, monkeypatch, failure
):
    """Aborted CAS writes retain owner quota across request rollback."""
    services = _configure(api_app, tmp_path)
    monkeypatch.setattr(sources, "get_settings", lambda: services.settings)
    monkeypatch.setattr(intake, "_MAX_OWNER_SOURCE_ROWS", 32)
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id="dev-contributor", role=Role.CONTRIBUTOR))
        await seed.commit()

    async def request_session():
        """Use independent transactions and force the final request commit to fail."""
        async with factory() as current:
            try:
                yield current
                if failure == "request-commit":
                    raise OSError("request commit unavailable")
                await current.commit()
            except BaseException:
                await current.rollback()
                raise

    api_app.dependency_overrides[get_session] = request_session
    original = bundle_storage.put_dir_layered
    written = []

    async def failed_write(directory):
        """Finish the real immutable write before reproducing the failing boundary."""
        result = await original(directory)
        written.append(result.digest)
        if failure == "cancelled":
            raise asyncio.CancelledError
        if failure == "storage":
            raise OSError("storage acknowledgement unavailable")
        return result

    monkeypatch.setattr(bundle_storage, "put_dir_layered", failed_write)
    archive = _zip(
        {"code-review/SKILL.md": "---\nname: code-review\n---\nReview code.\n"}
    )
    error = RuntimeError if failure == "cancelled" else OSError
    with pytest.raises(error):
        await client.post(
            "/skill2env/sources/upload",
            content=archive,
            headers=as_user("dev-contributor"),
        )
    assert len(written) == 1
    async with factory() as observer:
        rows = list(await observer.scalars(sa.select(Skill2EnvSource)))
        assert len(rows) == 1
        assert rows[0].owner_id == "dev-contributor"
        assert rows[0].manifest_digest == written[0]
        assert rows[0].snapshot["size_bytes"] > 0
    assert await bundle_storage.exists(written[0])
    refused = await client.post(
        "/skill2env/sources/upload",
        content=archive,
        headers=as_user("dev-contributor"),
    )
    assert refused.status_code == 429, refused.text
    assert len(written) == 1


async def test_durable_snapshot_keeps_owner_lock_through_cas(
    isolated_engine, api_app, client, bundle_storage, tmp_path, monkeypatch
):
    """Durable source accounting preserves admission until the original CAS ends."""
    services = _configure(api_app, tmp_path)
    monkeypatch.setattr(sources, "get_settings", lambda: services.settings)
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add_all(
            User(user_id=owner, role=Role.CONTRIBUTOR)
            for owner in ("dev-contributor", "dev-reviewer")
        )
        await seed.commit()

    async def request_session():
        """Give concurrent HTTP requests independent PostgreSQL transactions."""
        async with factory() as current:
            try:
                yield current
                await current.commit()
            except BaseException:
                await current.rollback()
                raise

    api_app.dependency_overrides[get_session] = request_session
    entered, release = asyncio.Event(), asyncio.Event()
    original = bundle_storage.put_dir_layered
    writes = []

    async def paused_write(directory):
        """Pause only the first immutable write after its source row is committed."""
        writes.append(directory)
        if len(writes) == 1:
            entered.set()
            await asyncio.wait_for(release.wait(), 5)
        return await original(directory)

    preview = AsyncMock(wraps=sources.preview_upload)
    monkeypatch.setattr(sources, "preview_upload", preview)
    monkeypatch.setattr(bundle_storage, "put_dir_layered", paused_write)
    archive = _zip(
        {"code-review/SKILL.md": "---\nname: code-review\n---\nReview code.\n"}
    )
    pending = asyncio.create_task(
        client.post(
            "/skill2env/sources/upload",
            content=archive,
            headers=as_user("dev-contributor"),
        )
    )
    try:
        await asyncio.wait_for(entered.wait(), 5)
        async with factory() as observer:
            rows = list(await observer.scalars(sa.select(Skill2EnvSource)))
            assert len(rows) == 1
            assert rows[0].owner_id == "dev-contributor"
            assert rows[0].snapshot["size_bytes"] > 0
        refused = await asyncio.wait_for(
            client.post(
                "/skill2env/sources/upload",
                content=archive,
                headers=as_user("dev-contributor"),
            ),
            2,
        )
        assert refused.status_code == 429, refused.text
        assert "in progress" in refused.json()["detail"]
        assert preview.await_count == len(writes) == 1
        independent = await asyncio.wait_for(
            client.post(
                "/skill2env/sources/upload",
                content=archive,
                headers=as_user("dev-reviewer"),
            ),
            2,
        )
        assert independent.status_code == 200, independent.text
        assert preview.await_count == len(writes) == 2
        release.set()
        response = await asyncio.wait_for(pending, 5)
        assert response.status_code == 200, response.text
    finally:
        release.set()
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
