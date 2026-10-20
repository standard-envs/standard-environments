"""Shared viewer preparation preserves REST evidence and edit capabilities."""

from unittest.mock import AsyncMock
from uuid import UUID

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_comparison_reads import _seed
from test_custom_benchmark_rounds_api import OWNER, STRANGER
from test_sync_reads import sync_enabled  # noqa: F401 -- live replica identity

from ge_api.db.tables import ComparisonRead, SyncReadGrant, User
from ge_api.services.comparison_reads import (
    ComparisonSelection,
    prepare_comparison_once,
)
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.sync_reads import authorization_epoch
from ge_api.testing import as_user
from ge_core.models.task import TaskVisibility

pytestmark = pytest.mark.usefixtures("sync_enabled")


@pytest.mark.parametrize("can_edit", [False, True], ids=["view", "edit"])
async def test_shared_viewer_preparation_matches_rest_page_metrics_and_capabilities(
    client, session, users, can_edit
):
    """View and Edit grants prepare private evidence under the recipient's identity."""
    benchmark, task, _group, job, trial = await _seed(session)
    task.visibility = TaskVisibility.PRIVATE
    await session.execute(
        sa.update(User)
        .where(User.user_id == STRANGER)
        .values(email="comparison-viewer@example.com")
    )
    await session.flush()
    path = f"/custom-benchmarks/{benchmark.benchmark_id}"
    headers = as_user(STRANGER)
    trial_key = str(trial.trial_id)
    assert benchmark.owner_id == task.contributor_id == job.submitted_by == OWNER
    denied_page = await client.get(f"{path}/leaderboard", headers=headers)
    assert denied_page.status_code == 404, denied_page.text
    denied_metrics = await client.post(
        "/observability/trials", headers=headers, json={"trial_ids": [trial_key]}
    )
    assert denied_metrics.status_code == 404, denied_metrics.text
    shared = await client.put(
        f"{path}/shares",
        headers=as_user(OWNER),
        json={"email": "comparison-viewer@example.com", "can_edit": can_edit},
    )
    assert shared.status_code == 204, shared.text
    token = await client.post("/sync/token", headers=headers)
    assert token.status_code == 200, token.text
    selection = ComparisonSelection(benchmark_id=benchmark.benchmark_id)
    authorized = await client.post(
        "/sync/authorize",
        headers={"authorization": f"Bearer {token.json()['token']}"},
        json={"comparisons": [selection.model_dump(mode="json", by_alias=True)]},
    )
    assert authorized.status_code == 200, authorized.text
    admission = authorized.json()
    epoch = await authorization_epoch(session)
    assert admission["user_id"] == STRANGER
    assert admission["epoch"] == epoch
    assert len(admission["comparisons"]) == 1
    allowed = admission["comparisons"][0]
    assert allowed["request_key"] == selection.request_key()
    row = await session.get(ComparisonRead, UUID(allowed["snapshot_id"]))
    assert row is not None and row.benchmark_id == benchmark.benchmark_id
    assert row.user_id == STRANGER and row.authorization_epoch == epoch
    assert row.request_key == selection.request_key()
    grant = await session.get(SyncReadGrant, (STRANGER, "comparison", row.snapshot_id))
    assert grant is not None and grant.epoch == epoch
    principal = await DatabasePrincipalRepository.read_principal(session, STRANGER)
    assert principal is not None and principal.user_id != OWNER
    resolver = AsyncMock(return_value=principal)
    factory = async_sessionmaker(
        bind=session.bind,
        expire_on_commit=False,
        autoflush=False,
        join_transaction_mode="create_savepoint",
    )
    assert await prepare_comparison_once(factory, resolver)
    resolver.assert_awaited_once_with(STRANGER)
    await session.refresh(row)
    assert row.state == "ready" and row.published_generation == row.generation
    assert row.document is not None
    document = row.document
    detail = await client.get(path, headers=headers)
    assert detail.status_code == 200, detail.text
    assert document["benchmark"] == detail.json()
    assert document["benchmark"]["can_edit"] is can_edit
    assert document["benchmark"]["can_share"] is False
    page = await client.get(f"{path}/leaderboard", headers=headers)
    assert page.status_code == 200, page.text
    assert document["page"] == page.json()
    assert document["page"]["total"] == 1
    evidence = document["page"]["items"][0]
    assert [item["trial_id"] for item in evidence["evidence"]] == [trial_key]
    metrics = await client.post(
        "/observability/trials", headers=headers, json={"trial_ids": [trial_key]}
    )
    assert metrics.status_code == 200, metrics.text
    key = f"row:{evidence['configuration_id']}"
    assert document["metrics"] == {key: metrics.json()}
    assert document["metrics"][key]["trials"][trial_key]["reward"] == 0.25
    assert set(document["metrics"][key]["tasks"]) == {str(task.task_id)}
    assert set(document["metrics"][key]["jobs"]) == {str(job.job_id)}
