"""Owner-only gating of `skill_overlay` on run-group reads and Zero-synced summaries."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from ge_api.db.tables import RunGroupSummary
from ge_api.routers import run_groups as group_routes
from ge_api.schemas import RunGroupChildRead, RunGroupRead, RunSkillOverlayRead
from ge_api.services import run_group_summaries as summaries
from ge_api.services import run_groups
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus

NOW = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
OWNER_ID = "owner-user"
SHARE_USER_ID = "share-recipient"
ADMIN_ID = "admin-user"
OVERLAY_ID = uuid4()
OVERLAY_RECORD = {
    "overlay_id": str(OVERLAY_ID),
    "manifest_digest": "sha256:" + "d" * 64,
    "folders": ["review-security"],
    "label": "private security prompt",
}


class _Result:
    """Minimal SQLAlchemy execute() result wrapper for unit tests."""

    def __init__(self, rows: list[object]) -> None:
        """Store pre-seeded rows to return from `.all()`."""
        self._rows = rows

    def all(self) -> list[object]:
        """Return pre-seeded rows."""
        return self._rows


def _group(*, owner_only: bool = False) -> SimpleNamespace:
    """Build a minimal `RunGroup`-like object matching `RunGroupRead` fields."""
    return SimpleNamespace(
        group_id=uuid4(),
        dataset_id=None,
        custom_benchmark_id=uuid4(),
        campaign_id=None,
        dataset_manifest_digest="sha256:" + "a" * 64,
        task_set_digest="sha256:" + "b" * 64,
        comparison_fingerprint_version="ge.comparison-fingerprint/v1",
        comparison_fingerprint_digest="sha256:" + "c" * 64,
        comparison_id=None,
        selected_task_count=1,
        total_task_count=1,
        target_count=1,
        n_attempts=1,
        retry_max_retries=0,
        retry_spend_ceiling_usd=Decimal("0"),
        planned_trial_count=1,
        submitted_by=OWNER_ID,
        created_at=NOW,
        cancel_requested_at=None,
        paused_at=None,
        environment="docker",
        max_concurrency=None,
        sandbox_project_id=None,
        owner_only=owner_only,
    )


def _calc_session(group_id, overlay_record: dict[str, object]) -> AsyncMock:
    """Return a mocked `AsyncSession` answering `_calculated_reads`'s queries."""
    target_row = SimpleNamespace(
        group_id=group_id,
        target_ordinal=0,
        harness="codex",
        model_name="openai/gpt-5.4-mini",
        harness_version="0.162.1",
        lineup_digest=None,
        job_id=uuid4(),
        harbor_job_config={
            "agents": [{"name": "codex"}],
            "skill_overlay": overlay_record,
        },
        credential_source=None,
    )
    session = AsyncMock()
    session.execute = AsyncMock(
        side_effect=[
            _Result([target_row]),
            _Result([]),
            _Result([]),
            _Result([]),
            _Result([]),
            _Result([]),
            _Result([]),
        ]
    )
    return session


async def _all_visible(
    _session: object, groups: tuple[object, ...], **_kwargs: object
) -> dict[object, bool]:
    """Stub trial visibility returning visible for every group in *groups*."""
    return {group.group_id: True for group in groups}  # type: ignore[attr-defined]


def _patch_calc_helpers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stub secondary DB helpers so `_calculated_reads` runs without Postgres."""
    monkeypatch.setattr(
        run_groups, "judge_selectors_for_jobs", AsyncMock(return_value={})
    )
    monkeypatch.setattr(run_groups, "regraded_unrecorded", AsyncMock(return_value={}))
    monkeypatch.setattr(run_groups, "void_trials_by_job", AsyncMock(return_value={}))
    monkeypatch.setattr(
        run_groups, "regraded_no_answers", AsyncMock(return_value=set())
    )
    monkeypatch.setattr(run_groups, "regraded_refusals", AsyncMock(return_value=set()))
    monkeypatch.setattr(
        run_groups, "retained_trial_cost_totals", AsyncMock(return_value={})
    )
    monkeypatch.setattr(run_groups, "failure_trials", AsyncMock(return_value={}))
    monkeypatch.setattr(
        run_groups,
        "_trial_data_visibility",
        AsyncMock(side_effect=_all_visible),
    )


@pytest.mark.parametrize(
    ("principal", "owner_only", "expects_overlay"),
    [
        (Principal(user_id=OWNER_ID, role=Role.CONTRIBUTOR), False, True),
        (Principal(user_id=OWNER_ID, role=Role.CONTRIBUTOR), True, True),
        (Principal(user_id=SHARE_USER_ID, role=Role.CONTRIBUTOR), False, False),
        (Principal(user_id=ADMIN_ID, role=Role.ADMIN), False, True),
        (Principal(user_id=ADMIN_ID, role=Role.ADMIN), True, False),
        (None, False, False),
    ],
)
async def test_run_group_reads_gates_skill_overlay_by_ownership(
    monkeypatch: pytest.MonkeyPatch,
    principal: Principal | None,
    owner_only: bool,
    expects_overlay: bool,
) -> None:
    """`_run_group_reads` hides `skill_overlay` from non-owners and private admins."""
    _patch_calc_helpers(monkeypatch)
    group = _group(owner_only=owner_only)
    session = _calc_session(group.group_id, OVERLAY_RECORD)

    [read] = await run_groups._run_group_reads(session, (group,), principal=principal)

    if expects_overlay:
        assert read.skill_overlay == RunSkillOverlayRead.model_validate(OVERLAY_RECORD)
    else:
        assert read.skill_overlay is None


async def test_store_run_group_keeps_skill_overlay_out_of_zero_summary() -> None:
    """`RunGroupSummary.summary` omits `skill_overlay`; `detail` retains it."""
    group = _group()
    read = await _sample_read(group)
    added: list[RunGroupSummary] = []
    session = AsyncMock()
    session.get = AsyncMock(return_value=None)
    session.add = added.append

    await summaries.store_run_group(
        session, group, read, shared_trial_data_visible=True
    )

    assert len(added) == 1
    assert "skill_overlay" not in added[0].summary
    assert added[0].detail["skill_overlay"] == RunSkillOverlayRead.model_validate(
        OVERLAY_RECORD
    ).model_dump(mode="json")


async def test_refresh_group_writes_skill_overlay_to_detail_not_summary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Worker refresh stores `skill_overlay` in `detail` and omits it from `summary`."""
    _patch_calc_helpers(monkeypatch)
    group = _group(owner_only=False)
    added: list[RunGroupSummary] = []
    session = _calc_session(group.group_id, OVERLAY_RECORD)
    session.scalars = AsyncMock(return_value=[1])
    session.scalar = AsyncMock(return_value=True)
    session.get = AsyncMock(side_effect=[group, None])
    session.add = added.append
    session.execute = AsyncMock(
        side_effect=[
            *session.execute.side_effect,
            _Result([(group.group_id, {"skill_overlay": OVERLAY_RECORD})]),
            _Result([]),
        ]
    )
    monkeypatch.setattr(summaries, "unsettled", AsyncMock(return_value=False))
    monkeypatch.setattr(summaries, "_key", AsyncMock())

    refreshed = await summaries.refresh_group(session, group.group_id)

    assert refreshed is True
    assert len(added) == 1
    assert "skill_overlay" not in added[0].summary
    assert added[0].detail["skill_overlay"] == RunSkillOverlayRead.model_validate(
        OVERLAY_RECORD
    ).model_dump(mode="json")


@pytest.mark.parametrize(
    ("principal", "owner_only", "expects_overlay"),
    [
        (Principal(user_id=OWNER_ID, role=Role.CONTRIBUTOR), False, True),
        (Principal(user_id=SHARE_USER_ID, role=Role.CONTRIBUTOR), False, False),
        (Principal(user_id=ADMIN_ID, role=Role.ADMIN), False, True),
        (Principal(user_id=ADMIN_ID, role=Role.ADMIN), True, False),
    ],
)
async def test_stored_run_group_routes_hide_skill_overlay_from_non_owners(
    monkeypatch: pytest.MonkeyPatch,
    principal: Principal,
    owner_only: bool,
    expects_overlay: bool,
) -> None:
    """`GET /run-groups/{id}` and `GET /run-groups` hide `skill_overlay`."""
    group = _group(owner_only=owner_only)
    read = await _sample_read(group)
    summary_payload, detail_payload = summaries._parts(read)
    stored = RunGroupSummary(
        group_id=group.group_id,
        dataset_id=group.dataset_id,
        custom_benchmark_id=group.custom_benchmark_id,
        submitted_by=group.submitted_by,
        owner_only=group.owner_only,
        created_at=group.created_at,
        summary=summary_payload,
        detail=detail_payload,
        trial_data_visible=True,
        digest="sha256:" + "e" * 64,
        shape=summaries.SHAPE,
    )
    monkeypatch.setattr(
        summaries,
        "evidence_readable_group_ids",
        AsyncMock(return_value={group.group_id}),
    )

    detail_session = AsyncMock()
    detail_session.execute = AsyncMock(return_value=_Result([(group, stored, NOW)]))
    detail_session.scalars = AsyncMock(return_value=[group])
    detail_read = await summaries.read_stored_run_group(
        detail_session, group.group_id, principal
    )

    list_session = AsyncMock()
    list_session.execute = AsyncMock(
        return_value=_Result([(group, stored, NOW, True, 1)])
    )
    list_reads, total = await summaries.list_run_groups(
        list_session,
        principal,
        dataset_id=None,
        custom_benchmark_id=group.custom_benchmark_id,
        limit=50,
        offset=0,
    )

    assert total == 1
    for item in (detail_read, list_reads[0]):
        if expects_overlay:
            assert item.skill_overlay == RunSkillOverlayRead.model_validate(
                OVERLAY_RECORD
            )
        else:
            assert item.skill_overlay is None


async def _forward_run_group_reads(
    session: AsyncMock,
    groups: tuple[object, ...],
    *,
    principal: Principal | None = None,
) -> list[RunGroupRead]:
    """Forward `_run_group_reads` calls from fallback tests with *principal*."""
    return await run_groups._run_group_reads(
        session,
        groups,
        principal=principal,  # type: ignore[arg-type]
    )


async def _viewer_only_visibility(
    _session: object,
    groups: tuple[object, ...],
    *,
    principal: Principal | None = None,
    **_kwargs: object,
) -> dict[object, bool]:
    """Return trials visible only when a viewer *principal* is present."""
    return {group.group_id: principal is not None for group in groups}  # type: ignore[attr-defined]


async def test_list_run_groups_missing_summary_fallback_gates_skill_overlay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing-summary `list_run_groups` fallback hides `skill_overlay`."""
    _patch_calc_helpers(monkeypatch)
    group = _group(owner_only=False)
    monkeypatch.setattr(summaries, "_run_group_reads", _forward_run_group_reads)

    owner_session = _calc_session(group.group_id, OVERLAY_RECORD)
    owner_session.execute = AsyncMock(
        side_effect=[
            _Result([(group, None, NOW, True, 1)]),
            *owner_session.execute.side_effect,
        ]
    )
    owner_items, _ = await summaries.list_run_groups(
        owner_session,
        Principal(user_id=OWNER_ID, role=Role.CONTRIBUTOR),
        dataset_id=None,
        custom_benchmark_id=group.custom_benchmark_id,
        limit=50,
        offset=0,
    )
    assert owner_items[0].skill_overlay == RunSkillOverlayRead.model_validate(
        OVERLAY_RECORD
    )

    share_session = _calc_session(group.group_id, OVERLAY_RECORD)
    share_session.execute = AsyncMock(
        side_effect=[
            _Result([(group, None, NOW, True, 1)]),
            *share_session.execute.side_effect,
        ]
    )
    share_items, _ = await summaries.list_run_groups(
        share_session,
        Principal(user_id=SHARE_USER_ID, role=Role.CONTRIBUTOR),
        dataset_id=None,
        custom_benchmark_id=group.custom_benchmark_id,
        limit=50,
        offset=0,
    )
    assert share_items[0].skill_overlay is None

    admin_session = _calc_session(group.group_id, OVERLAY_RECORD)
    second_group = _group(owner_only=False)
    admin_session.execute = AsyncMock(
        side_effect=[
            _Result([(group, None, NOW, True, 2), (second_group, None, NOW, True, 2)]),
            _Result(
                [
                    SimpleNamespace(
                        group_id=group.group_id,
                        target_ordinal=0,
                        harness="codex",
                        model_name="openai/gpt-5.4-mini",
                        harness_version="0.162.1",
                        lineup_digest=None,
                        job_id=uuid4(),
                        harbor_job_config={
                            "agents": [{"name": "codex"}],
                            "skill_overlay": OVERLAY_RECORD,
                        },
                        credential_source=None,
                    )
                ]
            ),
            *list(admin_session.execute.side_effect)[1:],
            _Result([(group.group_id, {"skill_overlay": OVERLAY_RECORD})]),
        ]
    )
    monkeypatch.setattr(run_groups, "_trial_data_visibility", _viewer_only_visibility)
    admin_items, _ = await summaries.list_run_groups(
        admin_session,
        Principal(user_id=ADMIN_ID, role=Role.ADMIN),
        dataset_id=None,
        custom_benchmark_id=group.custom_benchmark_id,
        limit=50,
        offset=0,
    )
    assert [item.group_id for item in admin_items] == [
        group.group_id,
        second_group.group_id,
    ]
    assert admin_items[0].skill_overlay == RunSkillOverlayRead.model_validate(
        OVERLAY_RECORD
    )
    assert admin_items[1].skill_overlay is None
    assert all(item.trial_data_visible is False for item in admin_items)
    assert admin_session.execute.await_count == 9

    private_group = _group(owner_only=True)
    private_admin_session = _calc_session(private_group.group_id, OVERLAY_RECORD)
    private_admin_session.execute = AsyncMock(
        side_effect=[
            _Result([(private_group, None, NOW, False, 1)]),
            *private_admin_session.execute.side_effect,
        ]
    )
    private_admin_items, _ = await summaries.list_run_groups(
        private_admin_session,
        Principal(user_id=ADMIN_ID, role=Role.ADMIN),
        dataset_id=None,
        custom_benchmark_id=private_group.custom_benchmark_id,
        limit=50,
        offset=0,
    )
    assert private_admin_items[0].skill_overlay is None


async def test_group_skill_overlays_picks_lowest_ordinal_target_and_batches() -> None:
    """`group_skill_overlays` compiles the shared target-ordinal join/order query and
    picks only each group's lowest-ordinal target in one batched call."""
    assert await run_groups.group_skill_overlays(AsyncMock(), ()) == {}

    first_group = uuid4()
    second_group = uuid4()
    compiled = str(run_groups._skill_overlays_query((first_group, second_group)))
    assert "run_group_targets" in compiled
    assert "run_group_attempt_slots" in compiled
    assert "run_group_attempt_initial_jobs" in compiled
    assert "job_submissions" in compiled
    assert "ORDER BY run_group_targets.group_id, run_group_targets.ordinal" in compiled

    other_overlay = {
        **OVERLAY_RECORD,
        "overlay_id": "99999999-9999-4999-8999-999999999999",
        "label": "later ordinal",
    }
    session = AsyncMock()
    session.execute = AsyncMock(
        return_value=_Result(
            [
                (first_group, {"skill_overlay": OVERLAY_RECORD}),
                (first_group, {"skill_overlay": other_overlay}),
                (second_group, None),
            ]
        )
    )

    overlays = await run_groups.group_skill_overlays(
        session, (first_group, second_group)
    )

    assert list(overlays) == [first_group]
    assert overlays[first_group] == RunSkillOverlayRead.model_validate(OVERLAY_RECORD)
    assert session.execute.await_count == 1


async def _sample_read(group: SimpleNamespace) -> RunGroupRead:
    """Construct a valid `RunGroupRead` carrying `OVERLAY_RECORD` for summary tests."""
    return RunGroupRead.model_validate(
        {
            "group_id": str(group.group_id),
            "dataset_id": None,
            "custom_benchmark_id": str(group.custom_benchmark_id),
            "dataset_manifest_digest": group.dataset_manifest_digest,
            "task_set_digest": group.task_set_digest,
            "comparison_fingerprint": {
                "version": group.comparison_fingerprint_version,
                "digest": group.comparison_fingerprint_digest,
            },
            "comparison_id": None,
            "selected_task_count": 1,
            "total_task_count": 1,
            "target_count": 1,
            "n_attempts": 1,
            "automatic_retry": {"max_retries": 0, "spend_ceiling_usd": "0"},
            "planned_trial_count": 1,
            "submitted_by": group.submitted_by,
            "created_at": NOW.isoformat(),
            "environment": "docker",
            "targets": [],
            "skill_overlay": OVERLAY_RECORD,
            "children": [],
            "progress": {
                "queued_count": 0,
                "running_count": 0,
                "placing_count": 0,
                "acquiring_capacity_count": 0,
                "booting_count": 0,
                "grading_count": 0,
                "terminal_count": 1,
                "succeeded_count": 1,
                "failed_count": 0,
                "cancelled_count": 0,
            },
            "trial_data_visible": True,
            "attempts": {
                "complete_count": 1,
                "scored_count": 1,
                "void_count": 0,
                "unscored_count": 0,
                "total_count": 1,
            },
            "elapsed_seconds": 1.0,
            "cost_usd": 0.0,
            "harbor_aggregates": [],
        }
    )


@pytest.mark.parametrize("evidence_visible", [True, False])
@pytest.mark.usefixtures("unpinned")
async def test_group_detail_only_adds_navigation_for_readable_evidence(
    monkeypatch: pytest.MonkeyPatch, evidence_visible: bool
) -> None:
    """Keep the retained slot separate from the job's authorized task version."""
    group = _group()
    slot, job, current_task = uuid4(), uuid4(), uuid4()
    read = await _sample_read(group)
    read.children = [
        RunGroupChildRead(
            task_id=slot, job_id=job, current_job_id=job, status=RunStatus.SUCCEEDED
        )
    ]
    read.trial_data_visible = evidence_visible
    monkeypatch.setattr(
        group_routes, "read_stored_run_group", AsyncMock(return_value=read)
    )
    session = AsyncMock()
    session.execute.return_value = _Result([(None, slot), (job, current_task)])
    viewer = Principal(user_id=SHARE_USER_ID, role=Role.CONTRIBUTOR)

    response = await group_routes.get_run_group(viewer, session, group.group_id)
    assert response.children[0].task_id == slot
    assert response.children[0].current_job_task_id is None
    wire = response.model_dump(mode="json")
    if evidence_visible:
        session.execute.assert_awaited_once()
        statement = session.execute.await_args.args[0]
        assert "tasks.task_id = job_submissions.task_id" in str(statement)
        assert wire["workbench_targets"] == {
            "tasks": [str(slot)],
            "jobs": {str(job): str(current_task)},
        }
    else:
        session.execute.assert_not_awaited()
        assert wire["workbench_targets"] == {"tasks": [], "jobs": {}}
        assert str(current_task) not in response.model_dump_json()


@pytest.mark.usefixtures("unpinned")
async def test_lineage_keeps_a_readable_slot_when_its_job_target_is_denied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A readable slot never supplies a fallback version for its denied job."""
    slot, job = uuid4(), uuid4()
    execution = SimpleNamespace(
        slot_id=uuid4(),
        task_id=slot,
        task_ordinal=0,
        target_ordinal=0,
        sample_ordinal=0,
        attempt_number=1,
        job_id=job,
        job_task_id=None,
        predecessor_job_id=None,
        status=RunStatus.SUCCEEDED,
        reason_code=None,
        failure_reason=None,
        operator_retry_reason=None,
        next_attempt_at=None,
        automatic_retry_decision=None,
        automatic_retry_error=None,
        automatic_retry_evaluated_at=None,
        automatic_retry_state="not_applicable",
        is_current=True,
    )
    monkeypatch.setattr(
        group_routes,
        "list_run_group_attempt_execution_history",
        AsyncMock(return_value=([execution], 1, None)),
    )
    session = AsyncMock()
    session.execute.return_value = _Result([(None, slot)])
    viewer = Principal(user_id=SHARE_USER_ID, role=Role.CONTRIBUTOR)
    response = await group_routes.list_run_group_lineage(
        viewer, session, SimpleNamespace(max_page_size=50), uuid4()
    )
    session.execute.assert_awaited_once()
    assert response.items[0].job_id == job
    assert response.items[0].job_task_id is None
    assert response.workbench_targets.tasks == [slot]
    assert response.workbench_targets.jobs == {}
