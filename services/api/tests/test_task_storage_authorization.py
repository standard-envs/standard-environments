from __future__ import annotations

from ge_api.db.tables import Task
from ge_api.deps import get_object_storage
from ge_api.testing import as_user
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskProvenance, TaskVisibility


class RecordingStorage:
    def __init__(self) -> None:
        self.url_calls: list[tuple[str, int]] = []

    async def url_for(self, digest: str, *, expires_seconds: int = 3600) -> str:
        self.url_calls.append((digest, expires_seconds))
        return f"https://storage.test/object/{digest}"


async def test_task_detail_authorizes_before_issuing_a_storage_capability(
    api_app, client, session, users
) -> None:
    archive_digest = "sha256:" + "a" * 64
    task = Task(
        org="acme",
        name="private-download",
        version=1,
        digest="sha256:" + "b" * 64,
        archive_digest=archive_digest,
        contributor_id=users["contributor"],
        title="Private download",
        domain="office",
        state=ReviewState.DRAFT,
        provenance=TaskProvenance.CONTRIBUTED,
        visibility=TaskVisibility.PRIVATE,
    )
    session.add(task)
    await session.flush()

    storage = RecordingStorage()
    api_app.dependency_overrides[get_object_storage] = lambda: storage

    unauthenticated = await client.get(
        f"/tasks/{task.task_id}",
        headers={"Authorization": "Bearer definitely-invalid"},
    )
    hidden = await client.get(
        f"/tasks/{task.task_id}", headers=as_user(users["reviewer"])
    )

    assert unauthenticated.status_code == 401
    assert hidden.status_code == 404
    assert storage.url_calls == []

    visible = await client.get(
        f"/tasks/{task.task_id}", headers=as_user(users["contributor"])
    )

    assert visible.status_code == 200, visible.text
    assert visible.json()["bundle_url"] == (
        f"https://storage.test/object/{archive_digest}"
    )
    assert storage.url_calls == [(archive_digest, 3600)]
