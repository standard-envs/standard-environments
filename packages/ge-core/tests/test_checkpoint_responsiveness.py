"""Native checkpoint I/O keeps the event loop responsive through cancellation."""

import asyncio
import threading

import pytest

from ge_core import plugin_session as runtime
from ge_core.adapters.local_storage import LocalFileStorage


@pytest.fixture
def blocked_mask(tmp_path, monkeypatch):
    """Pause real masking until the event loop permits its filesystem work to finish."""
    home = tmp_path / "home"
    trace = home / ".codex/sessions/rollout.jsonl"
    trace.parent.mkdir(parents=True)
    trace.write_text('{"answer":"retained", "token":"secret-value"}\n')
    entered, release = threading.Event(), threading.Event()
    responsive = []
    mask = runtime.mask_native

    def paused(*args, **kwargs):
        """A short wait models a blocking large trace while retaining real masking."""
        entered.set()
        responsive.append(release.wait(0.5))
        return mask(*args, **kwargs)

    monkeypatch.setattr(runtime, "mask_native", paused)
    monkeypatch.setattr(runtime, "_converter", lambda *args: None)
    return home, entered, release, responsive


async def test_checkpoint_masking_allows_event_loop_progress(tmp_path, blocked_mask):
    """The loop can service a callback while checkpoint masking is still running."""
    home, entered, release, responsive = blocked_mask

    async def heartbeat():
        """Release the filesystem worker from an event-loop task."""
        assert await asyncio.to_thread(entered.wait, 2)
        release.set()

    pulse = asyncio.create_task(heartbeat())
    storage = LocalFileStorage(tmp_path / "cas")
    try:
        saved, artifacts = await runtime.checkpoint(
            storage, home, tmp_path, "codex", "fixture", ("secret-value",)
        )
        await pulse
    finally:
        release.set()
        await asyncio.gather(pulse, return_exceptions=True)
    assert responsive == [True]
    restored = tmp_path / "restored"
    await storage.materialise_dir(saved, restored)
    contents = (restored / artifacts[0]["path"]).read_text()
    assert "retained" in contents
    assert "secret-value" not in contents
    assert not list(tmp_path.glob("checkpoint-*"))


async def test_cancelled_checkpoint_waits_for_masking_before_cleanup(
    tmp_path, blocked_mask
):
    """Cancellation cannot delete the staging directory while its worker writes it."""
    home, entered, release, _ = blocked_mask
    storage = LocalFileStorage(tmp_path / "cas")
    active = asyncio.create_task(
        runtime.checkpoint(
            storage, home, tmp_path, "codex", "fixture", ("secret-value",)
        )
    )
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        active.cancel()
        await asyncio.sleep(0)
        assert not active.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await active
        assert not list(tmp_path.glob("checkpoint-*"))
    finally:
        release.set()
        await asyncio.gather(active, return_exceptions=True)
