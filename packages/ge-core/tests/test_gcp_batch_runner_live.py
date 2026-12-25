"""The in-VM phase runner publishes and joins live steps before cleanup (414)."""

from __future__ import annotations

import asyncio
import json
import threading
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import pytest
from test_gcp_batch_runner_script import _stage, _stores

from ge_core.gcp_batch import runner as runner_module
from ge_core.gcp_batch.manifest import (
    BatchPhase,
    SecretPayload,
    done_object,
    manifest_object,
)
from ge_core.gcp_batch.runner import run_phase
from ge_core.live import vm
from ge_core.live.watcher import TrialWatcher
from ge_core.live_relay import LiveRelayPush, live_prefix
from ge_core.live_trajectory import LiveStepBatch, LiveStreamMeta
from ge_core.models.credential import CredentialMaterial
from ge_core.models.market import CredentialSource
from ge_core.ports.runner import RunHandle, RunStatus


class Changes:
    """An event-backed receipt or live-source observer, without an OS subscription."""

    def __init__(self, paths, *, predicate):
        """Retain the watched paths and predicate, with no unsolicited events."""
        self.paths = list(paths)
        self.predicate = predicate
        self.changed = asyncio.Event()
        self.error = None
        self.closed = False

    def check(self):
        """Raise any modeled observer failure."""
        if self.error is not None:
            raise self.error

    async def close(self):
        """Close the observer without waiting on a subprocess or native watcher."""
        self.closed = True


class PhaseRunner:
    """A Harbor runner whose receipt changes only on an explicit fixture event."""

    def __init__(self, root, rig, *, environment, **options):
        """Record the local runner's real work path and validate its lane."""
        assert environment == "docker"
        self.root, self.rig = root, rig
        self.on_supervisor_exit = None
        self.handle = None
        assert options["harbor_bin"] == "harbor"

    def job_dir(self, job_id: UUID) -> Path:
        """Return the runner's job directory for the configured job only."""
        assert job_id == self.rig.job_id
        return self.root / str(job_id)

    async def submit(self, spec) -> RunHandle:
        """Create the minimal receipts and trial files a running Harbor writes."""
        assert spec.job_id == self.rig.job_id
        assert self.handle is None
        job = self.job_dir(spec.job_id)
        trial = job / "jobs" / str(spec.job_id) / "trial-1"
        (trial / "agent").mkdir(parents=True)
        (trial / "config.json").write_text(
            json.dumps({"agent": {"name": "antigravity-cli"}})
        )
        (job / "harbor.log").write_text("harbor started\n")
        if self.rig.transcript is not None:
            (trial / "agent" / "antigravity-cli.txt").write_text(self.rig.transcript)
        self.handle = RunHandle(
            job_id=spec.job_id,
            status=RunStatus.RUNNING,
            output_dir=trial.parent,
            started_at=datetime.now(UTC),
            external_ref="synthetic-harbor",
        )
        return self.handle.model_copy()

    async def status(self, handle: RunHandle) -> RunHandle:
        """Read the recorded receipt status, not a queued next answer."""
        assert self.handle is not None and handle.job_id == self.handle.job_id
        return self.handle.model_copy()

    def complete(self, job_id: UUID):
        """Write the terminal receipts and notify the observer of that write."""
        assert self.handle is not None and job_id == self.handle.job_id
        assert self.handle.status is RunStatus.RUNNING
        job = self.job_dir(job_id)
        output = job / "jobs" / str(job_id)
        (output / "trial-1" / "result.json").write_text(json.dumps({"id": "t-1"}))
        (output / "result.json").write_text(json.dumps({"id": str(job_id)}))
        (job / "exit_code").write_text("0")
        self.handle = self.handle.model_copy(
            update={
                "status": RunStatus.SUCCEEDED,
                "finished_at": datetime.now(UTC),
            }
        )
        self.rig.receipt.changed.set()

    async def cancel(self, handle: RunHandle) -> RunHandle:
        """Return the cancelled receipt and signal that cancellation has returned."""
        assert self.handle is not None and handle.job_id == self.handle.job_id
        if self.handle.status not in {
            RunStatus.SUCCEEDED,
            RunStatus.FAILED,
            RunStatus.CANCELLED,
        }:
            (self.job_dir(handle.job_id) / "exit_code").write_text("143")
            self.handle = self.handle.model_copy(
                update={
                    "status": RunStatus.CANCELLED,
                    "finished_at": datetime.now(UTC),
                }
            )
            self.rig.receipt.changed.set()
        self.rig.cancelled.set()
        return await self.status(handle)


class Rig:
    """Mock only the external runner and filesystem observation boundaries."""

    def __init__(self, monkeypatch):
        """Install the local fake factories and record cleanup calls."""
        self.runner = None
        self.receipt = None
        self.receipt_factory = Changes
        self.transcript = None
        self.cancelled = asyncio.Event()
        self.cleaned = []
        self.events = []
        monkeypatch.setattr(runner_module, "LocalHarborRunner", self.make_runner)
        monkeypatch.setattr(runner_module, "_AsyncTreeChanges", self.watch_receipt)
        monkeypatch.setattr(vm, "_AsyncTreeChanges", Changes)
        monkeypatch.setattr(runner_module, "cleanup_image_builds", self.cleanup)

    def prepare(self, job_id, *, transcript=None):
        """Set the expected identity and source bytes for the next phase."""
        self.job_id, self.transcript = job_id, transcript
        self.cancelled.clear()
        self.runner = self.receipt = None

    def make_runner(self, root, **options):
        """Construct one fake runner for the exact phase."""
        assert self.runner is None
        self.runner = PhaseRunner(root, self, **options)
        return self.runner

    def watch_receipt(self, paths, *, predicate):
        """The phase observes its own runner receipt directory before submit."""
        assert self.runner is not None and self.runner.handle is None
        assert paths == [self.runner.job_dir(self.job_id)]
        self.receipt = self.receipt_factory(paths, predicate=predicate)
        return self.receipt

    async def cleanup(self, path):
        """Record the targeted cleanup, leaving local image state untouched."""
        assert path == self.runner.root / ".image-builds" / str(self.job_id)
        self.cleaned.append(path)
        self.events.append("cleanup")

    async def complete_started(self, handle):
        """Simulate Harbor writing the terminal receipt after submission."""
        self.runner.complete(handle.job_id)


@pytest.fixture
def rig(monkeypatch):
    """Each case has its own local mocked runner and observer."""
    return Rig(monkeypatch)


def cancellation_delivered(monkeypatch):
    """Observe cancellation delivered at the phase's real shield, then re-raise it."""
    delivered = asyncio.Event()

    async def shield(awaitable):
        """Keep asyncio shield semantics and expose its cancellation handshake."""
        try:
            return await asyncio.shield(awaitable)
        except asyncio.CancelledError:
            delivered.set()
            raise

    class Asyncio:
        """Delegate every other asyncio operation unchanged."""

        def __getattr__(self, name):
            """Resolve the original asyncio attribute."""
            return getattr(asyncio, name)

    proxy = Asyncio()
    proxy.shield = shield
    monkeypatch.setattr(runner_module, "asyncio", proxy)
    return delivered


async def test_an_ordinary_run_watches_the_jobs_own_folder_only(
    tmp_path: Path, rig, monkeypatch
):
    """Following whichever folder appears is for a package's own `start.sh`."""
    named, trees, task_cas, manifest = await _stage(tmp_path, phase=BatchPhase.AGENT)
    rig.prepare(manifest.job_id)
    watched = []

    def watch(paths, *, predicate):
        """Keep what the live publication subscribes to."""
        watched.append(list(paths))
        return Changes(paths, predicate=predicate)

    monkeypatch.setattr(vm, "_AsyncTreeChanges", watch)
    await asyncio.wait_for(
        run_phase(
            job_id=manifest.job_id,
            phase=BatchPhase.AGENT,
            named=named,
            task_cas_for=_stores(task_cas, trees),
            work=tmp_path / "work",
            secret=None,
            collect_image_digests=lambda _dir, _refs, **_kw: {},
            stage=lambda _images: None,
            on_started=rig.complete_started,
        ),
        5,
    )
    job = rig.runner.job_dir(manifest.job_id)
    assert watched == [[job / "jobs" / str(manifest.job_id), job / "harbor.log"]]


async def test_agent_phase_pushes_scrubbed_live_batches_before_done(
    tmp_path: Path, rig, monkeypatch
):
    """Release the modeled Harbor only after its actual scrubbed batch is written."""
    secret = "sk-byo-0123456789abcdefghijklmnopqrstuv"
    named, trees, task_cas, manifest = await _stage(tmp_path, phase=BatchPhase.AGENT)
    rig.prepare(manifest.job_id, transcript=f"thinking with {secret} in hand\n")
    secret_payload = SecretPayload(
        credential=CredentialMaterial(
            env={"OPENAI_API_KEY": secret}, source=CredentialSource.BYO_API_KEY
        )
    )
    prefix = live_prefix(manifest.job_id, "agent")
    batch_name = f"{prefix}trial-1/batches/00000001.jsonl"
    original_write = named.write
    published = []

    async def write(name, data):
        """Observe the real batch write before completing the fake Harbor."""
        await original_write(name, data)
        if name == batch_name:
            assert not await named.exists(
                done_object(manifest.job_id, BatchPhase.AGENT)
            )
            published.append(data)
            rig.runner.complete(manifest.job_id)

    monkeypatch.setattr(named, "write", write)
    done = await asyncio.wait_for(
        run_phase(
            job_id=manifest.job_id,
            phase=BatchPhase.AGENT,
            named=named,
            task_cas_for=_stores(task_cas, trees),
            work=tmp_path / "work",
            secret=secret_payload,
            collect_image_digests=lambda _dir, _refs, **_kw: {},
            stage=lambda _images: None,
        ),
        5,
    )
    assert len(published) == 1
    assert done.status is RunStatus.SUCCEEDED

    raw = await named.read(batch_name)
    batch = LiveStepBatch.model_validate_json(raw)
    assert (
        batch.steps[0]["message"] == "thinking with [redacted:openai-api-key] in hand"
    )
    assert secret not in raw.decode()
    meta = LiveStreamMeta.model_validate_json(
        await named.read(f"{prefix}trial-1/meta.json")
    )
    assert meta.agent_name == "antigravity-cli"
    assert meta.live_tier == "incremental"
    assert meta.state.value == "running"  # the worker seals, with the trial id
    assert b"harbor started" in await named.read(f"{prefix}harbor.log.tail")
    # The VM's own .ge-live ships inside the phase tree, unsealed.
    restored = tmp_path / "restored"
    await trees.materialise_dir(done.output_digest, restored)
    live_dir = restored / "jobs" / str(manifest.job_id) / "trial-1" / ".ge-live"
    assert (live_dir / "steps.jsonl").is_file()
    assert json.loads((live_dir / "meta.json").read_text())["state"] == "running"


async def test_grader_phase_pushes_no_live_objects(tmp_path: Path, rig):
    """A simulated agent tree is regraded without publishing new live steps."""
    (tmp_path / "grader").mkdir()
    agent_named, trees, task_cas, agent_manifest = await _stage(
        tmp_path, phase=BatchPhase.AGENT
    )
    rig.prepare(agent_manifest.job_id)
    agent_done = await run_phase(
        job_id=agent_manifest.job_id,
        phase=BatchPhase.AGENT,
        named=agent_named,
        task_cas_for=_stores(task_cas, trees),
        work=tmp_path / "work-agent",
        secret=None,
        on_started=rig.complete_started,
        collect_image_digests=lambda _dir, _refs, **_kw: {},
        stage=lambda _images: None,
    )
    named, _trees, _task_cas, manifest = await _stage(
        tmp_path / "grader",
        phase=BatchPhase.GRADER,
        source_digest=agent_done.output_digest,
    )
    manifest = manifest.model_copy(update={"job_id": agent_manifest.job_id})
    await named.write(
        manifest_object(manifest.job_id, BatchPhase.GRADER),
        manifest.model_dump_json().encode(),
    )
    rig.prepare(manifest.job_id)
    done = await run_phase(
        job_id=manifest.job_id,
        phase=BatchPhase.GRADER,
        named=named,
        task_cas_for=_stores(task_cas, trees),
        work=tmp_path / "work-grader",
        secret=None,
        on_started=rig.complete_started,
        collect_image_digests=lambda _dir, _refs, **_kw: {},
        stage=lambda _images: None,
    )
    assert done.status is RunStatus.SUCCEEDED
    for phase in ("grader", "agent"):
        names = [n async for n in named.names(live_prefix(manifest.job_id, phase))]
        assert names == [], phase


@pytest.mark.parametrize("cancel_cleanup", [False, True])
async def test_exceptional_phase_joins_live_worker_before_cleanup(
    tmp_path: Path, monkeypatch, rig, cancel_cleanup
):
    """An on-start failure joins the worker's last write before final relay/cleanup."""
    named, trees, task_cas, manifest = await _stage(tmp_path, phase=BatchPhase.AGENT)
    rig.prepare(manifest.job_id)
    started = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    local = tmp_path / "last-local-write"
    relayed = []
    stopping = loop.create_future()
    delivered = cancellation_delivered(monkeypatch)
    original_run = vm.VmLivePublication.run
    original_finish = vm.VmLivePublication.finish
    finish_after_relay = []
    watch_final = []

    def watch(self, output_dir, *, job_id, scrub, drain, raise_on_error, final):
        """Hold the worker until the test releases its final write."""
        assert output_dir == rig.runner.job_dir(manifest.job_id) / "jobs" / str(job_id)
        assert (job_id, drain, raise_on_error) == (manifest.job_id, True, True)
        watch_final.append(final)
        loop.call_soon_threadsafe(started.set)
        release.wait()
        local.write_text("final")
        return []

    async def sync(self, *args, **kwargs):
        """Observe the worker's last local write at relay time."""
        relayed.append(local.read_text() if local.exists() else None)
        rig.events.append("relay")
        return 0

    async def run(self, stop, **options):
        """Expose the actual stop event without changing publication behavior."""
        stopping.set_result(stop)
        await original_run(self, stop, **options)

    async def finish(self):
        """Record whether the running publication completed before final relay."""
        finish_after_relay.append(list(relayed))
        await original_finish(self)

    async def on_started(_handle):
        """Fail only once publication is inside the worker thread."""
        await started.wait()
        raise RuntimeError("start callback failed")

    monkeypatch.setattr(TrialWatcher, "watch_job", watch)
    monkeypatch.setattr(LiveRelayPush, "sync", sync)
    monkeypatch.setattr(vm.VmLivePublication, "run", run)
    monkeypatch.setattr(vm.VmLivePublication, "finish", finish)
    task = asyncio.create_task(
        run_phase(
            job_id=manifest.job_id,
            phase=BatchPhase.AGENT,
            named=named,
            task_cas_for=_stores(task_cas, trees),
            work=tmp_path / "work",
            secret=None,
            on_started=on_started,
            collect_image_digests=lambda _dir, _refs, **_kw: {},
            stage=lambda _images: None,
        )
    )
    try:
        stop = await asyncio.wait_for(stopping, 5)
        await asyncio.wait_for(started.wait(), 5)
        await asyncio.wait_for(rig.cancelled.wait(), 5)
        await asyncio.wait_for(stop.wait(), 5)
        assert not task.done() and relayed == [] and rig.cleaned == []
        if cancel_cleanup:
            task.cancel()
            await asyncio.wait_for(delivered.wait(), 5)
            assert not task.done()
        release.set()
        if cancel_cleanup:
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 5)
        else:
            with pytest.raises(RuntimeError, match="start callback failed"):
                await asyncio.wait_for(task, 5)
        assert relayed and all(value == "final" for value in relayed)
        assert watch_final == [False, True]
        assert finish_after_relay == [["final"]]
        assert rig.events == ["relay", "relay", "cleanup"]
        assert rig.cleaned == [
            tmp_path / "work" / "runner" / ".image-builds" / str(manifest.job_id)
        ]
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("close_fails", [False, True])
async def test_cancel_during_receipt_watch_close_still_finishes_live_relay(
    tmp_path: Path, monkeypatch, rig, close_fails
):
    """Join observation and preserve cancellation even when its close fails."""
    named, trees, task_cas, manifest = await _stage(tmp_path, phase=BatchPhase.AGENT)
    rig.prepare(manifest.job_id)
    closing = asyncio.Event()
    release = asyncio.Event()
    finished = asyncio.Event()
    delivered = cancellation_delivered(monkeypatch)

    class ClosingChanges(Changes):
        """Hold receipt watcher shutdown until the test releases it."""

        async def close(self):
            """Expose cancellation while observer shutdown is pending."""
            closing.set()
            await release.wait()
            if close_fails:
                raise RuntimeError("receipt observer close failed")
            await super().close()

    class Live:
        """Track the final live relay after observer shutdown."""

        def __init__(self, store, *, job_id, phase, output_dir, harbor_log, **options):
            """Check the real phase publication identity and destinations."""
            assert store is named and job_id == manifest.job_id and phase == "agent"
            job = rig.runner.job_dir(job_id)
            assert output_dir == job / "jobs" / str(job_id)
            assert harbor_log == job / "harbor.log"

        async def run(self, stop):
            """Wait for the phase to stop live publication."""
            await stop.wait()

        async def finish(self):
            """Record final relay after observer close and before image cleanup."""
            assert release.is_set() and not rig.cleaned
            finished.set()

    async def fail_start(_handle):
        """Enter the phase's exceptional cleanup path."""
        raise RuntimeError("start callback failed")

    rig.receipt_factory = ClosingChanges
    monkeypatch.setattr(runner_module, "VmLivePublication", Live)
    task = asyncio.create_task(
        run_phase(
            job_id=manifest.job_id,
            phase=BatchPhase.AGENT,
            named=named,
            task_cas_for=_stores(task_cas, trees),
            work=tmp_path / "work",
            secret=None,
            on_started=fail_start,
            collect_image_digests=lambda *_, **_kw: {},
            stage=lambda _: None,
        )
    )
    try:
        await asyncio.wait_for(closing.wait(), 5)
        task.cancel()
        await asyncio.wait_for(delivered.wait(), 5)
        assert not task.done() and not finished.is_set()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)
        assert finished.is_set()
        assert rig.cleaned == [
            tmp_path / "work" / "runner" / ".image-builds" / str(manifest.job_id)
        ]
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
