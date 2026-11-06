"""The in-VM runner publishes live steps while the agent phase runs (414)."""

from __future__ import annotations

import asyncio
import json
import sys
import textwrap
from pathlib import Path

import pytest
from test_gcp_batch_runner_script import _fake_harbor, _stage, _stores

from ge_core.gcp_batch.manifest import (
    BatchPhase,
    SecretPayload,
    done_object,
    manifest_object,
)
from ge_core.gcp_batch.runner import run_phase
from ge_core.live_relay import live_prefix
from ge_core.live_trajectory import LiveStepBatch, LiveStreamMeta
from ge_core.models.credential import CredentialMaterial
from ge_core.models.market import CredentialSource
from ge_core.ports.runner import RunStatus


def _fake_live_harbor(tmp_path: Path, *, release: Path, secret: str) -> Path:
    """A Harbor that writes a prose transcript line, then waits to be released."""
    script = tmp_path / "fake-live-harbor.py"
    script.write_text(
        textwrap.dedent(
            f"""\
            import json, pathlib, sys, time, yaml
            args = sys.argv[1:]
            config_path = pathlib.Path(args[args.index("-c") + 1])
            config = yaml.safe_load(config_path.read_text())
            job_dir = pathlib.Path(config["jobs_dir"]) / config["job_name"]
            trial = job_dir / "trial-1"
            (trial / "agent").mkdir(parents=True)
            (trial / "config.json").write_text(
                json.dumps({{"agent": {{"name": "antigravity-cli"}}}})
            )
            print("harbor started", flush=True)
            (trial / "agent" / "antigravity-cli.txt").write_text(
                "thinking with {secret} in hand\\n"
            )
            while not pathlib.Path({str(release)!r}).exists():
                time.sleep(0.01)
            (trial / "result.json").write_text(json.dumps({{"id": "t-1"}}))
            (job_dir / "result.json").write_text(
                json.dumps({{"id": config["job_name"]}})
            )
            raise SystemExit(0)
            """
        )
    )
    binary = tmp_path / "harbor-live"
    binary.write_text(f'#!/bin/sh\nexec {sys.executable} {script} "$@"\n')
    binary.chmod(0o755)
    return binary


async def test_agent_phase_pushes_scrubbed_live_batches_before_done(
    tmp_path: Path,
) -> None:
    secret = "sk-byo-0123456789abcdefghijklmnopqrstuv"
    release = tmp_path / "release"
    harbor = _fake_live_harbor(tmp_path, release=release, secret=secret)
    named, trees, task_cas, manifest = await _stage(tmp_path, phase=BatchPhase.AGENT)
    secret_payload = SecretPayload(
        credential=CredentialMaterial(
            env={"OPENAI_API_KEY": secret}, source=CredentialSource.BYO_API_KEY
        )
    )
    prefix = live_prefix(manifest.job_id, "agent")
    batch_name = f"{prefix}trial-1/batches/00000001.jsonl"

    async def release_once_live() -> None:
        deadline = asyncio.get_running_loop().time() + 10
        while not await named.exists(batch_name):
            assert asyncio.get_running_loop().time() < deadline, "no live batch"
            await asyncio.sleep(0.02)
        # Live before terminal: the batch is up while done.json is not.
        assert not await named.exists(done_object(manifest.job_id, BatchPhase.AGENT))
        release.write_text("go")

    releaser = asyncio.create_task(release_once_live())
    done = await run_phase(
        job_id=manifest.job_id,
        phase=BatchPhase.AGENT,
        named=named,
        task_cas_for=_stores(task_cas, trees),
        work=tmp_path / "work",
        secret=secret_payload,
        harbor_bin=str(harbor),
        poll_seconds=0.05,
        live_poll_seconds=0.05,
        collect_image_digests=lambda _dir, _refs: {},
        stage=lambda _images: None,
    )
    await releaser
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


async def test_grader_phase_pushes_no_live_objects(tmp_path: Path) -> None:
    harbor = _fake_harbor(tmp_path)
    (tmp_path / "grader").mkdir()
    agent_named, trees, task_cas, agent_manifest = await _stage(
        tmp_path, phase=BatchPhase.AGENT
    )
    agent_done = await run_phase(
        job_id=agent_manifest.job_id,
        phase=BatchPhase.AGENT,
        named=agent_named,
        task_cas_for=_stores(task_cas, trees),
        work=tmp_path / "work-agent",
        secret=None,
        harbor_bin=str(harbor),
        poll_seconds=0.05,
        collect_image_digests=lambda _dir, _refs: {},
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
    done = await run_phase(
        job_id=manifest.job_id,
        phase=BatchPhase.GRADER,
        named=named,
        task_cas_for=_stores(task_cas, trees),
        work=tmp_path / "work-grader",
        secret=None,
        harbor_bin=str(harbor),
        poll_seconds=0.05,
        live_poll_seconds=0.05,
        collect_image_digests=lambda _dir, _refs: {},
        stage=lambda _images: None,
    )
    assert done.status is RunStatus.SUCCEEDED
    for phase in ("grader", "agent"):
        names = [n async for n in named.names(live_prefix(manifest.job_id, phase))]
        assert names == [], phase


@pytest.mark.parametrize("cancel_cleanup", [False, True])
async def test_exceptional_phase_joins_live_worker_before_cleanup(
    tmp_path: Path, monkeypatch, cancel_cleanup: bool
) -> None:
    """An on-start failure joins publication before leaving the phase runner."""
    import threading

    from ge_core.adapters.local_runner import LocalHarborRunner
    from ge_core.gcp_batch import runner as runner_module
    from ge_core.live.watcher import TrialWatcher
    from ge_core.live_relay import LiveRelayPush

    named, trees, task_cas, manifest = await _stage(tmp_path, phase=BatchPhase.AGENT)
    harbor = _fake_live_harbor(tmp_path, release=tmp_path / "release", secret="none")
    started = asyncio.Event()
    cancelled = asyncio.Event()
    cleaned = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    local = tmp_path / "last-local-write"
    relayed = []

    def watch(self, *args, **kwargs):
        """Hold the worker until the test releases its final write."""
        loop.call_soon_threadsafe(started.set)
        assert release.wait(15)
        local.write_text("final")
        return []

    async def sync(self, *args, **kwargs):
        """Observe the worker's last local write at relay time."""
        relayed.append(local.read_text() if local.exists() else None)
        return 0

    async def on_started(_handle):
        """Fail only once publication is inside the worker thread."""
        await started.wait()
        raise RuntimeError("start callback failed")

    original_cancel = LocalHarborRunner.cancel

    async def cancel(self, handle):
        """Signal when Harbor cancellation has returned to the phase runner."""
        result = await original_cancel(self, handle)
        cancelled.set()
        return result

    original_cleanup = runner_module.cleanup_image_builds

    async def cleanup(*args):
        """Record cleanup after publication finishes."""
        await original_cleanup(*args)
        cleaned.set()

    monkeypatch.setattr(runner_module, "cleanup_image_builds", cleanup)
    monkeypatch.setattr(LocalHarborRunner, "cancel", cancel)
    monkeypatch.setattr(TrialWatcher, "watch_job", watch)
    monkeypatch.setattr(LiveRelayPush, "sync", sync)
    task = asyncio.create_task(
        run_phase(
            job_id=manifest.job_id,
            phase=BatchPhase.AGENT,
            named=named,
            task_cas_for=_stores(task_cas, trees),
            work=tmp_path / "work",
            secret=None,
            harbor_bin=str(harbor),
            poll_seconds=0.05,
            on_started=on_started,
            collect_image_digests=lambda _dir, _refs: {},
            stage=lambda _images: None,
        )
    )
    try:
        await asyncio.wait_for(started.wait(), 5)
        await asyncio.wait_for(cancelled.wait(), 10)
        await asyncio.sleep(0.1)
        assert not task.done() and relayed == []
        if cancel_cleanup:
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
        release.set()
        if cancel_cleanup:
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 5)
        else:
            with pytest.raises(RuntimeError, match="start callback failed"):
                await asyncio.wait_for(task, 5)
        assert relayed and all(value == "final" for value in relayed)
        assert cleaned.is_set()
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("close_fails", [False, True])
async def test_cancel_during_receipt_watch_close_still_finishes_live_relay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, close_fails: bool
) -> None:
    """Join observation and preserve cancellation even if its close fails."""
    named, trees, task_cas, manifest = await _stage(tmp_path, phase=BatchPhase.AGENT)
    closing = asyncio.Event()
    release = asyncio.Event()
    finished = asyncio.Event()

    class Changes:
        """Hold receipt watcher shutdown until the test releases it."""

        def __init__(self, paths, *, predicate):
            """Create a quiet receipt observer."""
            self.changed = asyncio.Event()
            self.error = None

        async def close(self):
            """Expose a cancellation while observer shutdown is pending."""
            closing.set()
            await release.wait()
            if close_fails:
                raise RuntimeError("receipt observer close failed")

    class Live:
        """Track the final live relay after observer shutdown."""

        def __init__(self, *args, **kwargs):
            """Accept the phase's live publication configuration."""

        async def run(self, stop):
            """Wait for the phase to stop live publication."""
            await stop.wait()

        async def finish(self):
            """Record the required final relay."""
            finished.set()

    async def fail_start(_handle):
        """Enter the phase's exceptional cleanup path."""
        raise RuntimeError("start callback failed")

    monkeypatch.setattr("ge_core.gcp_batch.runner._AsyncTreeChanges", Changes)
    monkeypatch.setattr("ge_core.gcp_batch.runner.VmLivePublication", Live)
    task = asyncio.create_task(
        run_phase(
            job_id=manifest.job_id,
            phase=BatchPhase.AGENT,
            named=named,
            task_cas_for=_stores(task_cas, trees),
            work=tmp_path / "work",
            secret=None,
            harbor_bin=str(_fake_harbor(tmp_path)),
            on_started=fail_start,
            collect_image_digests=lambda *_: {},
            stage=lambda _: None,
        )
    )
    try:
        await asyncio.wait_for(closing.wait(), 10)
        task.cancel()
        await asyncio.sleep(0.1)
        assert not task.done() and not finished.is_set()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 10)
        assert finished.is_set()
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
