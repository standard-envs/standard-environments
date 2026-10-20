"""Collection and My Tasks discovery share the instruction-path JSON allowance."""

import json
from uuid import UUID

import pytest
from test_custom_benchmarks_api import _create
from test_plugin_runs_api import ADMIN
from test_task_qa_api import qa as qa
from test_task_tree_api import _published_task

from ge_api import prompt_listing_limits as limits
from ge_api.db.tables import CustomBenchmarkTask
from ge_api.services.authoring import _stored_harbor_digest
from ge_api.testing import as_user
from ge_core.models.task import TaskVisibility


@pytest.mark.parametrize("collection", [False, True])
@pytest.mark.parametrize("escaped", [False, True])
@pytest.mark.parametrize("overflow", [False, True])
async def test_collection_prompt_output_budget_is_exact_and_atomic(
    client,
    session,
    qa,
    bundle_storage,
    tmp_path,
    monkeypatch,
    collection,
    escaped,
    overflow,
):
    """Count path arrays across tasks and refuse whole over-budget API responses."""
    first = await _published_task(
        session,
        bundle_storage,
        tmp_path,
        contributor_id=ADMIN,
        visibility=TaskVisibility.PRIVATE,
        name="first-output-task",
    )
    root = tmp_path / "first-output-task"
    names = ['réview"quoted', "report"] if escaped else ["review", "report"]
    config = root / "task.toml"
    config.write_text(
        config.read_text()
        + "".join(f"\n[[steps]]\nname = {json.dumps(name)}\n" for name in names)
    )
    for name in names:
        instruction = root / "steps" / name / "instruction.md"
        instruction.parent.mkdir(parents=True)
        instruction.write_text("Review the evidence.\n")
    first.archive_digest = (await bundle_storage.put_dir_layered(root)).digest
    first.digest = await _stored_harbor_digest(bundle_storage, first.archive_digest)
    second = await _published_task(
        session,
        bundle_storage,
        tmp_path,
        contributor_id=ADMIN,
        visibility=TaskVisibility.PRIVATE,
        name="second-output-task",
    )
    tasks = [first, second]
    benchmark_id = None
    if collection:
        benchmark = await _create(client, user=ADMIN)
        benchmark_id = UUID(benchmark["benchmark_id"])
        for ordinal, task in enumerate(tasks):
            session.add(
                CustomBenchmarkTask(
                    benchmark_id=benchmark_id,
                    ordinal=ordinal,
                    task_id=task.task_id,
                    task_digest=task.digest,
                )
            )
    await session.commit()
    created = await client.post(
        "/task-qa/sessions",
        headers=as_user(ADMIN),
        json={
            "benchmark_id": str(benchmark_id) if benchmark_id else None,
            "context": {"task_ids": [str(task.task_id) for task in tasks]},
        },
    )
    assert created.status_code == 201, created.text
    route = f"/task-qa/sessions/{created.json()['session_id']}/prompts"
    before = await client.get(route, headers=as_user(ADMIN))
    assert before.status_code == 200, before.text
    expected = before.json()
    assert len(expected) == 3
    assert [item["relative_path"] for item in expected[:2]] == sorted(
        f"steps/{name}/instruction.md" for name in names
    )
    size = sum(
        len(
            json.dumps(
                [
                    item["path"]
                    for item in expected
                    if item["task_id"] == str(task.task_id)
                ],
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
        )
        for task in tasks
    )
    assert len(json.dumps(expected).encode("utf-8")) > size
    monkeypatch.setattr(limits, "MAX_INSTRUCTION_PATH_JSON_BYTES", size - overflow)
    response = await client.get(route, headers=as_user(ADMIN))
    if overflow:
        assert response.status_code == 409, response.text
        assert "output capacity" in response.json()["detail"]
        assert "path" not in response.json()
        monkeypatch.setattr(limits, "MAX_INSTRUCTION_PATH_JSON_BYTES", size)
        response = await client.get(route, headers=as_user(ADMIN))
    assert response.status_code == 200, response.text
    assert response.json() == expected
