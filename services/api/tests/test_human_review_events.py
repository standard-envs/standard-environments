"""Database events refresh write capabilities and removed review membership."""

from copy import deepcopy
from datetime import UTC, datetime

import pytest
import sqlalchemy as sa
import test_human_reviews as fixtures
from test_human_reviews import DESCRIPTOR, EDITOR, OWNER, _cohort, _open

from ge_api.db.tables import (
    CustomBenchmark,
    RunGroup,
    RunGroupReviewEvent,
    RunGroupTask,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.db.tables.human_reviews import (
    HumanReviewCandidate,
    HumanReviewCollection,
    HumanReviewDecision,
    HumanReviewPresentation,
    HumanReviewSample,
)
from ge_api.services.sync_reads import _review_group_ids
from ge_api.testing import as_user
from ge_core.ports.identity import Principal, Role


@pytest.mark.parametrize("change", ["can_edit", "archived_at", "deletion_started_at"])
async def test_write_capability_change_bumps_event_without_revoking_document_read(
    client, session, users, monkeypatch, bundle_storage, api_app, change
):
    """Bulk grant and lifecycle updates wake readers while preserving read access."""
    benchmark_id, group_id, task_id, _ = await _cohort(
        client, session, users, monkeypatch, bundle_storage, api_app
    )
    path, opened = await _open(client, group_id, task_id, EDITOR)
    principal = Principal(user_id=EDITOR, role=Role.CONTRIBUTOR)
    assert await _review_group_ids(session, principal, {group_id}) == {group_id}
    before = await session.scalar(
        sa.select(RunGroupReviewEvent.revision).where(
            RunGroupReviewEvent.group_id == group_id
        )
    )
    if change == "can_edit":
        await session.execute(
            sa.update(CustomBenchmarkShare)
            .where(CustomBenchmarkShare.benchmark_id == benchmark_id)
            .values(can_edit=False)
        )
    else:
        await session.execute(
            sa.update(CustomBenchmark)
            .where(CustomBenchmark.benchmark_id == benchmark_id)
            .values({change: datetime.now(UTC)})
        )
    await session.commit()
    after = await session.scalar(
        sa.select(RunGroupReviewEvent.revision).where(
            RunGroupReviewEvent.group_id == group_id
        )
    )
    assert after > before
    assert await _review_group_ids(session, principal, {group_id}) == {group_id}
    read = await client.get(path, headers=as_user(EDITOR))
    assert read.status_code == 200, read.text
    assert read.json()["can_review"] is False
    document = await client.get(
        path
        + f"/candidates/{opened['candidates'][0]['candidate_id']}/documents/revised",
        headers=as_user(EDITOR),
    )
    assert document.status_code == 200, document.text
    assert document.json()["srcdoc"] == "<p>Synthetic revised</p>"


async def test_reviewed_membership_deletion_bumps_event_and_keeps_sibling_history(
    client, session, users, monkeypatch, bundle_storage, api_app
):
    """A cascaded collection delete invalidates the group and preserves its sibling."""
    original_custom = fixtures._custom

    async def reviewed_custom(*args, **kwargs):
        """Declare both selected tasks before their launch captures review contracts."""
        benchmark, tasks, body = await original_custom(*args, **kwargs)
        for task in tasks:
            task.review_metadata = {"metadata": {"human_review": DESCRIPTOR}}
        return benchmark, tasks, body

    monkeypatch.setattr(fixtures, "_custom", reviewed_custom)
    _, group_id, task_id, _ = await _cohort(
        client, session, users, monkeypatch, bundle_storage, api_app, task_count=2
    )
    path, opened = await _open(client, group_id, task_id)
    saved = await client.put(
        path + "/decision",
        json=dict(
            presentation_id=opened["presentation_id"],
            expected_revision=0,
            idempotency_key="membership-removal",
            outcome="skip",
            selected_candidate_ids=[],
        ),
        headers=as_user(OWNER),
    )
    assert saved.status_code == 200, saved.text
    sibling = await session.scalar(
        sa.select(RunGroupTask.task_id).where(
            RunGroupTask.group_id == group_id, RunGroupTask.task_id != task_id
        )
    )
    sibling_path, sibling_opened = await _open(client, group_id, sibling)
    sibling_saved = await client.put(
        sibling_path + "/decision",
        json=dict(
            presentation_id=sibling_opened["presentation_id"],
            expected_revision=0,
            idempotency_key="retained-sibling",
            outcome="skip",
            selected_candidate_ids=[],
        ),
        headers=as_user(OWNER),
    )
    assert sibling_saved.status_code == 200, sibling_saved.text
    sibling_collection = await session.scalar(
        sa.select(HumanReviewCollection.collection_id).where(
            HumanReviewCollection.group_id == group_id,
            HumanReviewCollection.task_id == sibling,
        )
    )

    async def sibling_rows():
        """Read stored sibling evidence independently of ORM identity map state."""
        return deepcopy(
            [
                [
                    dict(row)
                    for row in (
                        await session.execute(
                            sa.select(model.__table__).where(
                                model.collection_id == sibling_collection
                                if hasattr(model, "collection_id")
                                else model.presentation_id
                                == sibling_opened["presentation_id"]
                            )
                        )
                    ).mappings()
                ]
                for model in (
                    HumanReviewCollection,
                    HumanReviewSample,
                    HumanReviewCandidate,
                    HumanReviewPresentation,
                    HumanReviewDecision,
                )
            ]
        )

    before_rows = await sibling_rows()
    before = await session.scalar(
        sa.select(RunGroupReviewEvent.revision).where(
            RunGroupReviewEvent.group_id == group_id
        )
    )
    await session.execute(
        sa.delete(RunGroupTask).where(
            RunGroupTask.group_id == group_id, RunGroupTask.task_id == task_id
        )
    )
    await session.commit()
    after = await session.scalar(
        sa.select(RunGroupReviewEvent.revision).where(
            RunGroupReviewEvent.group_id == group_id
        )
    )
    assert after > before
    assert await sibling_rows() == before_rows
    group = await client.get(
        f"/run-groups/{group_id}/human-review", headers=as_user(OWNER)
    )
    assert group.status_code == 200, group.text
    assert [row["task_id"] for row in group.json()["tasks"]] == [str(sibling)]
    assert (await client.get(path, headers=as_user(OWNER))).status_code == 404
    await session.execute(sa.delete(RunGroup).where(RunGroup.group_id == group_id))
    await session.commit()
    assert await session.get(RunGroupReviewEvent, group_id) is None
