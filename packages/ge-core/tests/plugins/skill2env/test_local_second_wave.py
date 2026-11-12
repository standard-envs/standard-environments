"""Exercise local launch, cancellation, sidecar and credential recovery boundaries."""

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from test_local_conversion import login, settings, spec

from ge_core.gcp_batch.egress import VM_PLATFORM, sidecar_local_name
from ge_core.plugins.skill2env import local_runner, local_runtime
from ge_core.plugins.skill2env.contracts import MAX_AUTH_BYTES, GenerationInput
from ge_core.plugins.skill2env.local_runner import (
    LocalConversionState,
    Skill2EnvLocalRunner,
    save_state,
    write_private,
)
from ge_core.ports.runner import RunStatus, RuntimeState

PIN = "registry.example/egress@sha256:" + "e" * 64


def configured(root):
    """Set the existing immutable egress reference without requiring cloud access."""
    configuration = settings(root)
    return configuration.model_copy(
        update={
            "gcpbatch": configuration.gcpbatch.model_copy(
                update={"egress_sidecar_image": PIN}
            )
        }
    )


@pytest.mark.parametrize("published", [False, True])
async def test_launch_intent_failure_allows_same_job_retry(
    tmp_path, monkeypatch, published
):
    """A failed pre-spawn journal write retires admission and retries exactly once."""
    runner, request = Skill2EnvLocalRunner(configured(tmp_path)), spec()
    original = local_runner.write_launch_intent
    launches = []

    def fail(path, nonce):
        """Fail before or after publishing intent, without launching a supervisor."""
        if published:
            original(path, nonce)
        raise OSError("intent publication failed")

    def launch(*args, **kwargs):
        """Count admitted supervisors without creating an external process."""
        launches.append(True)
        return SimpleNamespace(wait=lambda: 0)

    monkeypatch.setattr(local_runner, "write_launch_intent", fail)
    monkeypatch.setattr(local_runner.subprocess, "Popen", launch)
    with pytest.raises(OSError, match="intent publication failed"):
        await runner.submit(request)
    root = runner._directory(request.job_id)
    assert runner.read_handle(request.job_id) is None
    assert not (root / "credential").exists()
    assert not launches
    monkeypatch.setattr(local_runner, "write_launch_intent", original)
    first = await runner.submit(request)
    second = await runner.submit(request)
    assert first.status is second.status is RunStatus.RUNNING
    assert first == second and launches == [True]


async def test_revalidation_never_stages_resolved_creator_login(tmp_path, monkeypatch):
    """Resolved creator credentials cannot enter a validation-only local job."""
    runner, request = Skill2EnvLocalRunner(configured(tmp_path)), spec()
    control = GenerationInput.model_validate(request.harbor_job_config["skill2env"])
    control = control.model_copy(
        update={
            "revalidate_task_id": uuid4(),
            "revalidate_task_digest": "sha256:" + "c" * 64,
            "revalidate_archive_digest": "sha256:" + "d" * 64,
        }
    )
    request = request.model_copy(
        update={"harbor_job_config": {"skill2env": control.model_dump(mode="json")}}
    )
    written = []
    original = local_runner.write_private

    def write(path, value):
        """Observe the actual private writes rather than only final directory state."""
        written.append(path)
        original(path, value)

    monkeypatch.setattr(local_runner, "write_private", write)
    monkeypatch.setattr(
        local_runner.subprocess,
        "Popen",
        lambda *args, **kwargs: SimpleNamespace(wait=lambda: 0),
    )
    handle = await runner.submit(request)
    root = runner._directory(request.job_id)
    assert (
        LocalConversionState.model_validate_json(handle.external_ref).phase
        == "validation"
    )
    assert not (root / "credential").exists()
    assert not any(path.parent.name == "credential" for path in written)


@pytest.mark.parametrize("kind", ["ascii", "utf8"])
async def test_initial_auth_byte_cap_precedes_parse_and_write(
    tmp_path, monkeypatch, kind
):
    """Reject oversized encoded login values before JSON parsing or secret staging."""
    runner, request = Skill2EnvLocalRunner(configured(tmp_path)), spec()
    char = "x" if kind == "ascii" else "é"
    auth = '{"padding":"' + char * MAX_AUTH_BYTES + '"}'
    request = request.model_copy(
        update={
            "credential": request.credential.model_copy(
                update={"env": {"CODEX_AUTH_JSON": auth}}
            )
        }
    )
    parsed = []
    original = local_runner.json.loads

    def parse(value, *args, **kwargs):
        """Count attempts to parse only the oversized synthetic credential."""
        if value == auth:
            parsed.append(True)
        return original(value, *args, **kwargs)

    monkeypatch.setattr(local_runner.json, "loads", parse)
    monkeypatch.setattr(
        local_runner.subprocess,
        "Popen",
        lambda *args, **kwargs: SimpleNamespace(wait=lambda: 0),
    )
    with pytest.raises(ValueError, match="credential.*large"):
        await runner.submit(request)
    assert not parsed
    assert not (runner._directory(request.job_id) / "credential").exists()
    assert runner.read_handle(request.job_id) is None


@pytest.mark.parametrize("channel", ["rotated.json", "rotation-pending.json"])
async def test_rotation_publication_failure_preserves_retry_copy(
    tmp_path, monkeypatch, channel
):
    """Retry cleanup with the exact validated rotation after a transient disk error."""
    runner = Skill2EnvLocalRunner(configured(tmp_path))
    state = LocalConversionState(
        job_id=uuid4(),
        run_id=uuid4(),
        created_at=datetime.now(UTC),
        status=RunStatus.SUCCEEDED,
    )
    root = runner._directory(state.job_id)
    (root / "credential").mkdir(parents=True)
    write_private(root / "credential/original.json", login("old"))
    write_private(root / "credential/auth.json", login("new"))
    save_state(root, state.model_copy(update={"status": RunStatus.RUNNING}))
    original = local_runtime.write_private
    failures = [True]
    cleanups = []

    def write(path, value):
        """Refuse the first publication at the selected durable credential channel."""
        if path.name == channel and failures:
            failures.pop()
            raise OSError("rotation publication failed")
        original(path, value)

    async def docker(*args, **kwargs):
        """Represent a clean owned Docker namespace without contacting a daemon."""
        cleanups.append(args)
        return ""

    monkeypatch.setattr(local_runtime, "write_private", write)
    monkeypatch.setattr(local_runtime, "docker_command", docker)
    monkeypatch.setattr(
        local_runner, "runtime_state", lambda path: RuntimeState.INACTIVE
    )
    pending = await local_runtime.finalize_cleanup(root, state)
    assert pending.status is RunStatus.RUNNING and pending.finished_at is None
    recovery = (
        root
        / "credential"
        / ("rotation-pending.json" if channel == "rotated.json" else "auth.json")
    )
    assert recovery.read_text() == login("new")
    assert cleanups
    terminal = await runner.status(pending)
    assert terminal.status is RunStatus.SUCCEEDED
    assert await runner.read_auth_rotation(state.job_id) == (login("old"), login("new"))
    assert not (root / "credential/auth.json").exists()
    assert not (root / "credential/rotation-pending.json").exists()


def test_late_accepted_cancel_overrides_success(tmp_path, monkeypatch):
    """Accept owner cancellation after validation exits, before the final receipt."""
    runner = Skill2EnvLocalRunner(configured(tmp_path))
    state = LocalConversionState(
        job_id=uuid4(), run_id=uuid4(), created_at=datetime.now(UTC), phase="validation"
    )
    root = runner._directory(state.job_id)
    root.mkdir(parents=True)
    handle = save_state(root, state)
    write_private(
        root / "policy.json",
        json.dumps({"settings": runner.settings.skill2env.model_dump(mode="json")}),
    )
    accepted = []

    async def cleanup(directory, job_id):
        """Submit cancellation after the final successful child has already exited."""
        assert runner.read_handle(job_id).status is RunStatus.RUNNING
        cancellation = await runner.cancel(handle)
        accepted.append(cancellation.status)
        assert (root / "cancel_requested").exists()

    monkeypatch.setattr(
        local_runtime.subprocess,
        "Popen",
        lambda *args, **kwargs: SimpleNamespace(returncode=0, poll=lambda: 0),
    )
    monkeypatch.setattr(local_runtime.signal, "signal", lambda *args: None)
    monkeypatch.setattr(local_runner, "runtime_state", lambda path: RuntimeState.ACTIVE)
    monkeypatch.setattr(local_runner, "signal_runtime", lambda *args: None)
    monkeypatch.setattr(local_runtime, "cleanup", cleanup)
    local_runtime.supervise(root)
    terminal = runner.read_handle(state.job_id)
    assert accepted == [RunStatus.RUNNING]
    assert terminal.status is RunStatus.CANCELLED and terminal.finished_at is not None


@pytest.mark.parametrize("reference", [None, "registry.example/egress:latest"])
async def test_sidecar_readiness_requires_immutable_reference(tmp_path, reference):
    """Local readiness rejects missing or mutable operator sidecar references."""
    configuration = configured(tmp_path)
    configuration = configuration.model_copy(
        update={
            "gcpbatch": configuration.gcpbatch.model_copy(
                update={"egress_sidecar_image": reference}
            )
        }
    )
    with pytest.raises(ValueError, match="egress_sidecar_image"):
        await Skill2EnvLocalRunner(configuration).ensure_ready()


@pytest.mark.parametrize("phase", ["generation", "validation"])
@pytest.mark.parametrize("daemon_platform", ["linux/amd64", "linux/arm64"])
@pytest.mark.parametrize("default_image", [False, True])
async def test_local_phases_stage_pinned_sidecar(
    tmp_path, monkeypatch, phase, daemon_platform, default_image
):
    """Stage the pinned sidecar before either creator or validation networks."""
    import ge_core.plugins.skill2env.engine as engine

    runner, job = Skill2EnvLocalRunner(configured(tmp_path)), spec()
    if default_image:
        runner.settings.skill2env.codex_image = None
    request = GenerationInput.model_validate(job.harbor_job_config["skill2env"])
    if phase == "validation":
        request = request.model_copy(
            update={
                "revalidate_task_id": uuid4(),
                "revalidate_task_digest": "sha256:" + "c" * 64,
                "revalidate_archive_digest": "sha256:" + "d" * 64,
            }
        )
    root = runner._directory(job.job_id)
    root.mkdir(parents=True)
    source = tmp_path / "source"
    source.mkdir()
    (source / "SKILL.md").write_text("review")
    write_private(root / "request.json", request.model_dump_json())
    write_private(
        root / "policy.json",
        json.dumps(
            {
                "storage_root": str(tmp_path / "blobs"),
                "settings": runner.settings.skill2env.model_dump(mode="json"),
                "egress_sidecar_image": PIN,
            }
        ),
    )
    calls = []

    async def materialise(*args):
        """Return real source bytes without requiring CAS or cloud services."""
        return source

    async def platform():
        """Match the native platform of the fixture's pre-staged helper."""
        return daemon_platform

    async def docker(*args, **kwargs):
        """Record pull and local-tag staging without touching Docker or a registry."""
        calls.append(args)
        return ""

    async def start(network, command):
        """Require immutable staging before admitting a clean network namespace."""
        aliases = {sidecar_local_name(), sidecar_local_name(daemon_platform)}
        assert calls == [
            ("pull", "--platform", VM_PLATFORM, PIN),
            *(("tag", PIN, alias) for alias in sorted(aliases)),
        ]
        network.proxy_url = "http://172.18.0.2:3128"

    async def close(network, command):
        """Close the mocked namespace without contacting a daemon."""

    image_state = []

    @asynccontextmanager
    async def image(work, override, **kwargs):
        """Keep the ordinary builder output live until the creator exits."""
        assert override is None
        assert (
            kwargs["build_allowed_hosts"]
            == runner.settings.skill2env.build_allowed_hosts
        )
        image_state.append("built")
        try:
            yield "ge-task-build-owned:environment-main"
        finally:
            image_state.append("closed")

    if default_image:
        from ge_core.plugins.skill2env import creator_image

        monkeypatch.setattr(creator_image, "creator_image", image)

    def create(*args, **kwargs):
        """Produce bounded real candidate files at the creator boundary."""
        if default_image:
            assert image_state == ["built"]
            assert kwargs["generator_image"] == "ge-task-build-owned:environment-main"
        # the creator gets the tool proxy variables beside HTTP(S)_PROXY
        env = set(kwargs["container_args"])
        assert "HTTPS_PROXY=http://172.18.0.2:3128" in env
        assert "NODE_USE_ENV_PROXY=1" in env
        assert any(
            v.startswith("JAVA_TOOL_OPTIONS=-Dhttp.proxyHost=172.18.0.2") for v in env
        )
        candidates = root / "generation/candidates"
        candidates.mkdir()
        (candidates / "inventory.json").write_text("{}")
        return candidates

    monkeypatch.setattr(local_runtime, "materialise_bundle", materialise)
    monkeypatch.setattr(
        local_runtime, "default_docker_platform", platform, raising=False
    )
    monkeypatch.setattr(local_runtime, "docker_command", docker)
    monkeypatch.setattr(local_runtime.BuildNetwork, "start", start)
    monkeypatch.setattr(local_runtime.BuildNetwork, "close", close)

    async def validate(request, work, candidates, storage, **kwargs):
        """Require staged sidecar before the credential-free Harbor audit boundary."""
        assert kwargs["run_trials"] == (request.revalidate_task_id is not None)
        from ge_core.plugins.skill2env.contracts import GenerationResult

        aliases = {sidecar_local_name(), sidecar_local_name(daemon_platform)}
        assert calls == [
            ("pull", "--platform", VM_PLATFORM, PIN),
            *(("tag", PIN, alias) for alias in sorted(aliases)),
        ]
        return GenerationResult(
            job_id=request.job_id,
            owner_id=request.owner_id,
            source_bundle_digest=request.source.bundle_digest,
            candidates=[],
        )

    monkeypatch.setattr(engine, "generate_candidates", create)
    monkeypatch.setattr(engine, "validate_candidates", validate)
    shared_alias = sidecar_local_name()
    await local_runtime.run_phase(root, phase)
    assert image_state == (
        ["built", "closed"] if default_image and phase == "generation" else []
    )
    assert calls[1][-1] != shared_alias
    assert sidecar_local_name() == shared_alias
    assert (
        root / ("candidates.tar.gz" if phase == "generation" else "result.json")
    ).is_file()


async def test_cancel_rechecks_terminal_receipt_before_accepting(tmp_path, monkeypatch):
    """A stale status read cannot accept cancellation after terminal publication."""
    runner = Skill2EnvLocalRunner(configured(tmp_path))
    state = LocalConversionState(
        job_id=uuid4(), run_id=uuid4(), created_at=datetime.now(UTC)
    )
    root = runner._directory(state.job_id)
    root.mkdir(parents=True)
    handle = save_state(root, state)
    observed, release = asyncio.Event(), asyncio.Event()
    probes = []

    async def status(previous):
        """Pause the initial status read while a real terminal journal is committed."""
        probes.append(True)
        if len(probes) == 1:
            observed.set()
            await release.wait()
            return handle
        return runner.read_handle(state.job_id)

    monkeypatch.setattr(runner, "status", status)
    monkeypatch.setattr(local_runner, "signal_runtime", lambda *args: None)
    pending = asyncio.create_task(runner.cancel(handle))
    try:
        await asyncio.wait_for(observed.wait(), timeout=5)
        terminal = save_state(
            root, state.model_copy(update={"status": RunStatus.SUCCEEDED})
        )
        release.set()
        assert await asyncio.wait_for(pending, timeout=5) == terminal
        assert not (root / "cancel_requested").exists()
    finally:
        release.set()
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)


async def test_initial_auth_exact_byte_limit_can_launch(tmp_path, monkeypatch):
    """The existing one-MiB limit accepts an exactly sized valid credential."""
    runner, request = Skill2EnvLocalRunner(configured(tmp_path)), spec()
    auth = login("old")
    auth += " " * (MAX_AUTH_BYTES - len(auth.encode()))
    request = request.model_copy(
        update={
            "credential": request.credential.model_copy(
                update={"env": {"CODEX_AUTH_JSON": auth}}
            )
        }
    )
    monkeypatch.setattr(
        local_runner.subprocess,
        "Popen",
        lambda *args, **kwargs: SimpleNamespace(wait=lambda: 0),
    )
    assert (await runner.submit(request)).status is RunStatus.RUNNING
    assert (
        runner._directory(request.job_id) / "credential/auth.json"
    ).stat().st_size == MAX_AUTH_BYTES


def test_sandbox_probe_inherits_job_label_and_uses_fake_login(tmp_path, monkeypatch):
    """Inspect the job label and fake-login mount on the actual probe command."""
    import subprocess

    from ge_core.plugins.skill2env._upstream import generator

    auth = tmp_path / "auth.json"
    auth.write_text(login("old"))
    label = "ge.skill2env.job-id=" + str(uuid4())
    runner = generator.ContainerizedCodexRunner(
        auth_json=auth,
        image="sha256:" + "a" * 64,
        container_args=("--label", label),
    )
    probes = []

    def host_command(command, **kwargs):
        """Inspect the temporary probe mount while its fake home still exists."""
        if "sandbox" in command:
            probes.append(command)
            assert command[command.index("--label") + 1] == label
            mounts = [
                command[index + 1]
                for index, value in enumerate(command)
                if value == "--mount"
            ]
            home = next(
                value for value in mounts if "dst=/skill2env-codex-home" in value
            )
            directory = Path(home.split("src=", 1)[1].split(",", 1)[0])
            assert json.loads((directory / "auth.json").read_text()) == {
                "canary": "NOT_A_CREDENTIAL"
            }
            assert directory / "auth.json" != auth
            return subprocess.CompletedProcess(command, 3, "", "")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(generator, "_host_command", host_command)
    try:
        with pytest.raises(generator.GeneratorError, match="command sandbox"):
            runner._check_command_sandbox()
    finally:
        runner.close()
    assert len(probes) == 1
