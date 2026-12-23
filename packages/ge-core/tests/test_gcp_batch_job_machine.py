"""Which machine Google says a Batch job has, read from two recorded jobs."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from google.cloud import batch_v1

from ge_core.gcp_batch.client import BatchMachine, GoogleBatchClient

RECORDED = json.loads(
    (
        Path(__file__).parents[3]
        / "services/worker/tests/data/batch_events/recorded-jobs.json"
    ).read_text()
)["jobs"]
N2 = BatchMachine("n2-standard-4", "us-east1", "STANDARD", 50, True)
OTHER = {
    "machineType": "n2-standard-32",
    "provisioningModel": "SPOT",
    "bootDisk": {"sizeGb": "200"},
}


async def _machine(job: dict[str, Any]) -> BatchMachine | None:
    """The machine the client reads from *job*, given as Google's API spells it."""
    sent = batch_v1.Job.from_json(json.dumps(job))
    client = GoogleBatchClient.__new__(GoogleBatchClient)
    client._client = SimpleNamespace(get_job=lambda name: sent)  # type: ignore[assignment]
    return (await client.get_job(sent.name)).machine


@pytest.fixture
def job() -> dict[str, Any]:
    """The recorded n2-standard-4 job, for a test to change."""
    return copy.deepcopy(RECORDED["n2-standard-4"])


async def test_the_recorded_jobs_machines(job: dict[str, Any]) -> None:
    """As Google's API gave them on 2026-12-23."""
    a2 = BatchMachine("a2-ultragpu-1g", "us-central1", "SPOT", 50, True)
    assert await _machine(RECORDED["a2-ultragpu-1g"]) == a2
    assert await _machine(job) == N2


async def test_the_machine_that_ran_beats_the_one_that_was_asked_for(
    job: dict[str, Any],
) -> None:
    """The status names the machine the job got."""
    job["status"]["taskGroups"]["group0"]["instances"] = [OTHER]
    got = BatchMachine("n2-standard-32", "us-east1", "SPOT", 200, True)
    assert await _machine(job) == got


async def test_before_google_names_a_machine_it_is_the_one_asked_for(
    job: dict[str, Any],
) -> None:
    """A job that has none yet still has its own allocation policy."""
    del job["status"]["taskGroups"]
    job["allocationPolicy"]["instances"][0]["policy"] = OTHER
    asked = BatchMachine("n2-standard-32", "us-east1", "SPOT", 200, True)
    assert await _machine(job) == asked


async def test_a_job_from_a_template_has_no_machine_until_it_runs(
    job: dict[str, Any],
) -> None:
    """A template's name says nothing of its machine; the status does."""
    template = {"instanceTemplate": "projects/p/global/instanceTemplates/t"}
    job["allocationPolicy"]["instances"] = [template]
    assert await _machine(job) == N2
    del job["status"]["taskGroups"]
    assert await _machine(job) is None


async def test_facts_google_leaves_out(job: dict[str, Any]) -> None:
    """No model is Google's default, a standard VM; no disk size is not known."""
    for machine in (
        job["status"]["taskGroups"]["group0"]["instances"][0],
        job["allocationPolicy"]["instances"][0]["policy"],
    ):
        del machine["provisioningModel"], machine["bootDisk"]
    found = await _machine(job)
    assert found is not None
    assert (found.provisioning_model, found.boot_disk_gib) == ("STANDARD", None)


async def test_a_preemptible_machine_is_a_spot_one(job: dict[str, Any]) -> None:
    """Google runs the older model as spot, and only "SPOT" gets the spot price."""
    machine = job["status"]["taskGroups"]["group0"]["instances"][0]
    machine["provisioningModel"] = "PREEMPTIBLE"
    found = await _machine(job)
    assert found is not None and found.provisioning_model == "SPOT"


@pytest.mark.filterwarnings("ignore:Unrecognized ProvisioningModel")
async def test_a_model_newer_than_this_library_does_not_stop_the_read(
    job: dict[str, Any],
) -> None:
    """Every Batch job the app reads comes through here."""
    for machine in (
        job["status"]["taskGroups"]["group0"]["instances"][0],
        job["allocationPolicy"]["instances"][0]["policy"],
    ):
        machine["provisioningModel"] = 99
    found = await _machine(job)
    assert found is not None and found.provisioning_model == "99"


@pytest.mark.parametrize(
    ("network", "public"),
    [
        ({"networkInterfaces": [{"noExternalIpAddress": True}]}, False),
        ({"networkInterfaces": [{"noExternalIpAddress": False}]}, True),
        # Google's default for a job that names no network.
        ({}, True),
    ],
)
async def test_whether_the_machine_had_a_public_address(
    job: dict[str, Any], network: dict[str, Any], public: bool
) -> None:
    """The API leaves the field out when it is false, as in the recorded jobs."""
    job["allocationPolicy"]["network"] = network
    found = await _machine(job)
    assert found is not None and found.external_ip is public


@pytest.mark.parametrize(
    ("allowed", "region"),
    [
        (["zones/europe-west4-a", "zones/europe-west4-b"], "europe-west4"),
        (["regions/us-west1"], "us-west1"),
        ([], "us-east1"),
    ],
)
async def test_the_region_is_where_its_machines_may_run(
    job: dict[str, Any], allowed: list[str], region: str
) -> None:
    """Google still lets some projects run a job's machines outside its location."""
    job["allocationPolicy"]["location"] = {"allowedLocations": allowed}
    found = await _machine(job)
    assert found is not None and found.region == region


@pytest.mark.parametrize(
    ("machine_type", "accelerators", "shape"),
    [
        (
            "n1-standard-4",
            [{"type": "nvidia-tesla-t4", "count": "2"}],
            "n1-standard-4+nvidia-tesla-t4:2",
        ),
        # The type has its GPU already, listed again or not.
        (
            "a2-ultragpu-1g",
            [{"type": "nvidia-a100-80gb", "count": "1"}],
            "a2-ultragpu-1g",
        ),
    ],
)
async def test_an_attached_gpu_is_part_of_the_shape(
    job: dict[str, Any], machine_type: str, accelerators: list[Any], shape: str
) -> None:
    """Spelled as the app's own launches are, so it is priced with its GPU."""
    job["status"]["taskGroups"]["group0"]["instances"][0]["machineType"] = machine_type
    job["allocationPolicy"]["instances"][0]["policy"]["accelerators"] = accelerators
    found = await _machine(job)
    assert found is not None and found.machine_type == shape
