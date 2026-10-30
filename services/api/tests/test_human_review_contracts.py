"""Review preparation conflicts and benchmark lifecycle capabilities."""

from copy import deepcopy
from datetime import UTC, datetime

import pytest
import sqlalchemy as sa
from test_human_reviews import EDITOR, OWNER, _cohort, _open, _prepared

from ge_api.db.tables import CustomBenchmark
from ge_api.db.tables.human_reviews import HumanReviewCollection, HumanReviewSample
from ge_api.services import human_review_artifacts as artifacts
from ge_api.testing import as_user


@pytest.mark.parametrize("rebuild", [False, True])
@pytest.mark.parametrize("code", ["resource_limit", "cohort_resource_limit"])
async def test_resource_failure_conflicts_without_changing_frozen_membership(
    client, session, users, monkeypatch, bundle_storage, api_app, rebuild, code
):
    """A candidate budget failure cannot publish a partial cohort or policy rebuild."""
    _, group_id, task_id, _ = await _cohort(
        client, session, users, monkeypatch, bundle_storage, api_app
    )
    path = f"/run-groups/{group_id}/human-review/{task_id}"
    if rebuild:
        await _open(client, group_id, task_id)
        monkeypatch.setattr(
            artifacts, "POLICY_VERSION", artifacts.POLICY_VERSION + "-next"
        )

    async def frozen():
        """Copy persisted collection and sample values independently of ORM state."""
        return deepcopy(
            [
                [
                    dict(row)
                    for row in (
                        await session.execute(sa.select(model.__table__))
                    ).mappings()
                ]
                for model in (HumanReviewCollection, HumanReviewSample)
            ]
        )

    before = await frozen()
    calls = 0

    async def prepare(*_args, **_kwargs):
        """Exhaust one candidate's budget after another candidate prepared normally."""
        nonlocal calls
        calls += 1
        if calls == 2:
            raise artifacts.ReviewArtifactError(code, "synthetic preparation limit")
        return _prepared()

    monkeypatch.setattr(artifacts, "prepare_trial_review_artifacts", prepare)
    response = await client.post(path + "/prepare", headers=as_user(OWNER))
    assert response.status_code == 409, response.text
    assert calls == 2
    assert await frozen() == before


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
