"""The in-VM runner publishes live steps while the agent phase runs (414)."""

from __future__ import annotations

import asyncio
import json
import sys
import textwrap
from pathlib import Path

from test_gcp_batch_runner_script import _fake_harbor, _stage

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
    named, batch_cas, task_cas, manifest = await _stage(
        tmp_path, phase=BatchPhase.AGENT
    )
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
        batch_cas=batch_cas,
        task_cas_for=lambda _loc: task_cas,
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
    await batch_cas.materialise_dir(done.output_digest, restored)
    live_dir = restored / "jobs" / str(manifest.job_id) / "trial-1" / ".ge-live"
    assert (live_dir / "steps.jsonl").is_file()
    assert json.loads((live_dir / "meta.json").read_text())["state"] == "running"


async def test_grader_phase_pushes_no_live_objects(tmp_path: Path) -> None:
    harbor = _fake_harbor(tmp_path)
    (tmp_path / "grader").mkdir()
    agent_named, batch_cas, task_cas, agent_manifest = await _stage(
        tmp_path, phase=BatchPhase.AGENT
    )
    agent_done = await run_phase(
        job_id=agent_manifest.job_id,
        phase=BatchPhase.AGENT,
        named=agent_named,
        batch_cas=batch_cas,
        task_cas_for=lambda _loc: task_cas,
        work=tmp_path / "work-agent",
        secret=None,
        harbor_bin=str(harbor),
        poll_seconds=0.05,
        collect_image_digests=lambda _dir, _refs: {},
        stage=lambda _images: None,
    )
    named, _batch_cas, _task_cas, manifest = await _stage(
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
        batch_cas=batch_cas,
        task_cas_for=lambda _loc: task_cas,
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
