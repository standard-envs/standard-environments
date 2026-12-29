"""Fail-fast guard when starting a judge-required run without a judge (STA-459)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from ge_api.db.tables import JobEnv, JobSubmission, Task, Trial
from ge_api.routers import run_groups as run_groups_router
from ge_api.services import continuation as continuation_svc
from ge_api.services import gate as gate_svc
from ge_api.services import jobs as jobs_svc
from ge_api.services import team_submission as team_svc
from ge_api.services.gate import GateRunRefused, enqueue_gate_run_idempotent
from ge_api.services.jobs import (
    JobSubmissionRefused,
    require_launch_judge,
    retry_grading_job,
    submit_task_job,
)
from ge_api.services.regrade import RegradeTaskChoice
from ge_api.services.run_groups import PreparedRunGroup, SelectedTask
from ge_core.gcp_batch.manifest import GRADED_IN_PLACE
from ge_core.harbor.continuation import TaskContinuation
from ge_core.models.task import GateRung
from ge_core.ports.identity import Principal, Role
from ge_core.ports.meter import CeilingDecision, CostMeter
from ge_core.ports.runner import RunStatus
from ge_core.ports.storage import ObjectStorage
from ge_core.task_judge import LAUNCH_JUDGE_REQUIRED

ARCHIVE_DIGEST = "sha256:" + "a" * 64
OTHER_DIGEST = "sha256:" + "b" * 64
PRINCIPAL = Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR)


def _task(
    name: str = "43c7e377-fork",
    *,
    org: str = "dev-admin",
    version: int = 3,
    archive_digest: str = ARCHIVE_DIGEST,
) -> Task:
    """Minimal in-memory Task row with a stored archive digest."""
    return Task(
        task_id=uuid4(),
        org=org,
        name=name,
        version=version,
        digest="sha256:" + "1" * 64,
        archive_digest=archive_digest,
        contributor_id=PRINCIPAL.user_id,
        title=name,
    )


class _FakeMeter:
    """CostMeter stub that allows every spend check."""

    async def check_ceiling(
        self, *, user_id: str, estimated_usd: float
    ) -> CeilingDecision:
        """Allow any launch spend."""
        return CeilingDecision(
            allowed=True, estimated_usd=estimated_usd, remaining_usd=100.0
        )


def _meter() -> CostMeter:
    """Return a stub CostMeter typed for service entry points."""
    return cast(CostMeter, _FakeMeter())


class _SentinelStop(RuntimeError):
    """Raised past the judge guard to prove submission was accepted past it."""


@pytest.mark.asyncio
async def test_submit_task_job_refuses_judge_required_task_without_judge() -> None:
    """A judge-required task with no judge selector or credential fails fast."""
    session = AsyncMock()
    task = _task()

    with pytest.raises(JobSubmissionRefused) as exc_info:
        await submit_task_job(
            session,
            task,
            meter=_meter(),
            model_catalogs=(),
            agents=["codex"],
            models=["gpt-5.5"],
            submitted_by=PRINCIPAL.user_id,
            may_spend_owner_keys=False,
            task_continuation=TaskContinuation(default=False, requires_judge=True),
        )

    assert LAUNCH_JUDGE_REQUIRED in str(exc_info.value)
    assert "dev-admin/43c7e377-fork" in str(exc_info.value)
    session.get.assert_not_called()
    session.execute.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("env", "judge_credential_id", "requires_judge", "start_sh", "env_kwargs"),
    [
        ({"REWARDKIT_JUDGE": "codex"}, None, True, None, None),
        (None, uuid4(), True, None, None),
        (None, None, False, None, None),
        (None, None, True, {"env": {}}, {GRADED_IN_PLACE: True}),
    ],
    ids=[
        "explicit_judge_selector",
        "task_default_judge_credential",
        "deterministic_task",
        "start_sh_graded_in_place",
    ],
)
async def test_submit_task_job_allows_valid_judge_or_exempt_launches(
    monkeypatch: pytest.MonkeyPatch,
    env: dict[str, str] | None,
    judge_credential_id: Any,
    requires_judge: bool,
    start_sh: dict[str, Any] | None,
    env_kwargs: dict[str, Any] | None,
) -> None:
    """Explicit judge, task-default judge key, deterministic tasks, and in-place
    start_sh launches all pass the judge guard."""
    session = AsyncMock()

    async def _stop_after_guard(*_args: Any, **_kwargs: Any) -> Any:
        """Stop after the judge guard without needing a database."""
        raise _SentinelStop("past judge guard")

    monkeypatch.setattr(jobs_svc, "select_credentials_for_job", _stop_after_guard)
    monkeypatch.setattr(
        jobs_svc,
        "build_job_env",
        lambda *_a, **_kw: (_ for _ in ()).throw(_SentinelStop("past judge guard")),
    )

    with pytest.raises(_SentinelStop):
        await submit_task_job(
            session,
            _task(),
            meter=_meter(),
            model_catalogs=(),
            agents=["codex"],
            models=["gpt-5.5"],
            env=env,
            judge_credential_id=judge_credential_id,
            submitted_by=PRINCIPAL.user_id,
            may_spend_owner_keys=False,
            task_continuation=TaskContinuation(
                default=False, requires_judge=requires_judge
            ),
            start_sh=start_sh,
            environment_kwargs=env_kwargs,
        )


@pytest.mark.asyncio
async def test_submit_task_job_refuses_site_graded_start_sh_without_judge() -> None:
    """A start_sh run graded by our site grader still requires a judge."""
    with pytest.raises(JobSubmissionRefused, match="REWARDKIT_JUDGE"):
        await submit_task_job(
            AsyncMock(),
            _task(),
            meter=_meter(),
            model_catalogs=(),
            agents=["team-harness"],
            submitted_by=PRINCIPAL.user_id,
            may_spend_owner_keys=False,
            task_continuation=TaskContinuation(default=False, requires_judge=True),
            start_sh={"env": {}},
            environment_kwargs={GRADED_IN_PLACE: False},
        )


@pytest.mark.asyncio
async def test_team_judge_refuses_judge_required_task_without_judge() -> None:
    """Team launches refuse judge-required tasks before credential or seat admission."""
    context = SimpleNamespace(
        principal=PRINCIPAL,
        session=AsyncMock(),
        services=SimpleNamespace(
            settings=SimpleNamespace(cheaperinference_byok_enabled=True)
        ),
        admission=SimpleNamespace(select=AsyncMock()),
        catalogs=None,
    )
    launch = SimpleNamespace(
        env=SimpleNamespace(as_mapping=lambda: {}),
        judge_credential_id=None,
    )
    det_task = _task("det-task", archive_digest=OTHER_DIGEST)
    judged_task = _task("judged-task", archive_digest=ARCHIVE_DIGEST)
    continuations: dict[str | None, TaskContinuation] = {
        OTHER_DIGEST: TaskContinuation(default=False, requires_judge=False),
        ARCHIVE_DIGEST: TaskContinuation(default=False, requires_judge=True),
    }

    with pytest.raises(JobSubmissionRefused) as exc_info:
        await team_svc._team_judge(
            cast(Any, context),
            cast(Any, launch),
            [det_task, judged_task],
            continuations=continuations,
        )

    assert "dev-admin/judged-task" in str(exc_info.value)
    assert LAUNCH_JUDGE_REQUIRED in str(exc_info.value)
    context.admission.select.assert_not_called()


@pytest.mark.asyncio
async def test_mixed_run_group_refuses_atomically_before_any_child_job(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A mixed deterministic + judge-required batch fails before creating any child."""
    det_task = _task("det-task", archive_digest=OTHER_DIGEST)
    judged_task = _task("judged-task", archive_digest=ARCHIVE_DIGEST)
    prepared = PreparedRunGroup(
        group_id=uuid4(),
        tasks=(
            SelectedTask(ordinal=0, task=det_task),
            SelectedTask(ordinal=1, task=judged_task),
        ),
        source_digest=None,
        request_digest="req",
        replayed=False,
        total_task_count=2,
    )
    launch = SimpleNamespace(
        env=SimpleNamespace(as_mapping=lambda: {}),
        judge_credential_id=None,
        team_lineup=None,
        start_sh=None,
        skill_overlay_id=None,
        credential_id=None,
        agents=["codex"],
        targets=None,
        gateway=None,
        models=["gpt-5.5"],
        model_effort=None,
        keeps_default_effort=False,
        agent_options=None,
        n_attempts=1,
        estimated_usd=None,
        compaction=None,
    )
    body = SimpleNamespace(run=launch)
    submit_spy = AsyncMock()
    monkeypatch.setattr(run_groups_router, "submit_task_job", submit_spy)
    monkeypatch.setattr(
        run_groups_router, "launch_overlay_record", AsyncMock(return_value=None)
    )

    with pytest.raises(JobSubmissionRefused) as exc_info:
        await run_groups_router._fan_out_group(
            session=AsyncMock(),
            principal=PRINCIPAL,
            services=cast(Any, SimpleNamespace(settings=SimpleNamespace())),
            settings=cast(Any, SimpleNamespace()),
            catalogs=cast(Any, None),
            harness_registry=cast(Any, None),
            body=cast(Any, body),
            prepared=prepared,
            frozen_versions={},
            comparison_id=None,
            resolved_sandboxes=[("gcpbatch", {}), ("gcpbatch", {})],
            credential_preflight=cast(Any, None),
            continuations={
                OTHER_DIGEST: TaskContinuation(default=False, requires_judge=False),
                ARCHIVE_DIGEST: TaskContinuation(default=False, requires_judge=True),
            },
            model_admission=cast(Any, None),
        )

    assert "dev-admin/judged-task" in str(exc_info.value)
    assert LAUNCH_JUDGE_REQUIRED in str(exc_info.value)
    submit_spy.assert_not_called()


@pytest.mark.asyncio
async def test_retry_grading_job_refuses_unjudged_regrade_of_judge_required_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regrading a judge-required trial without a judge selector or key fails fast."""
    task = _task()
    job_id = uuid4()
    trial_id = uuid4()
    source_job = JobSubmission(
        job_id=job_id,
        kind="harbor_run",
        submitted_by=PRINCIPAL.user_id,
        task_id=task.task_id,
        status=RunStatus.FAILED,
        environment="gcpbatch",
        harbor_job_config={"agents": [{"name": "codex"}], "tasks": []},
        env=[],
        credentials=[],
        sandbox_images=[],
        sandbox_gpus=[],
    )
    trial = Trial(
        trial_id=trial_id,
        job_id=job_id,
        task_id=task.task_id,
        submitted_by=PRINCIPAL.user_id,
        harbor_payload={"agent_result": {"n_input_tokens": 10}},
    )

    session = AsyncMock()
    session.get.side_effect = lambda model, key, **_kw: {
        (Trial, trial_id): trial,
        (JobSubmission, job_id): source_job,
    }.get((model, key))
    session.scalars.return_value = [source_job]
    session.scalar.side_effect = [trial, None]

    monkeypatch.setattr(jobs_svc, "may_grade", AsyncMock(return_value=True))
    monkeypatch.setattr(
        jobs_svc, "campaign_regrade_refusal", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(jobs_svc, "regrade_root_trial", AsyncMock(return_value=trial))
    monkeypatch.setattr(
        jobs_svc,
        "resolve_regrade_roots",
        AsyncMock(
            return_value={
                trial_id: SimpleNamespace(
                    cyclic=False, trial=trial, source_failure=None, trial_count=1
                )
            }
        ),
    )
    monkeypatch.setattr(jobs_svc, "agent_outputs_recorded", lambda _p: True)
    monkeypatch.setattr(jobs_svc, "source_agent_refusal", lambda *_a, **_kw: None)
    monkeypatch.setattr(jobs_svc, "source_agent_requests", lambda *_a, **_kw: 1)
    monkeypatch.setattr(
        jobs_svc,
        "regrade_task_choices",
        AsyncMock(return_value=[RegradeTaskChoice(task=task, refusal=None)]),
    )
    monkeypatch.setattr(
        jobs_svc,
        "latest_regrade_choice",
        AsyncMock(return_value=RegradeTaskChoice(task=task, refusal=None)),
    )
    monkeypatch.setattr(jobs_svc, "grading_evidence_refusal", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        jobs_svc,
        "read_task_requires_judge",
        AsyncMock(return_value=True),
    )

    with pytest.raises(JobSubmissionRefused) as exc_info:
        await retry_grading_job(
            session,
            trial_id,
            meter=_meter(),
            principal=PRINCIPAL,
            storage=cast(ObjectStorage, object()),
            may_spend_owner_keys=False,
        )

    assert LAUNCH_JUDGE_REQUIRED in str(exc_info.value)
    assert "dev-admin/43c7e377-fork" in str(exc_info.value)


@pytest.mark.asyncio
async def test_enqueue_gate_run_refuses_judge_required_task_without_judge() -> None:
    """Validity gate enqueue refuses judge-required tasks with no judge or key."""
    task = _task()
    session = AsyncMock()
    locked_result = MagicMock()
    locked_result.scalar_one_or_none.return_value = task
    active_result = MagicMock()
    active_result.all.return_value = []
    session.execute.side_effect = [locked_result, active_result]

    with pytest.raises(GateRunRefused) as exc_info:
        await enqueue_gate_run_idempotent(
            session,
            task,
            meter=_meter(),
            submitted_by=PRINCIPAL.user_id,
            rung=GateRung.NOP,
            requires_judge=True,
        )

    assert LAUNCH_JUDGE_REQUIRED in str(exc_info.value)
    assert "dev-admin/43c7e377-fork" in str(exc_info.value)


@pytest.mark.asyncio
async def test_gate_requires_judge_skips_storage_read_when_judge_supplied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`gate_requires_judge` reads `task.toml` only when both judge and key
    are absent."""
    read_spy = AsyncMock(return_value=True)
    monkeypatch.setattr(gate_svc, "read_task_requires_judge", read_spy)
    storage = cast(ObjectStorage, object())

    assert (
        await gate_svc.gate_requires_judge(
            storage,
            ARCHIVE_DIGEST,
            env={"REWARDKIT_JUDGE": "codex"},
            judge_credential_id=None,
        )
        is False
    )
    assert (
        await gate_svc.gate_requires_judge(
            storage,
            ARCHIVE_DIGEST,
            env=None,
            judge_credential_id=uuid4(),
        )
        is False
    )
    read_spy.assert_not_called()

    assert (
        await gate_svc.gate_requires_judge(
            storage,
            ARCHIVE_DIGEST,
            env=None,
            judge_credential_id=None,
        )
        is True
    )
    read_spy.assert_awaited_once_with(storage, ARCHIVE_DIGEST)


@pytest.mark.asyncio
async def test_enqueue_gate_run_allows_judge_required_task_with_judge_selector(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Validity gate enqueue allows a judge-required task with REWARDKIT_JUDGE."""
    task = _task()
    session = AsyncMock()
    locked_result = MagicMock()
    locked_result.scalar_one_or_none.return_value = task
    active_result = MagicMock()
    active_result.all.return_value = []
    session.execute.side_effect = [locked_result, active_result]
    monkeypatch.setattr(
        gate_svc,
        "enforce_ceiling",
        AsyncMock(side_effect=_SentinelStop("past judge guard")),
    )

    with pytest.raises(_SentinelStop):
        await enqueue_gate_run_idempotent(
            session,
            task,
            meter=_meter(),
            submitted_by=PRINCIPAL.user_id,
            env={"REWARDKIT_JUDGE": "codex"},
            rung=GateRung.NOP,
            requires_judge=True,
        )


def test_require_launch_judge_formats_task_and_draft_subjects() -> None:
    """Error message names both the missing REWARDKIT_JUDGE selector and the subject."""
    task = _task("my-task", org="acme", version=2)
    with pytest.raises(JobSubmissionRefused) as exc_info:
        require_launch_judge(
            task,
            requires_judge=True,
            env=None,
            judge_credential_id=None,
        )
    assert "acme/my-task" in str(exc_info.value)
    assert "version 2" in str(exc_info.value)
    assert "REWARDKIT_JUDGE" in str(exc_info.value)

    # No refusal when judge selector is present
    require_launch_judge(
        task,
        requires_judge=True,
        env={"REWARDKIT_JUDGE": "claude-code"},
        judge_credential_id=None,
    )
    # No refusal for deterministic tasks
    require_launch_judge(
        task,
        requires_judge=False,
        env=None,
        judge_credential_id=None,
    )
    # JobEnv rows with REWARDKIT_JUDGE also satisfy the guard when converted
    assert JobEnv(name="REWARDKIT_JUDGE", value="codex").value == "codex"


def test_require_group_launch_judge_accepts_explicit_judge_on_mixed_batch() -> None:
    """A mixed batch passes upfront group validation once REWARDKIT_JUDGE is set."""
    det_task = _task("det-task", archive_digest=OTHER_DIGEST)
    judged_task = _task("judged-task", archive_digest=ARCHIVE_DIGEST)
    prepared = PreparedRunGroup(
        group_id=uuid4(),
        tasks=(
            SelectedTask(ordinal=0, task=det_task),
            SelectedTask(ordinal=1, task=judged_task),
        ),
        source_digest=None,
        request_digest="req",
        replayed=False,
        total_task_count=2,
    )
    launch = SimpleNamespace(
        env=SimpleNamespace(as_mapping=lambda: {"REWARDKIT_JUDGE": "codex"}),
        judge_credential_id=None,
    )
    run_groups_router._require_group_launch_judge(
        cast(Any, launch),
        prepared,
        {
            OTHER_DIGEST: TaskContinuation(default=False, requires_judge=False),
            ARCHIVE_DIGEST: TaskContinuation(default=False, requires_judge=True),
        },
    )


@pytest.mark.asyncio
async def test_retry_grading_job_skips_toml_read_when_judge_supplied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regrading with an explicit judge skips reading `task.toml`."""
    task = _task()
    job_id = uuid4()
    trial_id = uuid4()
    source_job = JobSubmission(
        job_id=job_id,
        kind="harbor_run",
        submitted_by=PRINCIPAL.user_id,
        task_id=task.task_id,
        status=RunStatus.FAILED,
        environment="gcpbatch",
        harbor_job_config={"agents": [{"name": "codex"}], "tasks": []},
        env=[],
        credentials=[],
        sandbox_images=[],
        sandbox_gpus=[],
    )
    trial = Trial(
        trial_id=trial_id,
        job_id=job_id,
        task_id=task.task_id,
        submitted_by=PRINCIPAL.user_id,
        harbor_payload={"agent_result": {"n_input_tokens": 10}},
    )
    session = AsyncMock()
    session.get.side_effect = lambda model, key, **_kw: {
        (Trial, trial_id): trial,
        (JobSubmission, job_id): source_job,
    }.get((model, key))
    session.scalars.return_value = [source_job]
    session.scalar.side_effect = [trial, None]

    read_spy = AsyncMock(return_value=True)
    monkeypatch.setattr(jobs_svc, "may_grade", AsyncMock(return_value=True))
    monkeypatch.setattr(
        jobs_svc, "campaign_regrade_refusal", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(jobs_svc, "regrade_root_trial", AsyncMock(return_value=trial))
    monkeypatch.setattr(
        jobs_svc,
        "resolve_regrade_roots",
        AsyncMock(
            return_value={
                trial_id: SimpleNamespace(
                    cyclic=False, trial=trial, source_failure=None, trial_count=1
                )
            }
        ),
    )
    monkeypatch.setattr(jobs_svc, "agent_outputs_recorded", lambda _p: True)
    monkeypatch.setattr(jobs_svc, "source_agent_refusal", lambda *_a, **_kw: None)
    monkeypatch.setattr(jobs_svc, "source_agent_requests", lambda *_a, **_kw: 1)
    monkeypatch.setattr(
        jobs_svc,
        "regrade_task_choices",
        AsyncMock(return_value=[RegradeTaskChoice(task=task, refusal=None)]),
    )
    monkeypatch.setattr(
        jobs_svc,
        "latest_regrade_choice",
        AsyncMock(return_value=RegradeTaskChoice(task=task, refusal=None)),
    )
    monkeypatch.setattr(jobs_svc, "grading_evidence_refusal", lambda *_a, **_kw: None)
    monkeypatch.setattr(jobs_svc, "read_task_requires_judge", read_spy)
    monkeypatch.setattr(
        jobs_svc,
        "replacement_images",
        AsyncMock(side_effect=_SentinelStop("past judge guard")),
    )

    with pytest.raises(_SentinelStop):
        await retry_grading_job(
            session,
            trial_id,
            meter=_meter(),
            principal=PRINCIPAL,
            storage=cast(ObjectStorage, object()),
            env={"REWARDKIT_JUDGE": "codex"},
            may_spend_owner_keys=False,
        )

    read_spy.assert_not_called()


@pytest.mark.asyncio
async def test_gate_and_regrade_judge_read_ignores_invalid_continuation_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-boolean `metadata.ge.continue_until_budget` does not raise ValueError
    on gate or regrade judge checks."""
    raw_toml = (
        b'[metadata.ge]\ncontinue_until_budget = "yes"\n'
        b'[verifier.env]\nREWARDKIT_JUDGE = "${REWARDKIT_JUDGE:-}"\n'
    )
    monkeypatch.setattr(
        continuation_svc,
        "read_bundle_files",
        AsyncMock(return_value={"task.toml": raw_toml}),
    )
    storage = cast(ObjectStorage, object())

    assert (
        await gate_svc.gate_requires_judge(
            storage,
            ARCHIVE_DIGEST,
            env=None,
            judge_credential_id=None,
        )
        is True
    )
    assert (
        await continuation_svc.read_task_requires_judge(storage, ARCHIVE_DIGEST) is True
    )
