"""Collection and My Tasks configurations share one verified transfer allowance."""

import pytest
from test_custom_benchmarks_api import BODY, _create
from test_plugin_runs_api import ADMIN
from test_task_qa_api import qa as qa  # noqa: F401
from test_task_tree_api import _published_task

from ge_api import prompt_listing_limits as limits
from ge_api.services.authoring import _stored_harbor_digest
from ge_api.testing import as_user
from ge_core.bundle import bundle_entries
from ge_core.models.task import TaskVisibility


@pytest.mark.parametrize("collection", [False, True])
@pytest.mark.parametrize("shared", [False, True])
@pytest.mark.parametrize("overflow", [False, True])
async def test_prompt_configuration_budget_is_shared_and_atomic(
    client,
    session,
    qa,
    bundle_storage,
    tmp_path,
    monkeypatch,
    collection,
    shared,
    overflow,
):
    """No-instruction tasks consume config bytes; duplicate configs transfer once."""
    tasks, configurations, manifest_sizes = [], {}, []
    for index in range(2):
        name = f"config-budget-{index}"
        task = await _published_task(
            session,
            bundle_storage,
            tmp_path,
            contributor_id=ADMIN,
            visibility=TaskVisibility.PRIVATE,
            name=name,
        )
        root = tmp_path / name
        config = root / "task.toml"
        config.write_text(
            config.read_text() + f"# configuration {0 if shared else index}\n"
        )
        if index:
            (root / "instruction.md").unlink()
        stored = await bundle_storage.put_dir_layered(root)
        task.archive_digest = stored.digest
        task.digest = await _stored_harbor_digest(bundle_storage, stored.digest)
        entries = await bundle_entries(bundle_storage, stored.digest)
        entry = next(entry for entry in entries if entry.path == "task.toml")
        configurations[entry.digest] = entry.size
        manifest_sizes.append(
            len(await bundle_storage.get_prefix(stored.digest, 16 * 1024 * 1024 + 1))
        )
        tasks.append(task)
    await session.commit()
    benchmark_id = None
    if collection:
        benchmark_id = (
            await _create(
                client,
                {
                    **BODY,
                    "tasks": [
                        {"task_id": str(task.task_id), "digest": task.digest}
                        for task in tasks
                    ],
                },
                user=ADMIN,
            )
        )["benchmark_id"]
    created = await client.post(
        "/task-qa/sessions",
        headers=as_user(ADMIN),
        json={
            "benchmark_id": benchmark_id,
            "context": {"task_ids": [str(task.task_id) for task in tasks]},
        },
    )
    assert created.status_code == 201, created.text
    route = f"/task-qa/sessions/{created.json()['session_id']}/prompts"
    before = await client.get(route, headers=as_user(ADMIN))
    assert before.status_code == 200, before.text
    expected = before.json()
    assert [item["task_id"] for item in expected] == [str(tasks[0].task_id)]
    allowance = sum(configurations.values()) + 1
    assert allowance < sum(manifest_sizes)
    reads = []
    original = bundle_storage.get_prefix

    async def observe(key, cap):
        """Record actual config transfers while preserving content verification."""
        raw = await original(key, cap)
        if key in configurations:
            reads.append((key, len(raw)))
        return raw

    monkeypatch.setattr(bundle_storage, "get_prefix", observe)
    monkeypatch.setattr(limits, "MAX_MANIFEST_READ_BYTES", allowance - int(overflow))
    response = await client.get(route, headers=as_user(ADMIN))
    if overflow:
        assert response.status_code == 409, response.text
        assert "capacity" in response.json()["detail"]
        assert set(response.json()) == {"detail"}
        assert sum(size for _, size in reads) < sum(configurations.values())
    else:
        assert response.status_code == 200, response.text
        assert response.json() == expected
        assert dict(reads) == configurations
        assert len(reads) == len(configurations)
    unchanged = await client.get(route.removesuffix("/prompts"), headers=as_user(ADMIN))
    assert unchanged.status_code == 200, unchanged.text
    assert unchanged.json()["context"] == created.json()["context"]
