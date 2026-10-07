"""Check local conversion recovery and credential boundaries without native secrets."""

import json
import stat
from datetime import UTC, datetime
from uuid import uuid4

import pytest

from ge_core.config import Settings
from ge_core.models.credential import CredentialMaterial
from ge_core.models.market import CredentialSource
from ge_core.plugins.skill2env.contracts import (
    GenerationInput,
    GenerationResult,
    SkillSource,
)
from ge_core.plugins.skill2env.local_runner import (
    LocalConversionState,
    Skill2EnvLocalRunner,
    save_state,
    write_private,
)
from ge_core.ports.runner import JobSpec, RunStatus, RuntimeState


def login(access):
    """Return synthetic same-account native login bytes."""
    return json.dumps(
        {
            "tokens": {
                "account_id": "owner",
                "access_token": access,
                "refresh_token": "fake-refresh-" + access,
            }
        }
    )


@pytest.mark.parametrize(
    "outcome",
    [
        "success",
        "creator_failed",
        "validator_failed",
        "cancel_creator",
        "cancel_validator",
        "deadline",
        "cleanup_failed",
        "revalidation",
    ],
)
def test_supervisor_preserves_rotation_and_phase_boundaries(
    tmp_path, monkeypatch, outcome
):
    """Every supervisor outcome strips usable login before validation or cleanup."""
    from ge_core.plugins.skill2env import local_runtime as runtime

    root = tmp_path / "conversion"
    root.mkdir()
    configuration = settings(tmp_path).skill2env.model_copy(
        update={"max_run_seconds": 60}
    )
    write_private(
        root / "policy.json",
        json.dumps({"settings": configuration.model_dump(mode="json")}),
    )
    state = LocalConversionState(
        job_id=uuid4(),
        run_id=uuid4(),
        created_at=datetime.now(UTC),
        phase="validation" if outcome == "revalidation" else "generation",
    )
    save_state(root, state)
    if outcome != "revalidation":
        (root / "credential").mkdir()
        write_private(root / "credential/original.json", login("old"))
        write_private(root / "credential/auth.json", login("old"))
    calls, signals, clock = [], [], []

    class Process:
        """Represent one phase child with a controlled terminal state."""

        def __init__(self, phase):
            """Model cancellation, failure or normal exit."""
            self.returncode = (
                None
                if outcome
                in {
                    "cancel_" + ("creator" if phase == "generation" else "validator"),
                    "deadline",
                }
                else int(
                    outcome
                    == (
                        "creator_failed"
                        if phase == "generation"
                        else "validator_failed"
                    )
                )
            )

        def poll(self):
            """Expose the phase state without spawning an external process."""
            return self.returncode

        def wait(self, timeout):
            """Observe termination after a recorded runtime signal."""
            self.returncode = -15
            return self.returncode

    def launch(command, **kwargs):
        """Assert login removal before any validator process starts."""
        phase = command[command.index("--phase") + 1]
        calls.append(phase)
        if phase == "generation":
            write_private(root / "credential/auth.json", login("new"))
        else:
            assert not (root / "credential/auth.json").exists()
        if outcome == (
            "cancel_creator" if phase == "generation" else "cancel_validator"
        ):
            write_private(root / "cancel_requested", "true")
        return Process(phase)

    async def cleanup(directory, job_id):
        """Inspect private-state cleanup before recording external resource teardown."""
        assert not (root / "credential/auth.json").exists()
        if outcome == "cleanup_failed":
            raise RuntimeError("external teardown failed")

    def monotonic():
        """Advance past the configured deadline only for that outcome."""
        clock.append(True)
        return 0 if len(clock) == 1 or outcome != "deadline" else 61

    monkeypatch.setattr(runtime.subprocess, "Popen", launch)
    monkeypatch.setattr(runtime, "cleanup", cleanup)
    monkeypatch.setattr(
        runtime, "signal_runtime", lambda path, value: signals.append(value)
    )
    monkeypatch.setattr(runtime.signal, "signal", lambda *args: None)
    monkeypatch.setattr(runtime.time, "monotonic", monotonic)
    runtime.supervise(root)
    saved = LocalConversionState.model_validate_json(
        json.loads((root / "handle.json").read_text())["external_ref"]
    )
    expected = (
        RunStatus.RUNNING
        if outcome == "cleanup_failed"
        else RunStatus.CANCELLED
        if outcome.startswith("cancel_")
        else RunStatus.SUCCEEDED
        if outcome in {"success", "revalidation"}
        else RunStatus.FAILED
    )
    assert saved.status is expected
    assert calls == (
        ["validation"]
        if outcome == "revalidation"
        else ["generation"]
        if outcome in {"creator_failed", "cancel_creator", "deadline"}
        else ["generation", "validation"]
    )
    assert not (root / "credential/auth.json").exists()
    if outcome != "revalidation":
        assert (root / "credential/rotated.json").read_text() == login("new")
        assert (root / "credential/original.json").read_text() == login("old")
    if outcome.startswith("cancel_"):
        assert saved.error is None and signals
    elif outcome == "deadline":
        assert saved.error == "local conversion deadline exceeded" and signals
    elif outcome == "cleanup_failed":
        assert saved.error is None
        assert saved.cleanup_status is RunStatus.SUCCEEDED
        assert json.loads((root / "handle.json").read_text())["finished_at"] is None


@pytest.mark.parametrize("stale", [False, True])
async def test_interrupted_submit_wipes_login_and_can_retry(
    tmp_path, monkeypatch, stale
):
    """A pre-journal disk failure cannot strand login state or wedge resubmission."""
    from ge_core.plugins.skill2env import local_runner as module

    runner, admitted = Skill2EnvLocalRunner(settings(tmp_path)), spec()
    root = runner._directory(admitted.job_id)
    if stale:
        (root / "credential").mkdir(parents=True)
        write_private(root / "credential/auth.json", "stale-login")
    original = module.write_private

    def write(path, data):
        """Fail after the login was written but before its handle exists."""
        if path.name == "request.json":
            raise OSError("disk write failed")
        original(path, data)

    monkeypatch.setattr(module, "write_private", write)
    with pytest.raises(OSError, match="disk write failed"):
        await runner.submit(admitted)
    assert not (root / "credential").exists()
    assert runner.read_handle(admitted.job_id) is None
    monkeypatch.setattr(module, "write_private", original)

    class Process:
        """Stand in for the successful retried supervisor launch."""

        def wait(self):
            """Return without executing a creator."""
            return 0

    monkeypatch.setattr(module.subprocess, "Popen", lambda *args, **kwargs: Process())
    handle = await runner.submit(admitted)
    assert handle.job_id == admitted.job_id and handle.status is RunStatus.RUNNING


def settings(root):
    """Configure immutable local conversion without any cloud services."""
    return Settings(
        _env_file=None,
        data_dir=root,
        gcpbatch={"egress_sidecar_image": "registry.example/egress@sha256:" + "e" * 64},
        skill2env={
            "enabled": True,
            "backend": "docker",
            "codex_image": "sha256:" + "a" * 64,
            "isolation_policy_version": "1",
        },
    )


def spec():
    """Freeze one owner request with a fake login used only by these tests."""
    job_id = uuid4()
    request = GenerationInput(
        job_id=job_id,
        owner_id="owner",
        source=SkillSource(
            source_kind="upload",
            skill_path="review",
            name="review",
            manifest_digest="sha256:" + "a" * 64,
            bundle_digest="b" * 64,
            file_count=1,
            size_bytes=10,
        ),
    )
    return JobSpec(
        job_id=job_id,
        submitted_by="owner",
        harbor_job_config={"skill2env": request.model_dump(mode="json")},
        credential=CredentialMaterial(
            env={"CODEX_AUTH_JSON": json.dumps({"fake": "local-canary"})},
            source=CredentialSource.BYO_OAUTH,
        ),
    )


async def test_resubmit_adopts_private_journal_without_spawning_twice(
    tmp_path, monkeypatch
):
    """A replacement worker adopts the launch intent and never duplicates authoring."""
    import ge_core.plugins.skill2env.local_runner as module

    calls = []

    class Process:
        """Stand in for a detached supervisor at the launch boundary."""

        def wait(self):
            """Return without launching authoring or contacting Docker."""
            return 0

    def launch(command, **kwargs):
        """Inspect the credential-free process contract and count launches."""
        calls.append((command, kwargs))
        return Process()

    monkeypatch.setattr(module.subprocess, "Popen", launch)
    runner = Skill2EnvLocalRunner(settings(tmp_path))
    admitted = spec()
    first = await runner.submit(admitted)
    recovered = await Skill2EnvLocalRunner(settings(tmp_path)).submit(admitted)
    assert first == recovered and len(calls) == 1
    command, kwargs = calls[0]
    assert "local-canary" not in json.dumps(command)
    assert "local-canary" not in json.dumps(kwargs["env"])
    assert kwargs["start_new_session"] is True
    root = runner._directory(admitted.job_id)
    for path in (root / "credential").iterdir():
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert "local-canary" not in (root / "handle.json").read_text()
    assert "local-canary" not in (root / "policy.json").read_text()


async def test_launch_failure_removes_login_and_retains_terminal_receipt(
    tmp_path, monkeypatch
):
    """A failed process spawn cannot leave a usable creator channel behind."""
    import ge_core.plugins.skill2env.local_runner as module

    def refuse(*args, **kwargs):
        """Stop at the external process boundary."""
        raise OSError("spawn refused")

    monkeypatch.setattr(module.subprocess, "Popen", refuse)
    runner = Skill2EnvLocalRunner(settings(tmp_path))
    admitted = spec()
    with pytest.raises(OSError, match="spawn refused"):
        await runner.submit(admitted)
    assert not (runner._directory(admitted.job_id) / "credential").exists()
    assert runner.read_handle(admitted.job_id).status is RunStatus.FAILED


async def test_dead_runtime_cleanup_precedes_cancel_receipt(tmp_path, monkeypatch):
    """Stopped cancellation removes credentials and Docker state before completion."""
    import ge_core.plugins.skill2env.local_runner as module
    import ge_core.plugins.skill2env.local_runtime as runtime

    runner = Skill2EnvLocalRunner(settings(tmp_path))
    admitted = spec()
    root = runner._directory(admitted.job_id)
    (root / "credential").mkdir(parents=True)
    write_private(root / "credential" / "auth.json", "fake-login")
    write_private(root / "cancel_requested", "true")
    handle = save_state(
        root,
        LocalConversionState(
            job_id=admitted.job_id,
            run_id=uuid4(),
            created_at=datetime.now(UTC),
        ),
    )
    cleaned = []

    async def cleanup(directory, job_id):
        """Record successful external resource cleanup."""
        assert runner.read_handle(job_id).status is RunStatus.RUNNING
        cleaned.append(job_id)

    monkeypatch.setattr(runtime, "cleanup", cleanup)
    monkeypatch.setattr(module, "runtime_state", lambda path: RuntimeState.INACTIVE)
    result = await runner.status(handle)
    assert result.status is RunStatus.CANCELLED and cleaned == [admitted.job_id]
    assert not (root / "credential").exists()


async def test_dead_runtime_keeps_rotation_until_reconciled(tmp_path, monkeypatch):
    """Stopped runtime recovery preserves the changed login until explicit release."""
    from ge_core.plugins.skill2env import local_runner as module
    from ge_core.plugins.skill2env import local_runtime as runtime

    runner, admitted = Skill2EnvLocalRunner(settings(tmp_path)), spec()
    root = runner._directory(admitted.job_id)
    (root / "credential").mkdir(parents=True)
    write_private(root / "credential/original.json", login("old"))
    write_private(root / "credential/auth.json", login("new"))
    handle = save_state(
        root,
        LocalConversionState(
            job_id=admitted.job_id, run_id=uuid4(), created_at=datetime.now(UTC)
        ),
    )

    async def cleanup(directory, job_id):
        """Require stopped-creator capture before resource cleanup begins."""
        assert not (directory / "credential/auth.json").exists()

    monkeypatch.setattr(runtime, "cleanup", cleanup)
    monkeypatch.setattr(module, "runtime_state", lambda path: RuntimeState.INACTIVE)
    terminal = await runner.status(handle)
    assert terminal.status is RunStatus.FAILED
    assert await runner.read_auth_rotation(admitted.job_id) == (
        login("old"),
        login("new"),
    )
    await runner.release_auth_rotation(admitted.job_id)
    assert not (root / "credential").exists()


@pytest.mark.parametrize("changed", [False, True])
def test_creator_login_is_removed_before_validator(tmp_path, changed):
    """Only a changed same-account login survives in the reconciliation channel."""
    from ge_core.plugins.skill2env.local_runtime import finish_creator_login

    root = tmp_path / "credential"
    root.mkdir()
    original = {
        "tokens": {
            "account_id": "account",
            "access_token": "fake-old",
            "refresh_token": "fake-refresh",
        }
    }
    rotated = (
        {"tokens": {**original["tokens"], "access_token": "fake-new"}}
        if changed
        else original
    )
    write_private(root / "original.json", json.dumps(original))
    write_private(root / "auth.json", json.dumps(rotated))
    finish_creator_login(tmp_path)
    assert not (root / "auth.json").exists()
    assert (root / "rotated.json").exists() is changed
    assert root.exists() is changed


async def test_revalidation_uses_job_scoped_container_names(tmp_path, monkeypatch):
    """Revalidation keeps task bytes while naming Harbor resources for its own job."""
    import ge_core.plugins.skill2env.engine as engine
    import ge_core.plugins.skill2env.local_runtime as runtime

    admitted = spec()
    request = GenerationInput.model_validate(
        admitted.harbor_job_config["skill2env"]
    ).model_copy(
        update={
            "revalidate_task_id": uuid4(),
            "revalidate_task_digest": "sha256:" + "c" * 64,
            "revalidate_archive_digest": "sha256:" + "d" * 64,
        }
    )
    source, task, root = (
        tmp_path / "source",
        tmp_path / "original",
        tmp_path / "control",
    )
    source.mkdir()
    task.mkdir()
    root.mkdir()
    (source / "SKILL.md").write_text("review")
    (task / "instruction.md").write_text("original immutable instruction")
    write_private(root / "request.json", request.model_dump_json())
    write_private(
        root / "policy.json",
        json.dumps(
            {
                "storage_root": str(tmp_path / "blobs"),
                "settings": settings(tmp_path).skill2env.model_dump(mode="json"),
                "egress_sidecar_image": settings(
                    tmp_path
                ).gcpbatch.egress_sidecar_image,
            }
        ),
    )

    async def materialise(storage, digest, cache):
        """Return immutable source and task directories at the storage boundary."""
        return task if digest == request.revalidate_archive_digest else source

    async def validate(request, work, candidates, storage, **kwargs):
        """Inspect the isolated handoff before any Docker execution."""
        assert kwargs["run_trials"] is True
        inventory = json.loads((candidates / "inventory.json").read_text())
        name = inventory["attempts"][0]["path"]
        assert name == f"generation-{request.job_id.hex}-v0"
        assert (candidates / name / "instruction.md").read_bytes() == (
            task / "instruction.md"
        ).read_bytes()
        return GenerationResult(
            job_id=request.job_id,
            owner_id=request.owner_id,
            source_bundle_digest=request.source.bundle_digest,
            candidates=[],
        )

    async def docker(*args, **kwargs):
        """Stage the pinned sidecar at a mocked local Docker boundary."""
        return ""

    async def platform():
        """Return the native platform at the mocked Docker boundary."""
        return "linux/arm64"

    monkeypatch.setattr(runtime, "default_docker_platform", platform)
    monkeypatch.setattr(runtime, "materialise_bundle", materialise)
    monkeypatch.setattr(runtime, "docker_command", docker)
    monkeypatch.setattr(engine, "validate_candidates", validate)
    await runtime.run_phase(root, "validation")


@pytest.mark.docker
async def test_cleanup_removes_owned_compose_resources_only(tmp_path):
    """Real Docker cleanup removes this job's network and volume, preserving peers."""
    from ge_core.plugins.skill2env.local_runtime import cleanup
    from ge_core.plugins.skill2env.runtime import docker_command

    job_id = uuid4()
    owned = f"generation-{job_id.hex}-cleanup-proof"
    peer = f"generation-{uuid4().hex}-cleanup-peer"
    try:
        for resource in ("network", "volume"):
            for name in (owned, peer):
                await docker_command(resource, "create", name)
        await cleanup(tmp_path, job_id)
        for resource in ("network", "volume"):
            remaining = (
                await docker_command(
                    resource,
                    "ls",
                    "--format",
                    "{{.Name}}",
                    "--filter",
                    "name=generation-",
                )
            ).split()
            assert owned not in remaining
            assert peer in remaining
    finally:
        for resource in ("network", "volume"):
            for name in (owned, peer):
                remaining = (
                    await docker_command(
                        resource, "ls", "--quiet", "--filter", f"name={name}"
                    )
                ).split()
                if remaining:
                    await docker_command(resource, "rm", *remaining)


async def test_status_preserves_completion_written_during_liveness_probe(
    tmp_path, monkeypatch
):
    """A final supervisor receipt wins over a stale running handle."""
    import ge_core.plugins.skill2env.local_runner as module
    import ge_core.plugins.skill2env.local_runtime as runtime

    runner, admitted = Skill2EnvLocalRunner(settings(tmp_path)), spec()
    root = runner._directory(admitted.job_id)
    root.mkdir(parents=True)
    state = LocalConversionState(
        job_id=admitted.job_id, run_id=uuid4(), created_at=datetime.now(UTC)
    )
    handle = save_state(root, state)
    finished = state.model_copy(update={"status": RunStatus.SUCCEEDED})

    async def probe(job_id):
        """Model the supervisor writing its receipt and exiting during the probe."""
        save_state(root, finished)
        return RuntimeState.INACTIVE

    async def cleanup(directory, job_id):
        """Refuse cleanup based on a stale running receipt."""
        pytest.fail("a completed receipt must not enter crash recovery")

    monkeypatch.setattr(module, "runtime_state", lambda path: RuntimeState.INACTIVE)
    monkeypatch.setattr(runner, "runtime_state", probe)
    monkeypatch.setattr(runtime, "cleanup", cleanup)
    current = await runner.status(handle)
    assert current.status is RunStatus.SUCCEEDED
    assert runner.read_handle(admitted.job_id).status is RunStatus.SUCCEEDED


@pytest.mark.parametrize("liveness", list(RuntimeState))
async def test_terminal_cleanup_protects_live_login_and_removes_stopped_login(
    tmp_path, monkeypatch, liveness
):
    """Cleanup erases only stopped job credentials and preserves an adjacent job."""
    from unittest.mock import AsyncMock

    runner, admitted = Skill2EnvLocalRunner(settings(tmp_path)), spec()
    selected = runner._directory(admitted.job_id) / "credential"
    adjacent = runner._directory(uuid4()) / "credential"
    for path in (selected, adjacent):
        path.mkdir(parents=True)
        write_private(path / "original.json", login("old"))
    monkeypatch.setattr(runner, "runtime_state", AsyncMock(return_value=liveness))
    if liveness is RuntimeState.INACTIVE:
        await runner.discard_secrets(admitted.job_id)
        assert not selected.exists()
    else:
        with pytest.raises(RuntimeError, match="runtime still active"):
            await runner.discard_secrets(admitted.job_id)
        assert selected.exists()
    assert adjacent.exists()
