"""Review preparation conflicts and benchmark lifecycle capabilities."""

from datetime import UTC, datetime

import pytest
from test_human_reviews import EDITOR, OWNER, _cohort, _open

from ge_api.db.tables import CustomBenchmark
from ge_api.testing import as_user


@pytest.mark.parametrize("lifecycle", ["archived_at", "deletion_started_at"])
@pytest.mark.parametrize("actor", [OWNER, EDITOR])
async def test_inactive_benchmark_reports_read_only_review_capability(
    client, session, users, monkeypatch, bundle_storage, api_app, lifecycle, actor
):
    """Owner and editor read projections agree with lifecycle-blocked write commands."""
    benchmark_id, group_id, task_id, _ = await _cohort(
        client, session, users, monkeypatch, bundle_storage, api_app
    )
    path, opened = await _open(client, group_id, task_id, actor)
    benchmark = await session.get(CustomBenchmark, benchmark_id)
    setattr(benchmark, lifecycle, datetime.now(UTC))
    await session.commit()
    task = await client.get(path, headers=as_user(actor))
    assert task.status_code == 200, task.text
    assert task.json()["can_review"] is False
    group = await client.get(
        f"/run-groups/{group_id}/human-review", headers=as_user(actor)
    )
    assert group.status_code == 200, group.text
    assert group.json()["can_review"] is False
    for command in ("prepare", "open"):
        response = await client.post(path + "/" + command, headers=as_user(actor))
        assert response.status_code == 403, response.text
    saved = await client.put(
        path + "/decision",
        json=dict(
            presentation_id=opened["presentation_id"],
            expected_revision=0,
            idempotency_key="inactive-benchmark",
            outcome="skip",
            selected_candidate_ids=[],
        ),
        headers=as_user(actor),
    )
    assert saved.status_code == 403, saved.text
