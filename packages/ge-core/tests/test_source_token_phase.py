import asyncio
import contextlib
import json
import os
import shlex
import sys
import textwrap
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
import test_gcp_batch_runner_script as fixtures

from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.gcp_batch.egress import sidecar_local_name
from ge_core.gcp_batch.manifest import BatchPhase, SecretPayload, manifest_object
from ge_core.gcp_batch.runner import run_phase
from ge_core.ports.runner import RunStatus
from ge_core.source_token_channel import (
    PullToken,
    SourceTokenChannel,
    read_source_token_channel,
)

HOST = "registry.example"
BASE = HOST + "/base@sha256:" + "a" * 64
SIDECAR = HOST + "/sidecar@sha256:" + "e" * 64


async def setup(tmp_path, monkeypatch, *, kind="private", phase=BatchPhase.AGENT):
    original = fixtures._task_bundle

    def bundle(path):
        root = original(path)
        if kind == "shared":
            return root
        base = BASE if kind == "private" else BASE.replace(HOST, "public.example")
        approvals = f'"base:1"="{base}"\n' if kind != "scratch" else ""
        with (root / "task.toml").open("a") as stream:
            stream.write(
                '\n[metadata.ge]\nimage_policy="on_demand"\n'
                f"[metadata.ge.source_images]\n{approvals}"
                '[metadata.ge.build_network]\nmode="none"\n'
            )
        (root / "environment/Dockerfile").write_text(
            "FROM scratch\n" if kind == "scratch" else "FROM base:1\n"
        )
        return root

    monkeypatch.setattr(fixtures, "_task_bundle", bundle)
    named, trees, task_cas, manifest = await fixtures._stage(tmp_path, phase=phase)
    images = {sidecar_local_name(): SIDECAR}
    if kind in {"private", "public"}:
        images["base:1"] = (
            BASE if kind == "private" else BASE.replace(HOST, "public.example")
        )
    manifest.images = images
    if phase is BatchPhase.GRADER:
        source = tmp_path / "agent"
        job = source / "jobs" / str(manifest.job_id)
        job.mkdir(parents=True)
        (job / "result.json").write_text("{}")
        manifest.source_output_digest = (await trees.put_dir_layered(source)).digest
    await named.write(
        manifest_object(manifest.job_id, phase), manifest.model_dump_json().encode()
    )
    staged = []
    return dict(
        job_id=manifest.job_id,
        phase=phase,
        named=named,
        task_cas_for=fixtures._stores(task_cas, trees),
        work=tmp_path / "work",
        secret=SecretPayload(),
        harbor_bin=str(fixtures._fake_harbor(tmp_path)),
        poll_seconds=0.01,
        stage=staged.append,
        collect_image_digests=lambda *_, **_kw: {},
    ), staged


def waiting_harbor(tmp_path, up):
    """A fake `harbor` that opens the `up` FIFO once started, then waits for SIGTERM."""
    script = tmp_path / "waiting-harbor.py"
    script.write_text(
        textwrap.dedent(
            f"""\
            import signal
            signal.alarm(60)
            with open({str(up)!r}, "w") as stream:
                stream.write("up")
                stream.flush()
                signal.pause()
            """
        )
    )
    binary = tmp_path / "harbor-waiting"
    python, path = shlex.quote(sys.executable), shlex.quote(str(script))
    binary.write_text(f'#!/bin/sh\nexec {python} {path} "$@"\n')
    binary.chmod(0o755)
    return binary


async def harbor_is_up(up):
    """Return once the fake harbor wrote to `up`, so its supervisor has its handlers."""
    ready = asyncio.Event()
    loop = asyncio.get_running_loop()
    fd = os.open(up, os.O_RDONLY | os.O_NONBLOCK)

    def on_readable() -> None:
        """Count only the harbor's own bytes, never an empty read before it opens."""
        with contextlib.suppress(BlockingIOError):
            if os.read(fd, 2) == b"up":
                ready.set()

    loop.add_reader(fd, on_readable)
    try:
        await asyncio.wait_for(ready.wait(), 30)
    finally:
        loop.remove_reader(fd)
        os.close(fd)


@pytest.mark.parametrize("kind", ["shared", "scratch", "public"])
async def test_phases_without_private_source_dependencies_never_mint(
    tmp_path, monkeypatch, kind
):
    options, _ = await setup(tmp_path, monkeypatch, kind=kind)
    mint = AsyncMock(side_effect=AssertionError("must not mint"))
    done = await run_phase(**options, source_build_token_source=mint)
    assert done.status is RunStatus.SUCCEEDED
    mint.assert_not_awaited()


async def test_prebuilt_antigravity_batch_phase_does_not_require_source_setup(
    tmp_path, monkeypatch
):
    """A prebuilt Batch task does not enter source-build harness admission."""
    from ge_core.adapters.local_runner import LocalHarborRunner

    options, _ = await setup(tmp_path, monkeypatch, kind="shared")
    render = LocalHarborRunner._render_config
    configs = []

    def antigravity_config(self, spec):
        """Select a supported installer lacking source-build metadata."""
        spec.harbor_job_config["agents"] = [{"name": "antigravity-cli"}]
        rendered = render(self, spec)
        configs.append(rendered)
        return rendered

    monkeypatch.setattr(LocalHarborRunner, "_render_config", antigravity_config)
    done = await run_phase(**options)
    assert done.status is RunStatus.SUCCEEDED
    # A prebuilt Docker task runs in the guarded environment, never the source one.
    assert configs[0]["environment"]["import_path"] == (
        "ge_core.harbor.guarded_environment:GuardedDockerEnvironment"
    )
    assert "source_build_state" not in configs[0]["environment"].get("kwargs", {})


@pytest.mark.parametrize("phase", [BatchPhase.AGENT, BatchPhase.GRADER])
@pytest.mark.parametrize("failure", [None, "initial", "renewal", "submit"])
async def test_private_source_phase_owns_token_and_failure_lifecycle(
    tmp_path, monkeypatch, phase, failure
):
    options, staged = await setup(tmp_path, monkeypatch, phase=phase)
    up = tmp_path / "harbor-up"
    if failure == "renewal":
        os.mkfifo(up)
        options["harbor_bin"] = str(waiting_harbor(tmp_path, up))
    channels = []
    renew = asyncio.Event()
    attempted = asyncio.Event()
    calls = 0

    async def mint():
        nonlocal calls
        calls += 1
        if failure == "initial" or (failure == "renewal" and calls > 1):
            attempted.set()
            raise RuntimeError("provider-secret-must-not-leak")
        return PullToken("synthetic-pull-token", datetime.now(UTC) + timedelta(hours=1))

    async def sleep(_):
        await renew.wait()

    def channel(host, callback):
        item = SourceTokenChannel(host, callback, sleep=sleep)
        channels.append(item)
        return item

    monkeypatch.setattr("ge_core.gcp_batch.runner.SourceTokenChannel", channel)
    from ge_core.adapters.local_runner import LocalHarborRunner

    cancel = LocalHarborRunner.cancel
    cancellations = []

    async def cancel_runner(self, handle):
        cancellations.append(handle.job_id)
        return await cancel(self, handle)

    monkeypatch.setattr(LocalHarborRunner, "cancel", cancel_runner)
    if failure == "submit":
        monkeypatch.setattr(
            "ge_core.gcp_batch.runner.LocalHarborRunner.submit",
            AsyncMock(side_effect=RuntimeError("submit failed")),
        )

    async def started(_):
        assert channels[0].path is not None
        assert (
            read_source_token_channel(channels[0].path, (HOST,))[1].value
            == "synthetic-pull-token"
        )
        assert not channels[0].path.is_relative_to(options["work"])
        if failure == "renewal":
            await harbor_is_up(up)
            renew.set()
            await asyncio.wait_for(attempted.wait(), 1)

    if failure in {"initial", "submit"}:
        message = (
            "cannot refresh source registry authentication"
            if failure == "initial"
            else "submit failed"
        )
        with pytest.raises(RuntimeError, match=message) as caught:
            await run_phase(
                **options, source_build_token_source=mint, on_started=started
            )
        assert "provider-secret" not in str(caught.value)
    else:
        done = await asyncio.wait_for(
            run_phase(**options, source_build_token_source=mint, on_started=started), 30
        )
        assert done.status is (RunStatus.FAILED if failure else RunStatus.SUCCEEDED)
        restored = tmp_path / "receipt"
        await LocalFileStorage(tmp_path / "tree-cas").materialise_dir(
            done.output_digest, restored
        )
        if failure:
            assert "source registry authentication renewal failed" in done.error
            assert cancellations == [options["job_id"]]
            # The supervisor's own receipt for the TERM it forwarded to the harbor.
            assert done.harbor_exit_code == 143
        else:
            result = json.loads(
                (restored / "jobs" / str(options["job_id"]) / "result.json").read_text()
            )
            assert result["config"]["environment"]["kwargs"][
                "source_build_registry_token_path"
            ] == str(channels[0].path)
        for path in restored.rglob("*"):
            if path.is_file():
                assert b"synthetic-pull-token" not in path.read_bytes()
    assert staged == [{sidecar_local_name(): SIDECAR}]
    assert channels[0].path is not None and not channels[0].path.parent.exists()
