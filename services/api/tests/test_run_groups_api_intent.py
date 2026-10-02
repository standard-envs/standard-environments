"""Public run-group submission and read contracts (Ticket 154)."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import httpx
import pytest
import sqlalchemy as sa
from run_groups_api_support import (
    USER,
    _aws_resolver,
    _benchmark,
    _children,
    _comparison,
    _group_count,
    _lanes,
    _oauth_credential,
    _ready_local_docker,  # noqa: F401 - autouse
    _request,
    _request_with_retry,
    _stub_lane_reasons,
    _versioned_codex_launch,
)
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.db.tables import (
    EnvironmentImage,
    Job,
    JobCredential,
    JobSubmission,
    RunGroup,
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptExecution,
    RunGroupAttemptInitialJob,
    RunGroupAttemptRetryRequest,
    RunGroupAttemptSlot,
    RunGroupJob,
    RunGroupOperatorRetryRequest,
    RunGroupTarget,
    Trial,
    TrialReward,
    User,
    UserCredential,
)
from ge_api.deps import get_session
from ge_api.schemas import RunGroupComparisonSubmitRequest, RunGroupSubmitRequest
from ge_api.services import run_groups as run_groups_service
from ge_api.services.jobs import JobSubmissionRefused
from ge_api.services.run_group_retries import (
    AutomaticRetryBatchResult,
    schedule_automatic_run_group_retries,
)
from ge_api.services.run_groups import (
    RunGroupRefused,
)
from ge_api.testing import allow_only_lanes, as_user, view_of
from ge_core.aws_batch.models import AwsBatchSettings
from ge_core.config import Settings
from ge_core.models.catalog import ImageDigestSource, ImageOrigin
from ge_core.models.credential import (
    CredentialKind,
    CredentialProvider,
    CredentialRole,
)
from ge_core.models.market import CredentialSource
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus


def test_canonical_intent_folds_exact_target_aliases_and_coerced_values() -> None:
    """Devin / Codex (PR 387 r3): the sole exact target names the harness for the
    effort alias fold, and option values hash by declared kind, not JSON spelling."""

    dataset_id = str(uuid4())

    def request(run: dict) -> RunGroupSubmitRequest:
        return RunGroupSubmitRequest.model_validate(
            {
                "dataset_id": dataset_id,
                "selection": {"mode": "all"},
                "idempotency_key": "canonical",
                "run": {"sandbox": {"provider": "docker"}, **run},
            }
        )

    target = [{"harness": "codex", "provider_model_id": "openai/gpt-5.4"}]
    alias = request({"targets": target, "model_effort": "high"})
    generic = request(
        {"targets": target, "agent_options": {"reasoning_effort": "high"}}
    )
    assert run_groups_service.request_intent_digest(
        alias
    ) == run_groups_service.request_intent_digest(generic)

    typed = request({"agents": ["claude-code"], "agent_options": {"max_turns": 12}})
    spelled = request({"agents": ["claude-code"], "agent_options": {"max_turns": "12"}})
    assert run_groups_service.request_intent_digest(
        typed
    ) == run_groups_service.request_intent_digest(spelled)
    assert run_groups_service._legacy_default_retry_digest(
        typed
    ) == run_groups_service._legacy_default_retry_digest(spelled)
    # Codex (PR 387 r4): the digest is a stable JSON rule, never option discovery.
    flagged = request(
        {"agents": ["claude-code"], "agent_options": {"stream": "false", "note": "12"}}
    )
    assert run_groups_service._canonical_run_intent(flagged)["run"][
        "agent_options"
    ] == {"stream": False, "note": 12}
    import ge_api.services.run_groups as module

    assert not hasattr(module, "admit_launch_options")
    # CodeRabbit / Codex (PR 387 r5): malformed signs never raise, padded
    # booleans stay strings, exactly as admission would treat them.
    odd = request(
        {"agents": ["claude-code"], "agent_options": {"a": "--5", "b": " false "}}
    )
    assert run_groups_service._canonical_run_intent(odd)["run"]["agent_options"] == {
        "a": "--5",
        "b": " false ",
    }


async def test_group_freezes_resolved_credential_target_and_sandbox(
    client, session, users, monkeypatch, fake_catalogs
) -> None:
    fake_catalogs(codex=["gpt-5.4-mini"])
    dataset_id, tasks = await _benchmark(session, count=1)
    credential = await client.post(
        "/settings/credentials",
        json={
            "provider": "openai",
            "kind": "api_key",
            "label": "group auto selection",
            "secret": "sk-proj-" + "A7zQp9m" * 7,
        },
        headers=as_user(USER),
    )
    assert credential.status_code == 201, credential.text

    async def resolved_sandboxes(_selection, *, tasks, **_kwargs):
        return [
            (
                "gcpbatch",
                {
                    "project_id": "resolved-project",
                    "region": "us-east1",
                    "machine_type": "n2-standard-8",
                    "provisioning_model": "STANDARD",
                },
            )
            for _task in tasks
        ]

    _stub_lane_reasons(monkeypatch, "gcpbatch", [])
    monkeypatch.setattr(
        "ge_api.routers.run_groups.resolve_run_group_sandboxes",
        resolved_sandboxes,
    )
    response = await client.post(
        "/run-groups",
        json={
            "dataset_id": str(dataset_id),
            "selection": {
                "mode": "subset",
                "task_ids": [str(tasks[0].task_id)],
            },
            "idempotency_key": "resolved-plan",
            "run": {
                "agents": ["codex"],
                "models": ["openai/gpt-5.4-mini"],
                "sandbox": {
                    "provider": "gcpbatch",
                    "project_id": "requested-project",
                    "region": "us-central1",
                },
            },
        },
        headers=as_user(USER),
    )
    assert response.status_code == 202, response.text

    stored = await session.get(RunGroup, UUID(response.json()["group_id"]))
    assert stored is not None
    assert str(stored.agent_credential_id) == credential.json()["credential_id"]
    assert stored.environment == "gcpbatch"
    assert stored.sandbox_project_id == "resolved-project"
    assert stored.sandbox_region == "us-east1"
    assert stored.sandbox_machine_type == "n2-standard-8"
    assert stored.sandbox_provisioning_model == "STANDARD"
    target = await session.scalar(
        sa.select(RunGroupTarget).where(RunGroupTarget.group_id == stored.group_id)
    )
    assert target is not None
    assert (target.harness, target.model_name) == (
        "codex",
        "openai/gpt-5.4-mini",
    )


async def test_model_driven_group_without_model_is_rejected_and_rolled_back(
    api_app, isolated_engine
) -> None:
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add_all(
            [
                User(user_id=USER, role=Role.CONTRIBUTOR),
                User(user_id="dev-admin", role=Role.ADMIN),
            ]
        )
        await seed.commit()
        dataset_id, tasks = await _benchmark(seed, count=1)

    async def independent_session():
        async with factory() as db:
            try:
                yield db
                await db.commit()
            except Exception:
                await db.rollback()
                raise

    previous = api_app.dependency_overrides[get_session]
    api_app.dependency_overrides[get_session] = independent_session
    transport = httpx.ASGITransport(app=api_app)
    try:
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as independent_client:
            credential = await independent_client.post(
                "/settings/credentials",
                json={
                    "provider": "openai",
                    "kind": "api_key",
                    "label": "missing group model",
                    "secret": "sk-proj-" + "M8vQ2rL" * 7,
                },
                headers=as_user(USER),
            )
            assert credential.status_code == 201, credential.text
            response = await independent_client.post(
                "/run-groups",
                json={
                    "dataset_id": str(dataset_id),
                    "selection": {
                        "mode": "subset",
                        "task_ids": [str(tasks[0].task_id)],
                    },
                    "idempotency_key": "missing-model",
                    "run": {
                        "agents": ["codex"],
                        "sandbox": {"provider": "docker"},
                    },
                },
                headers=as_user(USER),
            )
    finally:
        api_app.dependency_overrides[get_session] = previous

    assert response.status_code == 409
    assert response.json()["detail"] == (
        "model-driven harness codex resolved without a model"
    )
    async with factory() as verify:
        assert (
            await verify.scalar(
                sa.select(sa.func.count())
                .select_from(RunGroup)
                .where(RunGroup.idempotency_key == "missing-model")
            )
            == 0
        )
        assert (
            await verify.scalar(
                sa.select(sa.func.count())
                .select_from(JobSubmission)
                .where(JobSubmission.submitted_by == USER)
            )
            == 0
        )


async def test_credentialless_group_targets_allow_missing_models(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    response = await client.post(
        "/run-groups",
        json={
            "dataset_id": str(dataset_id),
            "selection": {
                "mode": "subset",
                "task_ids": [str(tasks[0].task_id)],
            },
            "idempotency_key": "credentialless-targets",
            "run": {
                "agents": ["nop", "oracle"],
                "sandbox": {"provider": "docker"},
            },
        },
        headers=as_user(USER),
    )

    assert response.status_code == 202, response.text
    assert response.json()["target_count"] == 2


async def test_group_refuses_children_with_different_resolved_plans(
    api_app, isolated_engine, monkeypatch
) -> None:
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add_all(
            [
                User(user_id=USER, role=Role.CONTRIBUTOR),
                User(user_id="dev-admin", role=Role.ADMIN),
            ]
        )
        await seed.commit()
        dataset_id, tasks = await _benchmark(seed, count=2)
    calls = 0

    async def divergent_sandboxes(_selection, *, tasks, **_kwargs):
        nonlocal calls
        resolved = []
        for _task in tasks:
            calls += 1
            resolved.append(
                (
                    "gcpbatch",
                    {
                        "project_id": "project-a" if calls == 1 else "project-b",
                        "region": "us-east1",
                    },
                )
            )
        return resolved

    monkeypatch.setattr(
        "ge_api.routers.run_groups.resolve_run_group_sandboxes",
        divergent_sandboxes,
    )

    async def independent_session():
        async with factory() as db:
            try:
                yield db
                await db.commit()
            except Exception:
                await db.rollback()
                raise

    previous = api_app.dependency_overrides[get_session]
    api_app.dependency_overrides[get_session] = independent_session
    transport = httpx.ASGITransport(app=api_app)
    try:
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as independent_client:
            response = await independent_client.post(
                "/run-groups",
                json=_request(dataset_id, tasks, key="divergent-plan"),
                headers=as_user(USER),
            )
    finally:
        api_app.dependency_overrides[get_session] = previous

    assert response.status_code == 409
    assert response.json()["detail"] == (
        "child jobs resolved to different execution plans"
    )
    async with factory() as verify:
        assert (
            await verify.scalar(
                sa.select(sa.func.count())
                .select_from(RunGroup)
                .where(RunGroup.idempotency_key == "divergent-plan")
            )
            == 0
        )
        assert (
            await verify.scalar(
                sa.select(sa.func.count())
                .select_from(JobSubmission)
                .where(JobSubmission.submitted_by == USER)
            )
            == 0
        )


async def test_grouped_children_do_not_enter_the_ordinary_active_scope(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    first_group = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="parallel-group-one"),
        headers=as_user(USER),
    )
    second_group = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="parallel-group-two"),
        headers=as_user(USER),
    )
    assert first_group.status_code == 202, first_group.text
    assert second_group.status_code == 202, second_group.text
    first_child = first_group.json()["children"][0]["job_id"]
    second_child = second_group.json()["children"][0]["job_id"]
    assert first_child != second_child

    active = await client.get(
        "/jobs/active",
        params={"task_id": str(tasks[0].task_id)},
        headers=as_user(USER),
    )
    assert active.status_code == 404, active.text

    ordinary = await client.post(
        "/jobs",
        json={
            "task_id": str(tasks[0].task_id),
            "agents": ["nop"],
            "n_attempts": 4,
            "sandbox": {"provider": "docker"},
        },
        headers=as_user(USER),
    )
    assert ordinary.status_code == 202, ordinary.text
    ordinary_id = ordinary.json()["job_id"]
    assert ordinary_id not in {first_child, second_child}

    resolved = await client.get(
        "/jobs/active",
        params={"task_id": str(tasks[0].task_id)},
        headers=as_user(USER),
    )
    first_read = await client.get(
        f"/run-groups/{first_group.json()['group_id']}", headers=as_user(USER)
    )
    second_read = await client.get(
        f"/run-groups/{second_group.json()['group_id']}", headers=as_user(USER)
    )

    assert resolved.status_code == 200, resolved.text
    assert resolved.json()["job_id"] == ordinary_id
    assert first_read.json()["children"][0]["job_id"] == first_child
    assert second_read.json()["children"][0]["job_id"] == second_child


@pytest.mark.parametrize("invalid", [None, "revoked", "other-owner"])
async def test_automatic_retry_preserves_the_original_credential_or_refuses_once(
    client, session, users, invalid
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request(dataset_id, tasks, key="retry-reresolves-credential")
    run = request["run"]
    assert isinstance(run, dict)
    run["n_attempts"] = 1
    run["automatic_retry"] = {"max_retries": 1, "spend_ceiling_usd": "0"}
    response = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert response.status_code == 202, response.text
    source_id = UUID(response.json()["children"][0]["job_id"])
    source = await session.get(JobSubmission, source_id)
    assert source is not None
    stale = _oauth_credential(label="Main Sub (old)", revoked=invalid == "revoked")
    if invalid == "other-owner":
        stale.user_id = "dev-admin"
    fresh = _oauth_credential(label="Main Sub", default=True)
    session.add_all([stale, fresh])
    await session.flush()
    source.credentials.append(
        JobCredential(role=CredentialRole.JUDGE, credential_id=stale.credential_id)
    )
    source.status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    await session.commit()

    scheduled = await schedule_automatic_run_group_retries(
        session, now=datetime.now(UTC), limit=10
    )

    current = await session.scalar(sa.select(RunGroupAttemptCurrentExecution))
    assert current is not None
    if invalid:
        assert scheduled == AutomaticRetryBatchResult(1, 0, 0, 1)
        assert current.job_id == source_id
        execution = await session.scalar(sa.select(RunGroupAttemptExecution))
        assert execution.automatic_retry_decision == "replacement_refused"
        assert "original credential" in execution.automatic_retry_error
        assert (
            await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission))
            == 1
        )
        assert (
            await session.scalar(
                sa.select(sa.func.count()).select_from(RunGroupAttemptRetryRequest)
            )
            == 0
        )
        assert await schedule_automatic_run_group_retries(
            session, now=datetime.now(UTC), limit=10
        ) == AutomaticRetryBatchResult(0, 0, 0, 0)
        return
    assert scheduled.created == 1
    assert current.job_id != source_id
    replacement = await session.get(JobSubmission, current.job_id)
    assert replacement is not None
    assert [(row.role, row.credential_id) for row in replacement.credentials] == [
        (CredentialRole.JUDGE, stale.credential_id)
    ]


@pytest.mark.parametrize(
    "invalid", ["revoked", "expired", "unsupported", "other-owner"]
)
async def test_retry_binding_refuses_invalid_identity_without_oauth_funding_fallback(
    session, users, invalid
) -> None:
    from ge_api.services.credentials import (
        CredentialForbidden,
        CredentialUnusable,
        reresolve_for_retry,
    )

    original = _oauth_credential(label="Original OAuth")
    if invalid == "revoked":
        original.revoked_at = datetime.now(UTC)
    elif invalid == "expired":
        original.expires_at = datetime.now(UTC) - timedelta(minutes=1)
    elif invalid == "unsupported":
        original.provider = CredentialProvider.OPENROUTER
    else:
        original.user_id = "dev-admin"
    alternative = _oauth_credential(label="Saved API key", default=True)
    alternative.kind = CredentialKind.API_KEY
    session.add_all([original, alternative])
    await session.flush()
    with pytest.raises(
        CredentialForbidden if invalid == "other-owner" else CredentialUnusable
    ):
        await reresolve_for_retry(
            session,
            user_id=USER,
            bindings=[(CredentialRole.JUDGE, original.credential_id)],
        )


async def test_retry_binding_retains_all_roles_despite_a_new_default(
    session, users
) -> None:
    from ge_api.services.credentials import reresolve_for_retry

    agent = _oauth_credential(label="Agent")
    judge = _oauth_credential(label="Judge")
    new_default = _oauth_credential(label="New default", default=True)
    session.add_all([agent, judge, new_default])
    await session.flush()
    bindings = [
        (CredentialRole.AGENT, agent.credential_id),
        (CredentialRole.JUDGE, judge.credential_id),
    ]
    assert (
        await reresolve_for_retry(session, user_id=USER, bindings=bindings) == bindings
    )


async def test_a_retry_with_no_usable_replacement_credential_is_refused(
    session, users
) -> None:
    from ge_api.services.credentials import CredentialUnusable, reresolve_for_retry

    stale = _oauth_credential(label="Main Sub", revoked=True)
    session.add(stale)
    await session.flush()

    with pytest.raises(
        CredentialUnusable, match="retry requires the original credential"
    ):
        await reresolve_for_retry(
            session,
            user_id=USER,
            bindings=[(CredentialRole.JUDGE, stale.credential_id)],
        )


async def test_the_partition_holds_with_mixed_outcomes_on_both_axes(
    client, session, users
) -> None:
    """Review I12/C1: one scored trial, one failed attempt, one job that never
    produced a trial. The attempt axis counts trials; the task axis counts
    jobs; neither borrows from the other."""
    dataset_id, tasks = await _benchmark(session, count=3)
    request = _request(dataset_id, tasks, key="mixed-outcomes-group")
    run = request["run"]
    assert isinstance(run, dict)
    run["n_attempts"] = 1
    created = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert created.status_code == 202, created.text
    group_id = UUID(created.json()["group_id"])
    children = {
        UUID(c["task_id"]): UUID(c["job_id"]) for c in created.json()["children"]
    }
    started = datetime(2026, 9, 4, 5, 0, tzinfo=UTC)
    finished = datetime(2026, 9, 4, 5, 9, tzinfo=UTC)

    async def terminal(job_id: UUID, status: RunStatus, *, reason: str | None = None):
        job = await session.get(JobSubmission, job_id)
        assert job is not None
        job.status = status
        job.terminal_status = status
        job.finished_at = finished
        if reason is not None:
            job.failure_stage = "agent"
            job.failure_reason = reason
        session.add(
            Job(
                job_id=job_id,
                n_total_trials=1,
                n_completed_trials=1 if status is RunStatus.SUCCEEDED else 0,
                started_at=started,
                finished_at=finished,
                harbor_payload={},
            )
        )

    def trial(job_id: UUID, task, *, payload: dict) -> Trial:
        return Trial(
            trial_id=uuid4(),
            job_id=job_id,
            trial_name=f"trial-{job_id}",
            task_id=task.task_id,
            task_name=task.name,
            task_digest=task.digest,
            agent_name="goose",
            model_name="openrouter/x:free",
            model_provider="openai",
            submitted_by=USER,
            credential_source=CredentialSource.UNKNOWN,
            n_input_tokens=100,
            n_output_tokens=10,
            harbor_payload=payload,
        )

    scored_job, failed_attempt_job, capacity_job = (children[t.task_id] for t in tasks)
    await terminal(scored_job, RunStatus.SUCCEEDED)
    scored = trial(scored_job, tasks[0], payload={})
    session.add(scored)
    await terminal(failed_attempt_job, RunStatus.FAILED, reason="agent_no_model_calls")
    failed = trial(
        failed_attempt_job,
        tasks[1],
        payload={
            "_ge_attempt_outcome": "failed",
            "_ge_attempt_failure": {
                "phase": "agent",
                "code": "agent_no_model_calls",
                "message": None,
                "retryable": True,
            },
        },
    )
    session.add(failed)
    await terminal(capacity_job, RunStatus.FAILED, reason="capacity_unavailable")
    await session.flush()
    session.add_all(
        [
            TrialReward(
                trial_id=scored.trial_id, dimension="reward", value=1.0, status="scored"
            ),
            TrialReward(
                trial_id=failed.trial_id,
                dimension="reward",
                value=None,
                status="errored",
                error="agent_no_model_calls",
                kind="agent_failed",
            ),
        ]
    )
    await session.commit()

    detail = await client.get(f"/run-groups/{group_id}", headers=as_user(USER))
    assert detail.status_code == 200, detail.text
    body = detail.json()
    assert body["attempts"] == {
        "complete_count": 2,
        "scored_count": 1,
        "void_count": 0,
        "unscored_count": 0,
        "failed_count": 1,
        "no_answer_count": 0,
        "total_count": 3,
    }
    assert body["progress"]["succeeded_count"] == 1
    assert body["progress"]["failed_count"] == 2
    assert body["progress"]["terminal_count"] == 3


async def test_aws_run_group_targets_read_their_own_child_jobs(
    client, session, users, monkeypatch
):
    """430 controller review: red before -- one child job stood for every
    target, but an AWS group launches one target per child job."""
    dataset_id, tasks = await _benchmark(session, count=1)

    async def resolve(selection, *, tasks, **kwargs):
        return [
            (
                "awsbatch",
                {"resources": {"vcpus": 4, "memory_mib": 8192, "disk_gib": 100}},
            )
            for _ in tasks
        ]

    _stub_lane_reasons(monkeypatch, "awsbatch", [])
    monkeypatch.setattr(
        "ge_api.routers.run_groups.resolve_run_group_sandboxes", resolve
    )
    body = _request(dataset_id, tasks, key="aws-per-target-snapshot")
    body["run"].update(sandbox={"provider": "awsbatch"}, agents=["nop", "oracle"])
    response = await client.post("/run-groups", json=body, headers=as_user(USER))
    assert response.status_code == 202, response.text
    group_id = UUID(response.json()["group_id"])
    slot_jobs = await session.execute(
        sa.select(RunGroupAttemptSlot.target_ordinal, RunGroupAttemptInitialJob.job_id)
        .join(
            RunGroupAttemptInitialJob,
            RunGroupAttemptInitialJob.slot_id == RunGroupAttemptSlot.slot_id,
        )
        .where(RunGroupAttemptSlot.group_id == group_id)
    )
    by_ordinal: dict[int, list[UUID]] = {}
    for ordinal, job_id in slot_jobs.all():
        by_ordinal.setdefault(ordinal, []).append(job_id)
    for ordinal, source in (
        (0, CredentialSource.PLATFORM),
        (1, CredentialSource.BYO_API_KEY),
    ):
        for job_id in by_ordinal[ordinal]:
            job = await session.get(JobSubmission, job_id)
            assert job is not None
            job.credential_source = source
        await session.flush()
    await session.commit()

    detail = await client.get(f"/run-groups/{group_id}", headers=as_user(USER))

    targets = detail.json()["targets"]
    assert [(t["harness"], t["credential_source"]) for t in targets] == [
        ("nop", "platform"),
        ("oracle", "byo_api_key"),
    ]


async def test_aws_slots_get_distinct_physical_jobs(
    client, session, users, monkeypatch
):
    dataset_id, tasks = await _benchmark(session, count=2)

    async def resolve(selection, *, tasks, **kwargs):
        assert selection.provider == "awsbatch"
        return [
            (
                "awsbatch",
                {"resources": {"vcpus": 4, "memory_mib": 8192, "disk_gib": 100}},
            )
            for _ in tasks
        ]

    _stub_lane_reasons(monkeypatch, "awsbatch", [])
    monkeypatch.setattr(
        "ge_api.routers.run_groups.resolve_run_group_sandboxes", resolve
    )
    body = _request(dataset_id, tasks, key="aws-physical-slots")
    body["run"].update(
        sandbox={"provider": "awsbatch"}, agents=["nop", "oracle"], n_attempts=2
    )
    response = await client.post("/run-groups", json=body, headers=as_user(USER))
    assert response.status_code == 202, response.text
    group = response.json()
    assert group["planned_trial_count"] == 8
    assert len(group["children"]) == 2
    jobs = list(
        await session.scalars(
            sa.select(JobSubmission)
            .join(RunGroupJob)
            .where(RunGroupJob.group_id == UUID(group["group_id"]))
        )
    )
    assert len(jobs) == 8
    assert all(
        job.harbor_job_config["n_attempts"] == 1
        and len(job.harbor_job_config["agents"]) == 1
        for job in jobs
    )
    slots = list(
        await session.scalars(
            sa.select(RunGroupAttemptInitialJob).where(
                RunGroupAttemptInitialJob.group_id == UUID(group["group_id"])
            )
        )
    )
    assert len({slot.job_id for slot in slots}) == 8
    assert all(job.environment_kwargs["resources"]["vcpus"] == 4 for job in jobs)

    from types import SimpleNamespace

    from ge_core.config import Settings
    from ge_worker.service import JobService

    worker = object.__new__(JobService)
    worker._services = SimpleNamespace(settings=Settings())
    await worker._start_aws_admission(session, [jobs[0].job_id])
    stored_group = await session.get(RunGroup, UUID(group["group_id"]))
    first_deadline = stored_group.aws_admission_deadline
    assert first_deadline is not None
    await worker._start_aws_admission(session, [jobs[1].job_id])
    assert stored_group.aws_admission_deadline == first_deadline


@pytest.mark.parametrize(
    "phase,reason",
    [
        ("agent", "capacity_unavailable"),
        ("grader", "grader_capacity_unavailable"),
    ],
)
async def test_aws_waves_are_explicit_and_capacity_retries_follow_group_budget(
    client, session, users, monkeypatch, phase, reason
):
    from ge_api.services.run_group_retries import read_run_group_operator_retry_state
    from ge_worker.service import JobService
    from ge_worker.settings import WorkerSettings

    dataset_id, tasks = await _benchmark(session, count=1)

    async def resolve(selection, *, tasks, **kwargs):
        return [
            (
                "awsbatch",
                {
                    "resources": {
                        "vcpus": 4,
                        "memory_mib": 8192,
                        "disk_gib": 100,
                    }
                },
            )
            for _ in tasks
        ]

    _stub_lane_reasons(monkeypatch, "awsbatch", [])
    monkeypatch.setattr(
        "ge_api.routers.run_groups.resolve_run_group_sandboxes", resolve
    )
    request = _request(dataset_id, tasks, key="aws-waves")
    request["run"].update(
        sandbox={"provider": "awsbatch"},
        parallelism=2,
        n_attempts=4,
        automatic_retry={"max_retries": 0},
    )
    response = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert response.status_code == 202, response.text
    group_id = UUID(response.json()["group_id"])
    jobs = list(
        await session.scalars(
            sa.select(JobSubmission)
            .join(RunGroupJob)
            .where(RunGroupJob.group_id == group_id)
        )
    )
    from types import SimpleNamespace

    from ge_core.config import Settings

    service = object.__new__(JobService)
    service._settings = WorkerSettings(kinds=["harbor_run"])
    service._services = SimpleNamespace(settings=Settings())
    # Each job's workflow marks it waiting for capacity before admission.
    from ge_worker.testing import make_admissible

    for job in jobs:
        assert job.wait_reason == "runner_image"
        job.wait_reason = None  # the stubbed toolchain has completed PREPARE
    await session.flush()
    await make_admissible(session)
    first_wave = await service._aws_claimable_ids(session)
    assert len(first_wave) == 2
    for job in jobs:
        if job.job_id in first_wave:
            job.status = RunStatus.RUNNING
    await session.flush()
    assert await service._aws_claimable_ids(session) == []
    for job in jobs:
        if job.job_id == first_wave[0]:
            job.status = RunStatus.SUCCEEDED
    await session.flush()
    assert len(await service._aws_claimable_ids(session)) == 1
    for job in jobs:
        job.status = job.terminal_status = RunStatus.FAILED
        job.failure_stage = phase
        job.failure_reason = reason
        job.failure_retryable = True
    await session.flush()
    automatic = await schedule_automatic_run_group_retries(
        session,
        now=datetime.now(UTC),
        limit=100,
    )
    assert automatic == AutomaticRetryBatchResult(4, 0, 4, 0)
    state = await read_run_group_operator_retry_state(
        session,
        group_id,
        Principal(user_id=USER, role=Role.CONTRIBUTOR),
    )
    assert state.retryable_count == 4
    assert state.pending_count == 0


@pytest.mark.parametrize("automatic_budget", [0, 1])
@pytest.mark.parametrize("grader_regrade", [False, True])
async def test_http_retry_reports_credential_refusal_and_recovers_same_binding(
    client,
    api_app,
    session,
    users,
    automatic_budget,
    grader_regrade,
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request(dataset_id, tasks, key="credential-recovery")
    request["run"]["n_attempts"] = 1
    request["run"]["automatic_retry"] = {
        "max_retries": automatic_budget,
        "spend_ceiling_usd": "0",
    }
    created = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert created.status_code == 202, created.text
    group_id = UUID(created.json()["group_id"])
    source_id = UUID(created.json()["children"][0]["job_id"])
    source = await session.get(JobSubmission, source_id)
    private_label = "Private customer billing account: ACME-9147"
    original = _oauth_credential(label=private_label)
    original.expires_at = datetime.now(UTC) - timedelta(minutes=1)
    alternative = _oauth_credential(label="Different default", default=True)
    session.add_all([original, alternative])
    await session.flush()
    original_id = original.credential_id
    source.credentials.append(
        JobCredential(role=CredentialRole.JUDGE, credential_id=original_id)
    )
    source.status = RunStatus.FAILED
    source.failure_stage = "grader" if grader_regrade else "agent"
    source.failure_reason = (
        "capacity_unavailable" if grader_regrade else "runner_transport"
    )
    if grader_regrade:
        source.retained_output_ref = "cas:sha256:" + "a" * 64 + f":{source_id}"
        unused_agent = _oauth_credential(label="Unused revoked agent", revoked=True)
        session.add(unused_agent)
        await session.flush()
        source.credentials.append(
            JobCredential(
                role=CredentialRole.AGENT, credential_id=unused_agent.credential_id
            )
        )
    source.failure_retryable = True
    automatic = await schedule_automatic_run_group_retries(
        session, now=datetime.now(UTC), limit=10
    )
    assert automatic.created == 0
    assert automatic.refused == automatic_budget
    if automatic_budget:
        execution = await session.scalar(sa.select(RunGroupAttemptExecution))
        assert "judge credential is expired" in execution.automatic_retry_error
        assert private_label not in execution.automatic_retry_error
    assert await schedule_automatic_run_group_retries(
        session, now=datetime.now(UTC), limit=10
    ) == AutomaticRetryBatchResult(0, 0, 0, 0)

    async def transactional_request_session():
        async with session.begin_nested():
            yield session

    api_app.dependency_overrides[get_session] = transactional_request_session

    async def retained_state():
        return (
            frozenset(
                await session.execute(
                    sa.select(JobSubmission.job_id, JobSubmission.status)
                )
            ),
            frozenset(
                await session.execute(
                    sa.select(UserCredential.credential_id, UserCredential.expires_at)
                )
            ),
            frozenset(
                await session.execute(
                    sa.select(RunGroupAttemptCurrentExecution.__table__)
                )
            ),
            await session.scalar(
                sa.select(sa.func.count()).select_from(RunGroupOperatorRetryRequest)
            ),
        )

    baseline = await retained_state()
    for retrying_user in (USER, "dev-admin"):
        for infer_reasons in (False, True):
            async with session.begin_nested() as scenario:
                try:
                    state = await client.get(
                        f"/run-groups/{group_id}/retry-state",
                        headers=as_user(retrying_user),
                    )
                    assert state.status_code == 200, state.text
                    assert state.json()["retryable_count"] == 1
                    retry_request = {
                        "idempotency_key": "same-credential-recovery",
                        "reason_codes": [
                            "capacity_unavailable"
                            if grader_regrade
                            else "sandbox_startup_loss"
                        ],
                        "max_replacements": 1,
                        "spend_ceiling_usd": "0",
                    }
                    if infer_reasons:
                        retry_request.pop("reason_codes")
                    refused = await client.post(
                        f"/run-groups/{group_id}/retry",
                        json=retry_request,
                        headers=as_user(retrying_user),
                    )
                    assert refused.status_code == 409, refused.text
                    assert "judge credential is expired" in refused.json()["detail"]
                    assert private_label not in refused.text
                    assert refused.json()["detail"].startswith(
                        "credential_unavailable: "
                    )
                    assert (
                        "explicitly select a credential for a new run"
                        in refused.json()["detail"]
                    )
                    assert (
                        await session.scalar(
                            sa.select(sa.func.count()).select_from(JobSubmission)
                        )
                        == 1
                    )
                    assert (
                        await session.scalar(
                            sa.select(sa.func.count()).select_from(
                                RunGroupOperatorRetryRequest
                            )
                        )
                        == 0
                    )
                    await session.execute(
                        sa.update(UserCredential)
                        .where(UserCredential.credential_id == original_id)
                        .values(expires_at=None)
                    )
                    recovered = await client.post(
                        f"/run-groups/{group_id}/retry",
                        json=retry_request,
                        headers=as_user(retrying_user),
                    )
                    assert recovered.status_code == 202, recovered.text
                    assert recovered.json()["created_count"] == 1
                    replacement_id = UUID(recovered.json()["replacement_job_ids"][0])
                    bindings = (
                        await session.execute(
                            sa.select(
                                JobCredential.role, JobCredential.credential_id
                            ).where(JobCredential.job_id == replacement_id)
                        )
                    ).all()
                    assert bindings == [(CredentialRole.JUDGE, original_id)]
                    replacement = await session.get(JobSubmission, replacement_id)
                    if grader_regrade:
                        assert "agents" not in replacement.harbor_job_config
                        assert (
                            replacement.harbor_job_config["source_jobs"][0]["action"]
                            == "regrade"
                        )
                    else:
                        assert replacement.harbor_job_config["agents"]
                    replay = await client.post(
                        f"/run-groups/{group_id}/retry",
                        json=retry_request,
                        headers=as_user(retrying_user),
                    )
                    assert replay.status_code == 202, replay.text
                    assert replay.json()["replayed"] is True
                    assert replay.json()["replacement_job_ids"] == [str(replacement_id)]
                except AssertionError as exc:
                    exc.add_note(
                        f"retrying_user={retrying_user}, infer_reasons={infer_reasons}"
                    )
                    raise
                finally:
                    await scenario.rollback()
            assert await retained_state() == baseline, (retrying_user, infer_reasons)


async def test_partial_http_retry_retains_credential_diagnosis_for_skipped_source(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=2)
    request = _request(dataset_id, tasks, key="partial-credential-recovery")
    request["run"]["n_attempts"] = 1
    # 194: the default budget is 1 now; this test is about the operator path
    # after automatic exhaustion, so it opts out of automatic retries explicitly.
    request["run"]["automatic_retry"] = {"max_retries": 0, "spend_ceiling_usd": "0"}
    created = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert created.status_code == 202, created.text
    group_id = UUID(created.json()["group_id"])
    source_ids = [UUID(child["job_id"]) for child in created.json()["children"]]
    private_label = "Private customer billing account: ACME-9150"
    credential = _oauth_credential(label=private_label)
    credential.expires_at = datetime.now(UTC) - timedelta(minutes=1)
    session.add(credential)
    await session.flush()
    for index, source_id in enumerate(source_ids):
        source = await session.get(JobSubmission, source_id)
        source.status = RunStatus.FAILED
        source.failure_stage = "agent"
        source.failure_reason = "runner_transport"
        source.failure_retryable = True
        if index == 0:
            source.credentials.append(
                JobCredential(
                    role=CredentialRole.JUDGE, credential_id=credential.credential_id
                )
            )
    automatic = await schedule_automatic_run_group_retries(
        session, now=datetime.now(UTC), limit=10
    )
    assert automatic.exhausted == 2
    response = await client.post(
        f"/run-groups/{group_id}/retry",
        json={
            "idempotency_key": "partial-retry",
            "reason_codes": ["sandbox_startup_loss"],
            "max_replacements": 2,
            "spend_ceiling_usd": "0",
        },
        headers=as_user(USER),
    )
    assert response.status_code == 202, response.text
    assert response.json()["created_count"] == 1
    assert response.json()["skipped_count"] == 1
    assert response.json()["skipped_reasons"] == {"credential_unavailable": 1}
    assert private_label not in response.text
    execution = await session.scalar(
        sa.select(RunGroupAttemptExecution).where(
            RunGroupAttemptExecution.job_id == source_ids[0]
        )
    )
    assert execution.automatic_retry_decision == "replacement_refused"
    assert execution.automatic_retry_error.startswith("credential_unavailable: ")
    assert private_label not in execution.automatic_retry_error
    assert (
        "explicitly select a credential for a new run"
        in execution.automatic_retry_error
    )
    state = await client.get(
        f"/run-groups/{group_id}/retry-state", headers=as_user(USER)
    )
    assert state.status_code == 200, state.text
    assert state.json()["retryable_count"] == 1


async def test_automatic_retry_replaces_a_capacity_unavailable_agent_slot(
    client, session, users
) -> None:
    """182: capacity_unavailable is in the retry-policy registry, so a
    runner-reported retryable=True is honored (2026-09-05 launch 14e197cc:
    4/50 trials failed capacity_unavailable in the agent phase)."""
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request(dataset_id, tasks, key="capacity-unavailable-agent")
    run = request["run"]
    assert isinstance(run, dict)
    run["n_attempts"] = 1
    run["automatic_retry"] = {"max_retries": 2, "spend_ceiling_usd": "0"}
    response = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert response.status_code == 202, response.text
    source_id = UUID(response.json()["children"][0]["job_id"])
    source = await session.get(JobSubmission, source_id)
    assert source is not None
    source.status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "capacity_unavailable"
    source.failure_retryable = True

    result = await schedule_automatic_run_group_retries(
        session, now=datetime.now(UTC), limit=10
    )

    assert (result.evaluated, result.created, result.exhausted) == (1, 1, 0)
    current = await session.scalar(sa.select(RunGroupAttemptCurrentExecution))
    assert current is not None
    assert current.job_id != source_id
    replacement = await session.get(JobSubmission, current.job_id)
    assert replacement is not None
    assert replacement.status is RunStatus.PENDING
    assert replacement.source_agent_job_id is None
    assert "agents" in replacement.harbor_job_config


async def test_automatic_retry_regrades_a_grader_stage_capacity_failure(
    client, session, users
) -> None:
    """182 scope item 2: a grader-stage capacity failure regrades the
    retained agent output instead of re-running the agent (launch 14e197cc)."""
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request(dataset_id, tasks, key="capacity-unavailable-grader")
    run = request["run"]
    assert isinstance(run, dict)
    run["n_attempts"] = 1
    run["automatic_retry"] = {"max_retries": 2, "spend_ceiling_usd": "0"}
    response = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert response.status_code == 202, response.text
    source_id = UUID(response.json()["children"][0]["job_id"])
    source = await session.get(JobSubmission, source_id)
    assert source is not None
    assert "agents" in source.harbor_job_config
    source.status = RunStatus.FAILED
    source.failure_stage = "grader"
    source.failure_reason = "capacity_unavailable"
    source.failure_retryable = True
    source.retained_output_ref = "cas:" + "a" * 64

    result = await schedule_automatic_run_group_retries(
        session, now=datetime.now(UTC), limit=10
    )

    assert (result.evaluated, result.created, result.exhausted) == (1, 1, 0)
    current = await session.scalar(sa.select(RunGroupAttemptCurrentExecution))
    assert current is not None
    assert current.job_id != source_id
    replacement = await session.get(JobSubmission, current.job_id)
    assert replacement is not None
    assert replacement.status is RunStatus.PENDING
    assert replacement.source_agent_job_id == source_id
    assert "agents" not in replacement.harbor_job_config
    assert replacement.harbor_job_config["source_jobs"] == [
        {"action": "regrade", "type": "cas", "path": source.retained_output_ref}
    ]


async def test_two_consecutive_grader_stage_capacity_failures_both_regrade(
    client, session, users
) -> None:
    """The grading replacement omits `agents`/`n_attempts`; a second grader
    failure must still classify as a regrade with a spend denominator (PR 244)."""
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request(dataset_id, tasks, key="capacity-unavailable-grader-twice")
    run = request["run"]
    assert isinstance(run, dict)
    run["n_attempts"] = 1
    run["automatic_retry"] = {"max_retries": 3, "spend_ceiling_usd": "0"}
    response = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert response.status_code == 202, response.text
    source_id = UUID(response.json()["children"][0]["job_id"])
    source = await session.get(JobSubmission, source_id)
    assert source is not None
    retained = "cas:sha256:" + "a" * 64 + f":{source_id}"
    source.status = RunStatus.FAILED
    source.failure_stage = "grader"
    source.failure_reason = "capacity_unavailable"
    source.failure_retryable = True
    source.retained_output_ref = retained
    first = await schedule_automatic_run_group_retries(
        session, now=datetime.now(UTC), limit=10
    )
    assert (first.evaluated, first.created) == (1, 1)
    current = await session.scalar(sa.select(RunGroupAttemptCurrentExecution))
    assert current is not None
    replacement = await session.get(JobSubmission, current.job_id)
    assert replacement is not None
    assert replacement.retained_output_ref == retained
    replacement.status = RunStatus.FAILED
    replacement.failure_stage = "grader"
    replacement.failure_reason = "capacity_unavailable"
    replacement.failure_retryable = True

    second = await schedule_automatic_run_group_retries(
        session, now=datetime.now(UTC), limit=10
    )

    assert (second.evaluated, second.created, second.exhausted) == (1, 1, 0)
    current = await session.scalar(sa.select(RunGroupAttemptCurrentExecution))
    assert current is not None and current.job_id != replacement.job_id
    third = await session.get(JobSubmission, current.job_id)
    assert third is not None
    assert third.source_agent_job_id == source_id
    assert "agents" not in third.harbor_job_config
    assert third.harbor_job_config["source_jobs"] == [
        {"action": "regrade", "type": "cas", "path": retained}
    ]


async def test_automatic_retry_falls_back_to_full_rerun_for_a_multi_slot_source(
    client, session, users
) -> None:
    """182 finding #3: a multi-slot source must not regrade the full
    retained output per failed slot -- it falls back to a full rerun
    instead (Macroscope PR 244 review)."""
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request(dataset_id, tasks, key="capacity-unavailable-multi-slot")
    run = request["run"]
    assert isinstance(run, dict)
    # Leave n_attempts at its default of 4: one source job backs 4 slots.
    run["automatic_retry"] = {"max_retries": 2, "spend_ceiling_usd": "0"}
    response = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert response.status_code == 202, response.text
    source_id = UUID(response.json()["children"][0]["job_id"])
    source = await session.get(JobSubmission, source_id)
    assert source is not None
    assert source.harbor_job_config.get("n_attempts") == 4
    source.status = RunStatus.FAILED
    source.failure_stage = "grader"
    source.failure_reason = "capacity_unavailable"
    source.failure_retryable = True
    source.retained_output_ref = "cas:" + "a" * 64

    result = await schedule_automatic_run_group_retries(
        session, now=datetime.now(UTC), limit=10
    )

    assert (result.evaluated, result.created, result.exhausted) == (4, 4, 0)
    executions = (
        await session.scalars(
            sa.select(RunGroupAttemptCurrentExecution).order_by(
                RunGroupAttemptCurrentExecution.slot_id
            )
        )
    ).all()
    assert len(executions) == 4
    for current in executions:
        assert current.job_id != source_id
        replacement = await session.get(JobSubmission, current.job_id)
        assert replacement is not None
        assert replacement.status is RunStatus.PENDING
        # The full-rerun fallback, not a grading-only regrade.
        assert "agents" in replacement.harbor_job_config
        assert replacement.harbor_job_config["n_attempts"] == 1


async def test_grader_regrade_ignores_a_revoked_agent_credential(
    client, session, users
) -> None:
    """182 finding #4 (Macroscope PR 244 review): the agent never runs on a
    grader-only regrade, so a revoked/expired AGENT-role credential must not
    block re-resolution -- only the JUDGE binding needs to be usable."""
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request(dataset_id, tasks, key="capacity-unavailable-agent-revoked")
    run = request["run"]
    assert isinstance(run, dict)
    run["n_attempts"] = 1
    run["automatic_retry"] = {"max_retries": 2, "spend_ceiling_usd": "0"}
    response = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert response.status_code == 202, response.text
    source_id = UUID(response.json()["children"][0]["job_id"])
    source = await session.get(JobSubmission, source_id)
    assert source is not None
    # Revoked, and no other anthropic/oauth_subscription credential to
    # fall back to -- unresolvable unless filtered out before the regrade.
    stale_agent = UserCredential(
        user_id=USER,
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label="Agent Sub (revoked)",
        secret_ref=f"test:{uuid4().hex}",
        fingerprint=uuid4().hex,
        hint="claude",
        revoked_at=datetime.now(UTC),
        is_default=False,
    )
    judge = _oauth_credential(label="Judge Sub", default=True)
    session.add_all([stale_agent, judge])
    await session.flush()
    source.credentials.append(
        JobCredential(
            role=CredentialRole.AGENT, credential_id=stale_agent.credential_id
        )
    )
    source.credentials.append(
        JobCredential(role=CredentialRole.JUDGE, credential_id=judge.credential_id)
    )
    source.status = RunStatus.FAILED
    source.failure_stage = "grader"
    source.failure_reason = "capacity_unavailable"
    source.failure_retryable = True
    source.retained_output_ref = "cas:" + "a" * 64
    await session.commit()

    result = await schedule_automatic_run_group_retries(
        session, now=datetime.now(UTC), limit=10
    )

    assert (result.evaluated, result.created, result.exhausted) == (1, 1, 0)
    current = await session.scalar(sa.select(RunGroupAttemptCurrentExecution))
    assert current is not None
    replacement = await session.get(JobSubmission, current.job_id)
    assert replacement is not None
    assert replacement.status is RunStatus.PENDING
    assert "agents" not in replacement.harbor_job_config
    assert [(row.role, row.credential_id) for row in replacement.credentials] == [
        (CredentialRole.JUDGE, judge.credential_id)
    ]


async def test_automatic_retry_exhausts_a_capacity_unavailable_slot_at_zero_retries(
    client, session, users
) -> None:
    """182: exhaustion applies to capacity_unavailable the same as every
    other registered reason."""
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request(dataset_id, tasks, key="capacity-unavailable-exhausted")
    run = request["run"]
    assert isinstance(run, dict)
    run["n_attempts"] = 1
    run["automatic_retry"] = {"max_retries": 0, "spend_ceiling_usd": "0"}
    response = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert response.status_code == 202, response.text
    source_id = UUID(response.json()["children"][0]["job_id"])
    source = await session.get(JobSubmission, source_id)
    assert source is not None
    source.status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "capacity_unavailable"
    source.failure_retryable = True

    result = await schedule_automatic_run_group_retries(
        session, now=datetime.now(UTC), limit=10
    )

    assert (result.evaluated, result.created, result.exhausted) == (1, 0, 1)
    execution = await session.scalar(
        sa.select(RunGroupAttemptExecution).where(
            RunGroupAttemptExecution.job_id == source_id
        )
    )
    assert execution is not None
    assert execution.automatic_retry_decision == "retry_count_exhausted"


async def test_operator_retry_without_reason_codes_retries_every_registered_failure(
    client, session, users
) -> None:
    """182 scope item 3: omitting reason_codes is "retry retryable
    failures" -- every registry-retryable reason present is selected in
    one click, retroactively covering tonight's 14e197cc failures."""
    dataset_id, tasks = await _benchmark(session, count=2)
    created = await client.post(
        "/run-groups",
        # 194: max_retries=0 is an explicit choice here (the exhausted
        # precondition this test needs), not the platform default anymore.
        json=_request_with_retry(
            dataset_id,
            tasks,
            key="operator-retry-one-click",
            max_retries=0,
            spend_ceiling="0",
        ),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    source_ids = [UUID(child["job_id"]) for child in created.json()["children"]]
    for source_id, reason in zip(
        source_ids, ["capacity_unavailable", "rate_limit"], strict=True
    ):
        source = await session.get(JobSubmission, source_id)
        assert source is not None
        source.status = RunStatus.FAILED
        source.terminal_status = RunStatus.FAILED
        source.failure_stage = "agent"
        source.failure_reason = reason
        source.failure_retryable = True
    automatic = await schedule_automatic_run_group_retries(
        session, now=datetime.now(UTC), limit=10
    )
    # The default n_attempts=4 request means each task's one source job
    # backs 4 attempt slots, all evaluated together.
    assert automatic == AutomaticRetryBatchResult(8, 0, 8, 0)

    response = await client.post(
        f"/run-groups/{created.json()['group_id']}/retry",
        json={
            "idempotency_key": "operator-retry-one-click",
            "max_replacements": 8,
            "spend_ceiling_usd": "1.00",
        },
        headers=as_user(USER),
    )

    assert response.status_code == 202, response.text
    assert response.json()["affected_count"] == 8
    assert response.json()["created_count"] == 8

    # 182 finding #5: nothing is retryable now, but a replay of the same
    # key must still return the original result (Macroscope PR 244).
    replay = await client.post(
        f"/run-groups/{created.json()['group_id']}/retry",
        json={
            "idempotency_key": "operator-retry-one-click",
            "max_replacements": 8,
            "spend_ceiling_usd": "1.00",
        },
        headers=as_user(USER),
    )

    assert replay.status_code == 202, replay.text
    assert replay.json()["affected_count"] == 8
    assert replay.json()["created_count"] == 8
    assert (
        replay.json()["replacement_job_ids"] == response.json()["replacement_job_ids"]
    )


async def test_operator_retry_without_reason_codes_refuses_when_nothing_is_retryable(
    client, session, users
) -> None:
    """182/445: the one-click default refuses cleanly rather than silently doing
    nothing; since 445 "nothing" means no failed run at all, not a model failure."""
    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="operator-retry-one-click-empty"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text

    response = await client.post(
        f"/run-groups/{created.json()['group_id']}/retry",
        json={
            "idempotency_key": "operator-retry-one-click-empty",
            "max_replacements": 4,
            "spend_ceiling_usd": "1.00",
        },
        headers=as_user(USER),
    )

    assert response.status_code == 409, response.text


async def test_aws_physical_slots_are_capped_by_the_lane_ceiling(
    client, session, users, monkeypatch, api_app
):
    """Codex security review PR 248: NULL parallelism made a 480-task group with
    n_attempts=8 create 3,840 hosts; the ceiling is GE_AWSBATCH__MAX_GROUP_SLOTS."""
    _stub_lane_reasons(monkeypatch, "awsbatch", [])
    monkeypatch.setattr(
        "ge_api.routers.run_groups.resolve_run_group_sandboxes", _aws_resolver
    )
    dataset_id, tasks = await _benchmark(session, count=2)
    original_services = api_app.state.services
    api_app.state.services = replace(
        original_services,
        settings=original_services.settings.model_copy(
            update={"awsbatch": AwsBatchSettings(max_group_slots=4)}
        ),
    )
    try:
        body = _request(dataset_id, tasks, key="aws-slot-ceiling")
        body["run"].update(
            sandbox={"provider": "awsbatch"}, agents=["nop", "oracle"], n_attempts=2
        )
        refused = await client.post("/run-groups", json=body, headers=as_user(USER))
        body["run"].update(n_attempts=1)
        body["idempotency_key"] = "aws-slot-ceiling-fits"
        accepted = await client.post("/run-groups", json=body, headers=as_user(USER))
    finally:
        api_app.state.services = original_services
    assert refused.status_code == 409, refused.text
    assert "8 physical executions" in refused.json()["detail"]
    assert "max_group_slots" in refused.json()["detail"]
    assert accepted.status_code == 202, accepted.text
    count = await session.scalar(
        sa.select(sa.func.count())
        .select_from(JobSubmission)
        .join(RunGroupJob)
        .where(RunGroupJob.group_id == UUID(accepted.json()["group_id"]))
    )
    assert count == 4


async def test_aws_ceiling_refuses_before_resolving_sandboxes_or_expanding_the_matrix(
    client, session, users, monkeypatch, api_app
):
    """229d: an oversized request must be refused before the target matrix is
    built or sandboxes are resolved, not merely before jobs are created."""

    async def _resolver_must_not_be_called(*args, **kwargs):
        raise AssertionError(
            "resolve_run_group_sandboxes ran for a request the ceiling refuses"
        )

    monkeypatch.setattr(
        "ge_api.routers.run_groups.resolve_run_group_sandboxes",
        _resolver_must_not_be_called,
    )
    dataset_id, tasks = await _benchmark(session, count=2)
    original_services = api_app.state.services
    api_app.state.services = replace(
        original_services,
        settings=original_services.settings.model_copy(
            update={"awsbatch": AwsBatchSettings(max_group_slots=4)}
        ),
    )
    try:
        body = _request(dataset_id, tasks, key="aws-ceiling-before-expansion")
        body["run"].update(
            sandbox={"provider": "awsbatch"}, agents=["nop", "oracle"], n_attempts=2
        )
        refused = await client.post("/run-groups", json=body, headers=as_user(USER))
    finally:
        api_app.state.services = original_services
    assert refused.status_code == 409, refused.text
    assert "8 physical executions" in refused.json()["detail"]


async def test_aws_explicit_estimate_is_prorated_across_physical_slots(
    client, session, users, monkeypatch
):
    """Codex PR 248: the per-task estimate was copied to every slot, multiplying
    the reserved spend by the fan-out."""
    _stub_lane_reasons(monkeypatch, "awsbatch", [])
    monkeypatch.setattr(
        "ge_api.routers.run_groups.resolve_run_group_sandboxes", _aws_resolver
    )
    dataset_id, tasks = await _benchmark(session, count=2)
    body = _request(dataset_id, tasks, key="aws-prorated-estimate")
    body["run"].update(
        sandbox={"provider": "awsbatch"},
        agents=["nop", "oracle"],
        n_attempts=2,
        estimated_usd=8.0,
    )
    response = await client.post("/run-groups", json=body, headers=as_user(USER))
    assert response.status_code == 202, response.text
    estimates = list(
        await session.scalars(
            sa.select(JobSubmission.estimated_usd)
            .join(RunGroupJob)
            .where(RunGroupJob.group_id == UUID(response.json()["group_id"]))
        )
    )
    assert len(estimates) == 8
    assert all(estimate == pytest.approx(2.0) for estimate in estimates)


@pytest.mark.parametrize("phase,stage", [("agent", "agent"), ("verifier", "grader")])
def test_source_builder_setup_failure_enters_bounded_group_retry(phase, stage):
    from ge_api.services.run_group_retries import _retained_retry_classification
    from ge_core.harbor.attempt_outcome import (
        classify_agent_record,
        classify_verifier_phase,
    )
    from ge_core.retry_policy import RetryDisposition, SystemErrorKind

    role = "environment" if phase == "agent" else "tests"
    record = {
        "exception_info": {
            "exception_type": "TaskImageBuildSetupError",
            "exception_message": f"{role}: setup failed",
        }
    }
    failure = (
        classify_agent_record(record)
        if phase == "agent"
        else classify_verifier_phase(record, None)
    )
    classification = _retained_retry_classification(
        JobSubmission(
            failure_reason=failure.code,
            failure_stage=stage,
            failure_retryable=failure.retryable,
        )
    )
    assert classification.disposition is RetryDisposition.RETRY_ELIGIBLE
    assert classification.reason is SystemErrorKind.SANDBOX_STARTUP_LOSS


@pytest.mark.parametrize(
    "lineage", ["verified", "historical", "mismatched", "unlinked"]
)
async def test_automatic_grader_retry_launch_keeps_no_key_copy_for_any_lineage(
    client, session, users, tmp_path, lineage
) -> None:
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.db.tables import JobLogRedactionContext
    from ge_api.services.job_log_redaction import (
        load_job_log_redaction_materials,
        record_job_log_redaction_context,
    )
    from ge_core.adapters.factory import build_services
    from ge_core.models.credential import CredentialMaterial
    from ge_core.ports.runner import JobSpec
    from ge_worker.service import JobService
    from ge_worker.settings import WorkerSettings

    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request(dataset_id, tasks, key="grader-log-lineage")
    request["run"]["n_attempts"] = 1
    request["run"]["automatic_retry"] = {"max_retries": 2, "spend_ceiling_usd": "0"}
    response = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert response.status_code == 202, response.text
    source = await session.get(
        JobSubmission, UUID(response.json()["children"][0]["job_id"])
    )
    assert source is not None
    source.status = RunStatus.FAILED
    source.failure_stage = "grader"
    source.failure_reason = "capacity_unavailable"
    source.failure_retryable = True
    source.retained_output_ref = "cas:" + "a" * 64
    result = await schedule_automatic_run_group_retries(
        session, now=datetime.now(UTC), limit=10
    )
    assert result.created == 1
    current = await session.scalar(sa.select(RunGroupAttemptCurrentExecution))
    assert current is not None
    job = await session.get(JobSubmission, current.job_id)
    assert job is not None and job.retry_of_trial_id is None
    services = build_services(Settings(data_dir=tmp_path / "lineage-context"))
    service = JobService(
        async_sessionmaker(bind=session.bind), services, WorkerSettings()
    )
    original = "sk-source-log-context-A9x_Kd3Qw8Ex2mQw8Ex2m"
    judge = "sk-new-judge-context-A9x_Kd3Qw8Ex2mQw8Ex2m"
    if lineage != "historical":
        await record_job_log_redaction_context(
            session, services.secrets, source.job_id, [original]
        )
    if lineage == "mismatched":
        job.retained_output_ref = "cas:" + "b" * 64
        job.harbor_job_config = {
            "source_jobs": [
                {"action": "regrade", "type": "cas", "path": job.retained_output_ref}
            ]
        }
    elif lineage == "unlinked":
        job = JobSubmission(
            job_id=uuid4(),
            task_id=source.task_id,
            submitted_by=source.submitted_by,
            retained_output_ref=source.retained_output_ref,
            harbor_job_config=job.harbor_job_config,
        )
        session.add(job)
        await session.flush()
    spec = JobSpec(
        job_id=job.job_id,
        harbor_job_config=job.harbor_job_config,
        judge_credential=CredentialMaterial(env={"OPENAI_API_KEY": judge}),
    )

    await service._capture_log_redaction_context(session, job, spec)

    # No lineage inherits a copy any more (2026-09-29); the source's stays readable.
    assert job.log_redaction_by_pattern
    assert not await session.scalar(
        sa.select(sa.func.count())
        .select_from(JobLogRedactionContext)
        .where(JobLogRedactionContext.job_id == job.job_id)
    )
    assert await load_job_log_redaction_materials(
        session, services.secrets, source.job_id
    ) == (None if lineage == "historical" else [original])


def test_sandbox_disk_gb_is_gcpbatch_only_and_bounded() -> None:
    """Ticket 415: a launch may size the gcpbatch boot disk (30..2000 GB, the
    stock image is 30); other lanes take no disk, and the kwargs carry it."""
    import pydantic

    from ge_api.schemas import SandboxSelection

    sized = SandboxSelection(provider="gcpbatch", disk_gb=80)
    assert sized.kwargs()["disk_gb"] == 80
    assert "disk_gb" not in SandboxSelection(provider="gcpbatch").kwargs()
    with pytest.raises(pydantic.ValidationError):
        SandboxSelection(provider="docker", disk_gb=80)
    with pytest.raises(pydantic.ValidationError):
        SandboxSelection(provider="gcpbatch", disk_gb=20)


def test_a_job_row_disk_reaches_runner_kwargs_and_the_fingerprint_only_when_set() -> (
    None
):
    """Ticket 415: the stored `sandbox_disk_gib` rides back to the runner as
    `disk_gb`; the comparison fingerprint names it only when set, so historical
    groups keep their digests."""
    from ge_api.db.tables import JobSubmission

    row = JobSubmission(
        environment="gcpbatch",
        sandbox_project_id="proj",
        sandbox_region="us-east1",
        sandbox_disk_gib=80,
    )
    assert row.environment_kwargs["disk_gb"] == 80
    bare = JobSubmission(
        environment="gcpbatch", sandbox_project_id="proj", sandbox_region="us-east1"
    )
    assert "disk_gb" not in bare.environment_kwargs

    def snapshot(disk: int | None) -> run_groups_service.ExecutionSnapshot:
        return run_groups_service.ExecutionSnapshot(
            targets=(("codex", "openai/gpt-5.5"),),
            credentials=(),
            env=(),
            gateway=None,
            n_attempts=1,
            environment="gcpbatch",
            sandbox_project_id="proj",
            sandbox_region="us-east1",
            sandbox_machine_type=None,
            sandbox_provisioning_model=None,
            sandbox_disk_gb=disk,
        )

    sized = run_groups_service._canonical_environment(snapshot(80), [], [])
    plain = run_groups_service._canonical_environment(snapshot(None), [], [])
    assert sized["disk_gb"] == 80
    assert "disk_gb" not in plain
    assert set(plain) == {
        "provider",
        "project_id",
        "region",
        "machine_type",
        "provisioning_model",
        "task_images",
        "dataset_images",
    }


def test_canonical_intent_drops_an_unset_disk_and_keeps_a_named_one() -> None:
    """Ticket 415: `sandbox.disk_gb: null` never enters the request digest, so a
    replay of a pre-415 group still matches; a named disk is intent."""
    dataset_id = str(uuid4())

    def request(sandbox: dict) -> RunGroupSubmitRequest:
        return RunGroupSubmitRequest.model_validate(
            {
                "dataset_id": dataset_id,
                "selection": {"mode": "all"},
                "idempotency_key": "k",
                "run": {"agents": ["codex"], "sandbox": sandbox},
            }
        )

    plain = run_groups_service._canonical_run_intent(request({"provider": "gcpbatch"}))
    assert plain["run"]["sandbox"]["provider"] == "gcpbatch"
    assert "disk_gb" not in plain["run"]["sandbox"]
    sized = run_groups_service._canonical_run_intent(
        request({"provider": "gcpbatch", "disk_gb": 80})
    )
    assert sized["run"]["sandbox"]["disk_gb"] == 80


async def test_a_task_whose_publish_started_is_held_while_its_siblings_launch(
    client, session, users, monkeypatch
) -> None:
    """422 router wiring: one task's held entry never blocks the group, and
    only that task's children carry the publish markers."""
    from ge_api.services.sandbox import ImagePublishPending

    dataset_id, tasks = await _benchmark(session, count=2)
    _stub_lane_reasons(monkeypatch, "gcpbatch", [])

    async def sandboxes(_selection, *, tasks, **_kwargs):
        assert len(tasks) == 2
        return [
            ("gcpbatch", {}),
            ImagePublishPending(
                dataset="example",
                workflow_id="dataset-images/plain/example",
                run_id="run-7",
                environment_kwargs={},
            ),
        ]

    monkeypatch.setattr(
        "ge_api.routers.run_groups.resolve_run_group_sandboxes", sandboxes
    )
    request = _request(dataset_id, tasks, key="gcpbatch-held-task")
    request["run"]["sandbox"] = {"provider": "gcpbatch"}

    response = await client.post("/run-groups", json=request, headers=as_user(USER))

    assert response.status_code == 202, response.text
    held: dict[UUID, bool] = {}
    for child in response.json()["children"]:
        job = await session.get(JobSubmission, UUID(child["job_id"]))
        assert job is not None
        assert job.status is RunStatus.PENDING
        assert job.environment == "gcpbatch"
        held.setdefault(job.task_id, job.wait_reason == "image_publish")
        assert held[job.task_id] == (job.wait_reason == "image_publish")
    assert held == {tasks[0].task_id: False, tasks[1].task_id: True}


# --- 427: defer the gcpbatch registry liveness probe to the worker ----------


async def test_group_refuses_a_deferred_liveness_task_with_a_different_plan(
    client, session, users, monkeypatch
) -> None:
    """427 controller review: a liveness-deferred task skips the router's plan
    check, and the service-level check on created jobs still refuses a mix."""
    from ge_api.services.sandbox import SandboxPreflightPending

    dataset_id, tasks = await _benchmark(session, count=2)
    _stub_lane_reasons(monkeypatch, "gcpbatch", [])

    async def sandboxes(_selection, *, tasks, **_kwargs):
        return [
            ("gcpbatch", {"project_id": "project-a", "region": "us-east1"}),
            SandboxPreflightPending(
                environment_kwargs={"project_id": "project-b", "region": "us-east1"}
            ),
        ]

    monkeypatch.setattr(
        "ge_api.routers.run_groups.resolve_run_group_sandboxes", sandboxes
    )
    request = _request(dataset_id, tasks, key="gcpbatch-deferred-divergent")
    request["run"]["sandbox"] = {"provider": "gcpbatch"}

    response = await client.post("/run-groups", json=request, headers=as_user(USER))

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == (
        "child jobs resolved to different execution plans"
    )


async def test_a_deferred_liveness_task_is_held_while_its_siblings_launch(
    client, session, users, monkeypatch
) -> None:
    """427 router wiring: a task whose registry mapping is unverified never
    blocks the group, and only that task's children carry the preflight-hold
    marker; a sibling that resolved cleanly launches normally."""
    from ge_api.services.sandbox import SandboxPreflightPending

    dataset_id, tasks = await _benchmark(session, count=2)
    _stub_lane_reasons(monkeypatch, "gcpbatch", [])

    async def sandboxes(_selection, *, tasks, **_kwargs):
        assert len(tasks) == 2
        return [
            ("gcpbatch", {}),
            SandboxPreflightPending(environment_kwargs={}),
        ]

    monkeypatch.setattr(
        "ge_api.routers.run_groups.resolve_run_group_sandboxes", sandboxes
    )
    request = _request(dataset_id, tasks, key="gcpbatch-deferred-task")
    request["run"]["sandbox"] = {"provider": "gcpbatch"}

    response = await client.post("/run-groups", json=request, headers=as_user(USER))

    assert response.status_code == 202, response.text
    held: dict[UUID, bool] = {}
    for child in response.json()["children"]:
        job = await session.get(JobSubmission, UUID(child["job_id"]))
        assert job is not None
        assert job.status is RunStatus.PENDING
        assert job.environment == "gcpbatch"
        held.setdefault(job.task_id, job.wait_reason == "sandbox_preflight")
        assert held[job.task_id] == (job.wait_reason == "sandbox_preflight")
        # 427 Codex: the hold is a stage, never a run error.
        assert job.last_error is None
    assert held == {tasks[0].task_id: False, tasks[1].task_id: True}
    stages = {child["task_id"]: child["stage"] for child in response.json()["children"]}
    assert stages[str(tasks[0].task_id)] == "preparing_runner"
    assert stages[str(tasks[1].task_id)] == "checking_images"


async def test_gcpbatch_submit_returns_promptly_with_a_slow_registry_liveness_probe(
    client, session, users, api_app, monkeypatch, tmp_path
) -> None:
    """427 red-then-green: before this ticket, the request called
    `image_liveness` inline and blocked on it (`_SUBMIT_PROBES`, up to 30s a
    call, ~76s observed with several stacked calls). Now the registry probe
    never runs in the request at all -- the liveness the test wires up sleeps
    20s and the POST still returns in well under 2s, because the group is
    accepted with the liveness check deferred to the worker's claim tick."""
    import time

    dataset_id, tasks = await _benchmark(session, count=1)
    task = tasks[0]
    task.runtime_verifier_environment_mode = "separate"
    task.runtime_has_explicit_steps = False
    # Pre-set so submit keeps the row's facts; the stubbed admission view
    # below re-derives the image refs from the task.toml this test writes.
    task.runtime_image_references = ["worker-image:latest"]
    (tmp_path / "task.toml").write_text(
        'schema_version = "1.4"\n'
        '[task]\nname = "t"\nversion = "1.0.0"\ndescription = "d"\n'
        "authors = []\nkeywords = []\n[metadata]\n"
        '[environment]\ndocker_image = "worker-image:latest"\n'
    )
    monkeypatch.setattr("ge_api.services.sandbox.admission_view", view_of(tmp_path))
    session.add(
        EnvironmentImage(
            reference="worker-image:latest",
            repository="registry.example/worker-image",
            tag="latest",
            registry_host="registry.example",
            resolved_digest="sha256:" + "c" * 64,
            digest_source=ImageDigestSource.REGISTRY_DIGEST,
            image_origin=ImageOrigin.PLATFORM,
        )
    )
    await session.commit()
    _stub_lane_reasons(monkeypatch, "gcpbatch", [])
    # The estate (project/region/bucket/...) is deployment configuration
    # orthogonal to 427's liveness-probe deferral; bypassed the same way
    # test_sandbox_preflight.py isolates it for this exact code path.
    monkeypatch.setattr(
        "ge_api.services.sandbox.preflight_reasons", lambda *_a, **_k: []
    )

    liveness_calls: list[set[str]] = []

    async def slow_liveness(refs: set[str]) -> set[str]:
        liveness_calls.append(refs)
        await asyncio.sleep(20)
        return set()

    api_app.state.image_liveness = slow_liveness
    try:
        request = _request(dataset_id, tasks, key="gcpbatch-slow-liveness")
        request["run"]["sandbox"] = {"provider": "gcpbatch"}

        started = time.monotonic()
        response = await client.post("/run-groups", json=request, headers=as_user(USER))
        elapsed = time.monotonic() - started

        assert response.status_code == 202, response.text
        assert elapsed < 2.0, f"submit took {elapsed:.1f}s, expected under 2s"
        assert liveness_calls == []
        [child] = response.json()["children"]
        assert child["stage"] == "checking_images"
        job = await session.get(JobSubmission, UUID(child["job_id"]))
        assert job is not None
        assert job.wait_reason == "sandbox_preflight"
    finally:
        api_app.state.image_liveness = None


# --- 429: user-set max concurrency for a subscription-routed run -----------


async def test_run_group_stores_and_returns_its_max_concurrency(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=2)
    request = _request(dataset_id, tasks, key="subscription-cap")
    request["run"]["max_concurrency"] = 3

    response = await client.post("/run-groups", json=request, headers=as_user(USER))

    assert response.status_code == 202, response.text
    group = response.json()
    assert group["max_concurrency"] == 3

    stored = await session.get(RunGroup, UUID(group["group_id"]))
    assert stored is not None
    assert stored.max_concurrency == 3

    read = await client.get(f"/run-groups/{group['group_id']}", headers=as_user(USER))
    assert read.status_code == 200
    assert read.json()["max_concurrency"] == 3


async def test_run_group_omits_max_concurrency_by_default(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)

    response = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="no-cap"),
        headers=as_user(USER),
    )

    assert response.status_code == 202, response.text
    assert response.json()["max_concurrency"] is None
    stored = await session.get(RunGroup, UUID(response.json()["group_id"]))
    assert stored is not None
    assert stored.max_concurrency is None


def test_an_unset_max_concurrency_keeps_the_pre_upgrade_intent_digest() -> None:
    """Codex (PR 433): a null cap must not change an older request's digest."""
    body = RunGroupSubmitRequest.model_validate(
        {
            "dataset_id": str(uuid4()),
            "selection": {"mode": "all"},
            "idempotency_key": "cap-digest",
            "run": {"agents": ["nop"], "sandbox": {"provider": "docker"}},
        }
    )
    assert (
        "max_concurrency" not in run_groups_service._canonical_run_intent(body)["run"]
    )
    capped = body.model_copy(
        update={"run": body.run.model_copy(update={"max_concurrency": 2})}
    )
    assert (
        run_groups_service._canonical_run_intent(capped)["run"]["max_concurrency"] == 2
    )


async def test_run_group_refuses_a_non_positive_max_concurrency(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request(dataset_id, tasks, key="bad-cap")
    request["run"]["max_concurrency"] = 0

    response = await client.post("/run-groups", json=request, headers=as_user(USER))

    assert response.status_code == 422, response.text


async def test_a_max_concurrency_past_the_column_range_is_refused_not_a_500(
    client, session, users
) -> None:
    """Codex P2 (PR 433): `RunGroup.max_concurrency` is a 32-bit INTEGER, so a
    larger value used to pass validation and fail as a numeric overflow."""
    dataset_id, tasks = await _benchmark(session, count=2)
    request = _request(dataset_id, tasks, key="subscription-cap-overflow")
    request["run"]["max_concurrency"] = 2_147_483_648

    response = await client.post("/run-groups", json=request, headers=as_user(USER))

    assert response.status_code == 422, response.text


async def test_every_declaration_of_the_operator_retry_reasons_agrees(session) -> None:
    """Review finding 11 (445): the set lived in four places and the ORM literal had
    already drifted. Core declares it once; the API enum and the live database
    constraint are held to it here, the web list in `run-groups-client.test.ts`."""
    import re

    from ge_api.schemas import OperatorRetryReason
    from ge_core.retry_policy import OPERATOR_RETRYABLE_SYSTEM_ERRORS

    declared = [kind.value for kind in OPERATOR_RETRYABLE_SYSTEM_ERRORS]
    assert [reason.value for reason in OperatorRetryReason] == declared
    definition = await session.scalar(
        sa.text(
            "select pg_get_constraintdef(oid) from pg_constraint where conname = "
            "'ck_run_group_operator_retry_reasons_reason_retryable'"
        )
    )
    assert sorted(re.findall(r"'([a-z0-9_]+)'", definition)) == sorted(declared)


async def test_a_launch_with_no_pick_freezes_the_newest_release_for_every_child(
    client, session, users, fake_catalogs
) -> None:
    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True
    )

    created = await client.post(
        "/run-groups", json=request("freeze-newest"), headers=as_user(USER)
    )

    assert created.status_code == 202, created.text
    children = await _children(session, created)
    assert len(children) == 2
    assert all(
        child.harbor_job_config["agents"][0]["kwargs"] == {"version": "0.156.1"}
        for child in children
    )
    target = await session.get(RunGroupTarget, (UUID(created.json()["group_id"]), 0))
    assert target is not None
    assert target.harness_version == "0.156.1"


async def test_a_picked_version_runs_and_separates_the_cohort(
    client, session, users, fake_catalogs
) -> None:
    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True
    )

    newest = await client.post(
        "/run-groups", json=request("pick-newest"), headers=as_user(USER)
    )
    older = await client.post(
        "/run-groups",
        json=request("pick-older", run={"harness_versions": {"codex": "0.155.0"}}),
        headers=as_user(USER),
    )

    assert older.status_code == 202, older.text
    (child, *_) = await _children(session, older)
    assert child.harbor_job_config["agents"][0]["kwargs"] == {"version": "0.155.0"}
    assert (
        older.json()["comparison_fingerprint"]
        != newest.json()["comparison_fingerprint"]
    )


async def test_a_version_outside_the_catalog_is_refused_before_any_job(
    client, session, users, fake_catalogs
) -> None:
    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True
    )

    refused = await client.post(
        "/run-groups",
        json=request(
            "pick-evil", run={"harness_versions": {"codex": "0.156.1; curl evil"}}
        ),
        headers=as_user(USER),
    )

    assert refused.status_code == 409, refused.text
    assert "not a cataloged codex release" in refused.text
    assert (await session.scalar(sa.select(sa.func.count(JobSubmission.job_id)))) == 0


async def test_while_versions_are_off_a_launch_is_unpinned(
    client, session, users, fake_catalogs
) -> None:
    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=False
    )

    created = await client.post(
        "/run-groups", json=request("versions-off"), headers=as_user(USER)
    )
    picked = await client.post(
        "/run-groups",
        json=request(
            "versions-off-pick", run={"harness_versions": {"codex": "0.155.0"}}
        ),
        headers=as_user(USER),
    )

    assert created.status_code == 202, created.text
    (child, *_) = await _children(session, created)
    assert "kwargs" not in child.harbor_job_config["agents"][0]
    target = await session.get(RunGroupTarget, (UUID(created.json()["group_id"]), 0))
    assert target is not None and target.harness_version is None
    assert picked.status_code == 409, picked.text
    assert "not enabled" in picked.text


async def test_a_comparison_creates_every_sibling_under_one_comparison_id(
    client, session, users, fake_catalogs
) -> None:
    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True
    )

    created = await client.post(
        "/run-groups/comparisons",
        json=_comparison(
            request,
            "compare",
            {"harness_versions": {"codex": "0.156.1"}},
            {"harness_versions": {"codex": "0.154.0"}},
        ),
        headers=as_user(USER),
    )

    assert created.status_code == 202, created.text
    groups = created.json()["groups"]
    assert len(groups) == 2
    assert {group["comparison_id"] for group in groups} == {
        created.json()["comparison_id"]
    }
    assert [group["targets"][0]["harness_version"] for group in groups] == [
        "0.156.1",
        "0.154.0",
    ]


async def test_a_refused_sibling_launches_no_group_at_all(
    client, session, users, fake_catalogs
) -> None:
    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True
    )

    refused = await client.post(
        "/run-groups/comparisons",
        json=_comparison(
            request,
            "compare-refused",
            {"harness_versions": {"codex": "0.156.1"}},
            {"harness_versions": {"codex": "0.153.0"}},
        ),
        headers=as_user(USER),
    )

    assert refused.status_code == 409, refused.text
    assert "compared version 2" in refused.json()["detail"]
    assert await _group_count(session) == 0
    assert (await session.scalar(sa.select(sa.func.count(JobSubmission.job_id)))) == 0


async def test_a_replayed_comparison_returns_the_same_groups(
    client, session, users, fake_catalogs
) -> None:
    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True
    )
    body = _comparison(
        request,
        "compare-replay",
        {"harness_versions": {"codex": "0.156.1"}},
        {"harness_versions": {"codex": "0.154.0"}},
    )

    first = await client.post(
        "/run-groups/comparisons", json=body, headers=as_user(USER)
    )
    again = await client.post(
        "/run-groups/comparisons", json=body, headers=as_user(USER)
    )

    assert again.status_code == 202, again.text
    assert again.json()["comparison_id"] == first.json()["comparison_id"]
    assert [group["group_id"] for group in again.json()["groups"]] == [
        group["group_id"] for group in first.json()["groups"]
    ]
    assert await _group_count(session) == 2


async def test_a_comparison_whose_keys_were_partly_used_is_refused(
    client, session, users, fake_catalogs
) -> None:
    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True
    )
    single = await client.post(
        "/run-groups",
        json=request(
            "compare-partial:0", run={"harness_versions": {"codex": "0.156.1"}}
        ),
        headers=as_user(USER),
    )
    assert single.status_code == 202, single.text

    refused = await client.post(
        "/run-groups/comparisons",
        json=_comparison(
            request,
            "compare-partial",
            {"harness_versions": {"codex": "0.156.1"}},
            {"harness_versions": {"codex": "0.154.0"}},
        ),
        headers=as_user(USER),
    )

    assert refused.status_code == 409, refused.text
    assert "another run intent" in refused.json()["detail"]
    assert await _group_count(session) == 1


async def test_two_identical_compared_versions_are_refused(
    client, session, users, fake_catalogs
) -> None:
    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True
    )

    refused = await client.post(
        "/run-groups/comparisons",
        # A "Newest" card and an explicit pick of the newest release are one run.
        json=_comparison(
            request, "compare-same", {}, {"harness_versions": {"codex": "0.156.1"}}
        ),
        headers=as_user(USER),
    )

    assert refused.status_code == 409, refused.text
    assert "identical" in refused.json()["detail"]
    assert await _group_count(session) == 0


async def test_a_comparison_must_change_a_harness_release(
    client, session, users, fake_catalogs
) -> None:
    """Code review 64bb60d71: one release under two settings is not a version A/B."""
    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True
    )

    refused = await client.post(
        "/run-groups/comparisons",
        json=_comparison(
            request,
            "compare-same-release",
            {"harness_versions": {"codex": "0.156.1"}, "n_attempts": 1},
            {"harness_versions": {"codex": "0.156.1"}, "n_attempts": 2},
        ),
        headers=as_user(USER),
    )

    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"] == (
        "compared version 2 runs the same harness releases as an earlier one"
    )
    assert await _group_count(session) == 0


async def test_compared_versions_must_share_one_lane(
    client, session, users, fake_catalogs
) -> None:
    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True
    )

    refused = await client.post(
        "/run-groups/comparisons",
        json=_comparison(
            request,
            "compare-lanes",
            {"harness_versions": {"codex": "0.156.1"}},
            {
                "harness_versions": {"codex": "0.154.0"},
                "sandbox": {"provider": "gcpbatch"},
            },
        ),
        headers=as_user(USER),
    )

    assert refused.status_code == 409, refused.text
    assert "one lane" in refused.json()["detail"]
    assert await _group_count(session) == 0


async def test_compared_versions_must_share_one_sandbox_so_it_resolves_once(
    client, session, users, fake_catalogs
) -> None:
    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True
    )

    refused = await client.post(
        "/run-groups/comparisons",
        json=_comparison(
            request,
            "compare-disks",
            {
                "harness_versions": {"codex": "0.156.1"},
                "sandbox": {"provider": "gcpbatch", "disk_gb": 50},
            },
            {
                "harness_versions": {"codex": "0.154.0"},
                "sandbox": {"provider": "gcpbatch", "disk_gb": 60},
            },
        ),
        headers=as_user(USER),
    )

    assert refused.status_code == 409, refused.text
    assert "one lane and sandbox" in refused.json()["detail"]
    assert await _group_count(session) == 0


async def test_the_concurrency_cap_is_the_comparison_total(
    client, session, users, fake_catalogs
) -> None:
    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True
    )

    created = await client.post(
        "/run-groups/comparisons",
        json=_comparison(
            request,
            "compare-cap",
            {"harness_versions": {"codex": "0.156.1"}, "max_concurrency": 5},
            {"harness_versions": {"codex": "0.154.0"}, "max_concurrency": 5},
            {"harness_versions": {"codex": "0.155.0"}, "max_concurrency": 5},
        ),
        headers=as_user(USER),
    )

    assert created.status_code == 202, created.text
    assert [group["max_concurrency"] for group in created.json()["groups"]] == [
        1,
        1,
        1,
    ]


@pytest.mark.parametrize("field", ["max_concurrency", "parallelism"])
async def test_a_cap_below_the_version_count_is_refused_not_multiplied(
    client, session, users, fake_catalogs, field
) -> None:
    """Code review 64bb60d71: a total of 1 over 2 versions would run 2 at once."""
    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True
    )
    # Parallelism is a batch-lane setting; the refusal comes before any lane check.
    lane = {"sandbox": {"provider": "awsbatch"}} if field == "parallelism" else {}

    refused = await client.post(
        "/run-groups/comparisons",
        json=_comparison(
            request,
            f"compare-low-{field}",
            {"harness_versions": {"codex": "0.156.1"}, field: 1} | lane,
            {"harness_versions": {"codex": "0.154.0"}, field: 1} | lane,
        ),
        headers=as_user(USER),
    )

    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"] == (
        f"a {field} of 1 cannot be shared across 2 compared versions; "
        "raise it or compare fewer versions"
    )
    assert await _group_count(session) == 0


def test_a_comparison_holds_at_most_four_versions_in_its_one_transaction() -> None:
    """Code review 64bb60d71: every version's fan-out shares one held transaction."""
    body = {
        "dataset_id": str(uuid4()),
        "selection": {"mode": "all"},
        "idempotency_key": "compare-many",
    }
    run = {"agents": ["codex"], "sandbox": {"provider": "docker"}}

    assert len(RunGroupComparisonSubmitRequest(**body, runs=[run] * 4).runs) == 4
    with pytest.raises(ValueError, match="at most 4 items"):
        RunGroupComparisonSubmitRequest(**body, runs=[run] * 5)


async def test_newest_is_resolved_once_for_the_whole_comparison(
    client, session, users, fake_catalogs, monkeypatch
) -> None:
    from ge_api.db.tables.harness_releases import HarnessReleaseRow
    from ge_api.services import harness_releases

    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True
    )
    real_newest = harness_releases.newest_release
    calls = 0

    async def newest_moves(session, harness):
        # A sync landing mid-request would move "newest" between siblings.
        nonlocal calls
        calls += 1
        if calls > 1:
            return await session.scalar(
                sa.select(HarnessReleaseRow).where(
                    HarnessReleaseRow.harness == harness,
                    HarnessReleaseRow.version == "0.155.0",
                )
            )
        return await real_newest(session, harness)

    monkeypatch.setattr(harness_releases, "newest_release", newest_moves)

    created = await client.post(
        "/run-groups/comparisons",
        json=_comparison(
            request,
            "compare-newest-once",
            {"harness_versions": {"codex": "0.154.0"}},
            {},
        ),
        headers=as_user(USER),
    )

    assert created.status_code == 202, created.text
    assert [
        group["targets"][0]["harness_version"] for group in created.json()["groups"]
    ] == ["0.154.0", "0.156.1"]
    assert calls == 1


async def test_newest_resolves_once_across_target_and_agent_form_versions(
    client, session, users, fake_catalogs, monkeypatch
) -> None:
    """Codex, PR 499: an agents-only harness beside an exact-target version still
    resolves newest once for the whole comparison."""
    from ge_api.db.tables.harness_releases import HarnessReleaseRow
    from ge_api.services import harness_releases

    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True
    )
    now = datetime.now(UTC)
    session.add(
        HarnessReleaseRow(
            harness="claude-code",
            version="2.1.280",
            published_at=now,
            source="npm",
            first_seen_at=now,
            last_seen_at=now,
        )
    )
    await session.flush()
    real_newest = harness_releases.newest_release
    looked_up: list[str] = []

    async def counted(session, harness):
        looked_up.append(harness)
        return await real_newest(session, harness)

    monkeypatch.setattr(harness_releases, "newest_release", counted)
    exact = {
        "agents": [],
        "models": None,
        "targets": [{"harness": "codex", "provider_model_id": "openai/gpt-5.4-mini"}],
    }
    both = {"agents": ["claude-code", "codex"]}

    await client.post(
        "/run-groups/comparisons",
        json=_comparison(
            request,
            "compare-mixed-forms",
            exact | {"harness_versions": {"codex": "0.154.0"}},
            both | {"harness_versions": {"codex": "0.155.0"}},
            both | {"harness_versions": {"codex": "0.156.1"}},
        ),
        headers=as_user(USER),
    )

    assert looked_up.count("claude-code") == 1


async def test_a_comparison_reads_its_groups_in_one_batch(
    client, session, users, fake_catalogs, monkeypatch
) -> None:
    """Code review, PR 499: one batched read for every sibling, not one per sibling."""
    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True
    )
    batches: list[int] = []
    real_reads = run_groups_service._run_group_reads

    async def counted(session, groups):
        batches.append(len(groups))
        return await real_reads(session, groups)

    monkeypatch.setattr(run_groups_service, "_run_group_reads", counted)

    created = await client.post(
        "/run-groups/comparisons",
        json=_comparison(
            request,
            "compare-batch-read",
            {"harness_versions": {"codex": "0.156.1"}},
            {"harness_versions": {"codex": "0.154.0"}},
        ),
        headers=as_user(USER),
    )

    assert created.status_code == 202, created.text
    assert batches == [2]


async def test_reading_several_groups_costs_the_same_statements_as_one(
    client, session, users, fake_catalogs
) -> None:
    """Code review 64bb60d71: a cold batched read does not grow with the group count."""
    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True
    )
    created = await client.post(
        "/run-groups/comparisons",
        json=_comparison(
            request,
            "compare-cold-read",
            {"harness_versions": {"codex": "0.156.1"}},
            {"harness_versions": {"codex": "0.154.0"}},
        ),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    ids = [UUID(group["group_id"]) for group in created.json()["groups"]]
    principal = Principal(user_id=USER, role=Role.CONTRIBUTOR)
    statements: list[str] = []

    def count(_conn, _cursor, statement, *_args) -> None:
        statements.append(statement)

    engine = session.bind.sync_engine
    sa.event.listen(engine, "before_cursor_execute", count)
    try:
        session.expunge_all()
        one = await run_groups_service.read_run_groups(session, ids[:1], principal)
        single = len(statements)
        statements.clear()
        session.expunge_all()
        both = await run_groups_service.read_run_groups(session, ids, principal)
    finally:
        sa.event.remove(engine, "before_cursor_execute", count)

    assert [group.group_id for group in one] == ids[:1]
    assert [group.group_id for group in both] == ids
    assert len(statements) == single


async def test_a_comparison_preflights_a_shared_credential_once(
    client, session, users, fake_catalogs, monkeypatch
) -> None:
    """Code review, PR 499: the credential refresh and probe run once per request."""
    from ge_api.services import credentials as credentials_service

    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True
    )
    refreshed: list[list[UUID]] = []
    real_refresh = credentials_service.preflight_refresh

    async def counted(session, store, *, credential_ids, **kwargs):
        refreshed.append(list(credential_ids))
        return await real_refresh(
            session, store, credential_ids=credential_ids, **kwargs
        )

    monkeypatch.setattr(credentials_service, "preflight_refresh", counted)

    created = await client.post(
        "/run-groups/comparisons",
        json=_comparison(
            request,
            "compare-one-probe",
            {"harness_versions": {"codex": "0.156.1"}},
            {"harness_versions": {"codex": "0.154.0"}},
        ),
        headers=as_user(USER),
    )

    assert created.status_code == 202, created.text
    assert len(refreshed) == 1


async def test_a_comparison_resolves_sandboxes_once_and_never_before_a_refusal(
    client, session, users, fake_catalogs, monkeypatch
) -> None:
    """Code review, PR 499: resolution can start an image publish, so it runs once,
    after every compared version passed its checks."""
    from ge_api.routers import run_groups as run_groups_router

    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True
    )
    resolutions: list[int] = []
    real_resolve = run_groups_router.resolve_run_group_sandboxes

    async def counted(sandbox, **kwargs):
        resolutions.append(len(kwargs["tasks"]))
        return await real_resolve(sandbox, **kwargs)

    monkeypatch.setattr(run_groups_router, "resolve_run_group_sandboxes", counted)

    refused = await client.post(
        "/run-groups/comparisons",
        json=_comparison(
            request,
            "compare-refused-late",
            {"harness_versions": {"codex": "0.156.1"}},
            {"harness_versions": {"codex": "0.154.0"}, "credential_id": str(uuid4())},
        ),
        headers=as_user(USER),
    )
    assert refused.status_code == 404, refused.text
    assert refused.json()["detail"].startswith("compared version 2: no credential")
    assert resolutions == []

    created = await client.post(
        "/run-groups/comparisons",
        json=_comparison(
            request,
            "compare-resolve-once",
            {"harness_versions": {"codex": "0.156.1"}},
            {"harness_versions": {"codex": "0.154.0"}},
        ),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    assert resolutions == [2]


async def test_a_refusal_during_a_later_versions_fan_out_rolls_back_the_earlier_one(
    client, session, users, fake_catalogs, monkeypatch
) -> None:
    """Code review 834a36f00: version 1's rows exist when version 2 refuses."""
    from ge_api.routers import run_groups as run_groups_router

    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True
    )
    real_submit = run_groups_router.submit_task_job
    calls = 0

    async def refuse_third(*args, **kwargs):
        # Two tasks per version: the third submission is version 2's first job.
        nonlocal calls
        calls += 1
        if calls == 3:
            raise JobSubmissionRefused("the route refused this job")
        return await real_submit(*args, **kwargs)

    monkeypatch.setattr(run_groups_router, "submit_task_job", refuse_third)
    jobs_before = await session.scalar(sa.select(sa.func.count(JobSubmission.job_id)))

    async def rolled_back_on_refusal():
        # The suite's session never rolls back; this one does, as get_session does.
        savepoint = await session.begin_nested()
        try:
            yield session
        except Exception:
            await savepoint.rollback()
            raise

    app = client._transport.app  # type: ignore[attr-defined]
    monkeypatch.setitem(app.dependency_overrides, get_session, rolled_back_on_refusal)

    refused = await client.post(
        "/run-groups/comparisons",
        json=_comparison(
            request,
            "compare-late-refusal",
            {"harness_versions": {"codex": "0.156.1"}},
            {"harness_versions": {"codex": "0.154.0"}},
        ),
        headers=as_user(USER),
    )

    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"] == "compared version 2: the route refused this job"
    assert calls == 3
    assert await _group_count(session) == 0
    assert (
        await session.scalar(sa.select(sa.func.count(JobSubmission.job_id)))
        == jobs_before
    )


async def test_a_comparisons_versions_share_one_aws_slot_ceiling(
    client, session, users, fake_catalogs, monkeypatch
) -> None:
    """Code review 08ce6138a: two versions of 2 slots each fit a ceiling of 3 alone
    but not together, so the ceiling binds their sum."""
    _stub_lane_reasons(monkeypatch, "awsbatch", [])
    monkeypatch.setattr(
        "ge_api.routers.run_groups.resolve_run_group_sandboxes", _aws_resolver
    )
    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True
    )
    app = client._transport.app  # type: ignore[attr-defined]
    app.state.services = replace(
        app.state.services,
        settings=app.state.services.settings.model_copy(
            update={"awsbatch": AwsBatchSettings(max_group_slots=3)}
        ),
    )
    aws = {"sandbox": {"provider": "awsbatch"}}

    refused = await client.post(
        "/run-groups/comparisons",
        json=_comparison(
            request,
            "compare-aws-slots",
            {"harness_versions": {"codex": "0.156.1"}} | aws,
            {"harness_versions": {"codex": "0.154.0"}} | aws,
        ),
        headers=as_user(USER),
    )

    assert refused.status_code == 409, refused.text
    assert "4 physical executions" in refused.json()["detail"]
    assert "max_group_slots" in refused.json()["detail"]
    assert await _group_count(session) == 0


async def test_a_replay_that_leaves_out_a_version_is_refused(
    client, session, users, fake_catalogs
) -> None:
    """Codex, PR 499: the left-out version still runs, so this is a new intent."""
    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True
    )
    runs = (
        {"harness_versions": {"codex": "0.156.1"}},
        {"harness_versions": {"codex": "0.155.0"}},
        {"harness_versions": {"codex": "0.154.0"}},
    )
    created = await client.post(
        "/run-groups/comparisons",
        json=_comparison(request, "compare-three", *runs),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text

    shortened = await client.post(
        "/run-groups/comparisons",
        json=_comparison(request, "compare-three", *runs[:2]),
        headers=as_user(USER),
    )

    assert shortened.status_code == 409, shortened.text
    assert shortened.json()["detail"] == "idempotency key belongs to another run intent"


async def test_compared_versions_must_carry_the_same_cap_total(
    client, session, users, fake_catalogs
) -> None:
    """Codex, PR 499: a version with no cap beside a capped one would run unbounded."""
    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True
    )

    refused = await client.post(
        "/run-groups/comparisons",
        json=_comparison(
            request,
            "compare-uneven-cap",
            {"harness_versions": {"codex": "0.156.1"}, "max_concurrency": 4},
            {"harness_versions": {"codex": "0.154.0"}},
        ),
        headers=as_user(USER),
    )

    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"] == (
        "compared versions must share one max_concurrency total"
    )
    assert await _group_count(session) == 0


async def test_a_comparison_resolves_its_sandbox_under_any_versions_gateway(
    client, session, users, fake_catalogs, monkeypatch
) -> None:
    """Code review 834a36f00: resolution alone refuses an unreachable gateway, so it
    must see the gateway even when only a later version routes through it."""
    from ge_api.routers import run_groups as run_groups_router

    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True
    )
    services = client._transport.app.state.services  # type: ignore[attr-defined]
    client._transport.app.state.services = replace(  # type: ignore[attr-defined]
        services, gateway_route_lifecycle=object()
    )
    gateways: list[str | None] = []

    async def stop(_sandbox, **kwargs):
        gateways.append(kwargs["gateway"])
        raise RunGroupRefused("gateway address meter is not reachable")

    monkeypatch.setattr(run_groups_router, "resolve_run_group_sandboxes", stop)

    refused = await client.post(
        "/run-groups/comparisons",
        json=_comparison(
            request,
            "compare-later-gateway",
            {"harness_versions": {"codex": "0.156.1"}},
            {"harness_versions": {"codex": "0.154.0"}, "gateway": "litellm"},
        ),
        headers=as_user(USER),
    )

    assert refused.status_code == 409, refused.text
    assert gateways == ["litellm"]
    assert await _group_count(session) == 0


async def test_the_single_group_request_no_longer_takes_a_comparison_id(
    client, session, users, fake_catalogs
) -> None:
    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True
    )

    refused = await client.post(
        "/run-groups",
        json=request("single-comparison", comparison_id=str(uuid4())),
        headers=as_user(USER),
    )

    assert refused.status_code == 422, refused.text
    assert await _group_count(session) == 0


async def test_a_retry_runs_the_frozen_version_after_a_newer_release_lands(
    client, session, users, fake_catalogs
) -> None:
    from ge_api.db.tables.harness_releases import HarnessReleaseRow

    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True
    )
    created = await client.post(
        "/run-groups",
        json=request(
            "retry-frozen",
            run={"automatic_retry": {"max_retries": 1, "spend_ceiling_usd": "5.00"}},
        ),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    (source, *_) = await _children(session, created)
    session.add(
        HarnessReleaseRow(
            harness="codex",
            version="0.157.0",
            published_at=datetime.now(UTC),
            source="npm",
            first_seen_at=datetime.now(UTC),
            last_seen_at=datetime.now(UTC),
        )
    )
    source.status = RunStatus.FAILED
    source.terminal_status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "bundle_unavailable"
    source.failure_retryable = True
    await session.flush()

    scheduled = await schedule_automatic_run_group_retries(
        session, now=datetime.now(UTC), limit=10
    )

    assert scheduled.created >= 1
    replacements = list(
        await session.scalars(
            sa.select(JobSubmission).where(
                JobSubmission.task_id == source.task_id,
                JobSubmission.job_id != source.job_id,
            )
        )
    )
    assert replacements
    assert all(
        job.harbor_job_config["agents"][0]["kwargs"] == {"version": "0.156.1"}
        for job in replacements
    )


async def test_a_gcpbatch_only_deployment_refuses_a_docker_group_before_it_exists(
    client, api_app, session, users, monkeypatch
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    allow_only_lanes(api_app, "gcpbatch")
    probed: list[str] = []

    async def daemon() -> None:
        probed.append("docker")

    monkeypatch.setattr("ge_api.services.run_group_lanes.require_local_docker", daemon)
    response = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="gcpbatch-only"),
        headers=as_user(USER),
    )
    groups = await client.get(
        "/run-groups", params={"dataset_id": str(dataset_id)}, headers=as_user(USER)
    )

    assert response.status_code == 409
    assert response.json()["detail"] == (
        "this deployment launches trials only on gcpbatch, not docker"
    )
    assert probed == []
    assert groups.json()["items"] == []


async def test_lane_readiness_names_the_deployment_allowlist(
    client, api_app, monkeypatch
) -> None:
    allow_only_lanes(api_app, "gcpbatch")
    monkeypatch.setattr(
        "ge_api.services.run_group_lanes.preflight_reasons",
        lambda *_args, **_kwargs: [],
    )

    lanes = _lanes(await client.get("/run-groups/readiness", headers=as_user(USER)))

    assert lanes["docker"]["ready"] is False
    assert lanes["docker"]["reason"] == (
        "this deployment launches trials only on gcpbatch, not docker"
    )
    assert lanes["awsbatch"]["reason"] == (
        "this deployment launches trials only on gcpbatch, not awsbatch"
    )
    assert "this deployment" not in (lanes["gcpbatch"]["reason"] or "")


async def test_an_operator_retry_of_a_docker_group_is_refused_off_the_allowed_lanes(
    client, api_app, session, users
) -> None:
    """Review P2: the retry cloned the laptop-era docker lane past the allowlist."""
    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="operator-retry-docker-lane"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    source = await session.get(
        JobSubmission, UUID(created.json()["children"][0]["job_id"])
    )
    assert source is not None and source.environment == "docker"
    source.status = RunStatus.FAILED
    source.terminal_status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "bundle_unavailable"
    source.failure_retryable = True
    await session.flush()
    allow_only_lanes(api_app, "gcpbatch")

    response = await client.post(
        f"/run-groups/{created.json()['group_id']}/retry",
        json={
            "idempotency_key": "operator-retry-docker-lane",
            "reason_codes": ["sandbox_startup_loss"],
            "max_replacements": 4,
            "spend_ceiling_usd": "1.00",
        },
        headers=as_user("dev-admin"),
    )

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == (
        "this deployment launches trials only on gcpbatch, not docker"
    )


async def test_a_dev_cannot_retry_a_group_another_user_launched_when_hosted(
    client, api_app, session, users
) -> None:
    """Review residual risk: replacements run on the submitter's credentials, so a
    dev retrying someone else's group would spend their keys."""
    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="operator-retry-cross-user"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    source = await session.get(
        JobSubmission, UUID(created.json()["children"][0]["job_id"])
    )
    assert source is not None
    source.status = RunStatus.FAILED
    source.terminal_status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "bundle_unavailable"
    source.failure_retryable = True
    await session.flush()
    api_app.state.services = replace(
        api_app.state.services,
        settings=api_app.state.services.settings.model_copy(
            update={"environment_name": "dev-hosted"}
        ),
    )

    response = await client.post(
        f"/run-groups/{created.json()['group_id']}/retry",
        json={
            "idempotency_key": "operator-retry-cross-user-dev",
            "reason_codes": ["sandbox_startup_loss"],
            "max_replacements": 4,
            "spend_ceiling_usd": "1.00",
        },
        headers=as_user("dev-dev"),
    )

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == (
        "only the owner retries a run group someone else launched"
    )
