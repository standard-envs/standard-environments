"""Adding a judge to a run group: the prepaid gate reads each payer's balance once."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI

from ge_api import deps
from ge_api.routers import run_groups
from ge_api.services import additional_gradings, sandbox
from ge_core.ports.identity import Principal, Role
from ge_core.ports.meter import CeilingDecision, SpendRefused

ALICE = Principal(user_id="alice", role=Role.CONTRIBUTOR)
LAB, PERSONAL = UUID(int=1), UUID(int=2)


def _press(monkeypatch: pytest.MonkeyPatch, gate: AsyncMock) -> SimpleNamespace:
    """Three scored trials whose gradings are filed under LAB, LAB and PERSONAL."""
    trials = [
        SimpleNamespace(trial_id=uuid4(), job_id=uuid4(), task_id=uuid4())
        for _ in range(3)
    ]
    payer = dict(zip((t.job_id for t in trials), (LAB, LAB, PERSONAL), strict=True))
    gradings = {
        t.job_id: SimpleNamespace(
            job_id=t.job_id, env=[], source_agent_job_id=None, submitted_by="alice"
        )
        for t in trials
    }
    session = MagicMock()
    session.scalar = AsyncMock(side_effect=[SimpleNamespace(group_id=uuid4()), None])
    session.execute = AsyncMock()
    session.flush = AsyncMock()
    session.get = AsyncMock(side_effect=lambda _model, key: gradings.get(key))
    session.get_one = AsyncMock(side_effect=lambda _model, key: gradings[key])
    retry = AsyncMock(
        side_effect=lambda *a, **k: SimpleNamespace(job_id=uuid4(), estimated_usd=1.0)
    )

    async def roots(_session, trial):
        """Each trial is its own root."""
        return trial

    async def organization(_session, grading, _user, *, cache):
        """The organization each grading is filed under."""
        return payer[grading.job_id]

    for name, value in {
        "can_see_run_group": AsyncMock(return_value=True),
        "_group_trials": AsyncMock(return_value=trials),
        "regrade_root_trial": roots,
        "may_grade": AsyncMock(return_value=True),
        "regrade_env": lambda *_: [],
        "run_scored": AsyncMock(return_value=True),
        "grading_evidence_refusal": lambda *_: None,
        "grading_estimate_usd": lambda *a, **k: 1.0,
        "enforce_ceiling": AsyncMock(),
        "retry_organization": organization,
        "admit_launch": gate,
        "retry_grading_job": retry,
    }.items():
        monkeypatch.setattr(additional_gradings, name, value)
    return SimpleNamespace(session=session, retry=retry)


async def _add_judge(press: SimpleNamespace):
    """Press add-judge on the group for alice."""
    return await additional_gradings.add_judge_to_run_group(
        press.session,
        uuid4(),
        ALICE,
        idempotency_key="k",
        env={"REWARDKIT_JUDGE": "codex"},
        judge_credential_id=None,
        dry_run=False,
        regrade=MagicMock(),
    )


async def test_each_payer_is_read_once_and_no_grading_reads_it_again(
    monkeypatch,
) -> None:
    """Three gradings under two organizations make two gate reads, and each grading
    is queued with the organization the gate read for its own, not resolved again."""
    read = {LAB: uuid4(), PERSONAL: uuid4()}

    async def gate(_session, *, user_id, organization_id):
        """The organization the gate read for the one it was named."""
        return read[organization_id]

    press = _press(monkeypatch, AsyncMock(side_effect=gate))

    result = await _add_judge(press)

    assert result.queued_count == 3
    checked = [c.kwargs["checked_organizations"] for c in press.retry.await_args_list]
    assert checked == [read] * 3
    assert all("balance_checked" not in c.kwargs for c in press.retry.await_args_list)


async def test_a_spent_payer_queues_no_grading(monkeypatch) -> None:
    """A refusal for any one payer refuses the press before a grading is queued."""
    refused = SpendRefused(CeilingDecision(allowed=False, estimated_usd=0.0))
    gate = AsyncMock(side_effect=[None, refused])
    press = _press(monkeypatch, gate)

    with pytest.raises(SpendRefused):
        await _add_judge(press)

    assert gate.await_count == 2
    press.retry.assert_not_called()
    press.session.add.assert_not_called()


async def test_add_judge_carries_version_admission_to_the_grading_queue(
    monkeypatch,
) -> None:
    """A grader can admit the slot version when its launcher froze no images."""
    press = _press(monkeypatch, AsyncMock(return_value=None))
    app = FastAPI()
    app.include_router(run_groups.router)
    services = MagicMock()
    app.dependency_overrides[deps.get_current_user] = lambda: ALICE
    app.dependency_overrides[deps.get_session] = lambda: press.session
    app.dependency_overrides[deps.get_services] = lambda: services
    app.dependency_overrides[deps.get_api_config] = lambda: MagicMock()
    app.state.image_publisher = AsyncMock()
    app.state.image_liveness = AsyncMock()
    resolve = AsyncMock(return_value=("gcpbatch", {"disk_gb": 100}))
    monkeypatch.setattr(sandbox, "resolve_sandbox", resolve)
    body = {"idempotency_key": "k", "env": {"REWARDKIT_JUDGE": "codex"}}
    group = SimpleNamespace(group_id=uuid4())
    path = f"/run-groups/{group.group_id}/additional-gradings"
    press.session.scalar.side_effect = [group, group, None]
    press.retry.side_effect = [
        SimpleNamespace(job_id=uuid4(), estimated_usd=1.0),
        additional_gradings.JobSubmissionRefused("image unavailable"),
        SimpleNamespace(job_id=uuid4(), estimated_usd=1.0),
    ]

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        preview = await client.post(path, json={**body, "dry_run": True})
        assert preview.json()["to_grade_count"] == 3
        press.retry.assert_not_awaited()
        resolve.assert_not_awaited()
        answer = await client.post(path, json=body)
        assert answer.status_code == 202
        assert answer.json()["queued_count"] == 2
        assert answer.json()["refused_reasons"] == {"image unavailable": 1}
        press.session.scalar.side_effect = [group, press.session.add.call_args.args[0]]
        replay = await client.post(path, json=body)
        assert replay.json()["replayed"] is True
        assert replay.json()["job_ids"] == answer.json()["job_ids"]

    assert press.retry.await_count == 3
    resolve.assert_not_awaited()
    admit = press.retry.await_args.kwargs.get("admit_version")
    assert admit is not None
    task = SimpleNamespace(task_id=press.retry.await_args.kwargs["task_id"])
    await admit(task, {"provider": "gcpbatch"})
    [call] = resolve.await_args_list
    assert call.args[0].provider == "gcpbatch"
    assert call.kwargs["task"] is task
    assert call.kwargs["image_publisher"] is app.state.image_publisher
    assert call.kwargs["image_liveness"] is app.state.image_liveness
