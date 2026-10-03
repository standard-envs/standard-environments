"""The EC2 lane: each job's Harbor environment (size, SSH key, cloud-init, tags) and the
sweep that terminates any lane VM whose job has finished (KTD3, KTD6, KTD7)."""

from __future__ import annotations

import asyncio
import logging
import os
import urllib.request
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import UUID

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from ge_core.adapters.local_runner import LocalHarborRunner
from ge_core.config import EC2_LANE, Ec2Settings, RunnerEnvironment
from ge_core.harbor.local_image_staging import frozen_images
from ge_core.models.sandbox_images import CENTRAL_REPOSITORY
from ge_core.ports.runner import JobSpec, RunHandle

logger = logging.getLogger(__name__)

IMPORT_PATH = "ge_core.harbor.ec2_environment:GeEc2Environment"
#: The tag IAM lets the worker launch and terminate under (`ec2_lane.json`).
MANAGED_TAG = EC2_LANE["managed_tag"]["key"]
MANAGED_VALUE = EC2_LANE["managed_tag"]["value"]
DEPLOYMENT_TAG = "ge:deployment"
JOB_TAG = "ge:job_id"
#: States in which an instance still bills or can start billing again.
_LIVE_STATES = ["pending", "running", "stopping", "stopped"]
_KEY_FILE = "ec2_ed25519"
#: This VM's external address, the one the trial group must admit (KTD14).
EXTERNAL_IP_URL = (
    "http://metadata.google.internal/computeMetadata/v1/instance/network-interfaces/0"
    "/access-configs/0/external-ip"
)


# Codex PR 618: under Cloud NAT this read fails, but #615 gives the main VM a static
# address on its NIC and retires NAT, and infra/aws-ec2 admits that address; until
# #615 is applied the lane reads unavailable, which fails closed.
def host_external_ip(*, timeout: float = 2.0) -> str:
    """This GCE host's external address, from the metadata server."""
    request = urllib.request.Request(
        EXTERNAL_IP_URL, headers={"Metadata-Flavor": "Google"}
    )
    with urllib.request.urlopen(request, timeout=timeout) as reply:  # noqa: S310
        return reply.read().decode().strip()


def ssh_admission_reasons(
    settings: Ec2Settings,
    session: Callable[[], Any],
    *,
    egress_ip: Callable[[], str] = host_external_ip,
    client_config: Any | None = None,
) -> list[str]:
    """Why the trial group would refuse this host's SSH; empty when it admits it."""
    try:
        address = egress_ip()
    except Exception:  # noqa: BLE001 -- no metadata server: not the main VM
        return [
            "this host has no GCP external address; EC2 trials run from the main VM"
        ]
    try:
        groups = (
            session()
            .client("ec2", region_name=settings.region, config=client_config)
            .describe_security_groups(GroupIds=[settings.security_group_id])
        )
    except Exception as exc:  # noqa: BLE001 -- named, never raised into readiness
        return [f"cannot read the EC2 trial security group ({type(exc).__name__})"]
    admitted = {
        cidr["CidrIp"]
        for group in groups.get("SecurityGroups", [])
        for rule in group.get("IpPermissions", [])
        if rule.get("IpProtocol") == "tcp"
        and rule.get("FromPort", 0) <= 22 <= rule.get("ToPort", -1)
        for cidr in rule.get("IpRanges", [])
    }
    if f"{address}/32" not in admitted:
        return [f"the EC2 trial group does not admit SSH from this host ({address})"]
    return []


@dataclass
class Ec2ReconcileReport:
    """What one sweep did, in the fields the worker's reconcile log reads."""

    deleted_jobs: list[str] = field(default_factory=list)
    deleted_secrets: list[str] = field(default_factory=list)
    kept_jobs: list[str] = field(default_factory=list)
    #: Lane VMs whose job no row here explains: another database's, left alone.
    foreign_jobs: list[str] = field(default_factory=list)


def cloud_init(public_key: str, lifetime_minutes: int) -> str:
    """User data: authorise this job's key and power off at the lifetime cap."""
    return (
        "#cloud-config\n"
        f"ssh_authorized_keys:\n  - {public_key}\n"
        f'runcmd:\n  - [shutdown, -h, "+{lifetime_minutes}"]\n'
    )


def write_job_key(directory: Path) -> tuple[Path, str]:
    """A fresh ed25519 key for one job: the 0600 private file and the public line."""
    key = Ed25519PrivateKey.generate()
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = directory / _KEY_FILE
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.OpenSSH,
                serialization.NoEncryption(),
            )
        )
    public = key.public_key().public_bytes(
        serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH
    )
    return path, f"{public.decode()} ge-ec2"


@dataclass
class Ec2Lane:
    """Renders an `ec2` job's environment from the lane settings and its frozen row."""

    settings: Ec2Settings
    deployment: str
    #: A boto3 session on the keyless worker role (`aws_federation.session`).
    session: Callable[[], Any]
    registry_host: str = CENTRAL_REPOSITORY.split("/", 1)[0]
    import_path: str = IMPORT_PATH

    def environment_kwargs(self, spec: JobSpec, secrets_dir: Path) -> dict[str, Any]:
        """Harbor `environment.kwargs` for one job; its key lands in `secrets_dir`."""
        frozen = spec.environment_kwargs
        instance_type = frozen.get("machine_type")
        if not isinstance(instance_type, str) or not instance_type:
            raise ValueError(f"ec2 job {spec.job_id} froze no instance type")
        ami_id = self._ami_id()  # before the key, so a failed lookup leaves none
        key_path, public_key = write_job_key(secrets_dir)
        settings = self.settings
        return {
            "region": settings.region,
            "ami_id": ami_id,
            "instance_type": instance_type,
            "security_group_ids": [settings.security_group_id],
            "ssh_key_path": str(key_path),
            "root_volume_size_gb": int(frozen.get("disk_gb") or 100),
            "user_data": cloud_init(public_key, settings.max_lifetime_minutes),
            "metadata_options": {
                "HttpTokens": "required",
                "HttpPutResponseHopLimit": 1,
                "HttpEndpoint": "enabled",
            },
            "instance_initiated_shutdown_behavior": "terminate",
            "max_download_bytes": settings.max_artifact_mib << 20,
            "tags": {
                MANAGED_TAG: MANAGED_VALUE,
                DEPLOYMENT_TAG: self.deployment,
                JOB_TAG: str(spec.job_id),
            },
            "frozen_images": frozen_images(frozen),
            "registry_host": self.registry_host,
            "registry_puller": settings.registry_puller,
            "aws_role_arn": settings.role_arn,
            "aws_web_identity_audience": settings.web_identity_audience,
        }

    def _ami_id(self) -> str:
        """The current Ubuntu 24.04 image from its public SSM parameter, refused unless
        DescribeImages shows `ec2_lane.json`'s owner (Canonical) holds it."""
        aws = self.session()
        region = self.settings.region
        reply = aws.client("ssm", region_name=region).get_parameter(
            Name=self.settings.ami_parameter
        )
        ami_id = str(reply["Parameter"]["Value"])
        owner = EC2_LANE["ami_owner"]
        owned = aws.client("ec2", region_name=region).describe_images(
            ImageIds=[ami_id], Owners=[owner]
        )
        if not owned.get("Images"):
            raise RuntimeError(
                f"{ami_id}, named by {self.settings.ami_parameter}, is not owned by "
                f"{owner}; no VM boots it"
            )
        return ami_id

    def terminate_job_instances(self, job_id: UUID) -> list[str]:
        """Terminate this deployment's live VMs tagged with *job_id*: before a job
        launches, any such VM is an orphan of an attempt the worker lost."""
        ec2 = self.session().client("ec2", region_name=self.settings.region)
        filters = [
            {"Name": f"tag:{MANAGED_TAG}", "Values": [MANAGED_VALUE]},
            {"Name": f"tag:{DEPLOYMENT_TAG}", "Values": [self.deployment]},
            {"Name": f"tag:{JOB_TAG}", "Values": [str(job_id)]},
            {"Name": "instance-state-name", "Values": _LIVE_STATES},
        ]
        orphans = [
            instance["InstanceId"]
            for page in ec2.get_paginator("describe_instances").paginate(
                Filters=filters
            )
            for reservation in page.get("Reservations", [])
            for instance in reservation.get("Instances", [])
        ]
        if orphans:
            ec2.terminate_instances(InstanceIds=orphans)
            # Attestation counts `shutting-down` as live, so the retry waits it out.
            ec2.get_waiter("instance_terminated").wait(
                InstanceIds=orphans, WaiterConfig={"Delay": 5, "MaxAttempts": 60}
            )
        return orphans

    async def reconcile(
        self, active_job_ids: Iterable[UUID], known_job_ids: Iterable[UUID]
    ) -> Ec2ReconcileReport:
        """Terminate this deployment's lane VMs whose job this database has finished."""
        return await asyncio.to_thread(
            self._reconcile_sync,
            {str(job_id) for job_id in active_job_ids},
            {str(job_id) for job_id in known_job_ids},
        )

    def _reconcile_sync(self, active: set[str], known: set[str]) -> Ec2ReconcileReport:
        """One describe pass, then at most one terminate call."""
        ec2 = self.session().client("ec2", region_name=self.settings.region)
        report = Ec2ReconcileReport()
        filters = [
            {"Name": f"tag:{MANAGED_TAG}", "Values": [MANAGED_VALUE]},
            {"Name": f"tag:{DEPLOYMENT_TAG}", "Values": [self.deployment]},
            {"Name": "instance-state-name", "Values": _LIVE_STATES},
        ]
        for page in ec2.get_paginator("describe_instances").paginate(Filters=filters):
            for reservation in page.get("Reservations", []):
                for instance in reservation.get("Instances", []):
                    tags = {t["Key"]: t["Value"] for t in instance.get("Tags", [])}
                    job_id = tags.get(JOB_TAG, "")
                    if job_id in active:
                        report.kept_jobs.append(instance["InstanceId"])
                    elif job_id in known:
                        report.deleted_jobs.append(instance["InstanceId"])
                    else:
                        report.foreign_jobs.append(instance["InstanceId"])
        if report.deleted_jobs:
            ec2.terminate_instances(InstanceIds=report.deleted_jobs)
        return report


class Ec2HarborRunner(LocalHarborRunner):
    """`LocalHarborRunner` for `ec2` jobs, plus the reaper the worker sweep calls."""

    def __init__(self, work_dir: Path, *, lane: Ec2Lane, **kwargs: Any) -> None:
        """A Harbor runner whose every job launches through `lane`."""
        super().__init__(
            work_dir,
            environment=RunnerEnvironment.EC2.value,
            environment_binding=lane,
            **kwargs,
        )
        self._lane = lane

    def _submit_sync(self, spec: JobSpec) -> RunHandle:
        """Clear the job's orphaned VMs (a requeue after a lost worker), then launch."""
        if orphans := self._lane.terminate_job_instances(spec.job_id):
            logger.warning(
                "ec2 job %s: terminated orphaned VMs %s", spec.job_id, orphans
            )
        return super()._submit_sync(spec)

    def _render_config(self, spec: JobSpec) -> dict[str, Any]:
        """The base job config with one trial at a time: each trial is its own VM, and
        the worker's `max_concurrent_vms` counts a running job as one."""
        config = super()._render_config(spec)
        config["n_concurrent_trials"] = 1
        return config

    async def reconcile(
        self, active_job_ids: Iterable[UUID], known_job_ids: Iterable[UUID]
    ) -> Ec2ReconcileReport:
        """Delegate to the lane's sweep; the worker logs what it terminated."""
        return await self._lane.reconcile(active_job_ids, known_job_ids)
