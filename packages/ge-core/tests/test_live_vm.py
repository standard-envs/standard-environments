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
