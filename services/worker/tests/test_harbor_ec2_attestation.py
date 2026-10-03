"""EC2 trials earn `host_attested` only after the agent VM's absence is proven."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from harbor.models.environment_type import EnvironmentType
from harbor.models.job.lock import TrialLock
from harbor.models.trial.config import TrialConfig
from harbor.models.trial.result import TrialResult
from harbor.trial.hooks import TrialEvent, TrialHookEvent
from test_harbor_provider_liveness import (
    FIXTURE_TRIAL,
    _HookJob,
    _private_plugin_state,
)

import ge_core.harbor_plugin_shim as shim
from ge_core import ec2_session_probe
from ge_core.config import Ec2Settings
from ge_core.harbor import evidence as harbor_evidence

#: The kwargs `Ec2Lane.environment_kwargs` writes that the probe reads.
EC2_KWARGS = {
    "region": "us-east-2",
    "aws_role_arn": "arn:aws:iam::076463784618:role/ge-ec2-worker",
    "aws_web_identity_audience": "104729000000000000001",
}


def _ec2_event(harbor_output: Path) -> tuple[TrialHookEvent, Path]:
    """The recovery fixture's verification event, re-declared as an EC2 trial."""
    config = TrialConfig.model_validate_json(
        (FIXTURE_TRIAL / "config.json").read_text()
    ).model_copy(update={"trials_dir": harbor_output})
    lock = TrialLock.model_validate_json((FIXTURE_TRIAL / "lock.json").read_text())
    lock = lock.model_copy(
        update={
            "environment": lock.environment.model_copy(
                update={"type": EnvironmentType.EC2, "kwargs": dict(EC2_KWARGS)}
            )
        }
    )
    result = TrialResult.model_validate_json(
        (FIXTURE_TRIAL / "result.json").read_text()
    ).model_copy(update={"verifier": None, "verifier_result": None})
    verifier_dir = harbor_output / config.trial_name / "verifier"
    verifier_dir.mkdir(parents=True)
    (verifier_dir / "agent-written.json").write_bytes(b"{}\n")
    event = TrialHookEvent(
        event=TrialEvent.VERIFICATION_START,
        task_name=result.task_name,
        config=config,
        result=result,
        lock=lock,
    )
    return event, verifier_dir


class _Ec2Ops(shim._FilesystemOps):  # noqa: SLF001 - the rotation's private seam
    """Real filesystem operations with a fixed EC2 answer and no Docker probe."""

    def __init__(self, state: str) -> None:
        self.state = state
        self.ec2_probes: list[tuple[str, dict[str, Any]]] = []

    def provider_session_state(self, session_id: str) -> str:
        raise AssertionError("an EC2 trial must not be judged by `docker ps`")

    def ec2_session_state(self, session_id: str, kwargs: dict[str, Any]) -> str:
        self.ec2_probes.append((session_id, kwargs))
        return self.state


@pytest.mark.parametrize("state", ["absent", "live", "unknown"])
async def test_an_ec2_verifier_rotates_only_once_the_agent_vm_is_gone(
    tmp_path: Path, state: str
) -> None:
    """`docker ps` on the worker always finds no EC2 session, so it proves nothing."""
    harbor_output = tmp_path / "harbor-output"
    harbor_output.mkdir()
    event, verifier_dir = _ec2_event(harbor_output)
    state_path = tmp_path / "host-state"
    _private_plugin_state(state_path)
    plugin = shim.PlatformEvidencePlugin(state_path=str(state_path.resolve()))
    job = _HookJob()
    await plugin.on_job_start(job)
    [callback] = job.verification_callbacks
    ops = _Ec2Ops(state)
    plugin._rotation._ops = ops  # noqa: SLF001

    await callback(event)
    await plugin.on_job_end(None)

    status_path = state_path / f"isolation-status-{event.trial_id}.json"
    rotated = (state_path / f"verifier-quarantine-{event.trial_id}").is_dir()
    assert ops.ec2_probes == [(f"{event.config.trial_name}__env", EC2_KWARGS)]
    if state == "absent":
        assert rotated and not status_path.exists()
        assert not (verifier_dir / "agent-written.json").exists()
    else:
        assert not rotated
        assert json.loads(status_path.read_bytes()) == {
            "authority": "invalid",
            "reason": "agent_session_absence_unproven",
        }


class _Client:
    """A describe-only EC2 client returning one recorded reply."""

    def __init__(self, reply: dict[str, Any]) -> None:
        self.reply = reply
        self.filters: list[dict[str, Any]] = []

    def describe_instances(self, *, Filters: list[dict[str, Any]]) -> dict[str, Any]:
        self.filters = Filters
        return self.reply


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        ({"Reservations": [{"Instances": [{"InstanceId": "i-0a"}]}]}, "live"),
        ({"Reservations": []}, "absent"),
    ],
)
def test_the_probe_reads_the_session_tag_from_aws(
    reply: dict[str, Any], expected: str
) -> None:
    """Any instance still carrying the session tag, terminated aside, is live."""
    client = _Client(reply)
    sessions: list[Any] = []

    def session(settings: Any) -> SimpleNamespace:
        sessions.append(settings)
        return SimpleNamespace(client=lambda *_args, **_kwargs: client)

    settings = Ec2Settings(
        region="us-east-2",
        role_arn=EC2_KWARGS["aws_role_arn"],
        web_identity_audience=EC2_KWARGS["aws_web_identity_audience"],
    )

    assert ec2_session_probe.session_state("trial__env", settings, session) == expected
    assert sessions == [settings]
    assert client.filters == [
        {"Name": "tag:harbor:session", "Values": ["trial__env"]},
        {
            "Name": "instance-state-name",
            "Values": ["pending", "running", "shutting-down", "stopping", "stopped"],
        },
    ]


@pytest.mark.parametrize(
    ("returncode", "stdout", "expected"),
    [
        (0, b"absent\n", "absent"),
        (0, b"live\n", "live"),
        (1, b"", "unknown"),
        (0, b"maybe\n", "unknown"),
    ],
)
def test_the_shim_runs_the_probe_as_a_subprocess_with_no_inherited_secrets(
    monkeypatch: pytest.MonkeyPatch, returncode: int, stdout: bytes, expected: str
) -> None:
    """The shim stays stdlib-only, and the probe sees only PATH from its environment."""
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "must-not-reach-the-probe")
    calls: list[tuple[list[str], dict[str, Any]]] = []

    def run(argv: list[str], **kwargs: Any) -> SimpleNamespace:
        calls.append((argv, kwargs))
        return SimpleNamespace(returncode=returncode, stdout=stdout)

    monkeypatch.setattr(shim.subprocess, "run", run)

    state = shim._FilesystemOps().ec2_session_state("trial__env", EC2_KWARGS)  # noqa: SLF001

    assert state == expected
    argv, kwargs = calls[0]
    assert argv[1:] == [
        "-m",
        "ge_core.ec2_session_probe",
        "--session",
        "trial__env",
        "--region",
        "us-east-2",
        "--role-arn",
        EC2_KWARGS["aws_role_arn"],
        "--audience",
        EC2_KWARGS["aws_web_identity_audience"],
    ]
    assert set(kwargs["env"]) == {"PATH"}


@pytest.mark.parametrize(("kind", "supported"), [("ec2", True), ("gke", False)])
def test_the_worker_accepts_an_ec2_topology_and_still_refuses_others(
    kind: str, supported: bool
) -> None:
    """The worker-side gate names the same environments the shim attests."""
    result = json.loads((FIXTURE_TRIAL / "result.json").read_text())
    lock = json.loads((FIXTURE_TRIAL / "lock.json").read_text())
    lock["environment"]["type"] = kind
    pinned = harbor_evidence._PinnedTrialBytes(  # noqa: SLF001
        json.dumps(result).encode(), json.dumps(lock).encode()
    )

    assert harbor_evidence._confirms_supported_topology(pinned) is supported  # noqa: SLF001
    assert harbor_evidence._declares_unsupported_topology(pinned) is not supported  # noqa: SLF001


def test_the_shim_and_the_probe_agree_on_the_command_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Review finding: the argv the shim sends is the argv the probe parses, so a
    renamed flag cannot silently turn every EC2 verifier into `unknown`."""
    calls: list[list[str]] = []

    def run(argv: list[str], **_kwargs: Any) -> SimpleNamespace:
        calls.append(argv)
        return SimpleNamespace(returncode=0, stdout=b"absent\n")

    monkeypatch.setattr(shim.subprocess, "run", run)
    shim._FilesystemOps().ec2_session_state("trial__env", EC2_KWARGS)  # noqa: SLF001
    client = _Client({"Reservations": []})
    monkeypatch.setattr(
        "ge_core.aws_federation.session",
        lambda _settings: SimpleNamespace(client=lambda *_a, **_k: client),
    )

    assert ec2_session_probe.main(calls[0][3:]) == 0
    assert capsys.readouterr().out == "absent\n"
    assert client.filters[0] == {"Name": "tag:harbor:session", "Values": ["trial__env"]}
