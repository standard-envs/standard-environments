"""VM phase completion is driven by supervisor exits, not status timers."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import pytest
from test_gcp_batch_runner_live import _fake_live_harbor
from test_gcp_batch_runner_script import _stage, _stores
from test_source_token_phase import setup as setup_source_phase

from ge_core.adapters.local_runner import LocalHarborRunner
from ge_core.gcp_batch.manifest import BatchPhase, manifest_object
from ge_core.gcp_batch.runner import run_phase
from ge_core.ports.runner import RunHandle, RunStatus
from ge_core.source_token_channel import PullToken, SourceTokenChannel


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


@pytest.mark.parametrize("phase", [BatchPhase.AGENT, BatchPhase.GRADER])
@pytest.mark.parametrize("outcome", ["exit", "stop", "renewal"])
async def test_real_child_wakes_phase_without_idle_status_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: BatchPhase, outcome: str
) -> None:
    """Real child exit, Stop, and retired credentials wake both Batch phases."""
    options, _ = await setup_source_phase(tmp_path, monkeypatch, phase=phase)
    release = tmp_path / "release-child"
    options["harbor_bin"] = str(
        _fake_live_harbor(tmp_path, release=release, secret="no-secret")
    )
    stop = asyncio.Event()
    renew = asyncio.Event()
    started = asyncio.Event()
    reads: list[RunStatus] = []
    cancellations: list[bool] = []
    channels: list[SourceTokenChannel] = []
    submitted: list[tuple[LocalHarborRunner, RunHandle]] = []
    mint_calls = 0
    original_submit = LocalHarborRunner.submit
    original_status = LocalHarborRunner.status
    original_cancel = LocalHarborRunner.cancel

    async def submit(self: LocalHarborRunner, spec) -> RunHandle:
        """Retain the real supervisor handle for cleanup on a failed assertion."""
        handle = await original_submit(self, spec)
        submitted.append((self, handle))
        return handle

    async def status(self: LocalHarborRunner, handle: RunHandle) -> RunHandle:
        """Record reads made by the phase after a supervisor event."""
        reads.append(handle.status)
        return await original_status(self, handle)

    async def cancel(self: LocalHarborRunner, handle: RunHandle) -> RunHandle:
        """Record whether the token was retired before cancellation."""
        path = channels[0].path
        cancellations.append(path is not None and not path.exists())
        return await original_cancel(self, handle)

    async def mint() -> PullToken:
        """Fail the second mint only when renewal is explicitly requested."""
        nonlocal mint_calls
        mint_calls += 1
        if mint_calls > 1:
            raise RuntimeError("renewal failed")
        return PullToken("synthetic-token", datetime.now(UTC) + timedelta(hours=1))

    async def wait_for_renewal(_: float) -> None:
        """Hold the renewal deadline until the test releases it."""
        await renew.wait()

    def channel(host: str, callback) -> SourceTokenChannel:
        """Retain the private channel so cancellation can inspect its path."""
        instance = SourceTokenChannel(host, callback, sleep=wait_for_renewal)
        channels.append(instance)
        return instance

    async def on_started(_: RunHandle) -> None:
        """Expose completion of submission to the test."""
        started.set()

    monkeypatch.setattr(LocalHarborRunner, "submit", submit)
    monkeypatch.setattr(LocalHarborRunner, "status", status)
    monkeypatch.setattr(LocalHarborRunner, "cancel", cancel)
    monkeypatch.setattr("ge_core.gcp_batch.runner.SourceTokenChannel", channel)
    task = asyncio.create_task(
        run_phase(
            **options,
            stop=stop,
            source_build_token_source=mint,
            on_started=on_started,
        )
    )
    try:
        await asyncio.wait_for(started.wait(), 10)
        trial = (
            options["work"]
            / "runner"
            / str(options["job_id"])
            / "jobs"
            / str(options["job_id"])
            / "trial-1"
            / "config.json"
        )
        deadline = asyncio.get_running_loop().time() + 10
        while not trial.exists():
            assert not task.done(), "phase exited before the real child started"
            assert asyncio.get_running_loop().time() < deadline, "child did not start"
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.12)
        assert not task.done() and reads == []
        if outcome == "exit":
            release.write_text("go")
        elif outcome == "stop":
            stop.set()
        else:
            renew.set()
        try:
            done = await asyncio.wait_for(asyncio.shield(task), 15)
        except TimeoutError:
            pytest.fail(f"phase did not wake after {outcome}")
        if outcome == "exit":
            assert done.status is RunStatus.SUCCEEDED
            assert len(reads) == 1 and cancellations == []
        elif outcome == "stop":
            assert done.status is RunStatus.CANCELLED and cancellations
        else:
            assert done.status is RunStatus.FAILED
            assert "source registry authentication renewal failed" in done.error
            assert cancellations and all(cancellations)
        assert channels[0].path is not None and not channels[0].path.parent.exists()
    finally:
        stop.set()
        release.write_text("go")
        if not task.done() and submitted:
            await original_cancel(*submitted[0])
        await asyncio.gather(task, return_exceptions=True)
