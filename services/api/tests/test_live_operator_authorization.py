"""Operator subjects follow committed account policy while an SSE stream stays open."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from fastapi import Request
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.db.tables.identity import Identity, IdentityDeletion, User
from ge_api.routers import live as live_router
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.live_changes import LIVE_KINDS, LiveWakes
from ge_api.services.user_roles import set_role
from ge_core.adapters.dev_identity import DevHeaderIdentity
from ge_core.ports.identity import Principal, Role


async def _revoke(factory, change: str) -> None:
    """Commit the policy mutation separately from the stream's sessions."""
    async with factory() as writer, writer.begin():
        if change == "demoted":
            await set_role(writer, "operator", Role.CONTRIBUTOR)
        elif change == "inactive":
            await writer.execute(
                sa.update(User)
                .where(User.user_id == "operator")
                .values(is_active=False)
            )
        elif change == "deleted":
            await writer.execute(sa.delete(User).where(User.user_id == "operator"))
        elif change == "tombstoned":
            writer.add(
                IdentityDeletion(
                    provider="workos",
                    subject="user_operator",
                    event_id="event_deleted",
                    deleted_at=datetime.now(UTC),
                )
            )
        else:
            await set_role(writer, "operator", Role.ADMIN)


async def _stream(
    isolated_engine, monkeypatch, role: Role, *, subjects=None, identity=None
):
    """Open a real stream with a durable operator and a future registry kind."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed, seed.begin():
        seed.add(User(user_id="operator", role=role))
        await seed.flush()
        seed.add(
            Identity(provider="workos", subject="user_operator", user_id="operator")
        )
    identity = identity or DatabasePrincipalRepository(factory)
    viewer = await identity.principal_for("operator")
    assert viewer is not None
    wakes = LiveWakes()
    monkeypatch.setattr(live_router, "live_wakes", wakes)
    monkeypatch.setattr(live_router, "BATCH_SECONDS", 0)
    monkeypatch.setitem(LIVE_KINDS, "other_operator", "operator")
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/live/stream",
            "headers": [],
            "app": SimpleNamespace(
                state=SimpleNamespace(
                    sessionmaker=factory,
                    services=SimpleNamespace(
                        identity=identity, runner=object(), runners={}
                    ),
                )
            ),
        },
        receive=AsyncMock(return_value={"type": "http.request", "body": b""}),
    )
    response = await live_router.stream_changes(
        request, viewer, s=subjects or ["docs", "docs_drafts", "other_operator"]
    )
    return factory, wakes, response.body_iterator


@pytest.mark.parametrize("role", [Role.ADMIN, Role.DEV])
@pytest.mark.parametrize("change", ["demoted", "inactive", "deleted", "tombstoned"])
async def test_operator_subjects_stop_after_committed_revocation(
    isolated_engine, monkeypatch, role, change
) -> None:
    """Revoked notices send no timing frame; blocked accounts hear no data."""
    factory, wakes, frames = await _stream(isolated_engine, monkeypatch, role)
    assert await anext(frames) == (
        'event: ready\ndata: ["docs", "docs_drafts", "other_operator"]\n\n'
    )
    await _revoke(factory, change)
    pending = asyncio.create_task(anext(frames))
    try:
        wakes.notify("docs_drafts")
        wakes.notify("other_operator")
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(asyncio.shield(pending), timeout=0.1)
        assert "docs_drafts" not in wakes._by_subject
        assert "other_operator" not in wakes._by_subject
        wakes.notify("docs")
        if change == "demoted":
            assert await asyncio.wait_for(pending, timeout=5) == 'data: ["docs"]\n\n'
            pending = asyncio.create_task(anext(frames))
        else:
            assert wakes._by_subject == {}
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(asyncio.shield(pending), timeout=0.1)
        wakes.wake_all()
        assert (
            await asyncio.wait_for(pending, timeout=5)
            == "event: heartbeat\ndata: {}\n\n"
        )
    finally:
        if not pending.done():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        await frames.aclose()
    assert wakes._by_subject == {}


@pytest.mark.parametrize("change", ["demoted", "inactive", "deleted", "tombstoned"])
async def test_operator_admission_is_fresh_when_ready_is_sent(
    isolated_engine, monkeypatch, change
) -> None:
    """A role changed after request auth cannot appear in the initial ready frame."""
    factory, _wakes, frames = await _stream(isolated_engine, monkeypatch, Role.DEV)
    await _revoke(factory, change)
    try:
        expected = '["docs"]' if change == "demoted" else "[]"
        assert await anext(frames) == f"event: ready\ndata: {expected}\n\n"
    finally:
        await frames.aclose()


async def test_operator_to_operator_role_change_keeps_private_subjects(
    isolated_engine, monkeypatch
) -> None:
    """A Dev promoted to Admin remains authorized for every operator registry kind."""
    factory, wakes, frames = await _stream(isolated_engine, monkeypatch, Role.DEV)
    await anext(frames)
    await _revoke(factory, "promoted")
    try:
        wakes.notify("docs_drafts")
        wakes.notify("other_operator")
        assert await anext(frames) == 'data: ["docs_drafts", "other_operator"]\n\n'
    finally:
        await frames.aclose()


@pytest.mark.parametrize("change", ["demoted", "tombstoned"])
async def test_reconnect_resync_revalidates_operator_subscriptions(
    isolated_engine, monkeypatch, change
) -> None:
    """A missed notice cannot bypass policy when the listener asks streams to resync."""
    factory, wakes, frames = await _stream(isolated_engine, monkeypatch, Role.DEV)
    await anext(frames)
    await _revoke(factory, change)
    try:
        wakes.resync()
        if change == "tombstoned":
            pending = asyncio.create_task(anext(frames))
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(asyncio.shield(pending), timeout=0.1)
            assert wakes._by_subject == {}
            wakes.wake_all()
            assert (
                await asyncio.wait_for(pending, timeout=5)
                == "event: heartbeat\ndata: {}\n\n"
            )
        else:
            assert await anext(frames) == "event: resync\ndata: {}\n\n"
            assert "docs_drafts" not in wakes._by_subject
            assert "other_operator" not in wakes._by_subject
    finally:
        await frames.aclose()


@pytest.mark.parametrize("change", ["demoted", "tombstoned"])
async def test_rejected_private_notices_preserve_the_existing_heartbeat_deadline(
    isolated_engine, monkeypatch, change
) -> None:
    """Discarded draft events neither emit a frame nor delay the heartbeat."""
    from ge_api.services import live_changes

    monkeypatch.setattr(live_changes, "HEARTBEAT_SECONDS", 0.4)
    factory, wakes, frames = await _stream(isolated_engine, monkeypatch, Role.DEV)
    await anext(frames)
    await _revoke(factory, change)
    loop = asyncio.get_running_loop()
    started = loop.time()
    notices = [
        loop.call_later(delay, wakes.notify, "docs_drafts") for delay in (0.1, 0.2, 0.3)
    ]
    try:
        assert (
            await asyncio.wait_for(anext(frames), timeout=0.55)
            == "event: heartbeat\ndata: {}\n\n"
        )
        assert loop.time() - started >= 0.2
    finally:
        for notice in notices:
            notice.cancel()
        await frames.aclose()


async def test_an_operator_only_stream_silently_loses_its_last_subject(
    isolated_engine, monkeypatch
) -> None:
    """A revoked last subject cannot expose private timing through closure or resync."""
    factory, wakes, frames = await _stream(
        isolated_engine,
        monkeypatch,
        Role.DEV,
        subjects=["docs_drafts", "other_operator"],
    )
    await anext(frames)
    await _revoke(factory, "demoted")
    pending = asyncio.create_task(anext(frames))
    try:
        wakes.notify("docs_drafts")
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(asyncio.shield(pending), timeout=0.1)
        wakes.resync()
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(asyncio.shield(pending), timeout=0.1)
        wakes.wake_all()
        assert (
            await asyncio.wait_for(pending, timeout=5)
            == "event: heartbeat\ndata: {}\n\n"
        )
    finally:
        if not pending.done():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        await frames.aclose()


async def test_dev_header_operator_uses_the_same_effective_role_as_request_auth(
    isolated_engine, monkeypatch
) -> None:
    """Local fixture role simulation keeps its operator grants despite a stored role."""
    identity = DevHeaderIdentity(
        principals={"operator": Principal(user_id="operator", role=Role.ADMIN)}
    )
    _factory, wakes, frames = await _stream(
        isolated_engine, monkeypatch, Role.CONTRIBUTOR, identity=identity
    )
    try:
        assert await anext(frames) == (
            'event: ready\ndata: ["docs", "docs_drafts", "other_operator"]\n\n'
        )
        wakes.notify("docs_drafts")
        assert await anext(frames) == 'data: ["docs_drafts"]\n\n'
    finally:
        await frames.aclose()


async def test_promotion_never_adds_an_unadmitted_operator_subject(
    isolated_engine, monkeypatch
) -> None:
    """A later role grant cannot widen the initially admitted subjects."""
    factory, wakes, frames = await _stream(
        isolated_engine, monkeypatch, Role.CONTRIBUTOR
    )
    await _revoke(factory, "promoted")
    try:
        assert await anext(frames) == 'event: ready\ndata: ["docs"]\n\n'
        wakes.notify("docs_drafts")
        wakes.notify("other_operator")
        wakes.notify("docs")
        assert await anext(frames) == 'data: ["docs"]\n\n'
    finally:
        await frames.aclose()
