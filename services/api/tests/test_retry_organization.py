"""Retry attribution follows the source only for its own submitter."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import pytest

from ge_api.routers import campaigns as campaign_router
from ge_api.routers import run_group_reruns as rerun_router
from ge_api.routers import run_groups as group_router
from ge_api.services import draft_quality, jobs, visibility
from ge_api.services import run_group_retries as retries
from ge_api.services import run_groups as group_service
from ge_api.services.launch_organization import retry_organization
from ge_core.models.task import GateRung
from ge_core.ports.runner import RunStatus


@pytest.mark.parametrize(
    ("submitter", "expected"),
    [("alice", UUID(int=1)), ("bob", None)],
)
def test_retry_organization_requires_the_source_submitter(submitter, expected):
    """Only the source submitter may reuse its billing organization."""
    source = SimpleNamespace(submitted_by="alice", organization_id=UUID(int=1))
    assert retry_organization(source, submitter) == expected


@pytest.mark.parametrize("builder", ["agent", "grading", "version"])
def test_group_retry_builders_copy_source_organization(monkeypatch, builder):
    """Automatic and manual replacements write their source billing organization."""
    source = MagicMock()
    source.kind = retries.HARBOR_RUN_KIND
    source.submitted_by = "alice"
    source.organization_id = UUID(int=1)
    source.harbor_job_config = {"agents": [{"name": "nop"}]}
    source.retained_output_ref = "sha256:source"
    source.estimated_usd = None
    source.judge_estimated_usd = None
    source.model_route = None
    source.gateway_route = None
    source.sandbox_gpus = []
    source.sandbox_images = []
    source.credentials = []
    source.env = []
    slot = SimpleNamespace(task_id=UUID(int=2), target_ordinal=0)
    constructor = MagicMock()
    monkeypatch.setattr(retries, "JobSubmission", constructor)

    if builder == "agent":
        retries._build_frozen_replacement(source, slot, 0, None)
    elif builder == "grading":
        retries._build_frozen_grading_replacement(source, slot, ())
    else:
        retries._build_version_regrade_retry(source, ())

    assert constructor.call_args.kwargs["organization_id"] == UUID(int=1)


@pytest.mark.parametrize("kind", ["group", "comparison", "campaign"])
@pytest.mark.parametrize("submitter, expected", [("alice", UUID(int=1)), ("bob", None)])
async def test_rerun_passes_only_owners_organization(
    monkeypatch, kind, submitter, expected
):
    """Each rerun form forwards only the source submitter's organization."""
    router = rerun_router
    source = SimpleNamespace(submitted_by="alice", organization_id=UUID(int=1))
    session = MagicMock()
    session.get = AsyncMock(return_value=source)
    principal = SimpleNamespace(user_id=submitter)
    group_id = UUID(int=3)
    body = SimpleNamespace(idempotency_key="key", scope="all", newer_task_id=None)
    request = SimpleNamespace(qa_proposal_id=None)
    if kind == "comparison":
        result = router.ComparisonRerun(request=request, position=0, rerun_of=group_id)
    elif kind == "campaign":
        result = router.CampaignRejoin(UUID(int=4), request, frozenset())
    else:
        result = request
    monkeypatch.setattr(router, "rerun_request", AsyncMock(return_value=result))
    monkeypatch.setattr(router, "require_rerun_of", AsyncMock())
    group = SimpleNamespace(group_id=UUID(int=5))
    monkeypatch.setattr(router, "read_run_group", AsyncMock(return_value=group))
    submit = AsyncMock(return_value=group)
    compare = AsyncMock(return_value=SimpleNamespace(groups=[group]))
    launcher = MagicMock(return_value=object())
    monkeypatch.setattr(router, "submit_group", submit)
    monkeypatch.setattr(router, "submit_comparison", compare)
    monkeypatch.setattr(router, "campaign_launcher", launcher)
    monkeypatch.setattr(router, "join_campaign", AsyncMock(return_value=group))

    await router.rerun_run_group(
        group_id,
        principal,
        session,
        object(),
        object(),
        object(),
        object(),
        body,
        object(),
        object(),
    )

    called = {"group": submit, "comparison": compare, "campaign": launcher}[kind]
    assert called.call_args.kwargs["organization_id"] == expected


async def test_group_fanout_passes_organization_to_group_and_child(monkeypatch):
    """The group and every child row receive the same internal organization."""
    router = group_router
    launch = MagicMock()
    launch.targets = []
    launch.credential_id = None
    launch.judge_credential_id = None
    launch.gateway = "native"
    task = SimpleNamespace(ran=SimpleNamespace(archive_digest="digest"))
    task2 = SimpleNamespace(ran=SimpleNamespace(archive_digest="digest2"))
    prepared = SimpleNamespace(tasks=[task, task2], group_id=UUID(int=4))
    session = MagicMock()
    session.flush = AsyncMock()
    submit = AsyncMock(return_value=object())
    finalize = AsyncMock(return_value=object())
    monkeypatch.setattr(router, "launch_overlay_record", AsyncMock(return_value=None))
    monkeypatch.setattr(router, "submit_task_job", submit)
    monkeypatch.setattr(router, "finalize_run_group", finalize)
    monkeypatch.setattr(router, "may_spend_owner_keys", lambda *_: False)
    monkeypatch.setattr(router, "gateway_when_reachable", lambda *_: None)

    await router._fan_out_group(
        session=session,
        principal=SimpleNamespace(user_id="alice"),
        services=MagicMock(),
        settings=MagicMock(),
        catalogs=MagicMock(),
        harness_registry=MagicMock(),
        body=SimpleNamespace(run=launch),
        prepared=prepared,
        frozen_versions={},
        comparison_id=None,
        resolved_sandboxes=[("docker", {}), ("docker", {})],
        credential_preflight=MagicMock(),
        continuations={"digest": None, "digest2": None},
        model_admission=MagicMock(),
        organization_id=UUID(int=1),
    )

    assert [call.kwargs["organization_id"] for call in submit.await_args_list] == [
        UUID(int=1),
        UUID(int=1),
    ]
    assert finalize.await_args.kwargs["organization_id"] == UUID(int=1)


async def test_campaign_launcher_passes_organization_to_group(monkeypatch):
    """A campaign rejoin keeps the internal attribution in its group launcher."""
    submit = AsyncMock()
    monkeypatch.setattr(campaign_router, "submit_group", submit)
    launch = campaign_router.campaign_launcher(
        *([MagicMock()] * 9), organization_id=UUID(int=1)
    )

    await launch(MagicMock(), UUID(int=2))

    assert submit.await_args.kwargs["organization_id"] == UUID(int=1)


async def test_finalized_group_writes_organization(monkeypatch):
    """The new run group itself stores the internally selected organization."""
    task = SimpleNamespace(task_id=UUID(int=2))
    selected = SimpleNamespace(
        task=task, ran=SimpleNamespace(digest="digest"), ordinal=0
    )
    prepared = MagicMock(
        replayed=False,
        source_digest="source",
        tasks=[selected],
        benchmark_snapshot=None,
        group_id=UUID(int=3),
    )
    snapshot = MagicMock(credentials=[], targets=[], n_attempts=1)
    job = SimpleNamespace(task_id=task.task_id, sandbox_images=[])
    session = MagicMock()
    session.execute = AsyncMock(return_value=MagicMock())
    session.scalars = AsyncMock(return_value=[])
    constructor = MagicMock(side_effect=RuntimeError("captured"))
    monkeypatch.setattr(group_service, "execution_snapshot", lambda _job: snapshot)
    monkeypatch.setattr(
        group_service, "_group_comparison_fingerprint", lambda *_: MagicMock()
    )
    monkeypatch.setattr(group_service, "RunGroup", constructor)
    monkeypatch.setattr(visibility, "private_job", lambda _job: False)
    body = MagicMock(dataset_id=None, custom_benchmark_id=None)
    body.run.automatic_retry.spend_ceiling_usd = 1

    with pytest.raises(RuntimeError, match="captured"):
        await group_service.finalize_run_group(
            session,
            SimpleNamespace(user_id="alice"),
            body,
            prepared,
            [job],
            organization_id=UUID(int=1),
        )

    assert constructor.call_args.kwargs["organization_id"] == UUID(int=1)


async def test_submitted_child_job_writes_organization(monkeypatch):
    """A group's child job stores its organization on the job row itself."""
    task = SimpleNamespace(task_id=UUID(int=2), draft_revision_id=None)
    session = MagicMock()
    admission = AsyncMock(return_value={})
    admission.select = AsyncMock(return_value={})
    admission.digests = AsyncMock(return_value={})
    admission.can_be_held = False
    constructor = MagicMock(side_effect=RuntimeError("captured"))

    async def ceiling(*_args, **_kwargs):
        """Capture the new job after the launch's reads and admission checks."""
        monkeypatch.setattr(jobs, "JobSubmission", constructor)

    monkeypatch.setattr(jobs, "require_stored_archive", lambda *_: None)
    monkeypatch.setattr(jobs, "_declared_run_seconds", lambda *_: 1)
    monkeypatch.setattr(jobs, "_launch_estimate_usd", lambda *args, **kwargs: (0, 0, 0))
    monkeypatch.setattr(jobs, "_refuse_a_tiered_model_without_effort", lambda *_: None)
    monkeypatch.setattr(jobs, "task_job_config", lambda *args, **kwargs: {})
    monkeypatch.setattr(jobs, "plan_continuation", lambda *_: None)
    monkeypatch.setattr(jobs, "enforce_ceiling", ceiling)

    with pytest.raises(RuntimeError, match="captured"):
        await jobs.submit_task_job(
            session,
            task,
            meter=MagicMock(),
            model_catalogs=[],
            agents=["nop"],
            submitted_by="alice",
            organization_id=UUID(int=1),
            run_group_id=UUID(int=3),
            may_spend_owner_keys=False,
            model_admission=admission,
        )

    assert constructor.call_args.kwargs["organization_id"] == UUID(int=1)


async def test_quality_check_copies_oracle_organization(monkeypatch):
    """A quality check is billed to the same organization as its oracle."""
    session = MagicMock()
    session.scalar = AsyncMock(return_value=None)
    session.flush = AsyncMock()
    oracle_run = SimpleNamespace(
        rung=GateRung.ORACLE,
        task_id=UUID(int=2),
        draft_revision_id=None,
        quality_credential_id=UUID(int=3),
        quality_estimated_usd=1.0,
        job_id=UUID(int=4),
        digest="digest",
    )
    oracle_job = SimpleNamespace(
        submitted_by="alice",
        organization_id=UUID(int=1),
        environment="docker",
        max_attempts=1,
    )
    definition = SimpleNamespace(
        agent="agent",
        model="model",
        harbor_version="1",
        rubric_digest="r",
        prompt_digest="p",
        output_digest="o",
    )
    constructor = MagicMock(return_value=SimpleNamespace(job_id=UUID(int=5)))
    monkeypatch.setattr(draft_quality, "JobSubmission", constructor)
    monkeypatch.setattr(draft_quality, "enforce_ceiling", AsyncMock())
    monkeypatch.setattr(draft_quality, "load_quality_definition", lambda: definition)

    await draft_quality.enqueue_draft_quality_check(
        session, oracle_run, oracle_job, meter=MagicMock()
    )

    assert constructor.call_args.kwargs["organization_id"] == UUID(int=1)


async def test_individual_agent_retry_writes_source_organization(monkeypatch):
    """A retry of a failed standalone agent keeps the source's organization."""
    source = MagicMock()
    source.job_id = UUID(int=2)
    source.kind = jobs.HARBOR_RUN_KIND
    source.submitted_by = "alice"
    source.organization_id = UUID(int=1)
    source.purged_at = None
    source.status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_retryable = True
    source.retry_of_trial_id = None
    source.task_id = UUID(int=3)
    source.model_route = None
    source.gateway_route = None
    source.credentials = []
    source.env = []
    source.sandbox_gpus = []
    source.harbor_job_config = {"agents": [{"name": "nop"}]}
    session = MagicMock()
    session.get = AsyncMock(return_value=None)
    session.scalar = AsyncMock(side_effect=[False, source, None, object()])
    session.flush = AsyncMock()
    constructor = MagicMock(return_value=SimpleNamespace(job_id=UUID(int=4)))

    async def images(*_args):
        """Replace the row constructor after its SELECT statements are built."""
        monkeypatch.setattr(jobs, "JobSubmission", constructor)
        return [], {}

    monkeypatch.setattr(jobs, "select_credentials_for_job", AsyncMock(return_value={}))
    monkeypatch.setattr(jobs, "runnable_to", lambda _principal: True)
    monkeypatch.setattr(jobs, "validate_models_for_selected_credential", AsyncMock())
    monkeypatch.setattr(jobs, "_lock_retry_scope_and_refuse_active", AsyncMock())
    monkeypatch.setattr(jobs, "enforce_ceiling", AsyncMock())
    monkeypatch.setattr(jobs, "_retry_gateway_route", AsyncMock(return_value=None))
    monkeypatch.setattr(jobs, "replacement_images", images)

    await jobs.retry_agent_job(
        session,
        source.job_id,
        meter=MagicMock(),
        principal=SimpleNamespace(user_id="alice"),
        may_spend_owner_keys=False,
    )

    assert constructor.call_args.kwargs["organization_id"] == UUID(int=1)


@pytest.mark.parametrize("submitter, expected", [("alice", UUID(int=1)), ("bob", None)])
async def test_individual_regrade_uses_its_submitters_organization(
    monkeypatch, submitter, expected
):
    """A different user's added grade cannot inherit the graded job's organization."""
    source = MagicMock()
    source.job_id = UUID(int=2)
    source.submitted_by = "alice"
    source.organization_id = UUID(int=1)
    source.purged_at = None
    source.source_agent_job_id = None
    source.source_agent_provenance = None
    source.env = []
    source.gateway_route = None
    source.credential_for.return_value = None
    source.environment = "docker"
    source.sandbox_gpus = []
    source.harbor_job_config = {}
    trial = SimpleNamespace(
        trial_id=UUID(int=3),
        job_id=source.job_id,
        task_id=UUID(int=4),
        submitted_by="alice",
        harbor_payload={},
    )
    task = SimpleNamespace(task_id=trial.task_id, archive_digest="digest")
    session = MagicMock()
    session.get = AsyncMock(side_effect=[trial, source, source])
    session.scalars = AsyncMock(return_value=[source])
    session.scalar = AsyncMock(return_value=trial)
    session.flush = AsyncMock()
    constructor = MagicMock(return_value=object())

    async def gateway(*_args, **_kwargs):
        """Replace the constructor after the regrade's SELECT statements."""
        monkeypatch.setattr(jobs, "JobSubmission", constructor)
        return None

    monkeypatch.setattr(jobs, "may_grade", AsyncMock(return_value=True))
    monkeypatch.setattr(jobs, "regrade_root_trial", AsyncMock(return_value=trial))
    resolution = SimpleNamespace(
        cyclic=False, trial=trial, source_failure=None, trial_count=1
    )
    monkeypatch.setattr(
        jobs,
        "resolve_regrade_roots",
        AsyncMock(return_value={trial.trial_id: resolution}),
    )
    monkeypatch.setattr(jobs, "source_agent_failure_refusal", lambda *_: None)
    monkeypatch.setattr(jobs, "regrade_env", lambda *_: [])
    monkeypatch.setattr(jobs, "_copy_env", lambda *_: [])
    monkeypatch.setattr(jobs, "_judge_key_through_gateway", lambda *args, **kwargs: {})
    monkeypatch.setattr(jobs, "run_scored", AsyncMock(return_value=True))
    monkeypatch.setattr(jobs, "agent_outputs_recorded", lambda *_: True)
    monkeypatch.setattr(jobs, "source_agent_refusal", lambda *_: None)
    monkeypatch.setattr(jobs, "source_agent_requests", lambda *_: [])
    monkeypatch.setattr(
        jobs,
        "regrade_task_choices",
        AsyncMock(return_value=[SimpleNamespace(task=task, refusal=None)]),
    )
    monkeypatch.setattr(jobs, "grading_evidence_refusal", lambda *_: None)
    monkeypatch.setattr(jobs, "launch_lane_refusal", lambda *_: None)
    monkeypatch.setattr(jobs, "regrade_lane_refusal", lambda *_: None)
    monkeypatch.setattr(jobs, "task_reference", lambda *_: "local:task")
    monkeypatch.setattr(jobs, "replacement_images", AsyncMock(return_value=([], {})))
    monkeypatch.setattr(
        jobs, "_local_regrade_evidence_digest", AsyncMock(return_value="digest")
    )
    monkeypatch.setattr(jobs, "judge_provider_for_selector", lambda *_: None)
    monkeypatch.setattr(jobs, "grading_estimate_usd", lambda *args, **kwargs: 1.0)
    monkeypatch.setattr(jobs, "enforce_ceiling", AsyncMock())
    monkeypatch.setattr(jobs, "_regrade_judge_route", gateway)
    monkeypatch.setattr(jobs, "_regrade_source_judge_route", gateway)
    monkeypatch.setattr(jobs, "source_agent_provenance", AsyncMock(return_value=None))

    await jobs.retry_grading_job(
        session,
        trial.trial_id,
        meter=MagicMock(),
        principal=SimpleNamespace(user_id=submitter),
        storage=MagicMock(),
        env={"REWARDKIT_JUDGE": "judge"},
        may_spend_owner_keys=False,
        purpose=jobs.ADDITIONAL_GRADING,
    )

    assert constructor.call_args.kwargs["organization_id"] == expected
