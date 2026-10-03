"""The EC2 lane: its row, size rows, per-job environment, reaper and readiness."""

from __future__ import annotations

import json
import stat
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
import yaml

from ge_core.adapters.ec2_lane import (
    DEPLOYMENT_TAG,
    IMPORT_PATH,
    JOB_TAG,
    Ec2HarborRunner,
    Ec2Lane,
    cloud_init,
    ssh_admission_reasons,
)
from ge_core.adapters.factory import build_ec2_runner
from ge_core.adapters.local_runner import LocalHarborRunner
from ge_core.config import Ec2Settings, RunnerEnvironment, Settings
from ge_core.lanes import REMOTE_PHASE_LANES, VM_LANES, QueueScope, lane
from ge_core.ports.runner import JobSpec

#: A real DescribeInstances reply for one lane VM (probe 2026-10-02-ec2-lane).
DESCRIBED = json.loads(
    (Path(__file__).parent / "data/ec2/describe-instances.json").read_text()
)
PROBE_JOB = UUID("00000000-0000-4000-8000-0000000e2c01")
PROBE_INSTANCE = "i-08deb19dd3532ff93"
IMAGE = "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/x-env@sha256:" + "a" * 64


def _settings(**overrides: Any) -> Ec2Settings:
    """A configured lane, as `infra/aws-ec2`'s outputs would fill it."""
    return Ec2Settings(
        security_group_id="sg-0123456789abcdef0",
        role_arn="arn:aws:iam::076463784618:role/ge-ec2-worker",
        web_identity_audience="104729000000000000001",
        registry_puller="ge-registry-puller@p.iam.gserviceaccount.com",
        **overrides,
    )


class _Ssm:
    def get_parameter(self, *, Name: str) -> dict[str, Any]:
        assert Name.endswith(
            "/ubuntu/server/24.04/stable/current/amd64/hvm/ebs-gp3/ami-id"
        )
        return {"Parameter": {"Value": "ami-0fa99aa8f97f9e30b"}}


class _Ec2:
    """Pages the recorded reply and records terminations."""

    def __init__(self, reply: dict[str, Any] = DESCRIBED) -> None:
        self.reply = reply
        self.terminated: list[str] = []
        self.filters: list[dict[str, Any]] = []
        self.waited: list[tuple[str, list[str]]] = []

    def get_waiter(self, name: str) -> Any:
        """A waiter that records what it was asked to wait for."""
        return SimpleNamespace(
            wait=lambda *, InstanceIds, **_: self.waited.append((name, InstanceIds))
        )

    def get_paginator(self, name: str) -> _Ec2:
        assert name == "describe_instances"
        return self

    def paginate(self, *, Filters: list[dict[str, Any]]) -> list[dict[str, Any]]:
        self.filters = Filters
        return [self.reply]

    def terminate_instances(self, *, InstanceIds: list[str]) -> None:
        self.terminated.extend(InstanceIds)

    def describe_images(
        self, *, ImageIds: list[str], Owners: list[str]
    ) -> dict[str, Any]:
        """The recorded reply: Canonical (099720109477) owns the SSM-named image."""
        images = [{"ImageId": ImageIds[0], "OwnerId": "099720109477"}]
        return {"Images": [i for i in images if i["OwnerId"] in Owners]}

    def describe_security_groups(self, *, GroupIds: list[str]) -> dict[str, Any]:
        return {
            "SecurityGroups": [
                {
                    "GroupId": GroupIds[0],
                    "IpPermissions": [
                        {
                            "IpProtocol": "tcp",
                            "FromPort": 22,
                            "ToPort": 22,
                            "IpRanges": [{"CidrIp": "203.0.113.7/32"}],
                        }
                    ],
                }
            ]
        }


class _Session:
    def __init__(self, ec2: _Ec2 | None = None) -> None:
        self.ec2 = ec2 or _Ec2()

    def client(self, service: str, **_: Any) -> Any:
        return {"ssm": _Ssm(), "ec2": self.ec2}[service]


def _lane(session: _Session | None = None, deployment: str = "probe") -> Ec2Lane:
    chosen = session or _Session()
    return Ec2Lane(settings=_settings(), deployment=deployment, session=lambda: chosen)


def _spec(**frozen: Any) -> JobSpec:
    """An `ec2` job as the worker reads it back (`JobSubmission.environment_kwargs`)."""
    return JobSpec(
        job_id=uuid4(),
        environment="ec2",
        harbor_job_config={"agents": [{"name": "claude-code"}]},
        environment_kwargs={
            "machine_type": "m7i-flex.xlarge",
            "disk_gb": 120,
            "images": {"x-env:1": IMAGE},
            **frozen,
        },
    )


def test_ec2_is_a_host_lane_that_holds_a_vm() -> None:
    """Harbor runs on this worker (host queue) and each job holds a VM (KTD4)."""
    row = lane("ec2")
    assert row.queue_scope is QueueScope.HOST
    assert RunnerEnvironment.EC2 in VM_LANES
    assert RunnerEnvironment.EC2 not in REMOTE_PHASE_LANES


@pytest.mark.parametrize(
    ("vcpus", "memory", "expected"),
    [
        (4, 6144, "m7i-flex.xlarge"),
        (2, 8192, "m7i-flex.large"),
        (4, 20_000, "m7i-flex.2xlarge"),
        (64, 4096, None),
    ],
)
def test_the_smallest_configured_size_that_holds_the_task_is_chosen(
    vcpus: int, memory: int, expected: str | None
) -> None:
    """The next size is a settings row; none fitting is None, never a guess."""
    size = _settings().size_for(vcpus, memory)
    assert (size.name if size else None) == expected


def test_missing_settings_are_named_as_environment_variables() -> None:
    assert Ec2Settings().missing() == [
        "GE_EC2__SECURITY_GROUP_ID",
        "GE_EC2__ROLE_ARN",
        "GE_EC2__WEB_IDENTITY_AUDIENCE",
        "GE_EC2__REGISTRY_PULLER",
    ]
    assert _settings().missing() == []


def test_cloud_init_authorises_the_key_and_caps_the_lifetime() -> None:
    document = cloud_init("ssh-ed25519 AAAA ge-ec2", 360)
    assert document.startswith("#cloud-config\n")
    assert yaml.safe_load(document) == {
        "ssh_authorized_keys": ["ssh-ed25519 AAAA ge-ec2"],
        "runcmd": [["shutdown", "-h", "+360"]],
    }


def test_an_ec2_job_renders_its_frozen_size_key_tags_and_images(
    tmp_path: Path,
) -> None:
    """The job.yaml Harbor reads carries the GE subclass, no subnet, and a job key."""
    runner = Ec2HarborRunner(tmp_path / "work", lane=_lane(deployment="ge-dev-main"))
    spec = _spec()
    runner.job_dir(spec.job_id).mkdir(parents=True)

    environment = runner._render_config(spec)["environment"]  # noqa: SLF001

    kwargs = environment["kwargs"]
    assert environment["type"] == "ec2"
    assert environment["import_path"] == IMPORT_PATH
    assert "subnet_id" not in kwargs and "key_name" not in kwargs
    assert kwargs["instance_type"] == "m7i-flex.xlarge"
    assert kwargs["ami_id"] == "ami-0fa99aa8f97f9e30b"
    assert kwargs["root_volume_size_gb"] == 120
    assert kwargs["security_group_ids"] == ["sg-0123456789abcdef0"]
    assert kwargs["instance_initiated_shutdown_behavior"] == "terminate"
    # Codex PR 618: the download cap reaches the environment, in bytes.
    assert kwargs["max_download_bytes"] == 4096 << 20
    assert kwargs["metadata_options"]["HttpPutResponseHopLimit"] == 1
    assert kwargs["tags"] == {
        "ge:managed": "ec2",
        "ge:deployment": "ge-dev-main",
        "ge:job_id": str(spec.job_id),
    }
    assert kwargs["frozen_images"] == {"x-env:1": IMAGE}
    key = Path(kwargs["ssh_key_path"])
    assert key.parent == runner.job_dir(spec.job_id) / "secrets"
    assert stat.S_IMODE(key.stat().st_mode) == 0o600
    assert key.read_text().startswith("-----BEGIN OPENSSH PRIVATE KEY-----")
    authorised = yaml.safe_load(kwargs["user_data"])["ssh_authorized_keys"]
    assert authorised[0].startswith("ssh-ed25519 ") and authorised[0].endswith(
        " ge-ec2"
    )
    assert yaml.safe_dump(environment)  # the whole block is plain YAML


def test_discarding_a_finished_job_removes_its_ssh_key(tmp_path: Path) -> None:
    """The key lives in the secrets folder `discard_secrets` already removes."""
    runner = Ec2HarborRunner(tmp_path / "work", lane=_lane())
    spec = _spec()
    runner.job_dir(spec.job_id).mkdir(parents=True)
    key = Path(runner._render_config(spec)["environment"]["kwargs"]["ssh_key_path"])  # noqa: SLF001

    runner.discard_secrets(spec.job_id)

    assert not key.exists()


def test_an_ec2_job_without_a_frozen_instance_type_is_refused(tmp_path: Path) -> None:
    runner = Ec2HarborRunner(tmp_path / "work", lane=_lane())
    spec = _spec(machine_type=None)
    runner.job_dir(spec.job_id).mkdir(parents=True)
    with pytest.raises(ValueError, match="froze no instance type"):
        runner._render_config(spec)  # noqa: SLF001


def test_frozen_images_are_staged_on_the_vm_not_the_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The worker's Docker daemon never pulls an EC2 job's images."""
    pulled: list[Any] = []
    monkeypatch.setattr(
        "ge_core.adapters.local_runner.stage_local_images",
        lambda *args, **kwargs: pulled.append(args) or [],
    )
    Ec2HarborRunner(tmp_path / "work", lane=_lane())._stage_frozen_images(_spec())  # noqa: SLF001
    LocalHarborRunner(tmp_path / "docker")._stage_frozen_images(  # noqa: SLF001
        _spec().model_copy(update={"environment": "docker"})
    )
    assert len(pulled) == 1


async def test_the_reaper_terminates_a_finished_jobs_vm_only() -> None:
    """On the recorded reply: finished terminates, active and foreign stay (AE2)."""
    for active, known, terminated, report_field in (
        (set(), {PROBE_JOB}, [PROBE_INSTANCE], "deleted_jobs"),
        ({PROBE_JOB}, {PROBE_JOB}, [], "kept_jobs"),
        (set(), set(), [], "foreign_jobs"),
    ):
        ec2 = _Ec2()
        report = await _lane(_Session(ec2)).reconcile(active, known)
        assert ec2.terminated == terminated
        assert getattr(report, report_field) == [PROBE_INSTANCE]
        assert {f["Name"]: f["Values"] for f in ec2.filters} == {
            "tag:ge:managed": ["ec2"],
            "tag:ge:deployment": ["probe"],
            "instance-state-name": ["pending", "running", "stopping", "stopped"],
        }


@pytest.mark.parametrize(
    ("address", "expected"),
    [
        ("203.0.113.7", []),
        (
            "198.51.100.9",
            ["the EC2 trial group does not admit SSH from this host (198.51.100.9)"],
        ),
    ],
)
def test_readiness_requires_the_trial_group_to_admit_this_host(
    address: str, expected: list[str]
) -> None:
    session = _Session()
    reasons = ssh_admission_reasons(
        _settings(), lambda: session, egress_ip=lambda: address
    )
    assert reasons == expected


def test_readiness_off_the_main_vm_names_the_reason() -> None:
    def no_metadata() -> str:
        raise OSError("metadata.google.internal unreachable")

    assert ssh_admission_reasons(_settings(), _Session, egress_ip=no_metadata) == [
        "this host has no GCP external address; EC2 trials run from the main VM"
    ]


def test_the_lane_is_registered_only_once_configured(tmp_path: Path) -> None:
    assert build_ec2_runner(Settings(data_dir=tmp_path)) is None
    configured = Settings(data_dir=tmp_path, ec2=_settings().model_dump())
    runner = build_ec2_runner(configured)
    assert isinstance(runner, Ec2HarborRunner)
    assert runner._lane.deployment == configured.environment_name  # noqa: SLF001


def test_only_the_lanes_own_kwargs_reach_harbor(tmp_path: Path) -> None:
    """A stray `launch_mode: attach` or instance profile in the stored config never
    reaches Harbor: an EC2 job's kwargs are exactly the lane's."""
    runner = Ec2HarborRunner(tmp_path / "work", lane=_lane())
    spec = _spec().model_copy(
        update={
            "harbor_job_config": {
                "agents": [{"name": "claude-code"}],
                "environment": {
                    "kwargs": {"launch_mode": "attach", "iam_instance_profile": "x"}
                },
            }
        }
    )
    runner.job_dir(spec.job_id).mkdir(parents=True)

    kwargs = runner._render_config(spec)["environment"]["kwargs"]  # noqa: SLF001

    assert "launch_mode" not in kwargs and "iam_instance_profile" not in kwargs


def test_a_failed_ami_lookup_leaves_no_key_behind(tmp_path: Path) -> None:
    class _NoSsm(_Session):
        def client(self, service: str, **_: Any) -> Any:
            if service == "ssm":
                raise RuntimeError("ssm unreachable")
            return super().client(service)

    runner = Ec2HarborRunner(tmp_path / "work", lane=_lane(_NoSsm()))
    spec = _spec()
    runner.job_dir(spec.job_id).mkdir(parents=True)

    with pytest.raises(RuntimeError, match="ssm unreachable"):
        runner._render_config(spec)  # noqa: SLF001

    assert not (runner.job_dir(spec.job_id) / "secrets").exists()


def test_the_lane_tag_sizes_and_disk_cap_come_from_the_shared_file() -> None:
    """Codex PR 617: Terraform's policy and the worker read one ec2_lane.json."""
    source = Path(__file__).parents[1] / "src/ge_core"
    shared = json.loads((source / "ec2_lane.json").read_text())
    assert "m7i-flex" not in (source / "config.py").read_text()
    assert '"ge:managed"' not in (source / "adapters/ec2_lane.py").read_text()
    defaults = Ec2Settings()
    assert [row.model_dump() for row in defaults.instance_types] == shared[
        "instance_types"
    ]
    assert defaults.max_disk_gib == shared["max_disk_gib"]
    from ge_core.adapters import ec2_lane

    assert shared["managed_tag"]["key"] == ec2_lane.MANAGED_TAG
    assert RunnerEnvironment.EC2.value == shared["managed_tag"]["value"]


def test_an_ec2_job_runs_one_trial_at_a_time(tmp_path: Path) -> None:
    """Codex PR 618: each trial is its own VM and the worker's VM cap counts a job as
    one, so the job's own concurrency (Harbor locks use 4) is pinned to one trial."""
    runner = Ec2HarborRunner(
        tmp_path / "work", lane=_lane(deployment="ge-dev-main"), n_concurrent_trials=4
    )
    spec = _spec()
    spec = spec.model_copy(
        update={
            "harbor_job_config": {**spec.harbor_job_config, "n_concurrent_trials": 4}
        }
    )
    runner.job_dir(spec.job_id).mkdir(parents=True)

    assert runner._render_config(spec)["n_concurrent_trials"] == 1  # noqa: SLF001


def test_settings_refuse_sizes_and_disks_the_role_policy_denies() -> None:
    """Codex PR 618: the IAM policy is built from ec2_lane.json, so an override
    beyond it would admit jobs whose every RunInstances call is denied."""
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="ec2_lane.json"):
        Ec2Settings(max_disk_gib=600)
    with pytest.raises(ValidationError, match="ec2_lane.json"):
        Ec2Settings(
            instance_types=[
                {"name": "m7i.48xlarge", "vcpus": 192, "memory_mib": 786432}
            ]
        )
    narrowed = Ec2Settings(
        max_disk_gib=200, instance_types=Ec2Settings().instance_types[:2]
    )
    assert narrowed.max_disk_gib == 200 and len(narrowed.instance_types) == 2


def test_an_image_canonical_does_not_own_is_refused_before_launch(
    tmp_path: Path,
) -> None:
    """Codex PR 618: the SSM parameter only names an AMI; DescribeImages filtered to
    `ec2_lane.json`'s owner proves it is Canonical's before any VM boots it."""

    class Foreign(_Ec2):
        def describe_images(
            self, *, ImageIds: list[str], Owners: list[str]
        ) -> dict[str, Any]:
            return {"Images": []}

    lane = _lane(_Session(Foreign()))

    with pytest.raises(RuntimeError, match="099720109477"):
        lane.environment_kwargs(_spec(), tmp_path)
    assert not list(tmp_path.iterdir()), "no job key is written for a refused image"


def test_an_override_cannot_inflate_an_approved_instance_size() -> None:
    """Codex PR 618: a known name with a larger vCPU or memory figure would size
    tasks onto an instance that cannot hold them; each row must match the file."""
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="ec2_lane.json"):
        Ec2Settings(
            instance_types=[
                {"name": "m7i-flex.large", "vcpus": 32, "memory_mib": 131072}
            ]
        )


def test_a_jobs_leftover_vms_are_terminated_before_it_launches_again() -> None:
    """Codex PR 618: a worker restart mid-job requeues it while its VM keeps running;
    the next launch terminates that orphan first, matched by this job's own tag."""
    ec2 = _Ec2()

    terminated = _lane(_Session(ec2)).terminate_job_instances(PROBE_JOB)

    assert terminated == ["i-08deb19dd3532ff93"] == ec2.terminated
    # Codex PR 618: the probe counts `shutting-down` as live, so the retry waits for it.
    assert ec2.waited == [("instance_terminated", ["i-08deb19dd3532ff93"])]
    names = {f["Name"]: f["Values"] for f in ec2.filters}
    assert names[f"tag:{JOB_TAG}"] == [str(PROBE_JOB)]
    assert names[f"tag:{DEPLOYMENT_TAG}"] == ["probe"]


def test_the_ec2_runner_clears_orphans_before_harbor_launches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex PR 618: the orphan sweep runs inside submit, ahead of the Harbor launch."""
    order: list[str] = []
    lane = _lane()
    monkeypatch.setattr(
        Ec2Lane,
        "terminate_job_instances",
        lambda self, job_id: order.append("sweep") or [],
    )
    monkeypatch.setattr(
        LocalHarborRunner, "_submit_sync", lambda self, spec: order.append("launch")
    )
    runner = Ec2HarborRunner(tmp_path, lane=lane)

    runner._submit_sync(SimpleNamespace(job_id=PROBE_JOB))

    assert order == ["sweep", "launch"]
