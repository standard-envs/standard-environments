"""Reproduce credential, admission and reaper failures in local conversion."""

import asyncio
import json
import shutil
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from contextlib import suppress
from threading import Event, Thread
from types import SimpleNamespace

import pytest
from test_local_conversion import login, spec
from test_local_second_wave import configured

from ge_core.harbor.image_sources import ImageSourceError
from ge_core.plugins.skill2env import local_runner, local_runtime
from ge_core.plugins.skill2env.local_runner import Skill2EnvLocalRunner, write_private
from ge_core.ports.runner import RunStatus, RuntimeState


def test_concurrent_finalizers_preserve_rotation(tmp_path, monkeypatch):
    """Two real flock callers retain the sole rotation despite a stale auth read."""
    credentials = tmp_path / "credential"
    credentials.mkdir()
    write_private(credentials / "original.json", login("old"))
    write_private(credentials / "auth.json", login("new"))
    selected, release, second_started = Event(), Event(), Event()
    original = local_runtime.native_auth_rotation

    def read(original_auth, path):
        """Pause the first caller after selection while the second attempts cleanup."""
        if not selected.is_set():
            selected.set()
            assert release.wait(5)
        return original(original_auth, path)

    def second():
        """Enter the second finalizer through its production lock boundary."""
        second_started.set()
        local_runtime.finish_creator_login(tmp_path)

    monkeypatch.setattr(local_runtime, "native_auth_rotation", read)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(local_runtime.finish_creator_login, tmp_path)
        assert selected.wait(5)
        other = pool.submit(second)
        try:
            assert second_started.wait(5)
            with suppress(TimeoutError):
                other.result(timeout=0.2)
        finally:
            release.set()
        first.result(timeout=5)
        other.result(timeout=5)
    assert (credentials / "rotated.json").read_text() == login("new")
    assert not (credentials / "auth.json").exists()
    assert not (credentials / "rotation-pending.json").exists()


@pytest.mark.parametrize("outcome", ["active", "crashed", "terminal"])
async def test_reaper_failure_preserves_adoptable_launch(
    tmp_path, monkeypatch, outcome
):
    """A spawned supervisor survives thread exhaustion without losing its login."""
    runner, request = Skill2EnvLocalRunner(configured(tmp_path)), spec()
    request = request.model_copy(
        update={
            "credential": request.credential.model_copy(
                update={"env": {"CODEX_AUTH_JSON": login("old")}}
            )
        }
    )
    launches = []
    popen = local_runner.subprocess.Popen

    def launch(command, **kwargs):
        """Run the real nonce-fenced runtime with a cheap, sleeping child."""
        command = command[: command.index("--") + 1] + [
            "-c",
            "import time; time.sleep(30)",
        ]
        child = popen(command, **kwargs)
        launches.append(child)
        return child

    def fail(thread):
        """Represent failure to allocate only the optional local reaper thread."""
        raise RuntimeError("can't start new thread")

    class Reaper(Thread):
        """The runner's own reaper thread; asyncio's executor threads still start."""

        start = fail

    monkeypatch.setattr(local_runner.subprocess, "Popen", launch)
    monkeypatch.setattr(local_runner, "threading", SimpleNamespace(Thread=Reaper))

    async def cleanup(root, job_id):
        """Allow owned cleanup without Docker after the controlled child crashes."""
        assert job_id == request.job_id

    monkeypatch.setattr(local_runtime, "cleanup", cleanup)
    try:
        accepted = True
        try:
            first = await runner.submit(request)
        except RuntimeError:
            accepted = False
            first = runner.read_handle(request.job_id)
        assert first is not None
        root = runner._directory(request.job_id)
        for _ in range(100):
            if (
                json.loads((root / "runtime.json").read_text()).get("pid")
                == launches[0].pid
            ):
                break
            await asyncio.sleep(0.02)
        assert local_runner.runtime_state(root / "runtime.json") is RuntimeState.ACTIVE
        assert runner.read_handle(request.job_id).status is RunStatus.RUNNING
        assert (root / "credential/auth.json").read_text() == login("old")
        assert (await runner.submit(request)).status is RunStatus.RUNNING
        assert len(launches) == 1
        if outcome != "active":
            if outcome == "terminal":
                shutil.rmtree(root / "credential")
                state = local_runner.LocalConversionState.model_validate_json(
                    first.external_ref
                )
                local_runner.save_state(
                    root, state.model_copy(update={"status": RunStatus.SUCCEEDED})
                )
            launches[0].kill()
            replacement = Skill2EnvLocalRunner(configured(tmp_path))
            for _ in range(100):
                if launches[0].returncode is not None:
                    break
                await asyncio.sleep(0.02)
            assert launches[0].returncode is not None
            current = await replacement.status(first)
            assert current.status is (
                RunStatus.SUCCEEDED if outcome == "terminal" else RunStatus.FAILED
            )
            assert not (root / "credential/auth.json").exists()
        assert accepted
    finally:
        for child in launches:
            child.terminate()
            child.wait(timeout=5)
        await asyncio.sleep(0.25)


@pytest.mark.parametrize("field", ["generation_allowed_hosts", "build_allowed_hosts"])
@pytest.mark.parametrize(
    "hosts",
    [
        ["*.example.com"],
        ["10.0.0.0/8"],
        ["EXAMPLE.com"],
        ["example.com:443"],
        ["example.com", "example.com"],
        [f"a{i}.example.com" for i in range(129)],
    ],
)
async def test_invalid_local_policy_precedes_secret_staging(
    tmp_path, monkeypatch, field, hosts
):
    """Local admission applies the same exact-host grammar as hosted admission."""
    configuration = configured(tmp_path)
    configuration = configuration.model_copy(
        update={"skill2env": configuration.skill2env.model_copy(update={field: hosts})}
    )
    runner, request = Skill2EnvLocalRunner(configuration), spec()
    monkeypatch.setattr(
        local_runner.subprocess,
        "Popen",
        lambda *args, **kwargs: SimpleNamespace(wait=lambda: 0),
    )
    with pytest.raises(ValueError, match=field):
        await runner.submit(request)
    assert not runner._directory(request.job_id).exists()


@pytest.mark.parametrize("hosts", [[], ["example.com"]])
async def test_valid_local_policy_is_ready(tmp_path, hosts):
    """Empty deny-all and exact-host allowlists remain admitted controls."""
    configuration = configured(tmp_path)
    configuration = configuration.model_copy(
        update={
            "skill2env": configuration.skill2env.model_copy(
                update={"generation_allowed_hosts": hosts, "build_allowed_hosts": hosts}
            )
        }
    )
    await Skill2EnvLocalRunner(configuration).ensure_ready()


@pytest.mark.parametrize("phase", ["generation", "validation"])
@pytest.mark.parametrize("field", ["generation_allowed_hosts", "build_allowed_hosts"])
async def test_phase_rejects_invalid_frozen_policy_before_io(
    tmp_path, monkeypatch, phase, field
):
    """Direct phase execution revalidates frozen hosts before source or Docker IO."""
    configuration, request = configured(tmp_path), spec()
    write_private(
        tmp_path / "request.json", json.dumps(request.harbor_job_config["skill2env"])
    )
    settings = configuration.skill2env.model_dump(mode="json")
    settings[field] = ["*.example.com"]
    write_private(
        tmp_path / "policy.json",
        json.dumps(
            {
                "settings": settings,
                "storage_root": str(tmp_path / "blobs"),
                "egress_sidecar_image": configuration.gcpbatch.egress_sidecar_image,
            }
        ),
    )
    calls = []

    async def forbidden(*args, **kwargs):
        """Record boundary IO that must never follow an invalid frozen policy."""
        calls.append(args)
        raise AssertionError("IO preceded policy validation")

    monkeypatch.setattr(local_runtime, "materialise_bundle", forbidden)
    monkeypatch.setattr(local_runtime, "docker_command", forbidden)
    with pytest.raises(ImageSourceError, match="exact lowercase public DNS"):
        await local_runtime.run_phase(tmp_path, phase)
    assert not calls
