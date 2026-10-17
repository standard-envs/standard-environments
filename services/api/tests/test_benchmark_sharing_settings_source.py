"""Shared benchmark settings cannot select evidence private to the settings writer."""

from uuid import UUID

import pytest
from test_run_groups_drafts import OWNER as EDITOR
from test_run_groups_drafts import _benchmark, _draft, _pick, _request

from ge_api.db.tables import CustomBenchmark, RunGroup
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.testing import as_user

BENCHMARK_OWNER = "dev-reviewer"
VIEWER = "dev-lab"


async def _source(client, session, storage, kind, *, benchmark_owner=BENCHMARK_OWNER):
    """Launch a task-owning editor's real group under a separately owned benchmark."""
    benchmark_id, tasks = await _benchmark(session, storage, count=1)
    revision = await _draft(
        session, storage, tasks[0], {"instruction.md": b"Private draft\n"}
    )
    benchmark = await session.get(CustomBenchmark, benchmark_id)
    benchmark.owner_id = benchmark_owner
    if benchmark_owner != EDITOR:
        session.add(
            CustomBenchmarkShare(
                benchmark_id=benchmark_id,
                user_id=EDITOR,
                granted_by=benchmark_owner,
                can_edit=True,
            )
        )
    session.add(
        CustomBenchmarkShare(
            benchmark_id=benchmark_id,
            user_id=VIEWER,
            granted_by=benchmark_owner,
            can_edit=False,
        )
    )
    await session.flush()
    body = _request(
        benchmark_id,
        "source-" + kind,
        {str(tasks[0].task_id): _pick(revision)} if kind == "draft" else None,
    )
    response = await client.post("/run-groups", headers=as_user(EDITOR), json=body)
    assert response.status_code == 202, response.text
    group_id = UUID(response.json()["group_id"])
    if kind == "owner_only":
        (await session.get(RunGroup, group_id)).owner_only = True
        await session.flush()
    return benchmark_id, group_id


@pytest.mark.parametrize("kind", ["draft", "owner_only", "ordinary"])
async def test_shared_settings_select_only_benchmark_readable_sources(
    client, session, users, bundle_storage, kind
):
    """Caller-private evidence cannot become the benchmark's persisted task source."""
    benchmark_id, group_id = await _source(client, session, bundle_storage, kind)
    path = f"/custom-benchmarks/{benchmark_id}/leaderboard/settings"
    settings = await client.get(
        path + f"?source_group_id={group_id}", headers=as_user(EDITOR)
    )
    assert settings.status_code == 200, settings.text
    data = settings.json()
    source = next(
        (g for g in data["run_groups"] if g["group_id"] == str(group_id)), None
    )
    changed = await client.put(
        path,
        headers=as_user(EDITOR),
        json={
            "version": data["version"],
            "task_ids": None,
            "source_group_id": str(group_id),
            "source_version": source["version"] if source else "sha256:" + "0" * 64,
        },
    )
    if kind != "ordinary":
        assert source is None
        assert changed.status_code == 422, changed.text
        await session.refresh(await session.get(CustomBenchmark, benchmark_id))
        assert (
            await session.get(CustomBenchmark, benchmark_id)
        ).leaderboard_source_group_id is None
    else:
        assert source is not None
        assert changed.status_code == 200, changed.text
        for reader in [BENCHMARK_OWNER, VIEWER]:
            response = await client.get(path, headers=as_user(reader))
            assert response.status_code == 200, response.text
            assert response.json()["source_group_id"] == str(group_id)
            assert response.json()["source_unavailable"] is False


@pytest.mark.parametrize("reader", [EDITOR, "dev-admin"])
async def test_owner_operator_private_draft_source_contract_is_preserved(
    client, session, users, bundle_storage, reader
):
    """Owner/operator selection may intentionally retain a private draft source."""
    benchmark_id, group_id = await _source(
        client, session, bundle_storage, "draft", benchmark_owner=EDITOR
    )
    path = f"/custom-benchmarks/{benchmark_id}/leaderboard/settings"
    settings = await client.get(
        path + f"?source_group_id={group_id}", headers=as_user(reader)
    )
    assert settings.status_code == 200, settings.text
    data = settings.json()
    source = next(g for g in data["run_groups"] if g["group_id"] == str(group_id))
    changed = await client.put(
        path,
        headers=as_user(reader),
        json={
            "version": data["version"],
            "task_ids": None,
            "source_group_id": str(group_id),
            "source_version": source["version"],
        },
    )
    assert changed.status_code == 200, changed.text
    assert changed.json()["source_unavailable"] is False
    viewer = await client.get(path, headers=as_user(VIEWER))
    assert viewer.status_code == 200, viewer.text
    assert viewer.json()["source_unavailable"] is True
    assert viewer.json()["source_group_id"] is None
