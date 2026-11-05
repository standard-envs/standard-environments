"""VM phase completion is driven by supervisor exits, not status timers."""

from __future__ import annotations

import asyncio
from pathlib import Path
from uuid import UUID

import pytest
from test_gcp_batch_runner_script import _stage, _stores

from ge_core.gcp_batch.manifest import BatchPhase, manifest_object
from ge_core.gcp_batch.runner import run_phase
from ge_core.ports.runner import RunHandle, RunStatus


@pytest.mark.parametrize("repeat", range(3))
@pytest.mark.parametrize("phase", [BatchPhase.AGENT, BatchPhase.GRADER])
@pytest.mark.parametrize("early", [False, True])
async def test_idle_phase_reads_status_only_after_threaded_exit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    repeat: int,
    phase: BatchPhase,
    early: bool,
) -> None:
    """Three equivalent idle phases each need just one completion read."""
    named, trees, tasks, manifest = await _stage(tmp_path, phase=phase)
    if phase is BatchPhase.GRADER:
        source_job = tmp_path / "source" / "jobs" / str(manifest.job_id)
        source_job.mkdir(parents=True)
        (source_job / "result.json").write_text("{}")
        manifest.source_output_digest = (
            await trees.put_dir_layered(tmp_path / "source")
        ).digest
        await named.write(
            manifest_object(manifest.job_id, phase),
            manifest.model_dump_json().encode(),
        )
    reads = []
    finished = False
    instances = []

    class Runner:
        """A supervised job whose receipt arrives from a reaper thread."""

        def __init__(self, root: Path, **kwargs: object) -> None:
            """Retain the work directory and expose the production exit hook."""
            self.root = root
            self.on_supervisor_exit = None
            instances.append(self)

        def job_dir(self, job_id: UUID) -> Path:
            """Make the same per-job receipt directory as the runner."""
            path = self.root / str(job_id)
            path.mkdir(parents=True, exist_ok=True)
            return path

        async def submit(self, spec: object) -> RunHandle:
            """Start a still-running phase without creating a process."""
            assert self.on_supervisor_exit is not None
            if early:
                await asyncio.to_thread(finish)
            return RunHandle(job_id=manifest.job_id, status=RunStatus.RUNNING)

        async def status(self, handle: RunHandle) -> RunHandle:
            """Expose a terminal state only after its receipt was written."""
            reads.append(finished)
            return handle.model_copy(
                update={
                    "status": RunStatus.SUCCEEDED if finished else RunStatus.RUNNING
                }
            )

    def finish() -> None:
        """Publish the receipt before invoking the cross-thread exit hook."""
        nonlocal finished
        runner = instances[0]
        (runner.job_dir(manifest.job_id) / "exit_code").write_text("0")
        finished = True
        if runner.on_supervisor_exit is not None:
            runner.on_supervisor_exit(manifest.job_id)

    async def release() -> None:
        """Hold work quiet for twelve former polling intervals."""
        await asyncio.sleep(0.12)
        await asyncio.to_thread(finish)

    async def started(handle: RunHandle) -> None:
        """Schedule the controlled supervisor completion."""
        nonlocal release_task
        if not early:
            release_task = asyncio.create_task(release())

    monkeypatch.setattr("ge_core.gcp_batch.runner.LocalHarborRunner", Runner)
    release_task = None
    done = await asyncio.wait_for(
        run_phase(
            job_id=manifest.job_id,
            phase=manifest.phase,
            named=named,
            task_cas_for=_stores(tasks, trees),
            work=tmp_path / "work",
            secret=None,
            stage=lambda _: None,
            collect_image_digests=lambda *_: {},
            on_started=started,
            poll_seconds=0.01,
        ),
        5,
    )
    if release_task is not None:
        await release_task
    print(f"repeat={repeat} status_reads={len(reads)} idle_reads={reads.count(False)}")
    assert done.status is RunStatus.SUCCEEDED
    assert reads == [True]
