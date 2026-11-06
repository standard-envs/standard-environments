import asyncio
import json
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from ge_core.source_token_channel import (
    PullToken,
    SourceTokenChannel,
    read_source_token_channel,
)

NOW = datetime(2026, 9, 10, tzinfo=UTC)
HOST = "trusted.pkg.dev"


def token(value="first", minutes=60):
    return PullToken(value, NOW + timedelta(minutes=minutes))


async def test_rotating_channel_is_private_and_removed_after_phase(tmp_path):
    clock = NOW
    renew = asyncio.Event()
    sleeping = asyncio.Event()

    async def sleep(delay):
        assert delay == 3000
        sleeping.set()
        await renew.wait()
        renew.clear()

    mint = AsyncMock(side_effect=[token(), token("second", 110)])
    async with SourceTokenChannel(
        HOST, mint, clock=lambda: clock, sleep=sleep
    ) as channel:
        path = channel.path
        assert path is not None
        assert not path.is_relative_to(tmp_path)
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
        assert read_source_token_channel(path, (HOST,), now=clock)[1].value == "first"
        await sleeping.wait()
        sleeping.clear()
        clock += timedelta(minutes=50)
        renew.set()
        await asyncio.wait_for(sleeping.wait(), 1)
        assert read_source_token_channel(path, (HOST,), now=clock)[1].value == "second"
        assert not path.with_suffix(".tmp").exists()
        assert mint.await_count == 2
    assert not path.parent.exists()


async def test_renewal_failure_retires_grant_and_records_phase_failure():
    """A failed mint retires its file before waking when unlink succeeds."""
    renew = asyncio.Event()
    attempted = asyncio.Event()
    calls = 0

    async def mint():
        nonlocal calls
        calls += 1
        if calls == 1:
            return token()
        attempted.set()
        raise RuntimeError("synthetic private provider detail")

    async def sleep(_):
        await renew.wait()

    async with SourceTokenChannel(
        HOST, mint, clock=lambda: NOW, sleep=sleep
    ) as channel:
        path = channel.path
        renew.set()
        await asyncio.wait_for(channel.failure.wait(), 1)
        assert attempted.is_set()
        assert channel.failed
        assert path is not None and not path.exists()
        with pytest.raises(RuntimeError, match="unavailable or invalid"):
            read_source_token_channel(path, (HOST,), now=NOW)


async def test_renewal_unlink_error_wakes_waiter_and_propagates(monkeypatch):
    """An unlink failure still wakes the phase and reaches the caller unchanged."""
    renew = asyncio.Event()
    calls = 0
    original_unlink = Path.unlink
    unlink_error = OSError("synthetic unlink failure")
    channel = None

    async def mint():
        """Fail only the explicitly released renewal."""
        nonlocal calls
        calls += 1
        if calls == 1:
            return token()
        raise RuntimeError("renewal failed")

    async def sleep(_):
        """Hold renewal until the token file exists."""
        await renew.wait()

    def fail_unlink(path, *args, **kwargs):
        """Fail retirement while verifying notification has not happened yet."""
        if channel is not None and path == channel.path:
            assert not channel.failed
            raise unlink_error
        return original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail_unlink)
    channel = SourceTokenChannel(HOST, mint, clock=lambda: NOW, sleep=sleep)
    await channel.__aenter__()
    try:
        assert channel.path is not None and channel.path.exists()
        renew.set()
        await asyncio.wait_for(channel.failure.wait(), 1)
        assert channel.failed and channel.path.exists()
        with pytest.raises(OSError) as caught:
            await channel.__aexit__(None, None, None)
        assert caught.value is unlink_error
    finally:
        if channel._task is not None:
            await asyncio.gather(channel._task, return_exceptions=True)
        if channel._directory is not None:
            channel._directory.cleanup()


async def test_cancellation_during_refresh_cannot_recreate_channel():
    renewing = asyncio.Event()
    cancelled = asyncio.Event()
    calls = 0

    async def mint():
        nonlocal calls
        calls += 1
        if calls == 1:
            return token()
        renewing.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    async def sleep(_):
        return

    async with SourceTokenChannel(
        HOST, mint, clock=lambda: NOW, sleep=sleep
    ) as channel:
        path = channel.path
        await asyncio.wait_for(renewing.wait(), 1)
    assert cancelled.is_set()
    assert path is not None and not path.parent.exists()


@pytest.mark.parametrize(
    "value",
    [token(minutes=10), PullToken("", NOW), PullToken("x", NOW.replace(tzinfo=None))],
)
async def test_initial_invalid_grant_cleans_private_directory(value):
    channel = SourceTokenChannel(HOST, AsyncMock(return_value=value), clock=lambda: NOW)
    with pytest.raises(
        RuntimeError, match="cannot refresh source registry authentication"
    ):
        await channel.__aenter__()
    assert channel.path is not None and not channel.path.parent.exists()


@pytest.mark.parametrize(
    "damage",
    ["host", "expired", "naive", "mode", "symlink", "malformed", "extra", "oversized"],
)
async def test_reader_refuses_invalid_or_untrusted_grants(damage):
    async with SourceTokenChannel(
        HOST, AsyncMock(return_value=token()), clock=lambda: NOW
    ) as channel:
        path = channel.path
        assert path is not None
        payload = json.loads(path.read_text())
        if damage == "host":
            payload["kwargs"]["host"] = "attacker.test"
        elif damage == "expired":
            payload["kwargs"]["expires_at"] = NOW.isoformat()
        elif damage == "naive":
            payload["kwargs"]["expires_at"] = NOW.replace(tzinfo=None).isoformat()
        elif damage == "extra":
            payload["env"]["AWS_SECRET_ACCESS_KEY"] = "must-not-forward"
        path.write_text(json.dumps(payload))
        if damage == "mode":
            path.chmod(0o644)
        elif damage == "symlink":
            target = path.with_suffix(".real")
            path.rename(target)
            path.symlink_to(target)
        elif damage == "malformed":
            path.write_text("synthetic-secret: invalid json")
        elif damage == "oversized":
            path.write_bytes(b"x" * (1024 * 1024 + 1))
        with pytest.raises(
            RuntimeError, match="^source registry token is unavailable or invalid$"
        ):
            read_source_token_channel(path, (HOST,), now=NOW)


async def test_body_exception_and_initial_cancellation_remove_files():
    channel = SourceTokenChannel(
        HOST, AsyncMock(return_value=token()), clock=lambda: NOW
    )
    with pytest.raises(RuntimeError, match="submit failed"):
        async with channel:
            raise RuntimeError("submit failed")
    assert channel.path is not None and not channel.path.parent.exists()

    started = asyncio.Event()

    async def mint():
        started.set()
        await asyncio.Event().wait()

    channel = SourceTokenChannel(HOST, mint)
    opening = asyncio.create_task(channel.__aenter__())
    await started.wait()
    opening.cancel()
    with pytest.raises(asyncio.CancelledError):
        await opening
    assert channel.path is not None and not channel.path.parent.exists()
