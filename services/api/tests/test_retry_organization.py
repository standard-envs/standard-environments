"""Retry attribution follows the source only for its own submitter."""

from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, MagicMock
from uuid import UUID

import pytest

from ge_api.routers import campaigns as campaign_router
from ge_api.routers import run_group_reruns as rerun_router
from ge_api.routers import run_groups as group_router
from ge_api.schemas import (
    RunGroupAutomaticRetryPolicy,
    RunGroupLaunchRequest,
    SandboxSelection,
)
from ge_api.services import draft_quality, jobs, visibility
from ge_api.services import run_group_retries as retries
from ge_api.services import run_groups as group_service
from ge_api.services.launch_organization import retry_organization
from ge_api.services.runs import runs_team
from ge_core.models.task import GateRung
from ge_core.ports.runner import RunStatus

#: The organization a mocked gate says it read, unlike any the launch names.
CHECKED = UUID(int=9)
#: The organization a failed attempt was admitted under.
ADMITTED = UUID(int=8)


@pytest.mark.parametrize(
    "submitter, organization", [("bob", UUID(int=1)), ("alice", None)]
)
async def test_retry_organization_reads_the_launch_organization_when_none_is_kept(
    submitter, organization
):
    """A different submitter or a missing organization copies no payer: the retry
    reads the submitter's launch organization itself, not leaving it to the trigger."""
    from sqlalchemy.dialects import postgresql

    source = SimpleNamespace(submitted_by="alice", organization_id=organization)
    session = SimpleNamespace(scalar=AsyncMock(return_value=CHECKED))
    assert await retry_organization(session, source, submitter) == CHECKED
    query = session.scalar.await_args.args[0]
    sql = str(
        query.compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )
    assert sql == f"SELECT launch_organization('{submitter}') AS launch_organization_1"


async def test_a_platform_retry_reads_no_organization() -> None:
    """A launch no user made has no launch organization to read."""
    source = SimpleNamespace(submitted_by=None, organization_id=None)
    session = SimpleNamespace(scalar=AsyncMock())
    assert await retry_organization(session, source, None) is None
    session.scalar.assert_not_awaited()


@pytest.mark.parametrize("allowed", [UUID(int=1), None])
async def test_retry_organization_uses_the_current_entitlement(allowed):
    """The database decides whether the source organization is still available."""
    source = SimpleNamespace(submitted_by="alice", organization_id=UUID(int=1))
    session = SimpleNamespace(scalar=AsyncMock(return_value=allowed))
    assert await retry_organization(session, source, "alice") == allowed
    session.scalar.assert_awaited_once()


async def test_entitlement_query_excludes_internal_membership_without_role():
    """Default grants any organization; membership grants non-internal ones."""
    from sqlalchemy.dialects import postgresql

    source = SimpleNamespace(submitted_by="alice", organization_id=UUID(int=1))
    session = SimpleNamespace(scalar=AsyncMock(return_value=None))
    await retry_organization(session, source, "alice")
    query = session.scalar.await_args.args[0]
    sql = str(
        query.compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )
    assert (
        "organizations.organization_id = launch_organization('alice') OR "
        "organizations.kind != 'internal' AND (EXISTS"
    ) in sql
    assert "organization_members.user_id = 'alice'" in sql
    assert "organization_members.organization_id = organizations.organization_id" in sql
    # One read: an organization the submitter may no longer use falls back in SQL.
    assert sql.startswith("SELECT coalesce((SELECT organizations.organization_id")
    assert sql.endswith("), launch_organization('alice')) AS coalesce_1")


@pytest.mark.parametrize("allowed", [UUID(int=1), None])
async def test_packed_source_checks_organization_once(allowed):
    """A multi-slot operation reuses even a denied entitlement for the same payer."""
    source = SimpleNamespace(submitted_by="alice", organization_id=UUID(int=1))
    session = SimpleNamespace(scalar=AsyncMock(return_value=allowed))
    cache = {}
    assert await retry_organization(session, source, "alice", cache=cache) == allowed
    assert await retry_organization(session, source, "alice", cache=cache) == allowed
    session.scalar.assert_awaited_once()


async def test_packed_source_cache_distinguishes_payers():
    """A different organization requires its own entitlement query."""
    session = SimpleNamespace(scalar=AsyncMock(side_effect=[UUID(int=1), None]))
    cache = {}
    source = SimpleNamespace(submitted_by="alice", organization_id=UUID(int=1))
    assert await retry_organization(session, source, "alice", cache=cache) == UUID(
        int=1
    )
    source.organization_id = UUID(int=2)
    assert await retry_organization(session, source, "alice", cache=cache) is None
    assert session.scalar.await_count == 2


@pytest.mark.parametrize("builder", ["agent", "grading", "version"])
@pytest.mark.parametrize("allowed", [UUID(int=1), None])
def test_group_retry_builders_copy_source_organization(monkeypatch, builder, allowed):
    """Every replacement writes the authorized organization or the default marker."""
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
        retries._build_frozen_replacement(
            source, slot, 0, None, organization_id=allowed
        )
    elif builder == "grading":
        retries._build_frozen_grading_replacement(
            source, slot, (), organization_id=allowed
        )
    else:
        retries._build_version_regrade_retry(source, (), organization_id=allowed)

    assert constructor.call_args.kwargs["organization_id"] == allowed


def _replacement_harness(
    monkeypatch,
    allowed,
    failure_reason=None,
    regrades=None,
    requester="alice",
    gateway_route=None,
):
    """An automatic retry of a failed source run (a local regrade of trial *regrades*)
    up to its job builder, which raises "captured"; returns the call, the builder and
    the entitlement read."""
    from datetime import UTC, datetime
    from decimal import Decimal

    now = datetime.now(UTC)
    slot = SimpleNamespace(
        slot_id=UUID(int=2), group_id=UUID(int=3), task_id=UUID(int=4)
    )
    group = SimpleNamespace(
        retry_max_retries=1,
        retry_spend_ceiling_usd=Decimal("1"),
        cancel_requested_at=None,
        campaign_id=None,
    )
    source = SimpleNamespace(
        job_id=UUID(int=5),
        submitted_by="alice",
        purged_at=None,
        status=RunStatus.FAILED,
        terminal_status=None,
        environment="docker",
        harbor_job_config={},
        retry_of_trial_id=regrades,
        task_id=slot.task_id,
        source_agent_job_id=None,
        gateway_route=gateway_route,
        credentials=[],
        failure_reason=failure_reason,
        organization_id=ADMITTED,
    )
    current = SimpleNamespace(job_id=source.job_id, attempt_number=0)
    session = MagicMock()
    session.get = AsyncMock(return_value=slot)
    session.scalar = AsyncMock(side_effect=[current, None, source, None, True])
    policy = retries.AttemptRetryPolicy(max_retries=1, spend_ceiling_usd=Decimal("1"))
    decision = SimpleNamespace(
        reason=retries.RetryScheduleReason.SCHEDULED, next_attempt_at=now
    )
    builder = MagicMock(side_effect=RuntimeError("captured"))
    entitlement = AsyncMock(return_value=allowed)
    monkeypatch.setattr(retries, "_locked_run_group", AsyncMock(return_value=group))
    monkeypatch.setattr(retries, "can_read_run_group", lambda *_: True)
    monkeypatch.setattr(retries, "_replaceable_execution", lambda *args, **kwargs: True)
    monkeypatch.setattr(retries, "retired_lane_refusal", lambda *_: None)
    monkeypatch.setattr(retries, "_retained_retry_classification", lambda *_: object())
    monkeypatch.setattr(retries, "_is_grading_replacement", lambda *_: False)
    monkeypatch.setattr(retries, "_is_grader_regrade", lambda *_: False)
    monkeypatch.setattr(
        retries, "_retained_group_spend", AsyncMock(return_value=Decimal("0"))
    )
    monkeypatch.setattr(retries, "_estimated_slot_spend", lambda *_: Decimal("0"))
    monkeypatch.setattr(
        retries, "decide_retry_schedule", lambda *args, **kwargs: decision
    )
    monkeypatch.setattr(retries, "_retry_request_digest", lambda **kwargs: "digest")
    monkeypatch.setattr(retries, "_runnable_retry_task", lambda *_: True)
    monkeypatch.setattr(retries, "reresolve_for_retry", AsyncMock(return_value=[]))
    monkeypatch.setattr(retries, "replacement_images", AsyncMock(return_value=([], {})))
    monkeypatch.setattr(retries, "retry_organization", entitlement)
    monkeypatch.setattr(retries, "_build_frozen_replacement", builder)

    def call():
        """Create the replacement as the automatic retry drain does."""
        return retries._create_run_group_attempt_replacement(
            session,
            slot.slot_id,
            SimpleNamespace(user_id=requester),
            idempotency_key="key",
            policy=policy,
            now=now,
            operator_request_id=None,
            acquire_idempotency_lock=False,
        )

    return call, builder, entitlement


@pytest.mark.parametrize("requester", ["alice", "owner"])
async def test_only_the_submitter_retries_a_group_run_on_their_own_key(
    monkeypatch, requester
):
    """An own-key run's retry spends its submitter's personal key, so the platform
    owner retrying someone else's group is refused; the submitter's goes ahead."""
    call, _, _ = _replacement_harness(
        monkeypatch,
        UUID(int=1),
        requester=requester,
        gateway_route=MagicMock(is_byok=True),
    )
    monkeypatch.setattr(
        retries, "self_hosted_route_refusal", AsyncMock(return_value=None)
    )
    prices = AsyncMock(return_value={})
    monkeypatch.setattr(retries, "own_key_retry_prices", prices)
    if requester == "owner":
        with pytest.raises(retries.RunGroupCredentialRefused, match="submitter"):
            await call()
        prices.assert_not_awaited()
    else:
        with pytest.raises(RuntimeError, match="captured"):
            await call()
        prices.assert_awaited_once()


@pytest.mark.parametrize("allowed", [UUID(int=1), None])
async def test_group_retry_passes_entitlement_to_replacement(monkeypatch, allowed):
    """The coordinator passes the live authorization result into the job builder."""
    call, builder, entitlement = _replacement_harness(monkeypatch, allowed)
    with pytest.raises(RuntimeError, match="captured"):
        await call()
    assert builder.call_args.kwargs["organization_id"] == allowed
    entitlement.assert_awaited_once()


@pytest.mark.parametrize("reason", ["rate_limit", "provider_unavailable", None])
async def test_automatic_retry_of_a_customer_paid_failure_is_gated(monkeypatch, reason):
    """A failure the customer pays for is retried only while their organization has
    prepaid credit, and the refusal is the decision the drain records."""
    from ge_core.ports.meter import CeilingDecision, SpendRefused

    call, builder, _ = _replacement_harness(monkeypatch, UUID(int=1), reason)
    gate = AsyncMock(
        side_effect=SpendRefused(CeilingDecision(allowed=False, estimated_usd=0.0))
    )
    monkeypatch.setattr(retries, "admit_launch", gate)
    with pytest.raises(retries.RunGroupRefused):
        await call()
    gate.assert_awaited_once_with(ANY, user_id="alice", organization_id=UUID(int=1))
    builder.assert_not_called()


@pytest.mark.parametrize("allowed", [UUID(int=1), None])
async def test_automatic_retry_is_filed_under_the_organization_it_read(
    monkeypatch, allowed
):
    """A gated replacement gets the organization the gate read, not one the database
    resolves later, so a switch mid-request cannot move the bill."""
    call, builder, _ = _replacement_harness(monkeypatch, allowed)
    gate = AsyncMock(return_value=CHECKED)
    monkeypatch.setattr(retries, "admit_launch", gate)
    with pytest.raises(RuntimeError, match="captured"):
        await call()
    gate.assert_awaited_once_with(ANY, user_id="alice", organization_id=allowed)
    assert builder.call_args.kwargs["organization_id"] == CHECKED


@pytest.mark.parametrize(
    ("grading", "agent", "gated"),
    [("run_result_missing", None, False), ("rate_limit", "run_result_missing", True)],
)
async def test_a_regrade_retry_is_paid_as_its_failed_grading_says(
    monkeypatch, grading, agent, gated
):
    """A failed local regrade's retry clones its agent run, but who pays is read from
    the grading that failed, not from that agent run (Codex review)."""
    from ge_core.ports.meter import CeilingDecision, SpendRefused

    call, builder, _ = _replacement_harness(
        monkeypatch, UUID(int=1), grading, regrades=UUID(int=6)
    )
    run = SimpleNamespace(
        job_id=UUID(int=7),
        submitted_by="alice",
        environment="docker",
        harbor_job_config={},
        retry_of_trial_id=None,
        task_id=UUID(int=4),
        source_agent_job_id=None,
        gateway_route=None,
        credentials=[],
        failure_reason=agent,
        organization_id=UUID(int=10),
    )
    monkeypatch.setattr(retries, "_agent_run_source", AsyncMock(return_value=(run, 0)))
    refused = SpendRefused(CeilingDecision(allowed=False, estimated_usd=0.0))
    gate = AsyncMock(side_effect=refused)
    monkeypatch.setattr(retries, "admit_launch", gate)
    if gated:
        with pytest.raises(retries.RunGroupRefused):
            await call()
        gate.assert_awaited_once()
    else:
        with pytest.raises(RuntimeError, match="captured"):
            await call()
        gate.assert_not_awaited()
        assert builder.call_args.args[0] is run
        assert builder.call_args.kwargs["organization_id"] == ADMITTED


@pytest.mark.parametrize(
    "reason", ["capacity_unavailable", "startup_timeout", "run_result_missing"]
)
async def test_automatic_retry_of_a_platform_paid_failure_is_not_gated(
    monkeypatch, reason
):
    """Recovery from the platform's own failure never reads the balance."""
    call, builder, entitlement = _replacement_harness(monkeypatch, UUID(int=1), reason)
    gate = AsyncMock()
    monkeypatch.setattr(retries, "admit_launch", gate)
    with pytest.raises(RuntimeError, match="captured"):
        await call()
    gate.assert_not_awaited()
    # Recovery stays under the organization the failed attempt was admitted under.
    assert builder.call_args.kwargs["organization_id"] == ADMITTED
    entitlement.assert_not_awaited()


@pytest.mark.parametrize("kind", ["group", "comparison", "campaign"])
@pytest.mark.parametrize(
    "submitter, expected", [("alice", UUID(int=1)), ("alice", None), ("bob", None)]
)
async def test_rerun_passes_only_owners_organization(
    monkeypatch, kind, submitter, expected
):
    """Each rerun form forwards only the source submitter's organization."""
    router = rerun_router
    source = SimpleNamespace(submitted_by="alice", organization_id=UUID(int=1))
    session = MagicMock()
    session.get = AsyncMock(return_value=source)
    session.scalar = AsyncMock(return_value=expected)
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


@pytest.mark.parametrize("replayed", [True, False])
async def test_rerun_replay_or_refusal_skips_entitlement_query(monkeypatch, replayed):
    """Only an authorized, new rerun needs a billing entitlement lookup."""
    session = MagicMock()
    session.get = AsyncMock(
        return_value=SimpleNamespace(submitted_by="alice", organization_id=UUID(int=1))
    )
    session.scalar = AsyncMock()
    group = SimpleNamespace(group_id=UUID(int=2))
    request = AsyncMock(return_value=rerun_router.RerunReplay(group.group_id))
    if not replayed:
        request.side_effect = ValueError("refused")
    monkeypatch.setattr(rerun_router, "rerun_request", request)
    monkeypatch.setattr(rerun_router, "read_run_group", AsyncMock(return_value=group))
    body = SimpleNamespace(idempotency_key="key", scope="all", newer_task_id=None)
    args = (
        UUID(int=3),
        SimpleNamespace(user_id="alice"),
        session,
        object(),
        object(),
        object(),
        object(),
        body,
        object(),
        object(),
    )
    if replayed:
        assert await rerun_router.rerun_run_group(*args) is group
    else:
        with pytest.raises(ValueError, match="refused"):
            await rerun_router.rerun_run_group(*args)
    session.scalar.assert_not_awaited()


async def test_group_fanout_passes_organization_to_group_and_child(monkeypatch):
    """The group and every child row receive the same internal organization."""
    router = group_router
    launch = MagicMock(team_lineup=None)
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
    # The group read the balance once, so no child reads it again.
    assert [call.kwargs["balance_checked"] for call in submit.await_args_list] == [
        True,
        True,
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
    monkeypatch.setattr(
        group_service, "execution_snapshot", lambda _job, *, team, package: snapshot
    )
    monkeypatch.setattr(
        group_service, "_group_comparison_fingerprint", lambda *_: MagicMock()
    )
    monkeypatch.setattr(group_service, "RunGroup", constructor)
    monkeypatch.setattr(visibility, "private_job", lambda _job: False)
    run = RunGroupLaunchRequest(
        agents=["claude-code"],
        sandbox=SandboxSelection(provider="docker"),
        automatic_retry=RunGroupAutomaticRetryPolicy(spend_ceiling_usd=1),
    )
    body = MagicMock(dataset_id=None, custom_benchmark_id=None, run=run)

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


@pytest.mark.parametrize("balance_checked", [False, True])
async def test_submitted_child_job_writes_organization(monkeypatch, balance_checked):
    """A group's child job stores its organization on the job row itself, and a job
    reads that organization's prepaid balance unless its group already did."""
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
    gate = AsyncMock(return_value=CHECKED)
    monkeypatch.setattr(jobs, "admit_launch", gate)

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
            balance_checked=balance_checked,
        )

    # A job that read the balance itself is filed under the organization it read.
    filed = UUID(int=1) if balance_checked else CHECKED
    assert constructor.call_args.kwargs["organization_id"] == filed
    if balance_checked:
        gate.assert_not_awaited()
    else:
        gate.assert_awaited_once_with(
            session, user_id="alice", organization_id=UUID(int=1)
        )


async def test_quality_check_copies_oracle_organization(monkeypatch):
    """The check is accepted work behind the oracle, so it is filed under the oracle's
    organization, even if its owner has switched since."""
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
    session.scalar.assert_awaited_once()


@pytest.mark.parametrize("allowed", [UUID(int=1), None])
async def test_individual_agent_retry_writes_source_organization(monkeypatch, allowed):
    """A standalone retry uses the source payer only while it is authorized."""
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
    session.scalar = AsyncMock(side_effect=[False, source, None, object(), allowed])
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
    gate = AsyncMock(return_value=CHECKED)
    monkeypatch.setattr(jobs, "admit_launch", gate)

    await jobs.retry_agent_job(
        session,
        source.job_id,
        meter=MagicMock(),
        principal=SimpleNamespace(user_id="alice"),
        may_spend_owner_keys=False,
    )

    # The replacement is filed under the organization the gate read.
    assert constructor.call_args.kwargs["organization_id"] == CHECKED
    gate.assert_awaited_once_with(session, user_id="alice", organization_id=allowed)


@pytest.mark.parametrize("checked_by", ["itself", "fan-out", "fan-out read"])
@pytest.mark.parametrize(
    "submitter, expected", [("alice", UUID(int=1)), ("alice", None), ("bob", None)]
)
async def test_individual_regrade_uses_its_submitters_organization(
    monkeypatch, submitter, expected, checked_by
):
    """A different user's added grade cannot inherit the graded job's organization;
    the grade is filed under the organization its own or its fan-out's gate read."""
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
    source.harbor_job_config = {
        "start_sh": {"args": []},
        "agents": [{"name": "team-harness"}],
        "n_attempts": 1,
    }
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
    session.scalar = AsyncMock(side_effect=[trial, expected])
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
    monkeypatch.setattr(jobs, "read_task_requires_judge", AsyncMock(return_value=False))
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
    gate = AsyncMock(return_value=CHECKED)
    monkeypatch.setattr(jobs, "admit_launch", gate)
    given = {
        "itself": {},
        "fan-out": {"balance_checked": True},
        "fan-out read": {"checked_organizations": {expected: CHECKED}},
    }[checked_by]

    await jobs.retry_grading_job(
        session,
        trial.trial_id,
        meter=MagicMock(),
        principal=SimpleNamespace(user_id=submitter),
        storage=MagicMock(),
        env={"REWARDKIT_JUDGE": "judge"},
        # The trials route passes it, and a start.sh run's regrade needs it.
        admit_version=AsyncMock(return_value=({}, {})),
        may_spend_owner_keys=False,
        purpose=jobs.ADDITIONAL_GRADING,
        **given,
    )

    # A regrade grades the recorded trial, so it never starts the launcher again.
    config = constructor.call_args.kwargs["harbor_job_config"]
    assert "start_sh" not in config
    # Nor is it a team run of ours, which refuses a gateway judge.
    assert not runs_team(config)
    filed = expected if checked_by == "fan-out" else CHECKED
    assert constructor.call_args.kwargs["organization_id"] == filed
    if checked_by == "itself":
        gate.assert_awaited_once_with(
            session, user_id=submitter, organization_id=expected
        )
    else:
        gate.assert_not_awaited()
