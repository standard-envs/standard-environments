"""An author-scoped version builds on demand without a receipt; trust only records
the local gate's scores, and nothing wider than the author's rungs runs unreviewed."""

from types import SimpleNamespace
from uuid import UUID

import pytest

from ge_api.db.tables import Rfq, RfqSubmission, Task, ValidityGateResult
from ge_api.services.bundles import archive_dir
from ge_api.testing import as_user, write_bundle

PINNED = "docker.io/library/python@sha256:" + "b" * 64
HELPER = "us-central1-docker.pkg.dev/test-project/ge/egress@sha256:" + "e" * 64
GATE = {"nop_reward": 0.0, "oracle_reward": 1.0}


def on_demand_bundle(root, *, on_demand=True, canary=False):
    """The shared corpus task, building its environment from an approved base."""
    write_bundle(root, name="acme/reviewed-change", canary=canary)
    if on_demand:
        with (root / "task.toml").open("a") as toml:
            toml.write(
                '\n[metadata.ge]\nimage_policy = "on_demand"\n'
                '[metadata.ge.build_network]\nmode = "none"\n'
                f'[metadata.ge.source_images]\n"python:3.12-slim" = "{PINNED}"\n'
            )
    return root


async def upload(client, root, *, visibility="private"):
    """Upload *root* as dev-contributor, move it to *visibility*, return its id."""
    response = await client.post(
        "/bundles",
        files={"bundle": ("b.tar.gz", archive_dir(root), "application/gzip")},
        headers=as_user("dev-contributor"),
    )
    assert response.status_code == 201, response.text
    task_id = response.json()["task"]["task_id"]
    if visibility is not None:
        moved = await client.patch(
            f"/tasks/{task_id}/visibility",
            json={"visibility": visibility},
            headers=as_user("dev-contributor"),
        )
        assert moved.status_code == 200, moved.text
    return task_id


async def trust(client, task_id, evidence=GATE, user="dev-contributor"):
    """POST the trust route as *user*."""
    return await client.post(
        f"/tasks/{task_id}/trust",
        json={"evidence": evidence},
        headers=as_user(user),
    )


async def docker_admission(session, bundle_storage, monkeypatch, task):
    """Resolve the Docker lane for *task* with a pinned egress helper configured."""
    from ge_api.schemas import SandboxSelection
    from ge_api.services.sandbox import resolve_sandbox
    from ge_core.config import Settings

    settings = Settings(_env_file=None)
    settings.gcpbatch.egress_sidecar_image = HELPER
    return await resolve_sandbox(
        SandboxSelection(provider="docker"),
        settings=settings,
        storage=bundle_storage,
        task=task,
        session=session,
    )






















