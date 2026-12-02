"""Run readiness on every task read (D1): the launch's own admission rule, read before a
launch; and an owner's re-push moving their live benchmarks to the new version."""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

from ge_api.db.tables import Task
from ge_api.schemas import RunAdmission
from ge_api.services.bundles import archive_dir
from ge_api.services.run_admission import _generated, run_readiness
from ge_api.testing import as_user, write_bundle
from ge_core.models.review import ReviewState

OWNER = "dev-contributor"
PINNED = "docker.io/library/python@sha256:" + "b" * 64
GATE = {"nop_reward": 0.0, "oracle_reward": 1.0}
BENCHMARK = {
    "name": "readiness",
    "description": "",
    "domain_keys": ["software_computing"],
    "capability_keys": ["coding_software_maintenance"],
}


def _on_demand(root):
    """The corpus task, building its environment from an approved base."""
    write_bundle(root, name="acme/reviewed-change")
    with (root / "task.toml").open("a") as toml:
        toml.write(
            '\n[metadata.ge]\nimage_policy = "on_demand"\n'
            '[metadata.ge.build_network]\nmode = "none"\n'
            f'[metadata.ge.source_images]\n"python:3.12-slim" = "{PINNED}"\n'
        )
    return root


async def _upload(client, root, *, visibility: str | None = "private") -> dict:
    """Upload *root* as the owner, move it to *visibility*, return the task read."""
    response = await client.post(
        "/bundles",
        files={"bundle": ("b.tar.gz", archive_dir(root), "application/gzip")},
        headers=as_user(OWNER),
    )
    assert response.status_code == 201, response.text
    task = response.json()["task"]
    if visibility is not None:
        moved = await client.patch(
            f"/tasks/{task['task_id']}/visibility",
            json={"visibility": visibility},
            headers=as_user(OWNER),
        )
        assert moved.status_code == 200, moved.text
    return task


async def _readiness(client, task_id: str) -> dict:
    """The task's readiness as its detail route reports it."""
    response = await client.get(f"/tasks/{task_id}", headers=as_user(OWNER))
    assert response.status_code == 200, response.text
    return response.json()["run_readiness"]










def test_a_generated_version_follows_its_receipts() -> None:
    """Validated or freshly created bytes run; a version changed since does not."""
    task = SimpleNamespace(digest="sha256:" + "d" * 64)
    validated = SimpleNamespace(
        digest=task.digest, evidence_digest="sha256:" + "e" * 64, validated_at=1
    )
    created = SimpleNamespace(**{**vars(validated), "validated_at": None})
    changed = SimpleNamespace(**{**vars(validated), "digest": "sha256:" + "f" * 64})
    unreceipted = SimpleNamespace(**{**vars(validated), "evidence_digest": None})

    assert _generated(validated, task).runnable is True
    fresh = _generated(created, task)
    assert fresh.runnable is True and fresh.reason is not None
    stale = _generated(changed, task)
    assert (stale.runnable, stale.admission) == (
        False,
        RunAdmission.NEEDS_REVALIDATION,
    )
    missing = _generated(unreceipted, task)
    assert (missing.runnable, missing.admission) == (
        False,
        RunAdmission.NEEDS_REVALIDATION,
    )














def test_the_published_schema_requires_readiness_on_every_task_read() -> None:
    """Every task response fills it, so generated clients may rely on it."""
    from ge_api.schemas import TaskDetail, TaskRead

    for model in (TaskRead, TaskDetail):
        schema = model.model_json_schema(mode="serialization")
        assert "run_readiness" in schema["required"]
        assert "anyOf" not in schema["properties"]["run_readiness"]


