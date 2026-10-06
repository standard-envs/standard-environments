"""Owner intake capacity and transaction admission before any snapshot I/O."""

import asyncio
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker
from starlette.requests import Request
from test_skill2env_intake_feedback import _configure, _configure_gcp, _zip

from ge_api.db.tables import User
from ge_api.db.tables.skill2env import Skill2EnvSource
from ge_api.routers import skill2env
from ge_api.services import skill2env as intake
from ge_api.testing import as_user
from ge_core.plugins.skill2env import sources
from ge_core.ports.identity import Principal, Role


async def _snapshots(storage, services, monkeypatch):
    """Create the immutable snapshots through the real bounded parser and CAS writer."""
    monkeypatch.setattr(sources, "get_settings", lambda: services.settings)
    return await sources.preview_upload(
        storage,
        _zip(
            {
                f"{name}/SKILL.md": f"---\nname: {name}\n---\nReview code.\n"
                for name in ("one", "two")
            }
        ),
    )


@pytest.mark.parametrize("route", ["github", "upload", "skillhub"])
@pytest.mark.parametrize("backend", ["docker", "gcpbatch"])
@pytest.mark.parametrize(
    "capacity", ["rows", "bytes", "missing", "string", "negative", "oversize"]
)
async def test_owner_capacity_refuses_before_source_io(
    client,
    api_app,
    users,
    session,
    bundle_storage,
    tmp_path,
    monkeypatch,
    route,
    capacity,
    backend,
):
    """Exhausted source capacity refuses every write route before its first I/O."""
    services = (_configure_gcp if backend == "gcpbatch" else _configure)(
        api_app, tmp_path
    )
    snapshots = await _snapshots(bundle_storage, services, monkeypatch)
    (services.settings.bundle_root / "skill2env-intake").rmdir()
    count = 225 if capacity == "rows" else 2 if capacity == "bytes" else 8
    for i in range(count):
        snapshot = snapshots[i % 2].model_dump(mode="json")
        if capacity == "missing":
            snapshot.pop("size_bytes")
        elif capacity in {"string", "negative", "oversize"}:
            snapshot["size_bytes"] = {
                "string": "0",
                "negative": -1,
                "oversize": 10**20,
            }[capacity]
        session.add(
            Skill2EnvSource(
                owner_id="dev-contributor",
                manifest_digest=snapshots[i % 2].manifest_digest,
                snapshot=snapshot,
            )
        )
    await session.flush()
    if capacity == "bytes":
        monkeypatch.setattr(
            intake, "_MAX_OWNER_SOURCE_BYTES", 128 * 1024**2 + 1, raising=False
        )
    boundaries = []
    for name in ("preview_github", "preview_upload", "preview_skillhub"):
        mock = AsyncMock(return_value=[])
        monkeypatch.setattr(sources, name, mock)
        boundaries.append(mock)
    cas = AsyncMock(wraps=bundle_storage.put_dir_layered)
    monkeypatch.setattr(bundle_storage, "put_dir_layered", cas)
    stream = AsyncMock()

    async def unread_stream(self):
        """Record an upload body read that quota rejection must prevent."""
        await stream()
        yield b"unread upload"

    if route == "upload":
        monkeypatch.setattr(Request, "stream", unread_stream)
    kwargs = (
        {"content": b"unread upload"}
        if route == "upload"
        else {"json": {"url": "https://github.com/demo/skills"}}
        if route == "github"
        else {"json": {"path": "demo"}}
    )
    response = await client.post(
        f"/skill2env/sources/{route}", headers=as_user("dev-contributor"), **kwargs
    )
    assert response.status_code == 429, response.text
    assert "source" in response.json()["detail"]
    for boundary in [*boundaries, cas, stream]:
        boundary.assert_not_awaited()
    assert not (services.settings.bundle_root / "skill2env-intake").exists()
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(Skill2EnvSource))
        == count
    )


async def test_concurrent_intake_uses_committed_owner_capacity(
    isolated_engine, api_app, bundle_storage, tmp_path, monkeypatch
):
    """Independent PostgreSQL sessions refuse overlap and recheck committed usage."""
    services = _configure_gcp(api_app, tmp_path)
    snapshots = await _snapshots(bundle_storage, services, monkeypatch)
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add_all(
            [User(user_id=owner, role=Role.CONTRIBUTOR) for owner in ("owner", "other")]
        )
        await seed.flush()
        await intake.store_sources(seed, "owner", [snapshots[0]] * 223)
        await seed.commit()
    entered, release = asyncio.Event(), asyncio.Event()

    async def preview(storage, url, path, *, before_store):
        """Hold the first preview while another database session attempts intake."""
        if url.endswith("first"):
            entered.set()
            await release.wait()
        await before_store(snapshots)
        return snapshots

    monkeypatch.setattr(sources, "preview_github", preview)

    async def invoke(session, owner, suffix):
        """Invoke the route with an independent authenticated database session."""
        return await skill2env.github_source(
            skill2env.GitHubPreview(url=f"https://github.com/demo/{suffix}"),
            Principal(user_id=owner, role=Role.CONTRIBUTOR),
            session,
            bundle_storage,
            services,
        )

    async with factory() as first, factory() as competing, factory() as other:
        pending = asyncio.create_task(invoke(first, "owner", "first"))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            with pytest.raises(HTTPException) as refusal:
                await asyncio.wait_for(invoke(competing, "owner", "overlap"), 2)
            assert refusal.value.status_code == 429
            await competing.rollback()
            assert len((await invoke(other, "other", "independent"))["items"]) == 2
            await other.commit()
            release.set()
            assert len((await pending)["items"]) == 2
            await first.commit()
            with pytest.raises(HTTPException) as refusal:
                await invoke(competing, "owner", "after-commit")
            assert refusal.value.status_code == 429
            assert "quota" in refusal.value.detail
            await competing.rollback()
            assert (
                await competing.scalar(
                    sa.select(sa.func.count())
                    .select_from(Skill2EnvSource)
                    .where(Skill2EnvSource.owner_id == "owner")
                )
                == 225
            )
            assert (
                len((await invoke(competing, "other", "after-release"))["items"]) == 2
            )
            await competing.rollback()
        finally:
            release.set()
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
