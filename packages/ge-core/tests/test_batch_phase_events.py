"""Batch-owned child completion wakes phases; cleanup may still poll."""

from __future__ import annotations

import asyncio
import threading
import types
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from uuid import UUID

import pytest
from test_gcp_batch_runner_script import _stage, _stores
from test_source_token_phase import setup as setup_source_phase

from ge_core.adapters.local_runner import LocalHarborRunner
from ge_core.gcp_batch import runner as batch_runner
from ge_core.gcp_batch.manifest import (
    BatchPhase,
    PhaseDone,
    done_object,
    manifest_object,
)
from ge_core.gcp_batch.runner import run_phase
from ge_core.ports.runner import JobSpec, RunHandle, RunStatus
from ge_core.source_token_channel import PullToken, SourceTokenChannel

#: Loop turns an idle phase must stay parked: at `poll_seconds=0` an interval
#: re-read would wake it within two.
_IDLE_TURNS = 20


class _Parks:
    """Each wait `run_phase` makes for its next change, seen through the real wait."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Wrap the phase's wait, recording the timer tasks each wait holds."""
        self.waits: list[list[asyncio.Task[None]]] = []
        self._parked = asyncio.Event()
        wait = batch_runner._phase_change

        async def park(
            events: list[asyncio.Event], tasks: list[asyncio.Task[None]]
        ) -> None:
            """Record this wait's timers, then wait as the phase does."""
            self.waits.append(list(tasks))
            self._parked.set()
            await wait(events, tasks)

        monkeypatch.setattr(batch_runner, "_phase_change", park)

    async def beyond(self, count: int) -> None:
        """Wait until the phase has parked more than *count* times."""
        async with asyncio.timeout(5):
            while len(self.waits) <= count:
                self._parked.clear()
                await self._parked.wait()

    async def idle(self, after: int = 0) -> None:
        """Wait until the phase, past *after* waits, parks on events alone, then show
        it stays parked while the loop runs."""
        async with asyncio.timeout(5):
            while len(self.waits) <= after or self.waits[-1]:
                self._parked.clear()
                await self._parked.wait()
        waits = len(self.waits)
        for _ in range(_IDLE_TURNS):
            await asyncio.sleep(0)
        assert len(self.waits) == waits, "the phase woke with nothing to wake it"


class _QuietChanges:
    """A native watcher double that reports only what the test sets on it."""

    def __init__(
        self, seen: list[_QuietChanges], paths: object, *, predicate: object
    ) -> None:
        """Arm before submission, as the phase's watcher is, and join *seen*."""
        self.changed = asyncio.Event()
        self.error: BaseException | None = None
        seen.append(self)

    async def close(self) -> None:
        """Close the quiet watcher."""


class _ChildRunner:
    """A `LocalHarborRunner` double: its child ends when the test calls `exit`, which
    commits the `exit_code` receipt and reports the exit from a reaper thread."""

    def __init__(self, root: Path, **kwargs: object) -> None:
        """Keep the runner root; the phase sets `on_supervisor_exit`."""
        self.root = root
        self.on_supervisor_exit: Callable[[UUID], None] | None = None
        self.job_id: UUID | None = None
        self.cancelled = False
        #: Whether the receipt existed at each status read.
        self.reads: list[bool] = []

    def job_dir(self, job_id: UUID) -> Path:
        """Make the per-job directory, as the runner does."""
        path = self.root / str(job_id)
        path.mkdir(parents=True, exist_ok=True)
        return path

    async def submit(self, spec: JobSpec) -> RunHandle:
        """Start the child; it runs until `exit` or a cancellation."""
        self.job_id = spec.job_id
        return RunHandle(job_id=spec.job_id, status=RunStatus.RUNNING)

    def exit(self) -> None:
        """End the child with code 0: commit its receipt, then reap it in a thread."""
        assert self.job_id is not None
        job_id = self.job_id
        staged = self.job_dir(job_id) / ".exit_code.1.tmp"
        staged.write_text("0")
        staged.replace(self.job_dir(job_id) / "exit_code")

        def reap() -> None:
            """Deliver the exit as the supervisor's reaper thread does."""
            if self.on_supervisor_exit is not None:
                self.on_supervisor_exit(job_id)

        reaper = threading.Thread(target=reap)
        reaper.start()
        reaper.join()

    def _now(self, handle: RunHandle) -> RunHandle:
        """*handle* as the receipt, or else a cancellation, leaves it."""
        if (self.job_dir(handle.job_id) / "exit_code").exists():
            status = RunStatus.SUCCEEDED
        else:
            status = RunStatus.CANCELLED if self.cancelled else RunStatus.RUNNING
        return handle.model_copy(update={"status": status})

    async def status(self, handle: RunHandle) -> RunHandle:
        """Read the receipt: terminal only once the child has written it."""
        self.reads.append((self.job_dir(handle.job_id) / "exit_code").exists())
        return self._now(handle)

    _status_after_supervisor_exit = status

    async def cancel(self, handle: RunHandle) -> RunHandle:
        """Stop a running child as cancelled; a finished one keeps its result."""
        self.cancelled = True
        return self._now(handle)


class _Clock:
    """Virtual time for launch intents: the runner's `asyncio.sleep` waits until the
    test sets `flowing`, then moves `now` forward by its delay."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Route the intent clock and the runner's sleeps through this clock."""
        self.now = 1024.0
        self.flowing = asyncio.Event()
        self.armed = asyncio.Event()
        pause = asyncio.sleep

        async def sleep(delay: float, result: object = None) -> object:
            """Sleep in virtual time once the test lets time flow."""
            self.armed.set()
            await self.flowing.wait()
            self.now += delay
            await pause(0)
            return result

        proxy = types.ModuleType("asyncio")
        proxy.__dict__.update(vars(asyncio), sleep=sleep)
        monkeypatch.setattr(batch_runner, "asyncio", proxy)
        monkeypatch.setattr(
            "ge_core.harbor_runtime.time", types.SimpleNamespace(time=lambda: self.now)
        )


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
    parks = _Parks(monkeypatch)
    reads = []
    finished = False
    instances = []

    class Changes:
        """Keep filesystem events quiet while exercising the reaper callback."""

        def __init__(self, paths, *, predicate):
            """Expose an idle observer for the controlled phase."""
            self.changed = asyncio.Event()
            self.error = None

        async def close(self):
            """Close the controlled observer."""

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
        """Finish once the phase is parked, idle, on its events."""
        await parks.idle()
        await asyncio.to_thread(finish)

    async def started(handle: RunHandle) -> None:
        """Schedule the controlled supervisor completion."""
        nonlocal release_task
        if not early:
            release_task = asyncio.create_task(release())

    monkeypatch.setattr("ge_core.gcp_batch.runner.LocalHarborRunner", Runner)
    monkeypatch.setattr("ge_core.gcp_batch.runner._AsyncTreeChanges", Changes)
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
            collect_image_digests=lambda *_, **_kw: {},
            on_started=started,
            poll_seconds=0,
        ),
        5,
    )
    if release_task is not None:
        await release_task
    assert done.status is RunStatus.SUCCEEDED
    assert reads == [True]


@pytest.mark.parametrize("phase", [BatchPhase.AGENT, BatchPhase.GRADER])
@pytest.mark.parametrize(
    "outcome", ["exit", "stop", "renewal", "watch", "watch-stop", "watch-result"]
)
async def test_child_wakes_phase_without_idle_status_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: BatchPhase, outcome: str
) -> None:
    """Child exit, Stop, and token failure wake both Batch phases."""
    options, _ = await setup_source_phase(tmp_path, monkeypatch, phase=phase)
    options["poll_seconds"] = 0
    parks = _Parks(monkeypatch)
    stop = asyncio.Event()
    renew = asyncio.Event()
    runners: list[_ChildRunner] = []
    cancellations: list[bool] = []
    channels: list[SourceTokenChannel] = []
    observers: list[_QuietChanges] = []
    mint_calls = 0

    class Runner(_ChildRunner):
        """Record whether the token was retired before each cancellation."""

        def __init__(self, root: Path, **kwargs: object) -> None:
            """Join the test's runners."""
            super().__init__(root, **kwargs)
            runners.append(self)

        async def cancel(self, handle: RunHandle) -> RunHandle:
            """Note the token's state; for watch-result the child ends meanwhile."""
            path = channels[0].path
            cancellations.append(path is not None and not path.exists())
            if outcome == "watch-result":
                self.exit()
            return await super().cancel(handle)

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

    monkeypatch.setattr("ge_core.gcp_batch.runner.LocalHarborRunner", Runner)
    monkeypatch.setattr("ge_core.gcp_batch.runner.SourceTokenChannel", channel)
    monkeypatch.setattr(
        "ge_core.gcp_batch.runner._AsyncTreeChanges", partial(_QuietChanges, observers)
    )
    task = asyncio.create_task(
        run_phase(**options, stop=stop, source_build_token_source=mint)
    )
    try:
        await parks.idle()
        assert not task.done() and runners[0].reads == []
        if outcome == "exit":
            runners[0].exit()
        elif outcome == "stop":
            stop.set()
        elif outcome == "renewal":
            renew.set()
        else:
            if outcome == "watch-stop":
                stop.set()
            observers[0].error = RuntimeError("synthetic native observer failure")
            observers[0].changed.set()
        try:
            done = await asyncio.wait_for(asyncio.shield(task), 5)
        except TimeoutError:
            pytest.fail(f"phase did not wake after {outcome}")
        if outcome == "exit":
            assert done.status is RunStatus.SUCCEEDED
            assert runners[0].reads == [True] and cancellations == []
        elif outcome == "stop":
            assert done.status is RunStatus.CANCELLED and cancellations
        elif outcome == "renewal":
            assert done.status is RunStatus.FAILED
            assert "source registry authentication renewal failed" in done.error
            assert cancellations and all(cancellations)
        elif outcome == "watch":
            assert done.status is RunStatus.FAILED
            assert "native runner state watch failed" in done.error
            stored = await options["named"].read(done_object(options["job_id"], phase))
            saved = PhaseDone.model_validate_json(stored)
            assert saved.status is RunStatus.FAILED and saved.error == done.error
            assert cancellations and not any(cancellations)
        elif outcome == "watch-stop":
            assert done.status is RunStatus.CANCELLED
            assert cancellations and not any(cancellations)
        else:
            assert done.status is RunStatus.SUCCEEDED
            assert cancellations and not any(cancellations)
        assert channels[0].path is not None and not channels[0].path.parent.exists()
    finally:
        stop.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("phase", [BatchPhase.AGENT, BatchPhase.GRADER])
@pytest.mark.parametrize("wake", ["stop", "watcher_failure"])
async def test_pending_cancellation_waits_for_a_new_state_event(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: BatchPhase, wake: str
) -> None:
    """A nonterminal cancellation does not reread status until a state event."""
    named, trees, tasks, manifest = await _stage(tmp_path, phase=phase)
    if phase is BatchPhase.GRADER:
        source = tmp_path / "source"
        job = source / "jobs" / str(manifest.job_id)
        job.mkdir(parents=True)
        (job / "result.json").write_text("{}")
        manifest.source_output_digest = (await trees.put_dir_layered(source)).digest
        await named.write(
            manifest_object(manifest.job_id, phase), manifest.model_dump_json().encode()
        )
    stop = asyncio.Event()
    started = asyncio.Event()
    cancelled = asyncio.Event()
    ready = False
    reads: list[bool] = []
    observers = []
    parks = _Parks(monkeypatch)

    class Changes:
        """Expose a controlled native state event to the phase."""

        def __init__(self, paths, *, predicate):
            """Retain the event without watching the fixture's filesystem."""
            self.changed = asyncio.Event()
            self.error = None
            observers.append(self)

        async def close(self):
            """Close the controlled observer."""

    class Runner:
        """Keep cancellation pending until a controlled state change."""

        def __init__(self, root, **kwargs):
            """Retain the runner directory and exit callback."""
            self.root = root
            self.on_supervisor_exit = None

        def job_dir(self, job_id):
            """Create a phase directory for live publication."""
            path = self.root / str(job_id)
            path.mkdir(parents=True, exist_ok=True)
            return path

        async def submit(self, spec):
            """Return a running phase."""
            return RunHandle(job_id=manifest.job_id, status=RunStatus.RUNNING)

        async def cancel(self, handle):
            """Record one cancellation request without a terminal receipt."""
            cancelled.set()
            return handle

        async def status(self, handle):
            """Return terminal status only after the controlled state change."""
            reads.append(ready)
            return handle.model_copy(
                update={"status": RunStatus.CANCELLED if ready else RunStatus.RUNNING}
            )

    async def on_started(_handle):
        """Tell the test when the running phase can receive Stop."""
        started.set()

    monkeypatch.setattr("ge_core.gcp_batch.runner.LocalHarborRunner", Runner)
    monkeypatch.setattr(
        "ge_core.gcp_batch.runner._AsyncTreeChanges", Changes, raising=False
    )
    task = asyncio.create_task(
        run_phase(
            job_id=manifest.job_id,
            phase=phase,
            named=named,
            task_cas_for=_stores(tasks, trees),
            work=tmp_path / "work",
            secret=None,
            stage=lambda _: None,
            collect_image_digests=lambda *_, **_kw: {},
            stop=stop,
            on_started=on_started,
            poll_seconds=0,
        )
    )
    try:
        await asyncio.wait_for(started.wait(), 5)
        await parks.idle()
        waits = len(parks.waits)
        if wake == "stop":
            stop.set()
        else:
            assert observers
            observers[-1].error = RuntimeError("synthetic watcher failure")
            observers[-1].changed.set()
        await asyncio.wait_for(cancelled.wait(), 5)
        await parks.idle(after=waits)
        assert reads == ([False] if wake == "watcher_failure" else [])
        assert observers
        assert len(observers) == (2 if wake == "watcher_failure" else 1)
        ready = True
        observers[-1].changed.set()
        done = await asyncio.wait_for(asyncio.shield(task), 5)
        if wake == "watcher_failure":
            assert done.status is RunStatus.FAILED
            assert done.error == "native runner state watch failed"
        else:
            assert done.status is RunStatus.CANCELLED
        assert reads == ([False, True] if wake == "watcher_failure" else [True])
    finally:
        ready = True
        if observers:
            observers[-1].changed.set()
        await asyncio.gather(task, return_exceptions=True)


async def test_phase_refuses_to_launch_when_native_watch_setup_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed native subscription prevents starting the Harbor supervisor."""
    named, trees, tasks, manifest = await _stage(tmp_path, phase=BatchPhase.AGENT)
    submissions = []

    class Runner:
        """Record any attempt to launch a supervisor."""

        def __init__(self, root, **kwargs):
            """Retain the expected job directory."""
            self.root = root
            self.on_supervisor_exit = None

        def job_dir(self, job_id):
            """Return the directory to be watched before launch."""
            return self.root / str(job_id)

        async def submit(self, spec):
            """Record an unexpected launch."""
            submissions.append(spec)
            return RunHandle(job_id=manifest.job_id, status=RunStatus.RUNNING)

    def fail_watch(*args, **kwargs):
        """Reject a native subscription before the runner can submit."""
        raise RuntimeError("native watch unavailable")

    monkeypatch.setattr("ge_core.gcp_batch.runner.LocalHarborRunner", Runner)
    monkeypatch.setattr("ge_core.gcp_batch.runner._AsyncTreeChanges", fail_watch)
    with pytest.raises(RuntimeError, match="native watch unavailable"):
        await run_phase(
            job_id=manifest.job_id,
            phase=BatchPhase.AGENT,
            named=named,
            task_cas_for=_stores(tasks, trees),
            work=tmp_path / "work",
            secret=None,
            stage=lambda _: None,
            collect_image_digests=lambda *_, **_kw: {},
        )
    assert submissions == []


@pytest.mark.parametrize("recover", [False, True])
async def test_watch_failure_holds_live_channel_until_native_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recover: bool
) -> None:
    """A live phase retains its token until a receipt or watcher recovery."""
    options, _ = await setup_source_phase(tmp_path, monkeypatch)
    options["poll_seconds"] = 0
    parks = _Parks(monkeypatch)
    started = asyncio.Event()
    cancelled = asyncio.Event()
    rearm_failed = asyncio.Event()
    recovered = asyncio.Event()
    allow_recovery = False
    runners: list[_ChildRunner] = []
    channels = []
    observers = []
    cancellations = []

    class Changes:
        """Fail the active watcher and reject rearming until released."""

        def __init__(self, paths, *, predicate):
            """Retain the first watcher or a permitted replacement."""
            if observers and not allow_recovery:
                rearm_failed.set()
                raise RuntimeError("native subscription unavailable")
            self.changed = asyncio.Event()
            self.error = None
            observers.append(self)
            if len(observers) > 1:
                recovered.set()

        async def close(self):
            """Close the controlled native observer."""

    class Runner(_ChildRunner):
        """Keep the child running while recording a cancellation request."""

        def __init__(self, root: Path, **kwargs: object) -> None:
            """Join the test's runners."""
            super().__init__(root, **kwargs)
            runners.append(self)

        async def cancel(self, handle: RunHandle) -> RunHandle:
            """Record the request and leave the child running."""
            cancellations.append(handle.job_id)
            cancelled.set()
            return handle

    def channel(host, callback):
        """Retain the real private token channel for lifecycle assertions."""
        instance = SourceTokenChannel(host, callback)
        channels.append(instance)
        return instance

    async def mint():
        """Provide an unexpired local pull token."""
        return PullToken("synthetic-token", datetime.now(UTC) + timedelta(hours=1))

    async def on_started(_handle):
        """Expose a successfully submitted child."""
        started.set()

    monkeypatch.setattr("ge_core.gcp_batch.runner._AsyncTreeChanges", Changes)
    monkeypatch.setattr("ge_core.gcp_batch.runner.SourceTokenChannel", channel)
    monkeypatch.setattr("ge_core.gcp_batch.runner.LocalHarborRunner", Runner)
    task = asyncio.create_task(
        run_phase(**options, source_build_token_source=mint, on_started=on_started)
    )
    try:
        await asyncio.wait_for(started.wait(), 10)
        await parks.idle()
        waits = len(parks.waits)
        observers[0].error = RuntimeError("native watch lost")
        observers[0].changed.set()
        await asyncio.wait_for(cancelled.wait(), 5)
        await asyncio.wait_for(rearm_failed.wait(), 5)
        await parks.beyond(waits + 1)
        assert not task.done() and cancellations == [options["job_id"]]
        assert channels[0].path is not None and channels[0].path.exists()
        if recover:
            allow_recovery = True
            await asyncio.wait_for(recovered.wait(), 5)
        runners[0].exit()
        done = await asyncio.wait_for(asyncio.shield(task), 5)
        if not recover:
            assert not recovered.is_set()
        assert done.status is RunStatus.SUCCEEDED
        assert channels[0].path is not None and not channels[0].path.parent.exists()
    finally:
        allow_recovery = True
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("phase", [BatchPhase.AGENT, BatchPhase.GRADER])
async def test_phase_consumes_receipt_before_supervisor_callback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: BatchPhase
) -> None:
    """A committed receipt wakes the phase without waiting for the reaper."""
    named, trees, tasks, manifest = await _stage(tmp_path, phase=phase)
    if phase is BatchPhase.GRADER:
        source = tmp_path / "source"
        job = source / "jobs" / str(manifest.job_id)
        job.mkdir(parents=True)
        (job / "result.json").write_text("{}")
        manifest.source_output_digest = (await trees.put_dir_layered(source)).digest
        await named.write(
            manifest_object(manifest.job_id, phase), manifest.model_dump_json().encode()
        )
    started = asyncio.Event()
    observers = []
    runners = []
    reads = []
    parks = _Parks(monkeypatch)

    class Changes:
        """Deliver exact controlled native paths without invoking the reaper."""

        def __init__(self, paths, *, predicate):
            """Arm observation before the phase submits."""
            self.changed = asyncio.Event()
            self.error = None
            observers.append(self)

        async def close(self):
            """Close the controlled observer."""

    class Runner:
        """Expose an authoritative receipt before supervisor exit delivery."""

        def __init__(self, root, **kwargs):
            """Retain the job root and supervisor callback."""
            self.root = root
            self.on_supervisor_exit = None
            runners.append(self)

        def job_dir(self, job_id):
            """Create the fixture's receipt directory."""
            path = self.root / str(job_id)
            path.mkdir(parents=True, exist_ok=True)
            return path

        async def submit(self, spec):
            """Start only after the native observer exists."""
            assert observers
            return RunHandle(job_id=manifest.job_id, status=RunStatus.RUNNING)

        async def status(self, handle):
            """Consume only the atomically published terminal receipt."""
            receipt = self.job_dir(handle.job_id) / "exit_code"
            reads.append(receipt.exists())
            return handle.model_copy(
                update={
                    "status": RunStatus.SUCCEEDED
                    if receipt.exists()
                    else RunStatus.RUNNING
                }
            )

    async def on_started(_handle):
        """Expose the running phase before any receipt is written."""
        started.set()

    monkeypatch.setattr("ge_core.gcp_batch.runner.LocalHarborRunner", Runner)
    monkeypatch.setattr("ge_core.gcp_batch.runner._AsyncTreeChanges", Changes)
    task = asyncio.create_task(
        run_phase(
            job_id=manifest.job_id,
            phase=phase,
            named=named,
            task_cas_for=_stores(tasks, trees),
            work=tmp_path / "work",
            secret=None,
            stage=lambda _: None,
            collect_image_digests=lambda *_, **_kw: {},
            on_started=on_started,
            poll_seconds=0,
        )
    )
    try:
        await asyncio.wait_for(started.wait(), 5)
        job = runners[0].job_dir(manifest.job_id)
        await parks.idle()
        assert reads == []
        staged = job / ".exit_code.1.tmp"
        staged.write_text("0")
        staged.replace(job / "exit_code")
        observers[0].changed.set()
        done = await asyncio.wait_for(asyncio.shield(task), 2)
        assert done.status is RunStatus.SUCCEEDED
        assert reads == [True]
    finally:
        if not task.done() and runners and runners[0].on_supervisor_exit:
            runners[0].on_supervisor_exit(manifest.job_id)
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("phase", [BatchPhase.AGENT, BatchPhase.GRADER])
@pytest.mark.parametrize(
    "transition", ["group", "intent", "intent-clock", "intent-staged", "handoff"]
)
async def test_phase_checks_only_after_runtime_group_exit(
    tmp_path, monkeypatch, phase, transition
):
    """Wait for a live group or launch intent to become inactive."""
    from types import SimpleNamespace

    from ge_core.harbor_runtime import (
        LaunchIntent,
        _publish_launch_intent,
        runtime_state,
    )
    from ge_core.ports.runner import RuntimeState

    options, _ = await setup_source_phase(
        tmp_path, monkeypatch, kind="shared", phase=phase
    )
    options["poll_seconds"] = 0
    parks = _Parks(monkeypatch)
    clock = _Clock(monkeypatch)
    group_gone = asyncio.Event()
    started = asyncio.Event()
    armed = asyncio.Event()
    handoff = asyncio.Event()
    handoff_read = asyncio.Event()
    reads = []
    runners = []
    watchers = []

    class Changes:
        """Keep the native receipt watcher quiet during the liveness transition."""

        def __init__(self, paths, *, predicate):
            """Expose a quiet event."""
            self.changed = asyncio.Event()
            self.error = None
            watchers.append(self)

        async def close(self):
            """Close the fixture watcher."""

    class Runner:
        """Report active until the owned group transition occurs."""

        def __init__(self, root, **kwargs):
            """Keep the phase root and callback."""
            self.root = root
            self.on_supervisor_exit = None
            self._launch_intent_timeout_seconds = 0.5
            runners.append(self)

        def job_dir(self, job_id):
            """Create a phase directory."""
            path = self.root / str(job_id)
            path.mkdir(parents=True, exist_ok=True)
            return path

        async def submit(self, spec):
            """Return a running phase with a dead owner's near-expiry intent."""
            if transition not in {"group", "handoff"}:
                _publish_launch_intent(
                    self.job_dir(options["job_id"]) / "runtime.json",
                    LaunchIntent(str(options["job_id"]), 999999, "dead", clock.now),
                )
                if transition == "intent-staged":
                    (
                        self.job_dir(options["job_id"]) / ".runtime.json.stage.tmp"
                    ).write_text("partial")
            return RunHandle(job_id=options["job_id"], status=RunStatus.RUNNING)

        async def status(self, handle):
            """Count authoritative reads before and after the terminal transition."""
            done = (
                group_gone.is_set()
                if transition in {"group", "handoff"}
                else (
                    runtime_state(
                        self.job_dir(handle.job_id) / "runtime.json",
                        launch_intent_timeout_seconds=self._launch_intent_timeout_seconds,
                    )
                    is RuntimeState.INACTIVE
                )
            )
            reads.append(done)
            if transition == "handoff" and len(reads) == 2:
                handoff_read.set()
            return handle.model_copy(
                update={"status": RunStatus.SUCCEEDED if done else RunStatus.RUNNING}
            )

    def read_record(_path):
        """Expose the owned runtime group's recorded identity."""
        return SimpleNamespace(pgid=42)

    def group_probe(pgid, signum):
        """Report the kernel transition without reading receipt state."""
        assert (pgid, signum) == (42, 0)
        if group_gone.is_set():
            raise ProcessLookupError

    async def on_started(_handle):
        """Notify the test that the supervisor is registered."""
        started.set()

    def missing_owner(_pid):
        """Represent the dead owner of the launch intent."""
        return None

    monkeypatch.setattr("ge_core.gcp_batch.runner._AsyncTreeChanges", Changes)
    monkeypatch.setattr("ge_core.gcp_batch.runner.LocalHarborRunner", Runner)
    if transition == "group":
        monkeypatch.setattr("ge_core.gcp_batch.runner.read_runtime_record", read_record)
        monkeypatch.setattr("ge_core.gcp_batch.runner.os.killpg", group_probe)
    elif transition != "handoff":
        monkeypatch.setattr(
            "ge_core.harbor_runtime.process_start_identity", missing_owner
        )
    if transition == "handoff":
        monitors = []

        async def monitor(_job_dir, _interval, _timeout):
            """Deliver handoff and deadline together, then wait for group exit."""
            monitors.append(True)
            if len(monitors) == 1:
                armed.set()
                await handoff.wait()
                watchers[0].changed.set()
            else:
                await group_gone.wait()

        monkeypatch.setattr("ge_core.gcp_batch.runner._runtime_group_exit", monitor)
    task = asyncio.create_task(run_phase(**options, on_started=on_started))
    try:
        await asyncio.wait_for(started.wait(), 5)
        await parks.idle()
        waits = len(parks.waits)
        runners[0].on_supervisor_exit(options["job_id"])
        await parks.beyond(waits)
        deadline = armed if transition == "handoff" else clock.armed
        await asyncio.wait_for(deadline.wait(), 2)
        assert reads == [False]
        if transition == "intent-clock":
            clock.now -= 0.75
        if transition == "group":
            group_gone.set()
        elif transition == "handoff":
            handoff.set()
            await asyncio.wait_for(handoff_read.wait(), 2)
            group_gone.set()
        waits = len(parks.waits)
        clock.flowing.set()
        if transition == "intent-staged":
            await parks.idle(after=waits)
            assert reads == [False, False]
            (runners[0].job_dir(options["job_id"]) / ".runtime.json.stage.tmp").unlink()
            watchers[0].changed.set()
        assert (
            await asyncio.wait_for(asyncio.shield(task), 3)
        ).status is RunStatus.SUCCEEDED
        assert reads == (
            [False, False, True]
            if transition in {"intent-clock", "intent-staged", "handoff"}
            else [False, True]
        )
    finally:
        group_gone.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_reaped_supervisor_does_not_wait_for_a_reused_pid(tmp_path, monkeypatch):
    """The exact reaped child remains dead when its numeric PID is reused."""
    import subprocess
    import sys
    import time

    from ge_core.harbor_runtime import LaunchIntent, _publish_launch_intent

    options, _ = await setup_source_phase(tmp_path, monkeypatch, kind="shared")
    started = asyncio.Event()
    instances = []
    reads = []

    class Changes:
        """Keep native file events quiet while the owned reaper is exercised."""

        def __init__(self, paths, *, predicate):
            """Expose the phase's file-change event."""
            self.changed = asyncio.Event()
            self.error = None

        async def close(self):
            """Close the controlled observer."""

    class Runner(LocalHarborRunner):
        """Use real LocalHarborRunner status for a real short-lived child."""

        def __init__(self, root, **kwargs):
            """Retain the runner and its short intent deadline."""
            super().__init__(root, **kwargs)
            self._launch_intent_timeout_seconds = 0.2
            instances.append(self)

        async def submit(self, spec):
            """Record a real child and its expired claimed launch intent."""
            job = self.job_dir(options["job_id"])
            job.mkdir(parents=True, exist_ok=True)
            self.process = subprocess.Popen([sys.executable, "-c", "pass"])
            handle = RunHandle(
                job_id=options["job_id"],
                status=RunStatus.RUNNING,
                external_ref=str(self.process.pid),
            )
            self._write_handle(handle)
            _publish_launch_intent(
                job / "runtime.json",
                LaunchIntent(str(handle.job_id), 999999, "dead", time.time() - 1),
            )
            return handle

        async def _status_after_supervisor_exit(self, handle):
            """Record the status resolved after the owned Popen is reaped."""
            result = await super()._status_after_supervisor_exit(handle)
            reads.append(result.status)
            return result

    def reused_pid(_pid):
        """Represent an unrelated live process holding the old numeric PID."""
        return True

    def missing_owner(_pid):
        """The claimed launch owner has already exited."""
        return None

    async def on_started(_handle):
        """Expose the registered owned-supervisor callback."""
        started.set()

    monkeypatch.setattr("ge_core.gcp_batch.runner._AsyncTreeChanges", Changes)
    monkeypatch.setattr("ge_core.gcp_batch.runner.LocalHarborRunner", Runner)
    monkeypatch.setattr("ge_core.adapters.local_runner._pid_alive", reused_pid)
    monkeypatch.setattr("ge_core.harbor_runtime.process_start_identity", missing_owner)
    task = asyncio.create_task(run_phase(**options, on_started=on_started))
    try:
        await asyncio.wait_for(started.wait(), 5)
        runner = instances[0]
        handle = runner.read_handle(options["job_id"])
        assert handle is not None
        assert (await runner.status(handle)).status is RunStatus.RUNNING
        assert not (runner.job_dir(handle.job_id) / "runtime.json").exists()
        await asyncio.to_thread(runner._await_supervisor, runner.process, handle.job_id)
        result = await asyncio.wait_for(asyncio.shield(task), 3)
        assert result.status is RunStatus.FAILED
        assert reads == [RunStatus.FAILED]
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        if instances and instances[0].process.poll() is None:
            instances[0].process.kill()
            instances[0].process.wait()
