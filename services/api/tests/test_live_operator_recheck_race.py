"""Operator streams whose later re-check races a committed revocation, held until the
test releases it."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field

import pytest
from test_live_operator_authorization import (
    _HANG_GUARD_S,
    _quiet_timer,  # noqa: F401 -- fixture
    _revoke,
    _stream,
)

from ge_api.routers import live as live_router
from ge_api.services.live_changes import LIVE_KINDS, LiveWakes
from ge_api.services.user_roles import set_role
from ge_core.ports.identity import Role


@dataclass
class _Rechecks:
    """The stream's later re-checks, held until `release` is set; `entered` marks one
    started and `narrowed` the subscription cut to an answer."""

    entered: asyncio.Event = field(default_factory=asyncio.Event)
    release: asyncio.Event = field(default_factory=asyncio.Event)
    narrowed: asyncio.Event = field(default_factory=asyncio.Event)

    # Review finding shown invalid: each test installs the hold after its ready frame
    # and makes one re-check before answer(), so the first events are that re-check's.
    async def answer(self, pending: asyncio.Task[str]) -> None:
        """Release the re-check once it starts; no frame goes out before it narrows."""
        await asyncio.wait_for(self.entered.wait(), timeout=_HANG_GUARD_S)
        assert not pending.done()
        self.release.set()
        await asyncio.wait_for(self.narrowed.wait(), timeout=_HANG_GUARD_S)
        assert not pending.done()


def _rechecks(monkeypatch, wakes: LiveWakes) -> _Rechecks:
    """Hold the open stream's re-checks from here on and mark each narrowing."""
    held = _Rechecks()
    refresh, restrict = live_router.refresh_privileged_subjects, wakes.restrict

    async def gated(*args, **kwargs):
        """Wait for the test's release, then run the real re-check."""
        held.entered.set()
        await held.release.wait()
        return await refresh(*args, **kwargs)

    def marked(stream, subjects):
        """Narrow the subscription, then mark that it happened."""
        restrict(stream, subjects)
        held.narrowed.set()

    monkeypatch.setattr(live_router, "refresh_privileged_subjects", gated)
    monkeypatch.setattr(wakes, "restrict", marked)
    return held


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
    held = _rechecks(monkeypatch, wakes)
    await _revoke(factory, change)
    pending = asyncio.create_task(anext(frames))
    try:
        wakes.notify("docs_drafts")
        wakes.notify("other_operator")
        await held.answer(pending)
        assert "docs_drafts" not in wakes._by_subject
        assert "other_operator" not in wakes._by_subject
        wakes.notify("docs")
        if change == "demoted":
            assert (
                await asyncio.wait_for(pending, timeout=_HANG_GUARD_S)
                == 'data: ["docs"]\n\n'
            )
            pending = asyncio.create_task(anext(frames))
        else:
            assert wakes._by_subject == {}
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(asyncio.shield(pending), timeout=0.1)
        wakes.wake_all()
        assert (
            await asyncio.wait_for(pending, timeout=_HANG_GUARD_S)
            == "event: heartbeat\ndata: {}\n\n"
        )
    finally:
        if not pending.done():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        await frames.aclose()
    assert wakes._by_subject == {}


@pytest.mark.parametrize("change", ["demoted", "tombstoned"])
async def test_reconnect_resync_revalidates_operator_subscriptions(
    isolated_engine, monkeypatch, change
) -> None:
    """A missed notice cannot bypass policy when the listener asks streams to resync."""
    factory, wakes, frames = await _stream(isolated_engine, monkeypatch, Role.DEV)
    await anext(frames)
    held = _rechecks(monkeypatch, wakes)
    await _revoke(factory, change)
    try:
        wakes.resync()
        if change == "tombstoned":
            # Review finding shown invalid: the re-check stays held on purpose, so
            # the account check refusing the tombstoned account is the only narrowing
            # and leaves no subjects; a released re-check could keep the public ones.
            pending = asyncio.create_task(anext(frames))
            await asyncio.wait_for(held.narrowed.wait(), timeout=_HANG_GUARD_S)
            assert not pending.done()
            assert wakes._by_subject == {}
            wakes.wake_all()
            assert (
                await asyncio.wait_for(pending, timeout=_HANG_GUARD_S)
                == "event: heartbeat\ndata: {}\n\n"
            )
        else:
            held.release.set()
            assert await anext(frames) == "event: resync\ndata: {}\n\n"
            assert "docs_drafts" not in wakes._by_subject
            assert "other_operator" not in wakes._by_subject
    finally:
        await frames.aclose()


async def test_owner_demotion_restricts_activity_but_keeps_operator_subjects(
    isolated_engine, monkeypatch
) -> None:
    """A Dev may still hear operator changes but not owner-only activity."""
    monkeypatch.setitem(LIVE_KINDS, "other_owner", "owner")
    factory, wakes, frames = await _stream(
        isolated_engine,
        monkeypatch,
        Role.ADMIN,
        subjects=["activity", "docs_drafts", "other_owner"],
    )
    assert await anext(frames) == (
        'event: ready\ndata: ["activity", "docs_drafts", "other_owner"]\n\n'
    )
    held = _rechecks(monkeypatch, wakes)
    async with factory() as writer, writer.begin():
        await set_role(writer, "operator", Role.DEV)
    pending = asyncio.create_task(anext(frames))
    try:
        wakes.notify("activity")
        wakes.notify("other_owner")
        await held.answer(pending)
        assert "activity" not in wakes._by_subject
        assert "other_owner" not in wakes._by_subject
        wakes.notify("docs_drafts")
        assert (
            await asyncio.wait_for(pending, timeout=_HANG_GUARD_S)
            == 'data: ["docs_drafts"]\n\n'
        )
    finally:
        if not pending.done():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        await frames.aclose()


async def test_owner_only_stream_reauthenticates_revoked_credentials(
    isolated_engine, monkeypatch
) -> None:
    """An owner-only subscription stops when the account becomes inactive."""
    factory, wakes, frames = await _stream(
        isolated_engine, monkeypatch, Role.ADMIN, subjects=["activity"]
    )
    assert await anext(frames) == 'event: ready\ndata: ["activity"]\n\n'
    held = _rechecks(monkeypatch, wakes)
    await _revoke(factory, "inactive")
    pending = asyncio.create_task(anext(frames))
    try:
        wakes.notify("activity")
        await held.answer(pending)
        assert "activity" not in wakes._by_subject
    finally:
        if not pending.done():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        await frames.aclose()
