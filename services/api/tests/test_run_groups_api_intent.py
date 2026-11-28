"""Public run-group submission and read contracts (Ticket 154)."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import httpx
import pytest
import sqlalchemy as sa
from run_groups_api_support import (
    USER,
    _benchmark,
    _children,
    _comparison,
    _group_count,
    _lanes,
    _listed_codex,
    _oauth_credential,
    _request,
    _request_with_retry,
    _stub_lane_reasons,
    _versioned_codex_launch,
    schedule_automatic_run_group_retries,
)
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_jobs_api import _store_openrouter_list

from ge_api.db.tables import (
    EnvironmentImage,
    Job,
    JobCredential,
    JobSubmission,
    RunGroup,
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptExecution,
    RunGroupAttemptRetryRequest,
    RunGroupOperatorRetryRequest,
    RunGroupTarget,
    Task,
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
)
from ge_api.services.run_groups import (
    RunGroupRefused,
)
from ge_api.testing import (
    allow_only_lanes,
    as_user,
    view_of,
)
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
    del fake_catalogs
    dataset_id, tasks = await _benchmark(session, count=1)
    credential = await client.post(
        "/settings/credentials",
        json={
            "provider": "openai",
            "kind": "api_key",
            "label": "group_auto_selection",
            "secret": "sk-proj-" + "A7zQp9m" * 7,
        },
        headers=as_user(USER),
    )
    assert credential.status_code == 201, credential.text
    await _listed_codex(
        session, credential.json()["credential_id"], slugs=["gpt-5.4-mini"]
    )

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
                    "label": "missing_group_model",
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
    stale = _oauth_credential(label="main_sub_old", revoked=invalid == "revoked")
    if invalid == "other-owner":
        stale.user_id = "dev-admin"
    fresh = _oauth_credential(label="main_sub", default=True)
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

    original = _oauth_credential(label="original_oauth")
    if invalid == "revoked":
        original.revoked_at = datetime.now(UTC)
    elif invalid == "expired":
        original.provider = CredentialProvider.ANTHROPIC
        original.hint = "claude"
        original.expires_at = datetime.now(UTC) - timedelta(minutes=1)
    elif invalid == "unsupported":
        original.provider = CredentialProvider.OPENROUTER
    else:
        original.user_id = "dev-admin"
    alternative = _oauth_credential(label="saved_api_key", default=True)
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


@pytest.mark.parametrize(
    "provider", [CredentialProvider.OPENAI, CredentialProvider.XAI]
)
async def test_retry_keeps_an_expired_refreshable_sign_in(session, users, provider):
    """Retry keeps the original sign-in for its launch-time refresh."""
    from ge_api.services.credentials import reresolve_for_retry

    original = _oauth_credential(label="original_oauth")
    original.provider = provider
    original.hint = "codex" if provider == CredentialProvider.OPENAI else "grok"
    original.expires_at = datetime.now(UTC) - timedelta(minutes=1)
    alternative = _oauth_credential(label="different_default", default=True)
    session.add_all([original, alternative])
    await session.flush()

    bindings = [(CredentialRole.JUDGE, original.credential_id)]
    assert (
        await reresolve_for_retry(session, user_id=USER, bindings=bindings) == bindings
    )


async def test_retry_binding_retains_all_roles_despite_a_new_default(
    session, users
) -> None:
    from ge_api.services.credentials import reresolve_for_retry

    agent = _oauth_credential(label="agent")
    judge = _oauth_credential(label="judge")
    new_default = _oauth_credential(label="new_default", default=True)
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

    stale = _oauth_credential(label="main_sub", revoked=True)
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
        "refusal_count": 0,
        "total_count": 3,
    }
    assert body["progress"]["succeeded_count"] == 1
    assert body["progress"]["failed_count"] == 2
    assert body["progress"]["terminal_count"] == 3


@pytest.mark.parametrize("automatic_budget", [0, 1])
@pytest.mark.parametrize("grader_stage", [False, True])
async def test_http_retry_reports_credential_refusal_and_recovers_same_binding(
    client,
    api_app,
    session,
    users,
    automatic_budget,
    grader_stage,
) -> None:
    """An expired judge credential refuses the retry by name; once it is valid again
    the same request reruns the agent on the original binding and replays by key."""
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
    original.provider = CredentialProvider.ANTHROPIC
    original.hint = "claude"
    original.expires_at = datetime.now(UTC) - timedelta(minutes=1)
    alternative = _oauth_credential(label="different_default", default=True)
    session.add_all([original, alternative])
    await session.flush()
    original_id = original.credential_id
    source.credentials.append(
        JobCredential(role=CredentialRole.JUDGE, credential_id=original_id)
    )
    source.status = RunStatus.FAILED
    source.failure_stage = "grader" if grader_stage else "agent"
    source.failure_reason = (
        "capacity_unavailable" if grader_stage else "runner_transport"
    )
    if grader_stage:
        source.retained_output_ref = "cas:sha256:" + "a" * 64 + f":{source_id}"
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
                            if grader_stage
                            else "sandbox_startup_loss"
                        ],
                        "max_replacements": 1,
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
                    # An operator's retry reruns the agent, retained output or not.
                    assert replacement.harbor_job_config["agents"]
                    assert "source_jobs" not in replacement.harbor_job_config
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
    credential.provider = CredentialProvider.ANTHROPIC
    credential.hint = "claude"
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


@pytest.mark.parametrize("purged", [False, True])
async def test_automatic_retry_regrades_a_grader_stage_capacity_failure(
    client, session, users, purged
) -> None:
    """A grader retry requires retained output from an unpurged source."""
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
    if purged:
        await session.flush()
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == source_id)
            .values(purged_at=datetime.now(UTC))
            .execution_options(synchronize_session=False)
        )
        assert source.purged_at is None

    result = await schedule_automatic_run_group_retries(
        session, now=datetime.now(UTC), limit=10
    )

    if purged:
        assert (result.evaluated, result.created, result.refused) == (1, 0, 1)
        current = await session.scalar(sa.select(RunGroupAttemptCurrentExecution))
        assert current is not None and current.job_id == source_id
        assert (
            await session.scalar(
                sa.select(sa.func.count()).select_from(RunGroupAttemptRetryRequest)
            )
            == 0
        )
        assert (
            await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission))
            == 1
        )
        return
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


@pytest.mark.parametrize(
    ("source_reason", "source_case", "created"),
    [
        ("capacity_unavailable_quota_paced", "no-trial", 1),
        ("placement_no_capacity", "no-trial", 1),
        ("batch_job_failed", "no-trial", 0),
        ("grader_lowered_limit_failure", "no-trial", 0),
        ("capacity_unavailable", "failed-source", 0),
        ("capacity_unavailable", "missing-source-output", 0),
        ("capacity_unavailable", "verified-source", 1),
        ("capacity_unavailable", "failed-replacement", 0),
        ("capacity_unavailable", "missing-replacement-output", 0),
        ("capacity_unavailable", "verified-source-failed-replacement", 0),
        ("capacity_unavailable", "verified-source-missing-replacement-output", 0),
        ("capacity_unavailable", "different-ref", 0),
        ("capacity_unavailable", "invalid-ref", 0),
        ("capacity_unavailable", "wrong-owner", 0),
        ("capacity_unavailable", "missing-ref", 0),
        ("capacity_unavailable", "purged", 0),
        ("capacity_unavailable", "agent-stage", 0),
    ],
)
async def test_automatic_cas_retry_respects_prestart_and_retained_agent(
    client, session, users, source_reason, source_case, created
) -> None:
    """A missing source trial is allowed only for a pre-start grader failure."""
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request(dataset_id, tasks, key=f"prestart-{source_reason}-{source_case}")
    run = request["run"]
    assert isinstance(run, dict)
    run["n_attempts"] = 1
    run["automatic_retry"] = {"max_retries": 3, "spend_ceiling_usd": "0"}
    response = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert response.status_code == 202, response.text
    source = await session.get(
        JobSubmission, UUID(response.json()["children"][0]["job_id"])
    )
    source.status = RunStatus.FAILED
    source.failure_stage = "grader"
    source.failure_reason = "capacity_unavailable"
    source.failure_retryable = True
    source.retained_output_ref = "cas:sha256:" + "a" * 64 + f":{source.job_id}"
    first = await schedule_automatic_run_group_retries(
        session, now=datetime.now(UTC), limit=10
    )
    assert (first.evaluated, first.created) == (1, 1)
    current = await session.scalar(sa.select(RunGroupAttemptCurrentExecution))
    replacement = await session.get(JobSubmission, current.job_id)
    replacement.status = RunStatus.FAILED
    replacement.failure_stage = "grader"
    replacement.failure_reason = "capacity_unavailable"
    replacement.failure_retryable = True
    source.failure_reason = source_reason

    def retain(job: JobSubmission, payload: dict[str, object]) -> None:
        """Store the retained agent record against its originating job."""
        session.add(Job(job_id=job.job_id, n_total_trials=1, harbor_payload={}))
        session.add(
            Trial(
                trial_id=uuid4(),
                job_id=job.job_id,
                trial_name=f"trial-{job.job_id}",
                task_id=tasks[0].task_id,
                task_name=tasks[0].name,
                task_digest=tasks[0].digest,
                agent_name="nop",
                submitted_by=USER,
                credential_source=CredentialSource.UNKNOWN,
                harbor_payload=payload,
            )
        )

    if source_case == "different-ref":
        replacement.retained_output_ref = "cas:sha256:" + "b" * 64 + f":{source.job_id}"
    elif source_case == "invalid-ref":
        source.retained_output_ref = replacement.retained_output_ref = "cas:"
    elif source_case == "wrong-owner":
        source.retained_output_ref = replacement.retained_output_ref = (
            "cas:sha256:" + "a" * 64 + f":{uuid4()}"
        )
    elif source_case == "missing-ref":
        source.retained_output_ref = None
    elif source_case == "purged":
        source.purged_at = datetime.now(UTC)
    elif source_case == "agent-stage":
        source.failure_stage = "agent"
    elif source_case.startswith("verified-source-"):
        for retained_job in (source, replacement):
            payload: dict[str, object] = {"agent_result": {"n_input_tokens": 10}}
            if retained_job is replacement:
                if "failed-replacement" in source_case:
                    payload["_ge_attempt_failure"] = {
                        "phase": "agent",
                        "code": "agent_environment_error",
                    }
                else:
                    payload = {}
            retain(retained_job, payload)
    elif source_case != "no-trial":
        retained_job = (
            source
            if source_case.endswith("source") or source_case == "missing-source-output"
            else replacement
        )
        payload = {"agent_result": {"n_input_tokens": 10}}
        if source_case.startswith("failed"):
            payload["_ge_attempt_failure"] = {
                "phase": "agent",
                "code": "agent_environment_error",
            }
        elif source_case != "verified-source":
            payload = {}
        retain(retained_job, payload)

    second = await schedule_automatic_run_group_retries(
        session, now=datetime.now(UTC), limit=10
    )

    assert (second.evaluated, second.created, second.refused) == (
        1,
        created,
        1 - created,
    )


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
        label="agent_sub_revoked",
        secret_ref=f"test:{uuid4().hex}",
        fingerprint=uuid4().hex,
        hint="claude",
        revoked_at=datetime.now(UTC),
        is_default=False,
    )
    judge = _oauth_credential(label="judge_sub", default=True)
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
        },
        headers=as_user(USER),
    )

    assert response.status_code == 409, response.text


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


async def test_a_docker_task_whose_publish_started_is_held_on_the_docker_lane(
    client, session, users, monkeypatch
) -> None:
    """A held Docker task is created on the Docker lane, not rewritten to gcpbatch."""
    from ge_api.services.sandbox import ImagePublishPending

    dataset_id, tasks = await _benchmark(session, count=2)
    _stub_lane_reasons(monkeypatch, "docker", [])

    async def sandboxes(_selection, *, tasks, **_kwargs):
        return [
            ("docker", {}),
            ImagePublishPending(
                dataset="example",
                workflow_id="dataset-images/plain/example",
                run_id="run-7",
                environment_kwargs={},
                environment="docker",
            ),
        ]

    monkeypatch.setattr(
        "ge_api.routers.run_groups.resolve_run_group_sandboxes", sandboxes
    )
    request = _request(dataset_id, tasks, key="docker-held-task")
    request["run"]["sandbox"] = {"provider": "docker"}

    response = await client.post("/run-groups", json=request, headers=as_user(USER))

    assert response.status_code == 202, response.text
    held: dict[UUID, bool] = {}
    for child in response.json()["children"]:
        job = await session.get(JobSubmission, UUID(child["job_id"]))
        assert job is not None
        assert job.environment == "docker"
        held.setdefault(job.task_id, job.wait_reason == "image_publish")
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


async def test_a_launch_mixes_one_phase_and_two_phase_gcpbatch_tasks(
    client, session, users, monkeypatch
) -> None:
    """Review (PR 840): grading in place is decided per task, so a benchmark mixing a
    multi-step task with a regradable one launches instead of reading as two plans."""
    from ge_core.gcp_batch.manifest import GRADED_IN_PLACE

    dataset_id, tasks = await _benchmark(session, count=2)
    _stub_lane_reasons(monkeypatch, "gcpbatch", [])

    async def sandboxes(_selection, *, tasks, **_kwargs):
        """The first task grades in place; its sibling keeps two phases."""
        return [("gcpbatch", {GRADED_IN_PLACE: True}), ("gcpbatch", {})]

    monkeypatch.setattr(
        "ge_api.routers.run_groups.resolve_run_group_sandboxes", sandboxes
    )
    request = _request(dataset_id, tasks, key="gcpbatch-mixed-phases")
    request["run"]["sandbox"] = {"provider": "gcpbatch"}

    response = await client.post("/run-groups", json=request, headers=as_user(USER))

    assert response.status_code == 202, response.text
    in_place = {}
    for child in response.json()["children"]:
        job = await session.get(JobSubmission, UUID(child["job_id"]))
        assert job is not None
        in_place[job.task_id] = job.sandbox_graded_in_place
    assert in_place == {tasks[0].task_id: True, tasks[1].task_id: False}


async def test_a_launch_mixes_gpu_and_cpu_gcpbatch_tasks(
    client, session, users, monkeypatch
) -> None:
    """Each gcpbatch child boots its own VM, so a benchmark mixing a GPU task with a
    CPU one launches with per-task GPU rows instead of reading as two plans."""
    from ge_core.gcp_batch.manifest import BatchPhase

    dataset_id, tasks = await _benchmark(session, count=2)
    _stub_lane_reasons(monkeypatch, "gcpbatch", [])
    agent = BatchPhase.AGENT.value

    async def sandboxes(_selection, *, tasks, **_kwargs):
        """The first task declares one L4 for its agent, as `_task_gpus` writes it."""
        gpus = {agent: {"count": 1, "types": ["nvidia-l4"]}}
        return [("gcpbatch", {"gpus": gpus}), ("gcpbatch", {})]

    monkeypatch.setattr(
        "ge_api.routers.run_groups.resolve_run_group_sandboxes", sandboxes
    )
    request = _request(dataset_id, tasks, key="gcpbatch-mixed-gpus")
    request["run"]["sandbox"] = {"provider": "gcpbatch"}

    response = await client.post("/run-groups", json=request, headers=as_user(USER))

    assert response.status_code == 202, response.text
    gpus = {}
    for child in response.json()["children"]:
        job = await session.get(JobSubmission, UUID(child["job_id"]))
        assert job is not None
        await session.refresh(job, ["sandbox_gpus"])
        gpus[job.task_id] = [(row.phase, row.count) for row in job.sandbox_gpus]
    assert gpus == {tasks[0].task_id: [(agent, 1)], tasks[1].task_id: []}


async def test_a_launch_that_cannot_reach_task_storage_answers_503(
    client, session, users, api_app, monkeypatch
) -> None:
    """The 2026-10-11 launch 500: google-auth's TransportError while admission opened
    a task's view now answers 503 with a retry message."""
    from google.auth.exceptions import TransportError

    dataset_id, tasks = await _benchmark(session, count=1)
    _stub_lane_reasons(monkeypatch, "gcpbatch", [])

    @asynccontextmanager
    async def dropped(_storage, _digest):
        """The store's token refresh lost its route."""
        raise TransportError("No route to host")
        yield  # pragma: no cover - never reached

    monkeypatch.setattr("ge_api.services.sandbox.admission_view", dropped)
    monkeypatch.setattr(
        "ge_api.services.sandbox.preflight_reasons", lambda *_a, **_k: []
    )
    # Production's store is GCS; the test store answers as it would.
    monkeypatch.setattr(
        api_app.state.services.storage,
        "is_transient",
        lambda error: isinstance(error, TransportError),
    )
    request = _request(dataset_id, tasks, key="task-storage-unreachable")
    request["run"]["sandbox"] = {"provider": "gcpbatch"}

    response = await client.post("/run-groups", json=request, headers=as_user(USER))

    assert response.status_code == 503, response.text
    assert response.json() == {
        "detail": "Can't reach task storage right now; retry in a moment."
    }


async def test_gcpbatch_submit_never_starts_the_registry_liveness_probe(
    client, session, users, api_app, monkeypatch, tmp_path
) -> None:
    """Submit finishes with the registry probe never started: the liveness check is
    deferred to the worker's claim tick (427)."""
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
    probe_called = asyncio.Event()
    release_probe = asyncio.Event()

    async def blocked_liveness(refs: set[str]) -> set[str]:
        """Record the call, then block until the test releases it."""
        liveness_calls.append(refs)
        probe_called.set()
        await release_probe.wait()
        return set()

    api_app.state.image_liveness = blocked_liveness
    request = _request(dataset_id, tasks, key="gcpbatch-slow-liveness")
    request["run"]["sandbox"] = {"provider": "gcpbatch"}
    # Review finding shown invalid: no warm-up or drains are needed. They take the
    # session, not the app, so never reach `image_liveness`, and a cold submit that
    # starts the probe still fails this test (checked by mutating submit_group).
    post = asyncio.create_task(
        client.post("/run-groups", json=request, headers=as_user(USER))
    )
    probe_started = asyncio.create_task(probe_called.wait())
    try:
        # The probe blocks until released, so the POST finishing first proves submit
        # never waits on it.
        await asyncio.wait({post, probe_started}, return_when=asyncio.FIRST_COMPLETED)
        # Review finding shown invalid: a probe started inside submit, as a task or as
        # BackgroundTasks after the response, sets `called` before the POST ends
        # (checked by mutating submit_group). No timeout on purpose: a hung POST hangs
        # any API test alike, and a cap needs an incident (Code rule 12).
        assert post.done() and not probe_called.is_set(), "submit started the probe"
        response = post.result()
        assert response.status_code == 202, response.text
        assert liveness_calls == []
        [child] = response.json()["children"]
        assert child["stage"] == "checking_images"
        job = await session.get(JobSubmission, UUID(child["job_id"]))
        assert job is not None
        assert job.wait_reason == "sandbox_preflight"
    finally:
        release_probe.set()
        api_app.state.image_liveness = None
        probe_started.cancel()
        await asyncio.gather(post, probe_started, return_exceptions=True)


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


def _compaction_group(run: dict, compaction: dict[str, bool]) -> RunGroupSubmitRequest:
    """A run group request with each card's compaction choice."""
    return RunGroupSubmitRequest.model_validate(
        {
            "dataset_id": "5f0c1c0e-3f52-4c58-9d5e-3b1a2f0a7c11",
            "selection": {"mode": "all"},
            "idempotency_key": "compaction-digest",
            "run": {"sandbox": {"provider": "docker"}, **run, "compaction": compaction},
        }
    )


_GATEWAY_ORDER = {
    "agents": [],
    "targets": [
        {"harness": name, "provider_model_id": "sh-0123abcd-qwen"}
        for name in ("goose", "codex", "opencode")
    ],
    "gateway": "litellm",
}


def test_default_compaction_keeps_the_pre_upgrade_intent_digest() -> None:
    """Every card on is the default and stays out of the digest; a card off is intent,
    and which card is off matters."""
    default = _compaction_group(_GATEWAY_ORDER, {})
    digest = run_groups_service.request_intent_digest

    assert default.run.compaction == {}
    assert "compaction" not in run_groups_service._canonical_run_intent(default)["run"]
    # An explicit on is the default said aloud.
    assert digest(_compaction_group(_GATEWAY_ORDER, {"goose": True})) == digest(default)
    goose_off = _compaction_group(_GATEWAY_ORDER, {"goose": False})
    codex_off = _compaction_group(_GATEWAY_ORDER, {"codex": False})
    assert run_groups_service._canonical_run_intent(goose_off)["run"]["compaction"] == {
        "goose": False
    }
    assert len({digest(default), digest(goose_off), digest(codex_off)}) == 3


@pytest.mark.parametrize(
    ("run", "compaction"),
    [
        # opencode's row states no setting; swe-agent is not in the order.
        (_GATEWAY_ORDER, {"opencode": False}),
        (_GATEWAY_ORDER, {"swe-agent": False}),
        # A native run has no gateway route, so nothing is ever sent.
        ({"agents": ["goose"], "models": ["openai/gpt-5.5"]}, {"goose": False}),
    ],
)
def test_a_compaction_choice_that_cannot_apply_never_moves_the_digest(
    run: dict, compaction: dict[str, bool]
) -> None:
    """A card switched off that could never compact leaves the digest unchanged."""
    digest = run_groups_service.request_intent_digest

    assert digest(_compaction_group(run, compaction)) == digest(
        _compaction_group(run, {})
    )


async def test_run_group_refuses_a_non_positive_max_concurrency(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request(dataset_id, tasks, key="bad-cap")
    request["run"]["max_concurrency"] = 0

    response = await client.post("/run-groups", json=request, headers=as_user(USER))

    assert response.status_code == 422, response.text


async def test_a_launch_naming_the_retired_parallelism_field_is_refused(
    client, session, users
) -> None:
    """`run.parallelism` left with the AWS Batch lane; `max_concurrency` caps all."""
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request(dataset_id, tasks, key="retired-parallelism")
    request["run"]["parallelism"] = 2

    response = await client.post("/run-groups", json=request, headers=as_user(USER))

    assert response.status_code == 422, response.text
    assert "parallelism" in response.text
    assert await _group_count(session) == 0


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
        child.harbor_job_config["agents"][0]["kwargs"]
        == {"reasoning_effort": "high", "version": "0.156.1"}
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
    assert child.harbor_job_config["agents"][0]["kwargs"] == {
        "reasoning_effort": "high",
        "version": "0.155.0",
    }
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
    assert refused.json() == {
        "detail": "'0.156.1; curl evil' is not a cataloged codex release",
        "harness_version_refusal": {
            "code": "uncataloged_harness_version",
            "harness": "codex",
            "version": "0.156.1; curl evil",
        },
    }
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
    assert child.harbor_job_config["agents"][0]["kwargs"] == {
        "reasoning_effort": "high"
    }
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
    assert refused.json() == {
        "detail": "compared version 2: '0.153.0' is not a cataloged codex release",
        "harness_version_refusal": {
            "code": "uncataloged_harness_version",
            "harness": "codex",
            "version": "0.153.0",
            "comparison_run": 2,
        },
    }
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


async def _finish(session, group: dict) -> None:
    """Every child job of *group* finished, so Run again may start."""
    await session.execute(
        sa.update(JobSubmission)
        .where(
            JobSubmission.job_id.in_(
                [UUID(child["job_id"]) for child in group["children"]]
            )
        )
        .values(status=RunStatus.SUCCEEDED)
    )
    await session.commit()


async def test_run_again_of_a_comparison_sibling_reruns_the_whole_comparison(
    client, session, users, fake_catalogs, tmp_path, monkeypatch
) -> None:
    """Run again on one sibling launches every sibling again, linked under a new
    comparison and sharing its total concurrency as the first launch did."""
    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True
    )
    comparison_body = _comparison(
        request,
        "compare-rerun",
        {"harness_versions": {"codex": "0.156.1"}, "max_concurrency": 4},
        {"harness_versions": {"codex": "0.154.0"}, "max_concurrency": 4},
    )
    from test_skill_overlays_api import _skills, _upload

    from ge_api.services import skill_refinement

    await session.commit()
    uploaded = await _upload(client, _skills(tmp_path / "skills"), user=USER)
    assert uploaded.status_code == 201, uploaded.text
    overlay_id = UUID(uploaded.json()["overlay_id"])
    active = overlay_id

    async def resolve_active(db, principal, body):
        """Model the active pointer changing while retaining explicit saved overlays."""
        if body.run.skill_overlay_id or active is None:
            return body
        return body.model_copy(
            update={"run": body.run.model_copy(update={"skill_overlay_id": active})}
        )

    monkeypatch.setattr(skill_refinement, "benchmark_skill_default", resolve_active)
    created = await client.post(
        "/run-groups/comparisons",
        json=comparison_body,
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    first, second = created.json()["groups"]
    stored = await session.get(RunGroup, UUID(first["group_id"]))
    assert stored.launch_request["run"]["skill_overlay_id"] == str(overlay_id)
    active = None
    running = await client.post(
        f"/run-groups/{second['group_id']}/rerun",
        json={"idempotency_key": "compare-rerun-early"},
        headers=as_user(USER),
    )
    # One sibling done is not enough: the comparison reruns whole.
    await _finish(session, second)
    half = await client.post(
        f"/run-groups/{second['group_id']}/rerun",
        json={"idempotency_key": "compare-rerun-half"},
        headers=as_user(USER),
    )
    await _finish(session, first)

    again = await client.post(
        f"/run-groups/{second['group_id']}/rerun",
        json={"idempotency_key": "compare-rerun-again"},
        headers=as_user(USER),
    )
    replayed = await client.post(
        f"/run-groups/{second['group_id']}/rerun",
        json={"idempotency_key": "compare-rerun-again"},
        headers=as_user(USER),
    )

    assert running.status_code == 409 and half.status_code == 409, half.text
    assert "still going" in half.json()["detail"]
    assert again.status_code == 202, again.text
    rerun = again.json()
    assert rerun["comparison_id"] not in (None, created.json()["comparison_id"])
    assert rerun["targets"][0]["harness_version"] == "0.154.0"
    siblings = list(
        await session.scalars(
            sa.select(RunGroup)
            .where(RunGroup.comparison_id == UUID(rerun["comparison_id"]))
            .order_by(RunGroup.idempotency_key)
        )
    )
    assert [group.max_concurrency for group in siblings] == [2, 2]
    assert all(
        group.launch_request["run"]["skill_overlay_id"] == str(overlay_id)
        for group in siblings
    )
    assert rerun["group_id"] == str(siblings[1].group_id)
    assert replayed.json()["group_id"] == rerun["group_id"]
    assert await _group_count(session) == 4


async def test_run_again_of_a_comparison_lands_on_a_session_that_does_not_autoflush(
    client, session, users, fake_catalogs
) -> None:
    """Production sessions do not flush before a query (`db/session.py`), so each
    sibling's rerun marker has to be written before the route reads them back."""
    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True
    )
    created = await client.post(
        "/run-groups/comparisons",
        json=_comparison(
            request,
            "compare-noflush",
            {"harness_versions": {"codex": "0.156.1"}, "max_concurrency": 4},
            {"harness_versions": {"codex": "0.154.0"}, "max_concurrency": 4},
        ),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    for group in created.json()["groups"]:
        await _finish(session, group)
    session.sync_session.autoflush = False

    again = await client.post(
        f"/run-groups/{created.json()['groups'][0]['group_id']}/rerun",
        json={"idempotency_key": "compare-noflush-again"},
        headers=as_user(USER),
    )

    assert again.status_code == 202, again.text
    assert again.json()["comparison_id"] not in (None, created.json()["comparison_id"])
    assert await _group_count(session) == 4


async def test_use_latest_version_refuses_a_comparison_sibling(
    client, session, users, fake_catalogs
) -> None:
    """Siblings fail different tasks, so moving one sibling's failures alone would
    break the comparison; Use latest version refuses and points at Run again."""
    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True
    )
    created = await client.post(
        "/run-groups/comparisons",
        json=_comparison(
            request,
            "compare-latest",
            {"harness_versions": {"codex": "0.156.1"}, "max_concurrency": 4},
            {"harness_versions": {"codex": "0.154.0"}, "max_concurrency": 4},
        ),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    for group in created.json()["groups"]:
        await _finish(session, group)

    refused = await client.post(
        f"/run-groups/{created.json()['groups'][0]['group_id']}/rerun",
        json={"idempotency_key": "compare-latest-again", "scope": "newer_versions"},
        headers=as_user(USER),
    )

    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"] == (
        "a compared run moves to newer versions with its siblings; use Run again"
    )
    assert await _group_count(session) == 2


async def test_a_first_comparison_under_a_reruns_keys_is_not_the_rerun(
    client, session, users, fake_catalogs
) -> None:
    """A comparison first launched on purpose under a rerun's stored keys, with the
    very same launch, is what the submit step replays; Run again answers 409."""
    from ge_api.services.run_group_reruns import _rerun_key

    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True
    )
    versions = (
        {"harness_versions": {"codex": "0.156.1"}, "max_concurrency": 4},
        {"harness_versions": {"codex": "0.154.0"}, "max_concurrency": 4},
    )
    created = await client.post(
        "/run-groups/comparisons",
        json=_comparison(request, "compare-source", *versions),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    bound = _rerun_key(UUID(created.json()["comparison_id"]), "again")
    twin = await client.post(
        "/run-groups/comparisons",
        json=_comparison(request, bound, *versions),
        headers=as_user(USER),
    )
    assert twin.status_code == 202, twin.text
    for group in (*created.json()["groups"], *twin.json()["groups"]):
        await _finish(session, group)
    sibling = created.json()["groups"][1]["group_id"]

    again = await client.post(
        f"/run-groups/{sibling}/rerun",
        json={"idempotency_key": "again"},
        headers=as_user(USER),
    )
    genuine = await client.post(
        f"/run-groups/{sibling}/rerun",
        json={"idempotency_key": "another"},
        headers=as_user(USER),
    )

    assert again.status_code == 409, again.text
    assert "already used for another launch" in again.json()["detail"]
    assert genuine.status_code == 202, genuine.text
    assert await _group_count(session) == 6


async def test_run_again_of_a_dataset_subset_runs_the_same_tasks(
    client, session, users, fake_catalogs
) -> None:
    """A dataset subset reruns exactly the task ids it ran."""
    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True, count=3
    )
    picked = request("subset")["selection"]["task_ids"][:2]
    first = await client.post(
        "/run-groups",
        json=request("subset", selection={"mode": "subset", "task_ids": picked}),
        headers=as_user(USER),
    )
    assert first.status_code == 202, first.text
    await _finish(session, first.json())

    again = await client.post(
        f"/run-groups/{first.json()['group_id']}/rerun",
        json={"idempotency_key": "subset-again"},
        headers=as_user(USER),
    )

    assert again.status_code == 202, again.text
    assert again.json()["dataset_id"] == first.json()["dataset_id"]
    assert [child["task_id"] for child in again.json()["children"]] == [
        child["task_id"] for child in first.json()["children"]
    ]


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
        "compared version 2 runs the same harness releases and skills as an earlier one"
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


@pytest.mark.parametrize("field", ["max_concurrency"])
async def test_a_cap_below_the_version_count_is_refused_not_multiplied(
    client, session, users, fake_catalogs, field
) -> None:
    """Code review 64bb60d71: a total of 1 over 2 versions would run 2 at once."""
    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True
    )
    lane: dict[str, object] = {}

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
    both = {"agents": ["claude-code", "codex"], "agent_options": {}}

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
    real_reads = run_groups_service._calculated_reads

    async def counted(session, groups, **kwargs):
        """Record how many groups one calculation batches, then run the real one."""
        batches.append(len(groups))
        return await real_reads(session, groups, **kwargs)

    monkeypatch.setattr(run_groups_service, "_calculated_reads", counted)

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


@pytest.mark.parametrize("route", ["group", "comparison"])
async def test_a_launch_refreshes_a_sign_in_before_any_job_row_names_it(
    client, session, users, fake_catalogs, monkeypatch, route
) -> None:
    """A refresh locks the credential row on its own connection, which an earlier job
    row in the launch holds: 2026-11-01's 254-task launch waited on itself 600 s."""
    from ge_api.routers import run_groups as run_groups_router
    from ge_api.services import credentials as credentials_service
    from ge_core.harbor.continuation import task_continuation

    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True
    )
    sign_in = _oauth_credential(label="oai_main")
    # 4 h left: the short task's run fits inside the 1 h lead, the long one's does not.
    sign_in.expires_at = datetime.now(UTC) + timedelta(hours=4)
    session.add(sign_in)
    await session.flush()
    for version in ("0.156.1", "0.155.0", "0.154.0"):
        await _listed_codex(
            session,
            str(sign_in.credential_id),
            version=version,
            slugs=[("gpt-5.4-mini", ["low", "medium", "high", "xhigh"])],
        )
    tasks = (
        await session.scalars(
            sa.select(Task).where(Task.org == "ticket-154").order_by(Task.name)
        )
    ).all()
    timeouts = {tasks[0].archive_digest: 600, tasks[1].archive_digest: 36_000}

    async def continuations(_storage, archive_digests):
        """Each task's facts with its own agent timeout, so the two tasks differ."""
        return {
            digest: task_continuation({"agent": {"timeout_sec": timeouts[digest]}})
            for digest in archive_digests
        }

    monkeypatch.setattr(run_groups_router, "read_task_continuations", continuations)
    rows_at_refresh: list[int] = []

    async def staged(refresh_session, _store, *, credential_id, **_kwargs):
        """Record how many job rows already name the credential when it refreshes."""
        rows_at_refresh.append(
            await refresh_session.scalar(
                sa.select(sa.func.count())
                .select_from(JobCredential)
                .where(JobCredential.credential_id == credential_id)
            )
        )

    monkeypatch.setattr(credentials_service, "_stage_credential_refresh", staged)
    run = {"credential_id": str(sign_in.credential_id)}
    if route == "group":
        response = await client.post(
            "/run-groups", json=request("sign-in-group", run=run), headers=as_user(USER)
        )
    else:
        response = await client.post(
            "/run-groups/comparisons",
            json=_comparison(
                request,
                "sign-in-comparison",
                {**run, "harness_versions": {"codex": "0.156.1"}},
                {**run, "harness_versions": {"codex": "0.154.0"}},
            ),
            headers=as_user(USER),
        )

    assert response.status_code == 202, response.text
    assert rows_at_refresh == [0]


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
    await _store_openrouter_list(session)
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
        job.harbor_job_config["agents"][0]["kwargs"]
        == {"reasoning_effort": "high", "version": "0.156.1"}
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
    assert "awsbatch" not in lanes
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
        },
        headers=as_user("dev-dev"),
    )

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == (
        "only the owner retries a run group someone else launched"
    )


@pytest.mark.parametrize(
    ("gateway_url", "reachable"),
    [("http://34.1.2.3:4000", True), ("http://127.0.0.1:4000", False)],
)
async def test_a_group_child_is_handed_the_gateway_only_where_its_vm_can_dial_it(
    client, session, users, monkeypatch, fake_catalogs, gateway_url, reachable
) -> None:
    """1610: each child submits with the gateway lifecycle an unasked redirect needs,
    and without it where a cloud VM could not reach the gateway."""
    from ge_api.routers import run_groups as run_groups_router

    del fake_catalogs
    lifecycle = object()
    app = client._transport.app  # type: ignore[attr-defined]
    services = app.state.services
    app.state.services = replace(
        services,
        gateway_route_lifecycle=lifecycle,
        settings=services.settings.model_copy(
            update={
                "meter": services.settings.meter.model_copy(
                    update={"litellm_runtime_base_url": gateway_url}
                )
            }
        ),
    )
    dataset_id, tasks = await _benchmark(session, count=1)
    credential = await client.post(
        "/settings/credentials",
        json={
            "provider": "openai",
            "kind": "api_key",
            "label": "group_gateway_handoff",
            "secret": "sk-proj-" + "A7zQp9m" * 7,
        },
        headers=as_user(USER),
    )
    assert credential.status_code == 201, credential.text
    await _listed_codex(
        session, credential.json()["credential_id"], slugs=["gpt-5.4-mini"]
    )

    async def resolved_sandboxes(_selection, *, tasks, **_kwargs):
        """Resolve every child to GCP Batch, whatever lane the request named."""
        return [("gcpbatch", {"project_id": "p", "region": "r"}) for _ in tasks]

    handed = []
    real_submit = run_groups_router.submit_task_job

    async def spy(*args, **kwargs):
        """Record the gateway lifecycle each child is submitted with."""
        handed.append(kwargs["gateway_lifecycle"])
        return await real_submit(*args, **kwargs)

    _stub_lane_reasons(monkeypatch, "gcpbatch", [])
    monkeypatch.setattr(
        "ge_api.routers.run_groups.resolve_run_group_sandboxes", resolved_sandboxes
    )
    monkeypatch.setattr(run_groups_router, "submit_task_job", spy)
    response = await client.post(
        "/run-groups",
        json={
            "dataset_id": str(dataset_id),
            "selection": {"mode": "subset", "task_ids": [str(tasks[0].task_id)]},
            "idempotency_key": "gateway-handoff",
            "run": {
                "agents": ["codex"],
                "models": ["openai/gpt-5.4-mini"],
                # The request names Docker; the child's resolved lane is GCP Batch.
                "sandbox": {"provider": "docker"},
            },
        },
        headers=as_user(USER),
    )

    assert response.status_code == 202, response.text
    assert handed == [lifecycle if reachable else None]
