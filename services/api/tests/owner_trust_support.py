"""An author-scoped version builds on demand without a receipt; trust only records
the local gate's scores, and nothing wider than the author's rungs runs unreviewed."""

from ge_api.services.bundles import archive_dir
from ge_api.testing import as_user

PINNED = "docker.io/library/python@sha256:" + "b" * 64
GATE = {"nop_reward": 0.0, "oracle_reward": 1.0}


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
