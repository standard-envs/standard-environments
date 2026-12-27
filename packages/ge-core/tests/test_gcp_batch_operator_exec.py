"""Offline checks of the VM's private operator boundary."""

import asyncio
import inspect
import json
import os
import shutil
import signal
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from harbor.models.job.config import JobConfig
from harbor.models.trial.config import TaskConfig, TrialConfig
from test_gcp_batch_team_wire import (
    JOB,
    _descriptor,
    _manifest_data,
    _secret_data,
    _spec,
)
from test_hosted_team_images import LOCAL, PINS, VERIFIER, _package

from ge_core import runner_images
from ge_core.adapters.local_runner import LocalHarborRunner, UnsafeModelRoute
from ge_core.bundle import bundle_path
from ge_core.gcp_batch import operator_exec
from ge_core.gcp_batch.egress import sidecar_local_name
from ge_core.gcp_batch.manifest import (
    SOURCE_PATH_PLACEHOLDER,
    BatchPhase,
    InstalledTeamOperator,
    OperatorApproval,
    PhaseManifest,
    SecretPayload,
    usage_object,
)
from ge_core.gcp_batch.operator_exec import (
    OperatorLaunch,
    pull_operator,
    recover_operator,
)
from ge_core.gcp_batch.registry import ObservedLayerBytes, PullEvidence
from ge_core.gcp_batch.runner import (
    HostedTeamImage,
    PhaseSetupError,
    _operator_submission,
    run_phase,
)
from ge_core.gcp_batch.usage import PhaseUsage
from ge_core.harbor.image_build import TaskImageBuilder
from ge_core.harbor.image_sources import ImageSourceError
from ge_core.live.watcher import TrialWatcher
from ge_core.pinned_clis import pinned_cli
from ge_core.ports.runner import JobSpec, RunHandle, RunStatus, RuntimeState
from ge_core.ports.storage import ObjectStorage
from ge_core.source_token_channel import PullToken

RUNNER = "registry.example/runner@sha256:" + "a" * 64
OPERATOR = "registry.example/operator@sha256:" + "b" * 64


async def test_operator_approval_is_explicit(tmp_path: Path) -> None:
    """Only matching independent pins let a team phase reach storage."""
    parameter = inspect.signature(run_phase).parameters.get("operator")
    assert parameter is not None and parameter.default is None

    def storage(_location: object) -> ObjectStorage:
        """End the probe at the first access to the VM inputs."""
        raise LookupError("reached CAS")

    named = AsyncMock()
    named.read.return_value = json.dumps(_manifest_data()).encode()
    options: dict[str, Any] = dict(
        job_id=JOB,
        phase=BatchPhase.AGENT,
        named=named,
        task_cas_for=storage,
        work=tmp_path,
        secret=SecretPayload.model_validate(_secret_data()),
        runner_image=RUNNER,
    )
    with pytest.raises(PhaseSetupError, match="not enabled"):
        await run_phase(**options)
    binding = runner_images.TeamOperatorBinding(_descriptor(), RUNNER, OPERATOR)
    with pytest.raises(LookupError, match="reached CAS"):
        await run_phase(**options, operator=binding)


@pytest.mark.parametrize(
    "runner,operator",
    [
        ("registry.example/runner:main", OPERATOR),
        (RUNNER, "registry.example/operator:main"),
        (RUNNER, OPERATOR[:-1]),
        (RUNNER, RUNNER.replace("/runner", "/other")),
        (RUNNER, RUNNER),
    ],
)
def test_operator_requires_two_immutable_images(runner: str, operator: str) -> None:
    """A second repository or tag cannot stand in for a separate immutable operator."""
    with pytest.raises(ValueError):
        runner_images.TeamOperatorBinding(_descriptor(), runner, operator)


@pytest.mark.parametrize("broken", ["runner", "descriptor", "grants", "grader"])
async def test_crossed_operator_inputs_stop_before_storage(
    tmp_path: Path, broken: str
) -> None:
    """Bind runner, descriptor and grants to one agent phase."""
    data = _manifest_data()
    secret = SecretPayload.model_validate(_secret_data())
    phase = BatchPhase.AGENT
    actual = RUNNER
    if broken == "runner":
        actual = RUNNER.replace("runner", "unexpected")
    if broken == "descriptor":
        data["team_execution"]["package_fingerprint"] = "c" * 64
    if broken == "grants":
        secret.team_roles = None
    if broken == "grader":
        phase = BatchPhase.GRADER
        data.update(schema_version=1, team_execution=None, phase=phase)
        secret.team_roles = None
    named = AsyncMock()
    named.read.return_value = json.dumps(data).encode()
    binding = runner_images.TeamOperatorBinding(_descriptor(), RUNNER, OPERATOR)
    assert OPERATOR not in repr(binding)
    with pytest.raises(PhaseSetupError):
        await run_phase(
            job_id=JOB,
            phase=phase,
            named=named,
            task_cas_for=lambda _: pytest.fail("unexpected storage access"),
            work=tmp_path,
            secret=secret,
            runner_image=actual,
            operator=binding,
        )


@pytest.mark.parametrize(
    "broken", ["path", "mount", "agent", "alias", "count", "checks"]
)
async def test_manifest_cannot_redirect_the_operator(
    tmp_path: Path, broken: str
) -> None:
    """A bound phase cannot change tasks or inject executable options."""
    data = _manifest_data()
    config = data["harbor_job_config"]
    if broken == "path":
        config["tasks"][0]["path"] = "/etc"
    if broken == "mount":
        config["environment"] = {"kwargs": {"mount": "/"}}
    if broken == "agent":
        config["agents"][0]["import_path"] = "untrusted:Agent"
    if broken == "alias":
        data["images"] = {"task:1": OPERATOR.replace("/operator", "/other")}
    if broken == "count":
        config["n_attempts"] = 2
    if broken == "checks":
        config["ge_harbor_checks"] = {"agent": "oracle"}
    named = AsyncMock()
    named.read.return_value = json.dumps(data).encode()
    with pytest.raises(PhaseSetupError):
        await run_phase(
            job_id=JOB,
            phase=BatchPhase.AGENT,
            named=named,
            task_cas_for=lambda _: pytest.fail("accessed storage before validation"),
            work=tmp_path,
            secret=SecretPayload.model_validate(_secret_data()),
            runner_image=RUNNER,
            operator=runner_images.TeamOperatorBinding(_descriptor(), RUNNER, OPERATOR),
        )


@pytest.mark.parametrize(
    "failure",
    [
        "mismatch",
        "pull",
        "stop",
        "verifier",
        "create",
        "submit",
        "cancel",
        "token",
        "relative",
        "symlink",
    ],
)
async def test_operator_owns_partial_setup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """Recover an old container and retire private inputs on every setup failure."""
    package = tmp_path / "source"
    team = _package(package)
    sidecar = {sidecar_local_name(): "registry.example/guard@sha256:" + "d" * 64}
    data = _manifest_data()
    data.update(
        team_execution=team.model_dump(mode="json"),
        images=PINS | sidecar,
        task_archive_digests=[team.task_digest],
    )
    data["harbor_job_config"]["tasks"] = [{"path": f"cas:{team.task_digest}"}]
    if failure == "mismatch":
        data["images"]["grade:1"] = VERIFIER[:-1] + "0"
    payload = _secret_data()
    payload["team_roles"]["contract_digest"] = team.contract_digest
    named = AsyncMock()
    named.read.return_value = json.dumps(data).encode()
    storage = AsyncMock()
    work = tmp_path / "work"
    job = work / "runner" / str(JOB)
    private = work / f".operator-{JOB}"
    private.mkdir(parents=True)
    supplied_work = work
    if failure == "relative":
        monkeypatch.chdir(tmp_path)
        supplied_work = Path("work")
    elif failure == "symlink":
        supplied_work = tmp_path / "work-link"
        supplied_work.symlink_to(work, target_is_directory=True)
    (private / "stale").write_text("marker-stale")
    task = bundle_path(work / "bundles", team.task_digest)
    old, new = "f" * 64, "e" * 64
    containers = {old}
    commands: list[tuple[str, ...]] = []
    builds: list[tuple[str, ...]] = []
    staged: list[dict[str, str]] = []
    stop = asyncio.Event()
    tokens: list[Path] = []

    async def mint() -> PullToken:
        """Provide a grant only for the sidecar's registry."""
        return PullToken("marker-registry", datetime.now(UTC) + timedelta(hours=1))

    async def materialise(digest: str, target: Path) -> None:
        """Use the exact stamped package for this descriptor."""
        assert digest == team.task_digest
        shutil.copytree(package, target, dirs_exist_ok=True)

    async def build(builder: TaskImageBuilder, *args: str, **kwargs: Any) -> str:
        """Provide a local image without contacting the daemon."""
        builds.append(args)
        if failure == "token" and args[:2] == ("buildx", "build"):
            assert builder.registry_hosts == ("registry.example",)
            assert builder.gcp_registry_host is None
            token = builder.registry_token_path
            assert token is not None and "marker-registry" in token.read_text()
            assert not token.is_relative_to(work)
            tokens.append(token)
        return LOCAL if args[:2] in (("image", "inspect"), ("image", "ls")) else ""

    async def docker(binary: str, *args: str, **kwargs: Any) -> Mock:
        """Simulate Docker retaining a container despite a lost create response."""
        assert Path(binary).name == "docker"
        commands.append(args)
        assert "marker-" not in str(args)
        output = ""
        if args[0] == "ps":
            assert f"label=ge.operator.job={JOB}" in args
            output = "\n".join(containers)
        elif args[0] == "rm":
            assert "--force" in args
            containers.difference_update(args)
        elif args[0] == "pull":
            assert args[-1] == OPERATOR
            if failure == "stop":
                stop.set()
            assert not containers and not (private / "stale").exists()
        elif args[0] == "create":
            assert "--pull=never" in args and "--read-only" in args
            assert "--interactive" in args and "--privileged" not in args
            assert f"ge.operator.job={JOB}" in args
            assert OPERATOR in args and RUNNER not in args
            assert f"type=bind,src={task},dst={task},readonly" in args
            assert f"type=bind,src={job}/jobs,dst={job}/jobs" in args
            assert (
                f"type=bind,src={private}/inputs,dst=/run/ge-operator,readonly" in args
            )
            assert not any(
                f"src={work}," in arg or f"src={job}," in arg for arg in args
            )
            assert stat.S_IMODE(private.stat().st_mode) == 0o700
            seats = private / "inputs/seats.json"
            judge = private / "inputs/judge.json"
            assert stat.S_IMODE(seats.stat().st_mode) == 0o600
            assert stat.S_IMODE(judge.stat().st_mode) == 0o600
            assert (
                "marker-lead" in seats.read_text()
                and "marker-worker" in seats.read_text()
            )
            assert "marker-judge" not in seats.read_text()
            assert (
                "marker-judge" in judge.read_text()
                and "marker-lead" not in judge.read_text()
            )
            request = json.loads((private / "inputs/request.json").read_text())
            assert request["image_id"] == LOCAL
            assert request["verifier_images"] == {"grade:1": VERIFIER}
            assert staged == [sidecar, {"grade:1": VERIFIER}]
            containers.add(new)
            output = new
        else:
            pytest.fail(f"unexpected Docker operation {args[0]}")
        process = Mock(returncode=1 if args[0] == failure else 0)
        process.communicate = AsyncMock(
            return_value=(output.encode(), b"marker-stderr")
        )
        return process

    def stage(images: dict[str, str]) -> None:
        """Stage the grader's base only once the task image is built."""
        built = any(cmd[:2] == ("buildx", "build") for cmd in builds)
        assert built == ("grade:1" in images)
        staged.append(images)
        if failure == "verifier" and built:
            raise RuntimeError("verifier pull failed")

    async def submit(runner: LocalHarborRunner, spec: JobSpec) -> RunHandle:
        """Fail after container creation and before the supervisor has a handle."""
        assert containers == {new}
        assert runner.job_dir(JOB) == job
        assert runner._render_config(spec)["tasks"] == [{"path": str(task)}]
        assert runner._configured_harbor_bin == str(private / "attach")
        assert not any(cmd[:2] == ("image", "rm") for cmd in builds)
        if failure == "cancel":
            raise asyncio.CancelledError
        raise RuntimeError("submit failed")

    storage.materialise_dir.side_effect = materialise
    monkeypatch.setattr(TaskImageBuilder, "command", build)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", docker)
    monkeypatch.setattr(LocalHarborRunner, "submit", submit)
    expected = {"cancel": asyncio.CancelledError, "mismatch": ImageSourceError}
    with pytest.raises(expected.get(failure, RuntimeError)) as caught:
        await run_phase(
            job_id=JOB,
            phase=BatchPhase.AGENT,
            named=named,
            task_cas_for=lambda _: storage,
            work=supplied_work,
            secret=SecretPayload.model_validate(payload),
            runner_image=RUNNER,
            operator=runner_images.TeamOperatorBinding(team, RUNNER, OPERATOR),
            stage=stage,
            stop=stop,
            source_build_token_source=mint if failure == "token" else None,
        )
    assert "marker-" not in str(caught.value) and OPERATOR not in str(caught.value)
    pulled = failure != "mismatch"
    started_build = pulled and failure not in ("pull", "stop")
    assert staged == [sidecar, {"grade:1": VERIFIER}][: pulled + started_build]
    assert not containers and not private.exists()
    assert sum(args[0] == "pull" for args in commands) == int(pulled)
    if failure == "stop":
        assert isinstance(caught.value, PhaseSetupError) and not builds
    if failure == "token":
        assert len(tokens) == 1 and not tokens[0].exists()
    created = started_build and failure != "verifier"
    assert sum(args[0] == "create" for args in commands) == int(created)
    assert not any(b"marker-" in p.read_bytes() for p in work.rglob("*") if p.is_file())
    if started_build:
        assert sum(cmd[:2] == ("buildx", "build") for cmd in builds) == 1
        assert any(cmd[:2] == ("image", "rm") for cmd in builds)


async def test_done_record_names_the_verifier_images(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The finished phase inspects the grader's bases beside the sidecar."""
    team = _package(tmp_path / "source")
    sidecar = {sidecar_local_name(): "registry.example/guard@sha256:" + "d" * 64}
    data = _manifest_data()
    data.update(
        team_execution=team.model_dump(mode="json"),
        images=PINS | sidecar,
        task_archive_digests=[team.task_digest],
    )
    data["harbor_job_config"]["tasks"] = [{"path": f"cas:{team.task_digest}"}]
    payload = _secret_data()
    payload["team_roles"]["contract_digest"] = team.contract_digest
    named, storage = AsyncMock(), AsyncMock()
    named.read.return_value = json.dumps(data).encode()

    async def materialise(digest: str, target: Path) -> None:
        """Supply the stamped package."""
        shutil.copytree(tmp_path / "source", target, dirs_exist_ok=True)

    async def submit(runner: LocalHarborRunner, spec: JobSpec) -> RunHandle:
        """Finish at once, as a supervisor that already exited does."""
        assert runner.on_supervisor_exit is not None
        runner.on_supervisor_exit(JOB)
        return RunHandle(job_id=JOB, status=RunStatus.SUCCEEDED)

    storage.materialise_dir.side_effect = materialise
    monkeypatch.setattr(TaskImageBuilder, "command", AsyncMock(return_value=LOCAL))
    monkeypatch.setattr(operator_exec, "_docker", AsyncMock(return_value="e" * 64))
    monkeypatch.setattr(LocalHarborRunner, "submit", submit)
    monkeypatch.setattr(
        "ge_core.gcp_batch.runner.put_run_tree",
        AsyncMock(return_value=Mock(digest="sha256:" + "a" * 64, size_bytes=1)),
    )
    inspected = Mock(return_value={})
    await run_phase(
        job_id=JOB,
        phase=BatchPhase.AGENT,
        named=named,
        task_cas_for=lambda _: storage,
        work=tmp_path / "work",
        secret=SecretPayload.model_validate(payload),
        runner_image=RUNNER,
        operator=runner_images.TeamOperatorBinding(team, RUNNER, OPERATOR),
        stage=Mock(),
        collect_image_digests=inspected,
    )
    assert inspected.call_args.args[1] == sidecar | {"grade:1": VERIFIER}


async def test_regrade_stages_the_verifier_and_pins_its_judge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A regrade builds no task image, yet its operator still builds the grader."""
    team = _package(tmp_path / "source")
    sidecar = {sidecar_local_name(): "registry.example/guard@sha256:" + "d" * 64}
    source, retained = "00000000-0000-0000-0000-000000000009", "sha256:" + "9" * 64
    data = _manifest_data()
    data.update(
        schema_version=3,
        phase="grader",
        team_execution=None,
        team_regrade={
            "contract_id": str(team.contract_id),
            "task_digest": team.task_digest,
        },
        images=PINS | sidecar,
        task_archive_digests=[team.task_digest],
        source_job_id=source,
        source_output_digest=retained,
        extra_env={"REWARDKIT_JUDGE": "codex"},
        harbor_job_config={
            "tasks": [{"path": f"cas:{team.task_digest}"}],
            "source_jobs": [
                {"action": "regrade", "type": "local", "path": SOURCE_PATH_PLACEHOLDER}
            ],
        },
    )
    manifest = PhaseManifest.model_validate(data)
    secret = SecretPayload.model_validate(_secret_data())
    secret.team_roles = None
    secret.approval = OperatorApproval(
        installed=InstalledTeamOperator(
            contract_id=team.contract_id,
            image=OPERATOR,
            agent="example:Agent",
            environment="example:Environment",
            verifier="example:Verifier",
        ),
        runner_image=RUNNER,
        manifest_digest=manifest.digest(),
    )
    named, storage, builds = AsyncMock(), AsyncMock(), AsyncMock()
    named.read.return_value = manifest.model_dump_json().encode()
    work = tmp_path / "work"
    written: list[dict[str, Any]] = []

    async def materialise(digest: str, target: Path) -> None:
        """Supply the stamped package, or the retained output it grades."""
        if digest == team.task_digest:
            shutil.copytree(tmp_path / "source", target, dirs_exist_ok=True)
        else:
            assert digest == retained
            (target / "jobs" / source).mkdir(parents=True)
            (target / "jobs" / source / "result.json").write_text("{}")

    async def docker(*args: str) -> str:
        """Read the private inputs at the moment Docker would mount them."""
        if args[0] != "create":
            return ""
        inputs = work / f".operator-{JOB}" / "inputs"
        assert not (inputs / "seats.json").exists()
        written.append(json.loads((inputs / "request.json").read_text()))
        return "e" * 64

    async def submit(runner: LocalHarborRunner, spec: JobSpec) -> RunHandle:
        """Finish at once, as a supervisor that already exited does."""
        assert runner.on_supervisor_exit is not None
        runner.on_supervisor_exit(JOB)
        return RunHandle(job_id=JOB, status=RunStatus.SUCCEEDED)

    storage.materialise_dir.side_effect = materialise
    monkeypatch.setattr(TaskImageBuilder, "command", builds)
    monkeypatch.setattr(operator_exec, "_docker", docker)
    monkeypatch.setattr(LocalHarborRunner, "submit", submit)
    monkeypatch.setattr(
        "ge_core.gcp_batch.runner.put_run_tree",
        AsyncMock(return_value=Mock(digest="sha256:" + "a" * 64, size_bytes=1)),
    )

    def cached(images: dict[str, str]) -> list[PullEvidence]:
        """Staged pins are cached, but the operator pull is separate."""
        return [
            PullEvidence(ref, "linux/amd64", None, frozenset())
            for ref in images.values()
        ]

    stage = Mock(side_effect=cached)
    await run_phase(
        job_id=JOB,
        phase=BatchPhase.GRADER,
        named=named,
        task_cas_for=lambda _: storage,
        work=work,
        secret=secret,
        runner_image=RUNNER,
        stage=stage,
        usage=Mock(stop=AsyncMock(return_value=PhaseUsage())),
        observe_registry=AsyncMock(return_value=ObservedLayerBytes({}, frozenset())),
        collect_image_digests=Mock(return_value={}),
    )
    [payload] = [
        call.args[1]
        for call in named.write.await_args_list
        if call.args[0] == usage_object(JOB, BatchPhase.GRADER)
    ]
    usage = PhaseUsage.model_validate_json(payload)
    assert usage.registry_pull_bytes is None
    assert usage.registry_pull_bytes_by_region is None
    assert [c.args[0] for c in stage.call_args_list] == [sidecar, {"grade:1": VERIFIER}]
    assert not any(c.args[:2] == ("buildx", "build") for c in builds.await_args_list)
    [request] = written
    assert request["team_regrade"] == data["team_regrade"]
    env, row = request["judge_cli_env"], pinned_cli("codex")
    assert row is not None and env["REWARDKIT_JUDGE_MIN_VERSION"] == row.version
    assert "x86_64" in json.loads(env["REWARDKIT_JUDGE_MIN_ARTIFACTS"])
    assert env["DISABLE_AUTOUPDATER"] == "1"
    assert "image_id" not in request and "team_execution" not in request


async def _request(
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
    extra_env: dict[str, str],
    created: list[tuple[str, ...]] | None = None,
) -> str:
    """Return the request.json that the operator container is created with."""
    spec = _spec().model_copy(update={"extra_env": extra_env})
    written: list[str] = []

    async def docker(*args: str) -> str:
        """Read the private inputs at the moment Docker would mount them."""
        if args[0] == "create":
            private = work / f".operator-{JOB}"
            written.append((private / "inputs/request.json").read_text())
            if created is not None:
                created.append(args)
            return "e" * 64
        return ""

    monkeypatch.setattr(operator_exec, "_docker", docker)
    binding = runner_images.TeamOperatorBinding(_descriptor(), RUNNER, OPERATOR)
    task = bundle_path(work / "bundles", _descriptor().task_digest)
    task.mkdir(parents=True)
    async with operator_exec.operator_container(
        work, binding, spec, HostedTeamImage(LOCAL, {"grade:1": VERIFIER})
    ):
        pass
    (text,) = written
    return text


async def test_the_operator_runs_harbor_with_its_usage_reports_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The operator's `harbor run` inherits nothing from the VM: `create` says off."""
    monkeypatch.delenv("HARBOR_TELEMETRY", raising=False)
    created: list[tuple[str, ...]] = []

    await _request(tmp_path, monkeypatch, {}, created)

    (args,) = created
    assert "--env=HARBOR_TELEMETRY=0" in args


@pytest.mark.parametrize("judge", ["codex", "openrouter/some-model", None])
async def test_request_pins_the_judge_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, judge: str | None
) -> None:
    """The operator gets every judge pin, empty when unset, and no secret."""
    extra_env = {"REWARDKIT_JUDGE": judge} if judge else {}
    text = await _request(tmp_path, monkeypatch, extra_env)
    assert "marker-" not in text
    request = json.loads(text)
    env = request.pop("judge_cli_env")
    assert request == {
        "job_id": str(JOB),
        "team_execution": _descriptor().model_dump(mode="json"),
        "image_id": LOCAL,
        "verifier_images": {"grade:1": VERIFIER},
        "extra_env": extra_env,
    }
    assert env.pop("DISABLE_AUTOUPDATER") == "1"
    assert env.pop("AGY_CLI_DISABLE_AUTO_UPDATE") == "true"
    assert env.pop("REWARDKIT_JUDGE_MIN_STAGED") == ""
    version = env.pop("REWARDKIT_JUDGE_MIN_VERSION")
    artifacts = env.pop("REWARDKIT_JUDGE_MIN_ARTIFACTS")
    assert not env
    if judge == "codex":
        row = pinned_cli("codex")
        assert row is not None and version == row.version
        assert "x86_64" in json.loads(artifacts)
    else:
        assert version == artifacts == ""


async def test_cancelled_pull_reaps_docker(monkeypatch: pytest.MonkeyPatch) -> None:
    """Interrupting communication must stop Docker and any helper in its session."""
    child = Mock(pid=43210, returncode=None)
    child.communicate = AsyncMock(side_effect=asyncio.CancelledError)
    child.wait = AsyncMock(return_value=-9)
    spawn = AsyncMock(return_value=child)
    kill = Mock()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(os, "killpg", kill)
    with pytest.raises(asyncio.CancelledError):
        await pull_operator(
            runner_images.TeamOperatorBinding(_descriptor(), RUNNER, OPERATOR)
        )
    kill.assert_called_once_with(child.pid, signal.SIGKILL)
    assert spawn.await_args is not None
    assert spawn.await_args.kwargs["start_new_session"]
    child.wait.assert_awaited_once()


async def test_submit_after_cancellation_joins_the_supervisor() -> None:
    """A handle published after the waiter was cancelled still belongs to the phase."""
    started = asyncio.Event()
    release = asyncio.Event()
    exited = asyncio.Event()
    handle = RunHandle(job_id=JOB, status=RunStatus.RUNNING)
    runner = AsyncMock()

    async def delayed(spec: JobSpec) -> RunHandle:
        """Publish the handle after the submit thread finishes."""
        started.set()
        await release.wait()
        return handle

    async def cancel(owned: RunHandle) -> RunHandle:
        """Wake the phase from the exit callback installed during submission."""
        assert owned is handle
        runner.on_supervisor_exit(owned.job_id)
        return handle

    async def run() -> None:
        """Do not admit work after cancellation."""
        async with _operator_submission(
            runner, JobSpec(job_id=JOB, harbor_job_config={}), exited
        ):
            pytest.fail("late submit reached the trial")

    runner.submit.side_effect = delayed
    runner.cancel.side_effect = cancel
    runner.on_supervisor_exit = lambda _: exited.set()
    task = asyncio.create_task(run())
    await started.wait()
    task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    runner.cancel.assert_awaited_once()
    assert exited.is_set() and runner.on_supervisor_exit is None


async def test_recovery_reports_daemon_failure_and_retires_grants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failing removal cannot silently succeed or retain the grant directory."""
    private = tmp_path / f".operator-{JOB}"
    private.mkdir()
    (private / "seats.json").write_text("marker-seat")
    listing = Mock(returncode=0)
    listing.communicate = AsyncMock(return_value=(b"a" * 64, b""))
    removal = Mock(returncode=1)
    removal.communicate = AsyncMock(return_value=(b"", b"marker-diagnostic"))
    monkeypatch.setattr(
        asyncio, "create_subprocess_exec", AsyncMock(side_effect=[listing, removal])
    )
    with pytest.raises(RuntimeError, match="^operator rm failed$"):
        await recover_operator(tmp_path, JOB)
    assert not private.exists()


@pytest.mark.parametrize("agent", ["example:Agent", None])
def test_live_view_follows_the_trial(tmp_path: Path, agent: str | None) -> None:
    """The live watcher knows the trial by the config Harbor writes for this launch."""
    team = _descriptor()
    installed = agent and InstalledTeamOperator(
        contract_id=team.contract_id,
        image=OPERATOR,
        agent=agent,
        environment="example:Environment",
        verifier="example:Verifier",
    )
    binding = runner_images.TeamOperatorBinding(
        team, RUNNER, OPERATOR, installed or None
    )
    launch = OperatorLaunch(JOB, tmp_path / "attach", tmp_path / "task", binding)
    [given] = JobConfig.model_validate(launch.config(_spec())).agents
    assert given.import_path == agent
    trial = tmp_path / "jobs" / "task__trial"
    trial.mkdir(parents=True)
    written = TrialConfig(task=TaskConfig(path=launch.task), agent=given)
    (trial / "config.json").write_text(written.model_dump_json(indent=4))
    [stream] = TrialWatcher().watch_job(trial.parent, job_id=JOB)
    assert (stream.state, stream.agent_name) == ("running", "team-harness")


@pytest.mark.parametrize("case", ["owned", "replaced", "reused", "ordinary"])
async def test_lost_supervisor_stops_only_its_attached_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """A dead supervisor leaves no one to reap an attached client on a busy trial."""
    binding = runner_images.TeamOperatorBinding(_descriptor(), RUNNER, OPERATOR)
    launch = OperatorLaunch(JOB, tmp_path / "attach", tmp_path / "task", binding)
    runner = LocalHarborRunner(
        tmp_path, operator=None if case == "ordinary" else launch
    )
    handle = RunHandle(job_id=JOB, status=RunStatus.RUNNING, launch_nonce=str(JOB))
    job = runner.job_dir(JOB)
    job.mkdir()
    record = job / "runtime.json"
    record.write_text(
        json.dumps(
            {
                "pid": 1234,
                "pgid": 1234,
                "run_id": str(
                    binding.descriptor.contract_id if case == "replaced" else JOB
                ),
                "start_identity": "old",
            }
        )
    )
    record.chmod(0o600)
    monkeypatch.setattr(
        runner,
        "_watch_surviving_runtime",
        Mock(return_value=(RuntimeState.ACTIVE, None)),
    )
    monkeypatch.setattr(
        "ge_core.harbor_runtime.process_start_identity",
        Mock(return_value="new" if case == "reused" else "old"),
    )
    kill = Mock()
    monkeypatch.setattr(os, "killpg", kill)
    assert (await runner.status(handle)).status is RunStatus.RUNNING
    kill.assert_not_called()
    assert (
        await runner._status_after_supervisor_exit(handle)
    ).status is RunStatus.RUNNING
    if case == "owned":
        kill.assert_called_once_with(1234, signal.SIGKILL)
    else:
        kill.assert_not_called()


async def test_local_runner_refuses_unbound_team_before_launch(tmp_path: Path) -> None:
    """The ordinary Docker runner must not consume a hosted team grant."""
    runner = LocalHarborRunner(tmp_path, harbor_bin="missing-harbor")
    spec = JobSpec(job_id=JOB, harbor_job_config={}, team_execution=_descriptor())
    with pytest.raises(UnsafeModelRoute, match="requires an operator"):
        await runner.submit(spec)
    assert not runner.job_dir(JOB).exists()
