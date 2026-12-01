"""Collection and My Tasks verify configurations even for tasks without instructions."""

import pytest
from custom_benchmarks_api_support import BODY, _create
from test_plugin_runs_api import ADMIN
from test_task_qa_api import qa as qa  # noqa: F401
from test_task_tree_api import _published_task

from ge_api.services.authoring import _stored_harbor_digest
from ge_api.testing import as_user
from ge_core.bundle import bundle_entries
from ge_core.models.task import TaskVisibility


@pytest.mark.parametrize("collection", [False, True])
@pytest.mark.parametrize("shared", [False, True])
@pytest.mark.parametrize("corrupt", [False, True])
async def test_prompt_configurations_are_verified_and_preserve_session_context(
    client,
    session,
    qa,
    bundle_storage,
    tmp_path,
    monkeypatch,
    collection,
    shared,
    corrupt,
):
    """Verify every task config per request, including tasks without instructions."""
    tasks, configurations = [], {}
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
    reads = []
    original = bundle_storage.get_prefix

    async def observe(key, cap):
        """Record actual config transfers while preserving content verification."""
        raw = await original(key, cap)
        if key in configurations:
            reads.append((key, len(raw)))
            if corrupt:
                return raw + b" "
        return raw

    monkeypatch.setattr(bundle_storage, "get_prefix", observe)
    response = await client.get(route, headers=as_user(ADMIN))
    if corrupt:
        assert response.status_code == 409, response.text
        assert "corrupt" in response.json()["detail"]
        assert set(response.json()) == {"detail"}
        assert reads
    else:
        assert response.status_code == 200, response.text
        assert response.json() == expected
        assert dict(reads) == configurations
        # Shared configs are reread after each task releases its full input.
        # Unique-digest reuse would restore request-wide retention (Task QA OKF).
        assert len(reads) == len(tasks)
    unchanged = await client.get(route.removesuffix("/prompts"), headers=as_user(ADMIN))
    assert unchanged.status_code == 200, unchanged.text
    assert unchanged.json()["context"] == created.json()["context"]
