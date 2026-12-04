"""Unit tests for `ge-organization` Batch labels and `organization:<id>` accounts."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from uuid import uuid4

import pytest

from ge_core.adapters.batch_plugin_jobs import (
    BatchPluginJobs,
    BatchPluginShape,
    LaneJobs,
)
from ge_core.adapters.cloud_run_jobs import JobShape
from ge_core.gcp_batch.client import (
    ORGANIZATION_LABEL,
    USER_LABEL,
    BatchJobRequest,
    GoogleBatchClient,
)
from ge_core.gcp_batch.handle import GcpBatchHandle, PhaseRecord
from ge_core.gcp_batch.manifest import BatchPhase
from ge_core.gcp_batch.testing import FakeBatch
from ge_core.metering.payer import Payer
from ge_core.metering.usage import PLATFORM_COMPUTE_ACCOUNT, account_for
from ge_core.ports.runner import JobSpec

USER = "6f1c2a9e-0d4b-4c51-9a63-2f0e7b1d8c44"
ORG = "2a4e8c10-9b3d-4f6a-81c2-7d5e9f0a1b2c"


def _request(**overrides: object) -> BatchJobRequest:
    """Build a minimal valid `BatchJobRequest` for label tests."""
    fields: dict[str, object] = {
        "job_id": "ge-test-job",
        "image": "us-docker.pkg.dev/proj/repo/runner:latest",
        "args": ("--phase", "agent"),
        "secret_env": {},
        "plain_env": {},
        "boot_image": "projects/proj/global/images/family/ge-runner",
        "boot_disk_gb": 50,
        "provisioning_model": "STANDARD",
        "service_account": "runner@proj.iam.gserviceaccount.com",
        "machine_type": "n2-standard-4",
        "max_run_seconds": 3600,
        "labels": {"ge-job-id": "j"},
        "region": "us-east1",
    }
    fields.update(overrides)
    return BatchJobRequest(**fields)  # type: ignore[arg-type]


class _FixedImage:
    """Stub `ImageSource` returning a constant image tag."""

    async def image(self) -> str:
        """Return a fixed test image URI."""
        return "us-docker.pkg.dev/proj/repo/plugin:latest"


class _FakeCloudRun:
    """Stub Cloud Run launcher recording submitted env dicts."""

    def __init__(self) -> None:
        """Initialize an empty run log."""
        self.runs: list[dict[str, str]] = []

    async def run(self, env: dict[str, str], **kwargs: object) -> str:
        """Record the launch env and return a synthetic execution name."""
        del kwargs
        self.runs.append(dict(env))
        return "projects/p/locations/us-east1/jobs/ge-plugin-run/executions/e1"


async def _ignore_shape(_shape: JobShape) -> None:
    """No-op `LaunchRecorder` for Batch plugin label forwarding tests."""


def test_google_batch_job_labels_job_and_vms_with_organization_id() -> None:
    """Batch writes `ge-organization` beside `ge-user` on both job and VM labels."""
    assert USER_LABEL == "ge-user"
    assert ORGANIZATION_LABEL == "ge-organization"

    client = GoogleBatchClient.__new__(GoogleBatchClient)
    job = client._build(_request(user_id=USER, organization_id=ORG))
    expected = {"ge-job-id": "j", "ge-user": USER, "ge-organization": ORG}
    assert dict(job.labels) == expected
    assert dict(job.allocation_policy.labels) == expected

    unscoped = client._build(_request(user_id=USER, organization_id=None))
    assert dict(unscoped.labels) == {"ge-job-id": "j", "ge-user": USER}
    assert dict(unscoped.allocation_policy.labels) == {
        "ge-job-id": "j",
        "ge-user": USER,
    }


@pytest.mark.parametrize("org_id", ["Org@corp.com", "UPPER-UUID", "a" * 64, ""])
def test_invalid_organization_id_is_omitted_with_warning(
    org_id: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Invalid `organization_id` values are omitted with a warning, not rejected."""
    client = GoogleBatchClient.__new__(GoogleBatchClient)
    with caplog.at_level(logging.WARNING, logger="ge_core.gcp_batch.client"):
        job = client._build(_request(user_id=USER, organization_id=org_id))

    assert dict(job.labels) == {"ge-job-id": "j", "ge-user": USER}
    assert dict(job.allocation_policy.labels) == {"ge-job-id": "j", "ge-user": USER}
    assert any(ORGANIZATION_LABEL in rec.getMessage() for rec in caplog.records)


def test_account_for_uses_organization_with_user_fallback_and_platform_override() -> (
    None
):
    """User amounts post to `organization:<id>` or `user:<id>`; platform stays."""
    assert account_for(Payer.USER, "alice", organization_id=ORG) == (
        f"organization:{ORG}"
    )
    assert account_for(Payer.USER, "alice", organization_id=None) == "user:alice"
    assert account_for(Payer.USER, "alice", organization_id="") == "user:alice"
    assert account_for(Payer.USER, "alice") == "user:alice"
    assert (
        account_for(Payer.PLATFORM, "alice", organization_id=ORG)
        == PLATFORM_COMPUTE_ACCOUNT
    )


async def test_lane_jobs_forwards_organization_id_to_batch_plugin_jobs() -> None:
    """`LaneJobs.run` forwards `organization_id` to `BatchPluginJobs` on `gcpbatch`."""
    cloud_run, batch = _FakeCloudRun(), FakeBatch()
    plugin_jobs = BatchPluginJobs(
        batch=batch,
        images=_FixedImage(),
        shape=BatchPluginShape(
            project="proj",
            region="us-east1",
            service_account="runner@proj.iam.gserviceaccount.com",
            machine_type="e2-standard-4",
            boot_image="projects/proj/global/images/family/ge-runner",
            boot_disk_gb=50,
        ),
    )
    lanes = LaneJobs(cloud_run, plugin_jobs)

    await lanes.run(
        {},
        timeout_seconds=60,
        record=_ignore_shape,
        user_id=USER,
        organization_id=ORG,
    )
    await lanes.run(
        {},
        timeout_seconds=60,
        record=_ignore_shape,
        lane="gcpbatch",
        user_id=USER,
        organization_id=ORG,
    )

    assert len(cloud_run.runs) == 1
    assert [(r.user_id, r.organization_id) for r in batch.requests] == [(USER, ORG)]


def test_job_spec_and_batch_handle_carry_organization_id_with_legacy_default() -> None:
    """`JobSpec` and `GcpBatchHandle` carry `organization_id`; legacy defaults None."""
    job_id = uuid4()
    spec = JobSpec(
        job_id=job_id,
        harbor_job_config={},
        submitted_by=USER,
        organization_id=ORG,
    )
    assert spec.organization_id == ORG

    handle = GcpBatchHandle(
        job_id=job_id,
        project="proj",
        region="us-east1",
        bucket="bucket",
        submitted_by=USER,
        organization_id=ORG,
        phase=BatchPhase.AGENT,
        secret_id="sec",
        agent=PhaseRecord(),
        placement_started_at=datetime(2026, 12, 3, tzinfo=UTC),
    )
    restored = GcpBatchHandle.model_validate_json(handle.model_dump_json())
    assert restored.organization_id == ORG

    legacy_payload = handle.model_dump()
    legacy_payload.pop("organization_id")
    legacy = GcpBatchHandle.model_validate(legacy_payload)
    assert legacy.organization_id is None
