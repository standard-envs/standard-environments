"""The in-VM live publication loop survives a failing tick (414)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from uuid import uuid4

import pytest

from ge_core.gcp_batch.objects import LocalNamedObjectStore
from ge_core.live.vm import VmLivePublication

pytestmark = pytest.mark.usefixtures("private_umask")


class _FlakyPublication(VmLivePublication):
    def __init__(self, *args, stop: asyncio.Event, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.calls = 0
        self._stop = stop

    async def tick(self) -> int:
        self.calls += 1
        if self.calls == 1:
            raise RuntimeError("object store hiccup")
        self._stop.set()
        return 0


async def test_a_failing_tick_does_not_end_the_publication_loop(tmp_path: Path) -> None:
    stop = asyncio.Event()
    publication = _FlakyPublication(
        LocalNamedObjectStore(tmp_path / "bucket"),
        job_id=uuid4(),
        phase="agent",
        output_dir=tmp_path / "out",
        harbor_log=tmp_path / "harbor.log",
        scrub=lambda text: text,
        poll_seconds=0.01,
        stop=stop,
    )
    await asyncio.wait_for(publication.run(stop), timeout=5)
    assert publication.calls == 2


async def test_the_agent_vm_pushes_a_stream_that_opens_on_the_task_instruction(
    tmp_path: Path,
) -> None:
    """446: a batch lane's preview is the object the VM pushes; it must carry the
    request, found through the trial config Harbor writes on the VM."""
    import json

    from ge_core.live_relay import LiveRelayReader

    job_id = uuid4()
    output = tmp_path / "out" / "jobs" / str(job_id)
    trial = output / "task__abc"
    (trial / "agent").mkdir(parents=True)
    task = tmp_path / "task"
    task.mkdir()
    (task / "instruction.md").write_text("Fix the failing parser test.\n")
    (trial / "config.json").write_text(
        json.dumps(
            {
                "task": {"path": str(task)},
                "trial_name": trial.name,
                "agent": {"name": "claude-code", "model_name": "claude-haiku-4-5"},
            }
        )
    )
    fixture = Path(__file__).parent / "fixtures" / "claude-code-2.1.190-stream.jsonl"
    (trial / "agent" / "claude-code.txt").write_text(fixture.read_text())
    store = LocalNamedObjectStore(tmp_path / "bucket")
    publication = VmLivePublication(
        store,
        job_id=job_id,
        phase="agent",
        output_dir=output,
        harbor_log=tmp_path / "harbor.log",
        scrub=lambda text: text,
        poll_seconds=0.01,
    )

    await publication.tick()

    reader = LiveRelayReader(store, job_id=job_id, phase="agent")
    steps, _ = await reader.steps(trial.name, after_sequence=0, after_step=0)
    assert (steps[0]["step_id"], steps[0]["source"]) == (1, "user")
    assert steps[0]["message"] == "Fix the failing parser test.\n"
    assert steps[1]["source"] == "agent"


class _ObservedPublication(VmLivePublication):
    """Expose publication attempts without requiring a cloud object store."""

    def __init__(self, *args, **kwargs) -> None:
        """Retain a queue of snapshots for event synchronization."""
        super().__init__(*args, **kwargs)
        self.snapshots: asyncio.Queue[tuple[str, str]] = asyncio.Queue()

    async def tick(self) -> int:
        """Record the source content visible to each publication attempt."""
        source = self._output_dir / "trial" / "agent" / "stream"
        await self.snapshots.put(
            (
                source.read_text() if source.exists() else "",
                self._harbor_log.read_text() if self._harbor_log.exists() else "",
            )
        )
        return 0


async def test_native_publication_stays_idle_and_follows_new_output(
    tmp_path: Path,
) -> None:
    """Absent output, atomic replacement and Harbor logs each wake publication."""
    stop = asyncio.Event()
    output = tmp_path / "jobs" / "output"
    publication = _ObservedPublication(
        LocalNamedObjectStore(tmp_path / "bucket"),
        job_id=uuid4(),
        phase="agent",
        output_dir=output,
        harbor_log=tmp_path / "harbor.log",
        scrub=lambda text: text,
        poll_seconds=0.01,
    )
    runner = asyncio.create_task(publication.run(stop))
    try:
        assert await asyncio.wait_for(publication.snapshots.get(), 2) == ("", "")
        async with asyncio.timeout(2):
            while True:
                try:
                    await asyncio.wait_for(publication.snapshots.get(), 0.05)
                except TimeoutError:
                    break
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(publication.snapshots.get(), 0.05)
        source = output / "trial" / "agent" / "stream"
        source.parent.mkdir(parents=True)
        source.write_text("first")
        async with asyncio.timeout(2):
            while (await publication.snapshots.get())[0] != "first":
                pass
        replacement = source.with_suffix(".partial")
        replacement.write_text("second")
        replacement.replace(source)
        async with asyncio.timeout(2):
            while (await publication.snapshots.get())[0] != "second":
                pass
        publication._harbor_log.write_text("harbor")
        async with asyncio.timeout(2):
            while (await publication.snapshots.get())[1] != "harbor":
                pass
        stop.set()
        await asyncio.wait_for(runner, 2)
        source.write_text("final")
        await publication.finish()
        async with asyncio.timeout(2):
            while (await publication.snapshots.get())[0] != "final":
                pass
    finally:
        stop.set()
        await asyncio.wait_for(runner, 2)


async def test_an_unavailable_native_backend_keeps_the_final_snapshot(
    tmp_path: Path, monkeypatch, caplog
) -> None:
    """Reject watchfiles polling fallback while allowing final phase publication."""
    closed = []

    class Fallback:
        """Represent the pinned library's unsupported native backend fallback."""

        def __init__(self, *args):
            """Record no filesystem subscriptions in this backend test."""

        def __repr__(self):
            """Match watchfiles 1.2.0's fallback backend representation."""
            return "RustNotify(Poll(PollWatcher))"

        def close(self):
            """Record cleanup of the rejected fallback instance."""
            closed.append(True)

    monkeypatch.setattr("ge_core.live.vm.RustNotify", Fallback)
    publication = _ObservedPublication(
        LocalNamedObjectStore(tmp_path / "bucket"),
        job_id=uuid4(),
        phase="agent",
        output_dir=tmp_path / "output",
        harbor_log=tmp_path / "harbor.log",
        scrub=lambda text: text,
        poll_seconds=0.01,
    )
    await publication.run(asyncio.Event())
    assert closed == [True]
    assert "native live publication unavailable" in caplog.text
    assert publication.snapshots.empty()
    await publication.finish()
    assert await publication.snapshots.get() == ("", "")
