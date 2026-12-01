"""Public run-group submission and read contracts (Ticket 154)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import httpx
import pytest
import sqlalchemy as sa
from run_groups_api_support import (
    USER,
    _benchmark,
    _replacement_config,
    _request,
    _request_with_retry,
    _retry_policy,
    _retry_state,
    _RetryGatewayLifecycle,
    create_run_group_attempt_replacement,
    schedule_automatic_run_group_retries,
)
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.db.migration_retry import LOCK_NOT_AVAILABLE
from ge_api.db.tables import (
    Job,
    JobGatewayRoute,
    JobSubmission,
    RunGroup,
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptExecution,
    RunGroupAttemptInitialJob,
    RunGroupAttemptRetryRequest,
    RunGroupAttemptSlot,
    RunGroupSampleOrdinal,
    Task,
    Trial,
    User,
)
from ge_api.deps import get_session
from ge_api.services.run_group_retries import (
    AttemptRetryPolicy,
    AutomaticRetryBatchResult,
    RunGroupRetryPending,
    read_run_group_attempt_execution_history,
)
from ge_api.services.run_groups import (
    RunGroupNotFound,
    RunGroupRefused,
    cancel_run_group,
    read_run_group_attempt_slots,
)
from ge_api.testing import HANG_GUARD_S, as_user, statement_binds
from ge_core.models.market import CredentialSource
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus
from ge_core.retry_policy import (
    SystemErrorKind,
)


async def test_operator_retry_conceals_another_principals_group(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="operator-retry-private"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text

    response = await client.post(
        f"/run-groups/{created.json()['group_id']}/retry",
        json={
            "idempotency_key": "operator-retry-private-other",
            "reason_codes": ["sandbox_startup_loss"],
            "max_replacements": 4,
        },
        headers=as_user("dev-lab"),
    )

    assert response.status_code == 404, response.text


async def test_operator_retry_selects_a_model_failure(client, session, users) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="operator-retry-model-failure"),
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
    source.failure_reason = "model_execution"
    source.failure_retryable = False

    response = await client.post(
        f"/run-groups/{created.json()['group_id']}/retry",
        json={
            "idempotency_key": "operator-retry-model-failure-1",
            # Principal, 2026-09-18: "models are non deterministic one fail today
            # might be one that passes in 5 mins" -- a model failure is retryable.
            "reason_codes": ["platform_failure"],
            "max_replacements": 4,
        },
        headers=as_user(USER),
    )

    assert response.status_code == 202, response.text
    body = response.json()
    assert (body["affected_count"], body["created_count"]) == (4, 4)
    assert len(body["replacement_job_ids"]) == 4


async def test_operator_retry_selects_only_requested_retryable_reasons(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=3)
    created = await client.post(
        "/run-groups",
        # 194: max_retries=0 is an explicit choice here (the exhausted
        # precondition this test needs), not the platform default anymore.
        json=_request_with_retry(
            dataset_id,
            tasks,
            key="operator-retry-filter",
            max_retries=0,
            spend_ceiling="0",
        ),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    source_ids = [UUID(child["job_id"]) for child in created.json()["children"]]
    for source_id, reason in zip(
        source_ids,
        ["bundle_unavailable", "gateway_transport", "rate_limit"],
        strict=True,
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
    assert automatic == AutomaticRetryBatchResult(12, 0, 12, 0)

    sandbox = await client.post(
        f"/run-groups/{created.json()['group_id']}/retry",
        json={
            "idempotency_key": "operator-retry-filter-sandbox",
            "reason_codes": ["sandbox_startup_loss"],
            "max_replacements": 4,
        },
        headers=as_user(USER),
    )
    provider = await client.post(
        f"/run-groups/{created.json()['group_id']}/retry",
        json={
            "idempotency_key": "operator-retry-filter-provider",
            "reason_codes": ["transient_provider_5xx"],
            "max_replacements": 4,
        },
        headers=as_user(USER),
    )
    rate_limit = await client.post(
        f"/run-groups/{created.json()['group_id']}/retry",
        json={
            "idempotency_key": "operator-retry-filter-rate-limit",
            "reason_codes": ["rate_limit"],
            "max_replacements": 4,
        },
        headers=as_user(USER),
    )

    assert sandbox.status_code == 202, sandbox.text
    assert provider.status_code == 202, provider.text
    assert sandbox.json()["affected_count"] == 4
    assert sandbox.json()["created_count"] == 4
    assert provider.json()["affected_count"] == 4
    assert provider.json()["created_count"] == 4
    assert rate_limit.status_code == 202, rate_limit.text
    assert rate_limit.json()["affected_count"] == 4
    assert rate_limit.json()["created_count"] == 4
    assert set(sandbox.json()["replacement_job_ids"]).isdisjoint(
        provider.json()["replacement_job_ids"]
    )
    assert set(rate_limit.json()["replacement_job_ids"]).isdisjoint(
        sandbox.json()["replacement_job_ids"] + provider.json()["replacement_job_ids"]
    )


async def test_concurrent_operator_retry_replay_returns_one_replacement_set(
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
        ) as setup_client:
            created = await setup_client.post(
                "/run-groups",
                json=_request(dataset_id, tasks, key="operator-retry-race"),
                headers=as_user(USER),
            )
        assert created.status_code == 202, created.text
        async with factory.begin() as evidence:
            source = await evidence.get(
                JobSubmission, UUID(created.json()["children"][0]["job_id"])
            )
            assert source is not None
            source.status = RunStatus.FAILED
            source.terminal_status = RunStatus.FAILED
            source.failure_stage = "agent"
            source.failure_reason = "bundle_unavailable"
            source.failure_retryable = True
        request = {
            "idempotency_key": "operator-retry-race-1",
            "reason_codes": ["sandbox_startup_loss"],
            "max_replacements": 4,
        }
        path = f"/run-groups/{created.json()['group_id']}/retry"
        async with (
            httpx.AsyncClient(transport=transport, base_url="http://testserver") as one,
            httpx.AsyncClient(transport=transport, base_url="http://testserver") as two,
        ):
            first, second = await asyncio.gather(
                one.post(path, json=request, headers=as_user(USER)),
                two.post(path, json=request, headers=as_user(USER)),
            )
    finally:
        api_app.dependency_overrides[get_session] = previous

    assert first.status_code == 202, first.text
    assert second.status_code == 202, second.text
    assert sorted([first.json()["replayed"], second.json()["replayed"]]) == [
        False,
        True,
    ]
    assert {**first.json(), "replayed": False} == {
        **second.json(),
        "replayed": False,
    }


async def test_cancelled_failed_group_does_not_automatically_retry(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request_with_retry(
        dataset_id,
        tasks,
        key="cancelled-failed-auto-retry",
        max_retries=1,
        spend_ceiling="1",
    )
    created = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert created.status_code == 202, created.text
    group_id = UUID(created.json()["group_id"])
    source_id = UUID(created.json()["children"][0]["job_id"])
    source = await session.get(JobSubmission, source_id)
    assert source is not None
    source.status = RunStatus.FAILED
    source.terminal_status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    await session.flush()

    cancelled = await client.post(
        f"/run-groups/{group_id}/cancel", headers=as_user(USER)
    )
    result = await schedule_automatic_run_group_retries(
        session, now=datetime.now(UTC), limit=10
    )

    assert cancelled.status_code == 202, cancelled.text
    await session.refresh(source)
    assert source.cancel_requested_at is not None
    assert result == AutomaticRetryBatchResult(0, 0, 0, 0)
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission)) == 1
    )


async def test_a_trial_left_running_by_a_group_cancel_is_not_retried_when_it_fails(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request_with_retry(
        dataset_id,
        tasks,
        key="cancel-then-running-fails",
        max_retries=1,
        spend_ceiling="1",
    )
    created = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert created.status_code == 202, created.text
    group_id = UUID(created.json()["group_id"])
    source_id = UUID(created.json()["children"][0]["job_id"])
    source = await session.get(JobSubmission, source_id)
    assert source is not None
    # Launched: harbor_process writes its pid, so the cancel lets it finish.
    source.status = RunStatus.RUNNING
    source.external_ref = "48213"
    await session.flush()
    cancelled = await client.post(
        f"/run-groups/{group_id}/cancel", headers=as_user(USER)
    )
    assert cancelled.status_code == 202, cancelled.text
    await session.refresh(source)
    assert source.cancel_requested_at is None

    source.status = RunStatus.FAILED
    source.terminal_status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    await session.flush()
    before = await client.get(f"/run-groups/{group_id}/lineage", headers=as_user(USER))
    result = await schedule_automatic_run_group_retries(
        session, now=datetime.now(UTC), limit=10
    )

    assert before.status_code == 200, before.text
    # The scheduler retries nothing in a cancelled group; retrying the group itself
    # reruns the failure under its own reason.
    assert {
        (item["automatic_retry_state"], item["operator_retry_reason"])
        for item in before.json()["items"]
    } == {("not_applicable", "sandbox_startup_loss")}
    assert result.created == 0
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission)) == 1
    )
    state = await client.get(
        f"/run-groups/{group_id}/retry-state", headers=as_user(USER)
    )
    assert state.status_code == 200, state.text
    assert state.json()["retryable_count"] == len(before.json()["items"])
    lineage = await client.get(f"/run-groups/{group_id}/lineage", headers=as_user(USER))
    assert lineage.status_code == 200, lineage.text
    assert {
        (item["automatic_retry_state"], item["operator_retry_reason"])
        for item in lineage.json()["items"]
    } == {("evaluated", "sandbox_startup_loss")}


async def test_an_operator_retry_of_a_cancelled_group_reruns_a_later_failure(
    client, session, users
) -> None:
    """A trial the cancel let finish that then failed is offered and rerun when the
    cancelled group is retried, and the group reopens."""
    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="cancel-then-operator-retry"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    group_id = created.json()["group_id"]
    source = await session.get(
        JobSubmission, UUID(created.json()["children"][0]["job_id"])
    )
    assert source is not None
    # Launched (harbor_process writes its pid), so the cancel lets it finish.
    source.status = RunStatus.RUNNING
    source.external_ref = "48213"
    await session.flush()
    cancelled = await client.post(
        f"/run-groups/{group_id}/cancel", headers=as_user(USER)
    )
    assert cancelled.status_code == 202, cancelled.text
    source.status = RunStatus.FAILED
    source.terminal_status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "agent_execution"
    source.failure_retryable = False
    await session.flush()

    state = await client.get(
        f"/run-groups/{group_id}/retry-state", headers=as_user(USER)
    )
    slots = state.json()["retryable_count"]
    assert slots > 0
    retried = await client.post(
        f"/run-groups/{group_id}/retry",
        json={
            "idempotency_key": "cancelled-group-operator-retry",
            "max_replacements": 4,
        },
        headers=as_user(USER),
    )

    assert retried.status_code == 202, retried.text
    # The retry takes exactly the slots retry-state offered, and reopens the group.
    assert retried.json()["affected_count"] == slots
    assert retried.json()["created_count"] == slots
    assert retried.json()["skipped_reasons"] == {}
    group = await session.get(RunGroup, UUID(group_id))
    assert group is not None
    await session.refresh(group)
    assert group.cancel_requested_at is None


async def test_automatic_retry_clones_fresh_unactivated_gateway_intent(
    client, session, users
) -> None:
    """A replacement gets its own unactivated route, alias and secret path."""
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request(dataset_id, tasks, key="automatic-retry-gateway")
    run = request["run"]
    assert isinstance(run, dict)
    run["n_attempts"] = 1
    run["automatic_retry"] = {
        "max_retries": 1,
        "spend_ceiling_usd": "0",
    }
    response = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert response.status_code == 202, response.text
    source_id = UUID(response.json()["children"][0]["job_id"])
    source = await session.get(JobSubmission, source_id)
    assert source is not None
    source.status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    source.gateway_route = JobGatewayRoute(
        gateway_id="https://gateway.example",
        key_alias=f"ge-job-{source_id}",
        model="openrouter/example/model",
        protocol="openai_compatible",
        token_id="predecessor-token",
        secret_ref=f"secret://gateway/{source_id}",
    )
    lifecycle = _RetryGatewayLifecycle()

    result = await schedule_automatic_run_group_retries(
        session,
        now=datetime.now(UTC),
        limit=10,
        gateway_route_lifecycle=lifecycle,
    )

    assert result.created == 1
    current = await session.scalar(sa.select(RunGroupAttemptCurrentExecution))
    assert current is not None
    route = await session.get(JobGatewayRoute, current.job_id)
    assert route is not None
    assert route.key_alias == f"ge-job-{current.job_id}"
    assert route.secret_ref == lifecycle.secret_ref(current.job_id)
    assert route.token_id is None
    assert route.model == "openrouter/example/model"
    assert route.protocol == "openai_compatible"


async def test_automatic_retry_refuses_a_self_hosted_alias_no_longer_served(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request(dataset_id, tasks, key="automatic-retry-self-hosted")
    run = request["run"]
    assert isinstance(run, dict)
    run["n_attempts"] = 1
    run["automatic_retry"] = {"max_retries": 1, "spend_ceiling_usd": "0"}
    response = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert response.status_code == 202, response.text
    source_id = UUID(response.json()["children"][0]["job_id"])
    source = await session.get(JobSubmission, source_id)
    assert source is not None
    source.status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    # The endpoint that served this alias is gone (revoked, silent, or unlisted).
    source.gateway_route = JobGatewayRoute(
        gateway_id="https://gateway.example",
        key_alias=f"ge-job-{source_id}",
        model="sh-deadbeef-gone",
        protocol="openai_compatible",
        token_id="predecessor-token",
        secret_ref=f"secret://gateway/{source_id}",
    )

    result = await schedule_automatic_run_group_retries(
        session,
        now=datetime.now(UTC),
        limit=10,
        gateway_route_lifecycle=_RetryGatewayLifecycle(),
    )

    assert (result.created, result.refused) == (0, 1)
    refused = await session.scalar(
        sa.select(RunGroupAttemptExecution).where(
            RunGroupAttemptExecution.automatic_retry_decision == "replacement_refused"
        )
    )
    assert refused is not None
    assert refused.automatic_retry_error == (
        "self-hosted model is no longer served by one of your connected endpoints"
    )
    assert await session.scalar(sa.select(JobGatewayRoute.job_id)) == source_id


@pytest.mark.parametrize(
    ("current", "outcome"),
    [
        ({"temperature": 0.6}, (1, 0)),
        ({"temperature": 1.0}, (0, 1)),
    ],
)
async def test_automatic_retry_keeps_frozen_sampling_and_refuses_once_it_changed(
    client, session, users, current: dict[str, float], outcome: tuple[int, int]
) -> None:
    """The clone copies the source route's sampling; a model whose values differ
    from the frozen ones refuses the replacement."""
    from ge_api.db.tables import EndpointModel, ModelEndpoint
    from ge_core.models.self_hosted import EndpointAccess, EndpointStatus

    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request(dataset_id, tasks, key=f"automatic-retry-sampling-{outcome[0]}")
    run = request["run"]
    assert isinstance(run, dict)
    run["n_attempts"] = 1
    run["automatic_retry"] = {"max_retries": 1, "spend_ceiling_usd": "0"}
    response = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert response.status_code == 202, response.text
    source_id = UUID(response.json()["children"][0]["job_id"])
    source = await session.get(JobSubmission, source_id)
    assert source is not None
    now = datetime.now(UTC)
    # The rows a refresh writes for a connected public endpoint and one model.
    endpoint = ModelEndpoint(
        user_id=USER,
        label="studio",
        access=EndpointAccess.PUBLIC_URL,
        public_url="https://models.example.com",
        status=EndpointStatus.CONNECTED,
        last_seen_at=now,
        last_probe_at=now,
    )
    session.add(endpoint)
    await session.flush()
    alias = f"sh-{endpoint.endpoint_id.hex[:8]}-model"
    session.add(
        EndpointModel(
            endpoint_id=endpoint.endpoint_id,
            model_id="model",
            display_name="Model",
            gateway_alias=alias,
            seen_at=now,
            sampling=current,
        )
    )
    source.status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    source.gateway_route = JobGatewayRoute(
        gateway_id="https://gateway.example",
        key_alias=f"ge-job-{source_id}",
        model=alias,
        model_sampling={"temperature": 0.6},
        protocol="openai_compatible",
        token_id="predecessor-token",
        secret_ref=f"secret://gateway/{source_id}",
    )

    result = await schedule_automatic_run_group_retries(
        session,
        now=now,
        limit=10,
        gateway_route_lifecycle=_RetryGatewayLifecycle(),
    )

    assert (result.created, result.refused) == outcome
    if result.created:
        current_execution = await session.scalar(
            sa.select(RunGroupAttemptCurrentExecution)
        )
        assert current_execution is not None
        route = await session.get(JobGatewayRoute, current_execution.job_id)
        assert route is not None and route.model_sampling == {"temperature": 0.6}
    else:
        refused = await session.scalar(
            sa.select(RunGroupAttemptExecution).where(
                RunGroupAttemptExecution.automatic_retry_decision
                == "replacement_refused"
            )
        )
        assert refused is not None
        assert refused.automatic_retry_error == (
            f"self-hosted model {alias} sampling changed from temperature 0.6 "
            "to temperature 1; submit a new run"
        )


async def test_refused_automatic_candidate_does_not_block_a_sibling(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=2)
    request = _request(dataset_id, tasks, key="automatic-retry-isolation")
    run = request["run"]
    assert isinstance(run, dict)
    run["n_attempts"] = 1
    run["automatic_retry"] = {
        "max_retries": 1,
        "spend_ceiling_usd": "0",
    }
    response = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert response.status_code == 202, response.text
    source_ids = [UUID(child["job_id"]) for child in response.json()["children"]]
    sources = [await session.get(JobSubmission, job_id) for job_id in source_ids]
    assert all(source is not None for source in sources)
    for source in sources:
        assert source is not None
        source.status = RunStatus.FAILED
        source.failure_stage = "agent"
        source.failure_reason = "runner_transport"
        source.failure_retryable = True
    assert sources[0] is not None
    sources[0].harbor_job_config = {"agents": [], "n_attempts": 1}

    result = await schedule_automatic_run_group_retries(
        session, now=datetime.now(UTC), limit=10
    )

    assert (result.evaluated, result.created, result.refused) == (2, 1, 1)
    decisions = set(
        await session.scalars(
            sa.select(RunGroupAttemptExecution.automatic_retry_decision).where(
                RunGroupAttemptExecution.attempt_number == 0
            )
        )
    )
    assert decisions == {"scheduled", "replacement_refused"}
    refused = await session.scalar(
        sa.select(RunGroupAttemptExecution).where(
            RunGroupAttemptExecution.automatic_retry_decision == "replacement_refused"
        )
    )
    assert refused is not None
    assert refused.automatic_retry_error == (
        "retry source has no frozen spend denominator"
    )


async def test_automatic_retry_ignores_model_execution_failure(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request(dataset_id, tasks, key="automatic-retry-model-failure")
    run = request["run"]
    assert isinstance(run, dict)
    run["n_attempts"] = 1
    run["automatic_retry"] = {
        "max_retries": 1,
        "spend_ceiling_usd": "1",
    }
    response = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert response.status_code == 202, response.text
    source_id = UUID(response.json()["children"][0]["job_id"])
    source = await session.get(JobSubmission, source_id)
    assert source is not None
    source.status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "agent_execution"
    source.failure_retryable = True

    result = await schedule_automatic_run_group_retries(
        session, now=datetime.now(UTC), limit=10
    )

    assert result.evaluated == 0
    assert result.held == ()
    execution = await session.scalar(
        sa.select(RunGroupAttemptExecution).where(
            RunGroupAttemptExecution.job_id == source_id
        )
    )
    assert execution is not None
    assert execution.automatic_retry_decision is None


async def test_a_packed_source_with_one_decided_slot_is_decided_not_held(
    client, session, users
) -> None:
    """A refusal that decided one slot of a packed source leaves the other slot for the
    next evaluation to decide; no lock held it, so a finish never waits on it."""
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request(dataset_id, tasks, key="automatic-retry-half-decided")
    run = request["run"]
    assert isinstance(run, dict)
    run["n_attempts"] = 2
    run["automatic_retry"] = {"max_retries": 1, "spend_ceiling_usd": "1"}
    response = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert response.status_code == 202, response.text
    source_id = UUID(response.json()["children"][0]["job_id"])
    source = await session.get(JobSubmission, source_id)
    assert source is not None
    source.status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    now = datetime.now(UTC)
    decided, undecided = (
        await session.scalars(
            sa.select(RunGroupAttemptExecution)
            .where(RunGroupAttemptExecution.job_id == source_id)
            .order_by(RunGroupAttemptExecution.slot_id)
        )
    ).all()
    decided.automatic_retry_decision = "replacement_refused"
    decided.automatic_retry_error = "refused by an operator"
    decided.automatic_retry_evaluated_at = now
    await session.flush()

    result = await schedule_automatic_run_group_retries(session, now=now, limit=10)

    assert (result.sources, result.held) == ((source_id,), ())
    await session.refresh(undecided)
    assert undecided.automatic_retry_decision == "scheduled"


async def test_a_start_pass_decides_an_owed_source_once_and_then_writes_nothing(
    client, session, users
) -> None:
    """The pass a control worker runs at start decides a failed source no finish
    decided; a second start with nothing owed leaves every row as it was."""
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request(dataset_id, tasks, key="automatic-retry-start-pass")
    run = request["run"]
    assert isinstance(run, dict)
    run["automatic_retry"] = {"max_retries": 1, "spend_ceiling_usd": "1"}
    response = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert response.status_code == 202, response.text
    source_id = UUID(response.json()["children"][0]["job_id"])
    source = await session.get(JobSubmission, source_id)
    assert source is not None
    source.status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    await session.flush()
    now = datetime.now(UTC)

    async def stored() -> tuple[list[tuple[object, ...]], int]:
        """Every retry decision column and the job count, as the database holds them."""
        decisions = await session.execute(
            sa.select(
                RunGroupAttemptExecution.job_id,
                RunGroupAttemptExecution.automatic_retry_decision,
                RunGroupAttemptExecution.automatic_retry_evaluated_at,
                RunGroupAttemptExecution.automatic_retry_error,
            ).order_by(RunGroupAttemptExecution.job_id)
        )
        count = await session.scalar(
            sa.select(sa.func.count()).select_from(JobSubmission)
        )
        return [tuple(row) for row in decisions], int(count or 0)

    jobs_before = (await stored())[1]
    first = await schedule_automatic_run_group_retries(session, now=now, limit=10)
    after_first = await stored()
    second = await schedule_automatic_run_group_retries(
        session, now=now + timedelta(seconds=60), limit=10
    )

    assert (first.sources, first.held) == ((source_id,), ())
    assert "scheduled" in {row[1] for row in after_first[0]}
    assert after_first[1] > jobs_before
    assert (second.sources, second.held) == ((), ())
    assert await stored() == after_first


@pytest.mark.parametrize("reason", ["runner_transport", "provider_unavailable"])
async def test_automatic_retry_refuses_a_source_with_retained_trials(
    client, session, users, reason
) -> None:
    """A packed run's kept trial may be another slot's success, so even a reason
    whose row allows a kept trial is refused here."""
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request(dataset_id, tasks, key=f"automatic-retry-retained-{reason}")
    run = request["run"]
    assert isinstance(run, dict)
    run["n_attempts"] = 2
    run["automatic_retry"] = {
        "max_retries": 1,
        "spend_ceiling_usd": "1",
    }
    response = await client.post("/run-groups", json=request, headers=as_user(USER))
    source_id = UUID(response.json()["children"][0]["job_id"])
    source = await session.get(JobSubmission, source_id)
    assert source is not None
    source.status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = reason
    source.failure_retryable = True
    session.add(Job(job_id=source_id, harbor_payload={}))
    session.add(
        Trial(
            trial_id=uuid4(),
            job_id=source_id,
            trial_name="retained-success",
            task_id=tasks[0].task_id,
            task_name=tasks[0].name,
            task_digest=tasks[0].digest,
            agent_name="nop",
            submitted_by=USER,
            credential_source=CredentialSource.UNKNOWN,
            harbor_payload={},
        )
    )

    result = await schedule_automatic_run_group_retries(
        session, now=datetime.now(UTC), limit=10
    )

    assert (result.evaluated, result.created, result.refused) == (2, 0, 2)
    decisions = tuple(
        await session.scalars(
            sa.select(RunGroupAttemptExecution.automatic_retry_decision).where(
                RunGroupAttemptExecution.job_id == source_id
            )
        )
    )
    assert decisions == ("replacement_refused", "replacement_refused")
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(JobSubmission)
            .where(JobSubmission.job_id != source_id)
        )
        == 0
    )


@pytest.mark.parametrize(
    ("reason", "outcome"),
    [("provider_unavailable", (1, 1, 0)), ("runner_transport", (1, 0, 1))],
)
async def test_a_provider_outage_replaces_a_one_slot_run_that_kept_its_trial(
    client, session, users, reason, outcome
) -> None:
    """xAI's 525 (2026-11-09) ended runs that had kept a trial; a provider outage
    still retries, while a reason whose row does not allow it is refused."""
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request_with_retry(
        dataset_id,
        tasks,
        key=f"automatic-retry-kept-trial-{reason}",
        max_retries=1,
        spend_ceiling="1",
    )
    run = request["run"]
    assert isinstance(run, dict)
    run["n_attempts"] = 1
    response = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert response.status_code == 202, response.text
    source_id = UUID(response.json()["children"][0]["job_id"])
    source = await session.get(JobSubmission, source_id)
    assert source is not None
    # As the worker writes a Batch agent record whose run Harbor ended on a 5xx.
    source.status = RunStatus.FAILED
    source.terminal_status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = reason
    source.failure_retryable = True
    session.add(Job(job_id=source_id, harbor_payload={}))
    session.add(
        Trial(
            trial_id=uuid4(),
            job_id=source_id,
            trial_name="failed-on-provider-525",
            task_id=tasks[0].task_id,
            task_name=tasks[0].name,
            task_digest=tasks[0].digest,
            agent_name="nop",
            submitted_by=USER,
            credential_source=CredentialSource.UNKNOWN,
            harbor_payload={
                "exception_info": {
                    "exception_type": "ApiOverloadedError",
                    "exception_message": "API error (status 525 <none>)",
                }
            },
        )
    )
    await session.flush()

    result = await schedule_automatic_run_group_retries(
        session, now=datetime.now(UTC), limit=10
    )

    assert (result.evaluated, result.created, result.refused) == outcome
    execution = await session.scalar(
        sa.select(RunGroupAttemptExecution).where(
            RunGroupAttemptExecution.job_id == source_id
        )
    )
    assert execution is not None
    expected = "scheduled" if outcome[1] else "replacement_refused"
    assert execution.automatic_retry_decision == expected


async def test_automatic_retry_refuses_a_source_on_a_retired_lane(
    client, session, users
) -> None:
    """A failed group job stored on a lane that has since left (prod's ec2 rows) gets
    no replacement: one would copy the lane and wait for a worker nobody runs."""
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request_with_retry(
        dataset_id,
        tasks,
        key="automatic-retry-retired-lane",
        max_retries=1,
        spend_ceiling="1",
    )
    created = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert created.status_code == 202, created.text
    source_id = UUID(created.json()["children"][0]["job_id"])
    source = await session.get(JobSubmission, source_id)
    assert source is not None
    # As the EC2 lane wrote it (2026-10-03): a sized instance and no GCP estate.
    source.environment = "ec2"
    source.sandbox_project_id = None
    source.sandbox_region = None
    source.sandbox_machine_type = "m7i-flex.xlarge"
    source.sandbox_vcpus = 4
    source.sandbox_memory_mib = 10240
    source.sandbox_disk_gib = 100
    source.status = RunStatus.FAILED
    source.terminal_status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    await session.flush()

    result = await schedule_automatic_run_group_retries(
        session, now=datetime.now(UTC), limit=10
    )

    executions = list(
        await session.scalars(
            sa.select(RunGroupAttemptExecution).where(
                RunGroupAttemptExecution.job_id == source_id
            )
        )
    )
    # The one job carries every sample slot of its task, and each is refused.
    assert executions
    assert result == AutomaticRetryBatchResult(len(executions), 0, 0, len(executions))
    assert {
        (execution.automatic_retry_decision, execution.automatic_retry_error)
        for execution in executions
    } == {("replacement_refused", "the ec2 lane is retired: no worker runs it")}
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission)) == 1
    )


async def test_automatic_retry_rolls_back_a_partially_affordable_source(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request(dataset_id, tasks, key="automatic-retry-atomic-budget")
    run = request["run"]
    assert isinstance(run, dict)
    run["n_attempts"] = 2
    run["automatic_retry"] = {
        "max_retries": 1,
        "spend_ceiling_usd": "0.7",
    }
    response = await client.post("/run-groups", json=request, headers=as_user(USER))
    source_id = UUID(response.json()["children"][0]["job_id"])
    source = await session.get(JobSubmission, source_id)
    assert source is not None
    source.status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    source.estimated_usd = 1.2

    result = await schedule_automatic_run_group_retries(
        session, now=datetime.now(UTC), limit=10
    )

    assert (result.evaluated, result.created, result.exhausted) == (2, 0, 2)
    current_ids = set(
        await session.scalars(sa.select(RunGroupAttemptCurrentExecution.job_id))
    )
    assert current_ids == {source_id}
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission)) == 1
    )


# Review finding shown invalid (lookup results unchecked): this test checks the binds; a
# lookup that returns nothing or raises failed the landed-job and regrade verdict tests
# that drained through `follow_comparisons`; STA-107 deleted them.
@pytest.mark.parametrize("kept", [False, True])
async def test_automatic_retry_binds_as_many_parameters_for_any_source_size(
    client, session, users, kept
) -> None:
    """The scheduler binds a source's slots as one array, so a three-slot source binds
    no more parameters per statement than a one-slot source, scheduled or refused."""
    dataset_id, tasks = await _benchmark(session, count=1)

    async def binds(slots: int) -> dict[str, int]:
        """The most parameters each statement bound while the scheduler decided a failed
        source of *slots* slots, which kept a trial when *kept*."""
        request = _request(
            dataset_id, tasks, key=f"automatic-retry-binds-{kept}-{slots}"
        )
        run = request["run"]
        assert isinstance(run, dict)
        run["n_attempts"] = slots
        run["automatic_retry"] = {"max_retries": 1, "spend_ceiling_usd": "10"}
        response = await client.post("/run-groups", json=request, headers=as_user(USER))
        source_id = UUID(response.json()["children"][0]["job_id"])
        source = await session.get(JobSubmission, source_id)
        assert source is not None
        source.status = RunStatus.FAILED
        source.failure_stage = "agent"
        source.failure_reason = "runner_transport"
        source.failure_retryable = True
        if kept:
            session.add(Job(job_id=source_id, harbor_payload={}))
            session.add(
                Trial(
                    trial_id=uuid4(),
                    job_id=source_id,
                    trial_name="retained-success",
                    task_id=tasks[0].task_id,
                    task_name=tasks[0].name,
                    task_digest=tasks[0].digest,
                    agent_name="nop",
                    submitted_by=USER,
                    credential_source=CredentialSource.UNKNOWN,
                    harbor_payload={},
                )
            )
        await session.flush()
        with statement_binds(session) as bound:
            result = await schedule_automatic_run_group_retries(
                session, now=datetime.now(UTC), limit=10
            )
        made = 0 if kept else slots
        assert (result.evaluated, result.created, result.refused) == (
            slots,
            made,
            slots - made,
        )
        return bound

    one = await binds(1)
    three = await binds(3)

    # An expanding IN binds one parameter per id, so the larger source would bind more.
    assert {sql: n for sql, n in three.items() if n != one.get(sql)} == {}


async def test_automatic_retry_defers_when_a_source_slot_is_locked(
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
            request = _request(dataset_id, tasks, key="automatic-retry-slot-lock")
            run = request["run"]
            assert isinstance(run, dict)
            run["n_attempts"] = 2
            run["automatic_retry"] = {
                "max_retries": 1,
                "spend_ceiling_usd": "1",
            }
            created = await independent_client.post(
                "/run-groups", json=request, headers=as_user(USER)
            )
    finally:
        api_app.dependency_overrides[get_session] = previous
    assert created.status_code == 202, created.text
    source_id = UUID(created.json()["children"][0]["job_id"])
    async with factory.begin() as seed:
        source = await seed.get(JobSubmission, source_id)
        assert source is not None
        source.status = RunStatus.FAILED
        source.failure_stage = "agent"
        source.failure_reason = "runner_transport"
        source.failure_retryable = True

    async with factory() as blocker, blocker.begin():
        locked = await blocker.scalar(
            sa.select(RunGroupAttemptCurrentExecution)
            .where(RunGroupAttemptCurrentExecution.job_id == source_id)
            .limit(1)
            .with_for_update()
        )
        assert locked is not None
        async with factory.begin() as retry:
            result = await schedule_automatic_run_group_retries(
                retry, now=datetime.now(UTC), limit=10
            )

    assert result == AutomaticRetryBatchResult(0, 0, 0, 0)
    # The skip is reported, so the startup drain waits for the lock instead of ending.
    assert result.held == (source_id,)
    async with factory() as check:
        current_ids = set(
            await check.scalars(sa.select(RunGroupAttemptCurrentExecution.job_id))
        )
        decisions = set(
            await check.scalars(
                sa.select(RunGroupAttemptExecution.automatic_retry_decision)
            )
        )
        assert current_ids == {source_id}
        assert decisions == {None}
        assert (
            await check.scalar(sa.select(sa.func.count()).select_from(JobSubmission))
            == 1
        )
    async with factory.begin() as retry:
        later = await schedule_automatic_run_group_retries(
            retry, now=datetime.now(UTC), limit=10
        )
    assert (later.sources, later.held) == ((source_id,), ())


@pytest.mark.parametrize("competing_path", ["manual", "cancel"])
async def test_automatic_retry_defers_to_group_serialized_competing_paths(
    api_app, isolated_engine, competing_path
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
            created = await independent_client.post(
                "/run-groups",
                json=_request_with_retry(
                    dataset_id,
                    tasks,
                    key=f"automatic-retry-{competing_path}-lock",
                    max_retries=1,
                    spend_ceiling="1",
                ),
                headers=as_user(USER),
            )
    finally:
        api_app.dependency_overrides[get_session] = previous
    assert created.status_code == 202, created.text
    group_id = UUID(created.json()["group_id"])
    source_id = UUID(created.json()["children"][0]["job_id"])
    async with factory.begin() as seed:
        source = await seed.get(JobSubmission, source_id)
        assert source is not None
        source.status = RunStatus.FAILED
        source.terminal_status = RunStatus.FAILED
        source.failure_stage = "agent"
        source.failure_reason = "runner_transport"
        source.failure_retryable = True

    principal = Principal(user_id=USER, role=Role.CONTRIBUTOR)
    async with factory() as competitor:
        group = await competitor.scalar(
            sa.select(RunGroup).where(RunGroup.group_id == group_id).with_for_update()
        )
        assert group is not None
        async with factory.begin() as retry:
            # Review (2026-11-24), shown invalid: manual and cancel share
            # this one wait_for. The deadline belongs to that call, and the
            # [manual] reruns cover the line both parameters use.
            result = await asyncio.wait_for(
                schedule_automatic_run_group_retries(
                    retry, now=datetime.now(UTC), limit=10
                ),
                timeout=HANG_GUARD_S,
            )
        assert result == AutomaticRetryBatchResult(0, 0, 0, 0)
        assert result.held == (source_id,)
        if competing_path == "manual":
            slot = await competitor.scalar(
                sa.select(RunGroupAttemptSlot).where(
                    RunGroupAttemptSlot.group_id == group_id
                )
            )
            assert slot is not None
            await create_run_group_attempt_replacement(
                competitor,
                slot.slot_id,
                principal,
                idempotency_key="competing-manual-retry",
                policy=_retry_policy(1, "1"),
                now=datetime.now(UTC),
            )
            await competitor.commit()
        else:
            await cancel_run_group(competitor, group_id, principal)


async def _failed_retry_sources(
    api_app, factory, keys: list[str]
) -> list[tuple[UUID, UUID]]:
    """One committed retrying run group per key over one task, its source failed and
    retryable: (group id, source job id) per key."""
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
        """Give each request its own committed session."""
        async with factory() as db:
            try:
                yield db
                await db.commit()
            except Exception:
                await db.rollback()
                raise

    previous = api_app.dependency_overrides[get_session]
    api_app.dependency_overrides[get_session] = independent_session
    pairs = []
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api_app), base_url="http://testserver"
        ) as independent_client:
            for key in keys:
                created = await independent_client.post(
                    "/run-groups",
                    json=_request_with_retry(
                        dataset_id, tasks, key=key, max_retries=1, spend_ceiling="1"
                    ),
                    headers=as_user(USER),
                )
                assert created.status_code == 202, created.text
                body = created.json()
                pairs.append(
                    (UUID(body["group_id"]), UUID(body["children"][0]["job_id"]))
                )
    finally:
        api_app.dependency_overrides[get_session] = previous
    async with factory.begin() as seed:
        for _, source_id in pairs:
            source = await seed.get(JobSubmission, source_id)
            assert source is not None
            source.status = RunStatus.FAILED
            source.failure_stage = "agent"
            source.failure_reason = "runner_transport"
            source.failure_retryable = True
    return pairs


def _lock_timed_out(error: BaseException | None) -> bool:
    """Whether *error* is a lock wait that ran past the 2 s `lock_timeout` (55P03)."""
    return (
        isinstance(error, sa.exc.DBAPIError)
        and getattr(error.orig, "sqlstate", None) == LOCK_NOT_AVAILABLE
    )


async def _until_lock_waits(factory, count: int, *tasks: asyncio.Task) -> None:
    """Return once *count* backends in this test's database wait on a lock, counting a
    timed-out task as one; any other early end fails the test with its result."""
    async with factory() as probe:
        for _ in range(200):
            timed_out = 0
            for task in tasks:
                if not task.done():
                    continue
                if not _lock_timed_out(task.exception()):
                    raise AssertionError(f"ended without waiting: {task.result()!r}")
                timed_out += 1
            waiting = await probe.scalar(
                sa.text(
                    "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type ="
                    " 'Lock' AND datname = current_database()"
                )
            )
            # Activity stats are snapshotted per transaction; end it to re-read.
            await probe.rollback()
            if waiting + timed_out >= count:
                return
            await asyncio.sleep(0.05)
    raise AssertionError(f"fewer than {count} backends waited on a lock")


async def _named_decision(factory, source_ids: list[UUID]) -> AutomaticRetryBatchResult:
    """Decide *source_ids* by name in one committed transaction."""
    async with factory.begin() as retry:
        return await schedule_automatic_run_group_retries(
            retry, now=datetime.now(UTC), limit=10, source_job_ids=source_ids
        )


async def test_a_named_retry_decision_waits_for_a_locked_slot_and_decides_on_commit(
    api_app, isolated_engine
) -> None:
    """A call naming its source queues on the slot's lock instead of skipping it, and
    decides the source as the holder commits, with no timer between the two."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    ((_, source_id),) = await _failed_retry_sources(api_app, factory, ["named-wait"])

    async with factory() as blocker:
        await blocker.begin()
        assert (
            await blocker.scalar(
                sa.select(RunGroupAttemptCurrentExecution)
                .where(RunGroupAttemptCurrentExecution.job_id == source_id)
                .limit(1)
                .with_for_update()
            )
            is not None
        )
        waiter = asyncio.create_task(_named_decision(factory, [source_id]))
        await _until_lock_waits(factory, 1, waiter)
        await blocker.commit()
    result = await asyncio.wait_for(waiter, 30)

    async with factory() as check:
        decisions = list(
            await check.scalars(
                sa.select(RunGroupAttemptExecution.automatic_retry_decision).where(
                    RunGroupAttemptExecution.job_id == source_id
                )
            )
        )
    assert decisions and None not in decisions
    # One evaluation per slot execution the source ran, all in this one call.
    assert (
        result.evaluated,
        result.sources,
        result.held,
        result.decided_elsewhere,
    ) == (len(decisions), (source_id,), (), ())


@pytest.mark.parametrize("kept_trial", [False, True], ids=["scheduled", "refused"])
@pytest.mark.parametrize(
    "blocker_lock",
    [{"key_share": True}, {"read": True}],
    ids=["status-write", "share"],
)
async def test_a_named_retry_decision_waits_for_a_locked_source_job_row(
    api_app, isolated_engine, blocker_lock, kept_trial
) -> None:
    """A named call waits for its source job row's lock until the holder commits; a
    kept trial makes its decision a refusal, which takes no other lock on that row."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    ((_, source_id),) = await _failed_retry_sources(api_app, factory, ["named-row"])
    if kept_trial:
        async with factory.begin() as seed:
            task = await seed.scalar(sa.select(Task))
            assert task is not None
            seed.add(Job(job_id=source_id, harbor_payload={}))
            seed.add(
                Trial(
                    trial_id=uuid4(),
                    job_id=source_id,
                    trial_name="kept",
                    task_id=task.task_id,
                    task_name=task.name,
                    task_digest=task.digest,
                    agent_name="nop",
                    submitted_by=USER,
                    credential_source=CredentialSource.UNKNOWN,
                    harbor_payload={},
                )
            )

    async with factory() as blocker:
        await blocker.begin()
        assert (
            await blocker.scalar(
                sa.select(JobSubmission.job_id)
                .where(JobSubmission.job_id == source_id)
                .with_for_update(**blocker_lock)
            )
            == source_id
        )
        waiter = asyncio.create_task(_named_decision(factory, [source_id]))
        await _until_lock_waits(factory, 1, waiter)
        await blocker.commit()
    result = await asyncio.wait_for(waiter, 30)

    async with factory() as check:
        decisions = list(
            await check.scalars(
                sa.select(RunGroupAttemptExecution.automatic_retry_decision).where(
                    RunGroupAttemptExecution.job_id == source_id
                )
            )
        )
    assert decisions
    assert set(decisions) == {"replacement_refused" if kept_trial else "scheduled"}
    assert (
        result.evaluated,
        result.sources,
        result.held,
        result.decided_elsewhere,
    ) == (len(decisions), (source_id,), (), ())


async def test_a_named_retry_decision_fails_once_a_lock_outlasts_its_timeout(
    api_app, isolated_engine
) -> None:
    """A lock held past the decision's lock timeout ends the wait with Postgres's
    lock-timeout error, a failure its caller backs off on, never a hung connection."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    ((_, source_id),) = await _failed_retry_sources(api_app, factory, ["named-limit"])

    async with factory() as blocker, blocker.begin():
        assert (
            await blocker.scalar(
                sa.select(RunGroupAttemptCurrentExecution)
                .where(RunGroupAttemptCurrentExecution.job_id == source_id)
                .limit(1)
                .with_for_update()
            )
            is not None
        )
        with pytest.raises(sa.exc.DBAPIError) as raised:
            await asyncio.wait_for(_named_decision(factory, [source_id]), 30)

    assert getattr(raised.value.orig, "sqlstate", None) == LOCK_NOT_AVAILABLE
    async with factory() as check:
        decisions = set(
            await check.scalars(
                sa.select(RunGroupAttemptExecution.automatic_retry_decision).where(
                    RunGroupAttemptExecution.job_id == source_id
                )
            )
        )
    assert decisions == {None}


async def test_a_named_retry_decision_reports_no_source_another_call_decided_first(
    api_app, isolated_engine
) -> None:
    """A source its own `finish` decides while a named call queues on the group lock
    leaves nothing to decide, so the call reports it as decided elsewhere."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    ((_, source_id),) = await _failed_retry_sources(api_app, factory, ["decided-first"])

    async with factory() as finishing:
        await finishing.begin()
        first = await schedule_automatic_run_group_retries(
            finishing, now=datetime.now(UTC), limit=10, source_job_ids=[source_id]
        )
        assert first.sources == (source_id,)
        waiter = asyncio.create_task(_named_decision(factory, [source_id]))
        await _until_lock_waits(factory, 1, waiter)
        await finishing.commit()
    result = await asyncio.wait_for(waiter, 30)

    assert (
        result.evaluated,
        result.sources,
        result.held,
        result.decided_elsewhere,
    ) == (0, (), (), (source_id,))


async def test_a_named_retry_decision_writes_past_its_lock_timeout_once_rows_free(
    api_app, isolated_engine
) -> None:
    """Only the group, slot and source lock waits are bounded, so the decision's write
    waits on a held execution row past the timeout and runs when the holder commits."""
    from ge_api.services.run_group_retries import _DECISION_LOCK_TIMEOUT_SECONDS

    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    ((_, source_id),) = await _failed_retry_sources(api_app, factory, ["named-write"])

    async with factory() as blocker:
        await blocker.begin()
        assert (
            await blocker.scalar(
                sa.select(RunGroupAttemptExecution)
                .where(RunGroupAttemptExecution.job_id == source_id)
                .limit(1)
                .with_for_update()
            )
            is not None
        )
        waiter = asyncio.create_task(_named_decision(factory, [source_id]))
        await _until_lock_waits(factory, 1, waiter)
        done, _ = await asyncio.wait(
            {waiter}, timeout=_DECISION_LOCK_TIMEOUT_SECONDS + 1
        )
        assert not done, f"ended while the row was held: {waiter.exception()!r}"
        await blocker.commit()
    result = await asyncio.wait_for(waiter, 30)

    async with factory() as check:
        decisions = list(
            await check.scalars(
                sa.select(RunGroupAttemptExecution.automatic_retry_decision).where(
                    RunGroupAttemptExecution.job_id == source_id
                )
            )
        )
    assert decisions and None not in decisions
    assert (result.evaluated, result.sources, result.held) == (
        len(decisions),
        (source_id,),
        (),
    )


async def test_a_named_retry_decision_holds_the_lower_group_while_waiting_on_higher(
    api_app, isolated_engine
) -> None:
    """Groups lock in id order whatever order the sources failed in, so a call queued on
    the higher group already holds the lower one and two calls never deadlock."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    (lower_group, lower), (higher_group, higher) = sorted(
        await _failed_retry_sources(api_app, factory, ["order-low", "order-high"])
    )
    async with factory.begin() as seed:
        for job_id, minutes_ago in ((higher, 2), (lower, 1)):
            source = await seed.get(JobSubmission, job_id)
            assert source is not None
            source.finished_at = datetime.now(UTC) - timedelta(minutes=minutes_ago)

    async with factory() as blocker:
        await blocker.begin()
        await blocker.execute(
            sa.select(RunGroup)
            .where(RunGroup.group_id == higher_group)
            .with_for_update()
        )
        waiter = asyncio.create_task(_named_decision(factory, [higher, lower]))
        await _until_lock_waits(factory, 1, waiter)
        async with factory() as probe:
            with pytest.raises(sa.exc.DBAPIError) as raised:
                await probe.execute(
                    sa.select(RunGroup)
                    .where(RunGroup.group_id == lower_group)
                    .with_for_update(nowait=True)
                )
        assert getattr(raised.value.orig, "sqlstate", None) == LOCK_NOT_AVAILABLE
        await blocker.commit()
    result = await asyncio.wait_for(waiter, 30)

    assert set(result.sources) == {lower, higher}


def _result_unless_lock_timed_out(
    outcome: AutomaticRetryBatchResult | BaseException,
) -> AutomaticRetryBatchResult | None:
    """A gathered decision's result, or None when its lock wait timed out; any other
    exception is re-raised."""
    if not isinstance(outcome, BaseException):
        return outcome
    # Review note: a deadlock (40P01) is not retried, since groups lock in id order
    # (test_a_named_retry_decision_holds_the_lower_group_while_waiting_on_higher), so
    # a deadlock here would be a lock-order regression to report.
    if _lock_timed_out(outcome):
        return None
    raise outcome


async def test_two_named_retry_decisions_over_the_same_sources_decide_each_once(
    api_app, isolated_engine
) -> None:
    """Two calls naming the same sources decide each slot once; a call whose lock wait
    timed out runs again after both end, as the worker runs a batch after a failure."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    (first_group, first), (_, second) = sorted(
        await _failed_retry_sources(api_app, factory, ["cross-one", "cross-two"])
    )
    named = [[first, second], [second, first]]

    async with factory() as blocker:
        await blocker.begin()
        assert (
            await blocker.scalar(
                sa.select(RunGroup)
                .where(RunGroup.group_id == first_group)
                .with_for_update()
            )
            is not None
        )
        callers = [asyncio.create_task(_named_decision(factory, ids)) for ids in named]
        await _until_lock_waits(factory, 2, *callers)
        await blocker.commit()
    outcomes = await asyncio.wait_for(
        asyncio.gather(*callers, return_exceptions=True), 30
    )
    decided = [_result_unless_lock_timed_out(outcome) for outcome in outcomes]
    # Review note: either call or both may time out, on the blocker or on the other
    # call's decision. A timeout is the service's contract (wait 2 s, then fail for
    # the caller to retry), so this test neither counts timeouts nor times the decision.
    results = [
        result if result is not None else await _named_decision(factory, ids)
        for ids, result in zip(named, decided, strict=True)
    ]

    assert [result.held for result in results] == [(), ()]
    async with factory() as check:
        decisions = (
            await check.execute(
                sa.select(
                    RunGroupAttemptExecution.job_id,
                    RunGroupAttemptExecution.automatic_retry_decision,
                ).where(RunGroupAttemptExecution.job_id.in_([first, second]))
            )
        ).all()
    assert {job_id for job_id, _ in decisions} == {first, second}
    assert None not in {decision for _, decision in decisions}
    # Each slot execution was evaluated by exactly one of the two calls.
    assert sum(result.evaluated for result in results) == len(decisions)


async def test_submission_seeds_every_logical_attempt_slot_with_initial_lineage(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=2)
    request = _request(dataset_id, tasks, key="slot-matrix")
    run = request["run"]
    assert isinstance(run, dict)
    run["agents"] = ["nop", "oracle"]
    run["n_attempts"] = 3

    response = await client.post("/run-groups", json=request, headers=as_user(USER))

    assert response.status_code == 202, response.text
    group_id = UUID(response.json()["group_id"])
    slots = await read_run_group_attempt_slots(
        session,
        group_id,
        Principal(user_id=USER, role=Role.CONTRIBUTOR),
    )
    expected_keys = [
        (task.task_id, target_ordinal, sample_ordinal)
        for task in tasks
        for target_ordinal in range(2)
        for sample_ordinal in range(3)
    ]
    assert [
        (slot.task_id, slot.target_ordinal, slot.sample_ordinal) for slot in slots
    ] == expected_keys
    child_jobs = {
        UUID(child["task_id"]): UUID(child["job_id"])
        for child in response.json()["children"]
    }
    assert all(slot.initial_job_id == child_jobs[slot.task_id] for slot in slots)
    assert (
        await session.scalar(
            sa.select(sa.func.count()).select_from(RunGroupSampleOrdinal)
        )
        == 3
    )
    assert (
        await session.scalar(
            sa.select(sa.func.count()).select_from(RunGroupAttemptSlot)
        )
        == 12
    )
    assert (
        await session.scalar(
            sa.select(sa.func.count()).select_from(RunGroupAttemptInitialJob)
        )
        == 12
    )


async def test_logical_attempt_history_starts_with_one_authoritative_execution(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    response = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="initial-authority"),
        headers=as_user(USER),
    )
    assert response.status_code == 202, response.text
    group_id = UUID(response.json()["group_id"])
    slot = await session.scalar(
        sa.select(RunGroupAttemptSlot)
        .where(RunGroupAttemptSlot.group_id == group_id)
        .order_by(RunGroupAttemptSlot.slot_id)
        .limit(1)
    )
    assert slot is not None

    history = await read_run_group_attempt_execution_history(
        session,
        slot.slot_id,
        Principal(user_id=USER, role=Role.CONTRIBUTOR),
    )

    assert len(history) == 1
    assert history[0].attempt_number == 0
    assert history[0].job_id == UUID(response.json()["children"][0]["job_id"])
    assert history[0].predecessor_job_id is None
    assert history[0].is_current is True


async def test_duplicate_retry_request_reuses_one_replacement_and_advances_authority(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    response = await client.post(
        "/run-groups",
        json=_request_with_retry(
            dataset_id,
            tasks,
            key="replacement-lineage",
            max_retries=3,
            spend_ceiling="1.25",
        ),
        headers=as_user(USER),
    )
    assert response.status_code == 202, response.text
    group_id = UUID(response.json()["group_id"])
    slot = await session.scalar(
        sa.select(RunGroupAttemptSlot)
        .where(RunGroupAttemptSlot.group_id == group_id)
        .order_by(RunGroupAttemptSlot.slot_id)
        .limit(1)
    )
    assert slot is not None
    source_job_id = UUID(response.json()["children"][0]["job_id"])
    source = await session.get(JobSubmission, source_job_id)
    assert source is not None
    source.status = RunStatus.FAILED
    source.terminal_status = RunStatus.FAILED
    with pytest.raises(
        RunGroupRetryPending, match="terminal failure classification is still pending"
    ):
        await create_run_group_attempt_replacement(
            session,
            slot.slot_id,
            Principal(user_id=USER, role=Role.CONTRIBUTOR),
            idempotency_key="pending-failure-classification",
            policy=_retry_policy(3, "1.25"),
            now=datetime.now(UTC),
        )
    source.failure_stage = "agent"
    source.failure_reason = "bundle_unavailable"
    source.failure_retryable = True
    now = datetime.now(UTC)
    next_attempt_at = now + timedelta(seconds=10)
    first = await create_run_group_attempt_replacement(
        session,
        slot.slot_id,
        Principal(user_id=USER, role=Role.CONTRIBUTOR),
        idempotency_key="retry-request-1",
        policy=_retry_policy(3, "1.25"),
        now=now,
    )
    replay = await create_run_group_attempt_replacement(
        session,
        slot.slot_id,
        Principal(user_id=USER, role=Role.CONTRIBUTOR),
        idempotency_key="retry-request-1",
        policy=_retry_policy(3, "1.250"),
        now=now + timedelta(minutes=5),
    )
    replacement = await session.get(JobSubmission, first.execution.job_id)
    assert replacement is not None
    assert replacement.kind == "harbor_run"
    assert replacement.max_attempts == source.max_attempts
    assert replacement.retry_of_trial_id is None
    assert replacement.harbor_job_config == _replacement_config(
        source, slot.target_ordinal
    )
    assert first.replayed is False
    assert replay.execution == first.execution
    assert replay.replayed is True
    retry_request = await session.scalar(
        sa.select(RunGroupAttemptRetryRequest).where(
            RunGroupAttemptRetryRequest.replacement_job_id == replacement.job_id
        )
    )
    assert retry_request is not None
    assert retry_request.replacement_attempt_number == 1
    assert retry_request.replacement_job_id == replacement.job_id

    history = await read_run_group_attempt_execution_history(
        session,
        slot.slot_id,
        Principal(user_id=USER, role=Role.CONTRIBUTOR),
    )
    assert [(row.attempt_number, row.job_id, row.is_current) for row in history] == [
        (0, source.job_id, False),
        (1, replacement.job_id, True),
    ]
    assert history[1].predecessor_job_id == source.job_id
    assert history[1].reason_code is SystemErrorKind.SANDBOX_STARTUP_LOSS
    assert history[1].next_attempt_at == next_attempt_at


async def test_two_slots_covered_by_one_initial_job_can_each_be_replaced(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request_with_retry(
            dataset_id,
            tasks,
            key="sibling-slot-retries",
            max_retries=2,
            spend_ceiling="5.00",
        ),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    group_id = UUID(created.json()["group_id"])
    source = await session.get(
        JobSubmission, UUID(created.json()["children"][0]["job_id"])
    )
    slots = tuple(
        await session.scalars(
            sa.select(RunGroupAttemptSlot)
            .where(RunGroupAttemptSlot.group_id == group_id)
            .order_by(RunGroupAttemptSlot.sample_ordinal)
            .limit(2)
        )
    )
    assert source is not None and len(slots) == 2
    source.status = RunStatus.FAILED
    source.terminal_status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    now = datetime.now(UTC)
    principal = Principal(user_id=USER, role=Role.CONTRIBUTOR)

    replacements = []
    for ordinal, slot in enumerate(slots):
        if ordinal == 1:
            with pytest.raises(
                RunGroupRefused, match="differs from submitted group authority"
            ):
                await create_run_group_attempt_replacement(
                    session,
                    slot.slot_id,
                    principal,
                    idempotency_key="sibling-slot-policy-drift",
                    policy=_retry_policy(2, "6.00"),
                    now=now,
                )
        result = await create_run_group_attempt_replacement(
            session,
            slot.slot_id,
            principal,
            idempotency_key=f"sibling-slot-{ordinal}",
            policy=_retry_policy(2, "5.00"),
            now=now,
        )
        replacements.append(result.execution.job_id)

    assert len(set(replacements)) == 2
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(RunGroupAttemptExecution)
            .where(RunGroupAttemptExecution.predecessor_job_id == source.job_id)
        )
        == 2
    )


async def test_partial_slot_retry_preserves_one_stable_task_child(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=2)
    created = await client.post(
        "/run-groups",
        json=_request_with_retry(
            dataset_id,
            tasks,
            key="partial-slot-retry-child",
            max_retries=2,
            spend_ceiling="5.00",
        ),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    group_id = UUID(created.json()["group_id"])
    source_id = UUID(created.json()["children"][0]["job_id"])
    source = await session.get(JobSubmission, source_id)
    completed = await session.get(
        JobSubmission, UUID(created.json()["children"][1]["job_id"])
    )
    slot = await session.scalar(
        sa.select(RunGroupAttemptSlot)
        .where(
            RunGroupAttemptSlot.group_id == group_id,
            RunGroupAttemptSlot.task_id == tasks[0].task_id,
        )
        .order_by(RunGroupAttemptSlot.sample_ordinal)
        .limit(1)
    )
    assert source is not None and completed is not None and slot is not None
    completed.status = RunStatus.SUCCEEDED
    completed.terminal_status = RunStatus.SUCCEEDED
    source.status = RunStatus.FAILED
    source.terminal_status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    result = await create_run_group_attempt_replacement(
        session,
        slot.slot_id,
        Principal(user_id=USER, role=Role.CONTRIBUTOR),
        idempotency_key="partial-slot-retry-child-1",
        policy=_retry_policy(2, "5.00"),
        now=datetime.now(UTC),
    )
    replacement = await session.get(JobSubmission, result.execution.job_id)
    assert replacement is not None
    await session.commit()

    pending = await client.get(f"/run-groups/{group_id}", headers=as_user(USER))

    assert pending.status_code == 200, pending.text
    assert len(pending.json()["children"]) == pending.json()["selected_task_count"] == 2
    task_child = next(
        child
        for child in pending.json()["children"]
        if child["task_id"] == str(tasks[0].task_id)
    )
    assert task_child == {
        "task_id": str(tasks[0].task_id),
        "task_name": f"{tasks[0].org}/{tasks[0].name}",
        "task_version": tasks[0].version,
        "draft_revision_sequence": None,
        "job_id": str(source_id),
        # Two current executions (the source's other slot and the replacement).
        "current_job_id": None,
        "current_job_task_id": None,
        "status": "pending",
        "stage": None,
        "phase": None,
        "error": None,
        "outcomes": {"scored": 0, "void": 0, "unscored": 0, "failed": 0},
        "void_trials": [],
        "failure_stage": None,
        "failure_reason": None,
        "failure_trial_id": None,
    }
    assert pending.json()["progress"]["terminal_count"] == 1

    replacement.status = RunStatus.SUCCEEDED
    replacement.terminal_status = RunStatus.SUCCEEDED
    await session.commit()

    terminal = await client.get(f"/run-groups/{group_id}", headers=as_user(USER))

    assert terminal.status_code == 200, terminal.text
    task_child = next(
        child
        for child in terminal.json()["children"]
        if child["task_id"] == str(tasks[0].task_id)
    )
    assert task_child == {
        "task_id": str(tasks[0].task_id),
        "task_name": f"{tasks[0].org}/{tasks[0].name}",
        "task_version": tasks[0].version,
        "draft_revision_sequence": None,
        "job_id": str(source_id),
        "current_job_id": None,
        "current_job_task_id": None,
        "status": "failed",
        "stage": None,
        "phase": None,
        "error": None,
        "outcomes": {"scored": 0, "void": 0, "unscored": 0, "failed": 0},
        "void_trials": [],
        "failure_stage": "agent",
        "failure_reason": "runner_transport",
        "failure_trial_id": None,
    }
    assert terminal.json()["progress"]["terminal_count"] == 2


async def test_retry_idempotency_rejects_a_different_stable_intent(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request_with_retry(
            dataset_id,
            tasks,
            key="retry-intent-group",
            max_retries=2,
            spend_ceiling="3.00",
        ),
        headers=as_user(USER),
    )
    group_id = UUID(created.json()["group_id"])
    source = await session.get(
        JobSubmission, UUID(created.json()["children"][0]["job_id"])
    )
    slots = tuple(
        await session.scalars(
            sa.select(RunGroupAttemptSlot)
            .where(RunGroupAttemptSlot.group_id == group_id)
            .order_by(RunGroupAttemptSlot.sample_ordinal)
            .limit(2)
        )
    )
    assert source is not None and len(slots) == 2
    source.status = RunStatus.FAILED
    source.terminal_status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    now = datetime.now(UTC)
    principal = Principal(user_id=USER, role=Role.CONTRIBUTOR)
    await create_run_group_attempt_replacement(
        session,
        slots[0].slot_id,
        principal,
        idempotency_key="stable-retry-intent",
        policy=_retry_policy(2, "3.00"),
        now=now,
    )

    with pytest.raises(
        RunGroupRefused, match="idempotency key belongs to another retry intent"
    ):
        await create_run_group_attempt_replacement(
            session,
            slots[1].slot_id,
            principal,
            idempotency_key="stable-retry-intent",
            policy=_retry_policy(2, "3.00"),
            now=now,
        )
    for max_retries, ceiling in ((3, Decimal("3.00")), (2, Decimal("4.00"))):
        with pytest.raises(
            RunGroupRefused, match="differs from submitted group authority"
        ):
            await create_run_group_attempt_replacement(
                session,
                slots[0].slot_id,
                principal,
                idempotency_key="stable-retry-intent",
                policy=AttemptRetryPolicy(max_retries, ceiling),
                now=now,
            )


async def test_retry_refuses_when_the_next_slot_estimate_exceeds_the_spend_ceiling(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request_with_retry(
            dataset_id,
            tasks,
            key="retry-spend-ceiling",
            max_retries=2,
            spend_ceiling="0.50",
        ),
        headers=as_user(USER),
    )
    slot = await session.scalar(
        sa.select(RunGroupAttemptSlot).where(
            RunGroupAttemptSlot.group_id == UUID(created.json()["group_id"])
        )
    )
    source = await session.get(
        JobSubmission, UUID(created.json()["children"][0]["job_id"])
    )
    assert slot is not None and source is not None
    source.status = RunStatus.FAILED
    source.terminal_status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    source.estimated_usd = 4.0

    with pytest.raises(RunGroupRefused, match="spend ceiling is exhausted"):
        await create_run_group_attempt_replacement(
            session,
            slot.slot_id,
            Principal(user_id=USER, role=Role.CONTRIBUTOR),
            idempotency_key="over-budget-retry",
            policy=_retry_policy(2, "0.50"),
            now=datetime.now(UTC),
        )
    session.add(
        Job(
            job_id=source.job_id,
            n_total_trials=4,
            n_completed_trials=0,
            n_errored_trials=4,
            cost_usd=0.25,
            harbor_payload={},
        )
    )
    await session.flush()
    source.estimated_usd = 1.2
    # 194: the launch's own $0.25 is the baseline, not retry spend, so a $0.30
    # slot fits under $0.50 of extra authority and is created.
    await create_run_group_attempt_replacement(
        session,
        slot.slot_id,
        Principal(user_id=USER, role=Role.CONTRIBUTOR),
        idempotency_key="within-extra-authority-retry",
        policy=_retry_policy(2, "0.50"),
        now=datetime.now(UTC),
    )
    current = await session.scalar(
        sa.select(RunGroupAttemptCurrentExecution).where(
            RunGroupAttemptCurrentExecution.slot_id == slot.slot_id
        )
    )
    assert current is not None and current.job_id != source.job_id
    replacement = await session.get(JobSubmission, current.job_id)
    assert replacement is not None
    replacement.status = RunStatus.FAILED
    replacement.terminal_status = RunStatus.FAILED
    replacement.failure_stage = "agent"
    replacement.failure_reason = "runner_transport"
    replacement.failure_retryable = True
    replacement.estimated_usd = 0.3
    # Retry spend does count: $0.30 retained + $0.30 next exceeds the $0.50 extra.
    with pytest.raises(RunGroupRefused, match="spend ceiling is exhausted"):
        await create_run_group_attempt_replacement(
            session,
            slot.slot_id,
            Principal(user_id=USER, role=Role.CONTRIBUTOR),
            idempotency_key="cumulative-over-budget-retry",
            policy=_retry_policy(2, "0.50"),
            now=datetime.now(UTC) + timedelta(seconds=1),
        )


async def test_retry_spend_ceiling_reserves_queued_replacement_commitments(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request(dataset_id, tasks, key="queued-retry-commitments")
    run = request["run"]
    assert isinstance(run, dict)
    run["n_attempts"] = 2
    run["automatic_retry"] = {
        "max_retries": 2,
        "spend_ceiling_usd": "1.00",
    }
    created = await client.post("/run-groups", json=request, headers=as_user(USER))
    group_id = UUID(created.json()["group_id"])
    source = await session.get(
        JobSubmission, UUID(created.json()["children"][0]["job_id"])
    )
    slots = tuple(
        await session.scalars(
            sa.select(RunGroupAttemptSlot)
            .where(RunGroupAttemptSlot.group_id == group_id)
            .order_by(RunGroupAttemptSlot.sample_ordinal)
        )
    )
    assert source is not None and len(slots) == 2
    source.status = RunStatus.FAILED
    source.terminal_status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    source.estimated_usd = 1.2
    session.add(
        Job(
            job_id=source.job_id,
            n_total_trials=2,
            n_completed_trials=0,
            n_errored_trials=2,
            cost_usd=0.0,
            harbor_payload={},
        )
    )
    principal = Principal(user_id=USER, role=Role.CONTRIBUTOR)
    now = datetime.now(UTC)

    first = await create_run_group_attempt_replacement(
        session,
        slots[0].slot_id,
        principal,
        idempotency_key="queued-retry-commitment-1",
        policy=_retry_policy(2, "1.00"),
        now=now,
    )

    assert first.replayed is False
    first_replacement = await session.get(JobSubmission, first.execution.job_id)
    assert first_replacement is not None
    assert first_replacement.status is RunStatus.PENDING
    assert first_replacement.estimated_usd == pytest.approx(0.6)
    with pytest.raises(RunGroupRefused, match="spend ceiling is exhausted"):
        await create_run_group_attempt_replacement(
            session,
            slots[1].slot_id,
            principal,
            idempotency_key="queued-retry-commitment-2",
            policy=_retry_policy(2, "1.00"),
            now=now,
        )


async def test_retry_lineage_is_owner_scoped_and_admin_readable(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="retry-authorization"),
        headers=as_user(USER),
    )
    slot = await session.scalar(
        sa.select(RunGroupAttemptSlot).where(
            RunGroupAttemptSlot.group_id == UUID(created.json()["group_id"])
        )
    )
    assert slot is not None
    outsider = Principal(user_id="dev-reviewer", role=Role.CONTRIBUTOR)
    with pytest.raises(RunGroupNotFound, match="no run-group attempt slot"):
        await read_run_group_attempt_execution_history(session, slot.slot_id, outsider)
    with pytest.raises(RunGroupNotFound, match="no run-group attempt slot"):
        await create_run_group_attempt_replacement(
            session,
            slot.slot_id,
            outsider,
            idempotency_key="hidden-retry",
            policy=_retry_policy(2, "3.00"),
            now=datetime.now(UTC),
        )
    admin_history = await read_run_group_attempt_execution_history(
        session,
        slot.slot_id,
        Principal(user_id="dev-admin", role=Role.ADMIN),
    )
    assert len(admin_history) == 1


async def test_group_lineage_route_pages_in_logical_coordinate_order(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request_with_retry(
            dataset_id,
            tasks,
            key="public-lineage-page",
            max_retries=2,
            spend_ceiling="5.00",
        ),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    group_id = UUID(created.json()["group_id"])
    slots = tuple(
        await session.scalars(
            sa.select(RunGroupAttemptSlot)
            .where(RunGroupAttemptSlot.group_id == group_id)
            .order_by(RunGroupAttemptSlot.sample_ordinal)
        )
    )
    source = await session.get(
        JobSubmission, UUID(created.json()["children"][0]["job_id"])
    )
    assert len(slots) == 4 and source is not None
    source.status = RunStatus.FAILED
    source.terminal_status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    replacement = await create_run_group_attempt_replacement(
        session,
        slots[1].slot_id,
        Principal(user_id=USER, role=Role.CONTRIBUTOR),
        idempotency_key="public-lineage-replacement",
        policy=_retry_policy(2, "5.00"),
        now=datetime.now(UTC),
    )

    first_page = await client.get(
        f"/run-groups/{group_id}/lineage?limit=3",
        headers=as_user(USER),
    )
    cursor = first_page.json()["next_cursor"]
    assert cursor is not None
    second_page = await client.get(
        f"/run-groups/{group_id}/lineage?limit=3&cursor={cursor}",
        headers=as_user(USER),
    )

    assert first_page.status_code == 200, first_page.text
    assert second_page.status_code == 200, second_page.text
    assert first_page.json()["total"] == 5
    assert first_page.json()["limit"] == 3
    assert second_page.json()["total"] == 5
    assert second_page.json()["next_cursor"] is None
    combined = first_page.json()["items"] + second_page.json()["items"]
    assert [
        (
            row["task_ordinal"],
            row["target_ordinal"],
            row["sample_ordinal"],
            row["attempt_number"],
        )
        for row in combined
    ] == [
        (0, 0, 0, 0),
        (0, 0, 1, 0),
        (0, 0, 1, 1),
        (0, 0, 2, 0),
        (0, 0, 3, 0),
    ]
    assert combined[1]["job_id"] == str(source.job_id)
    assert combined[1]["status"] == "failed"
    assert combined[1]["is_current"] is False
    assert combined[2]["job_id"] == str(replacement.execution.job_id)
    assert combined[2]["predecessor_job_id"] == str(source.job_id)
    assert combined[2]["reason_code"] == "sandbox_startup_loss"
    assert combined[2]["is_current"] is True


async def test_group_lineage_projects_server_owned_automatic_retry_state(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="public-lineage-retry-state"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    group_id = UUID(created.json()["group_id"])
    source = await session.get(
        JobSubmission, UUID(created.json()["children"][0]["job_id"])
    )
    assert source is not None
    source.status = RunStatus.FAILED
    source.terminal_status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    await session.flush()

    pending = await client.get(f"/run-groups/{group_id}/lineage", headers=as_user(USER))
    assert pending.status_code == 200, pending.text
    assert {item["automatic_retry_state"] for item in pending.json()["items"]} == {
        "pending"
    }

    source.failure_retryable = False
    await session.flush()
    not_applicable = await client.get(
        f"/run-groups/{group_id}/lineage", headers=as_user(USER)
    )
    assert not_applicable.status_code == 200, not_applicable.text
    assert {
        item["automatic_retry_state"] for item in not_applicable.json()["items"]
    } == {"not_applicable"}

    await session.execute(
        sa.update(RunGroupAttemptExecution)
        .where(RunGroupAttemptExecution.group_id == group_id)
        .values(
            automatic_retry_decision="retry_count_exhausted",
            automatic_retry_evaluated_at=datetime.now(UTC),
        )
    )
    await session.flush()
    evaluated = await client.get(
        f"/run-groups/{group_id}/lineage", headers=as_user(USER)
    )
    assert evaluated.status_code == 200, evaluated.text
    assert {item["automatic_retry_state"] for item in evaluated.json()["items"]} == {
        "evaluated"
    }

    source.failure_retryable = True
    await session.flush()
    eligible = await client.get(
        f"/run-groups/{group_id}/lineage", headers=as_user(USER)
    )
    assert eligible.status_code == 200, eligible.text
    assert {item["failure_reason"] for item in eligible.json()["items"]} == {
        "runner_transport"
    }
    assert {item["operator_retry_reason"] for item in eligible.json()["items"]} == {
        "sandbox_startup_loss"
    }


async def test_group_retry_state_projects_bounded_current_slot_counts(
    client, session, users
) -> None:
    """Retry state summarizes current slots without loading all attempt history."""
    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="public-retry-state-summary"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    group_id = UUID(created.json()["group_id"])
    source = await session.get(
        JobSubmission, UUID(created.json()["children"][0]["job_id"])
    )
    assert source is not None

    active = await client.get(
        f"/run-groups/{group_id}/retry-state", headers=as_user(USER)
    )
    assert active.status_code == 200, active.text
    assert _retry_state(active) == {
        "can_run_again": True,
        "active_count": 4,
        "pending_count": 0,
        "retryable_count": 0,
        "unavailable_count": 0,
        "recoverable_count": 0,
        "retryable_estimated_usd": Decimal(0),
        "regradable_count": 0,
        "regrade_skipped_details": {},
        "regrade_on_newest": False,
        "void_rerun_count": 0,
        "newer_version_task_ids": [],
    }

    source.status = RunStatus.FAILED
    source.terminal_status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    await session.flush()
    pending = await client.get(
        f"/run-groups/{group_id}/retry-state", headers=as_user(USER)
    )
    assert _retry_state(pending) == {
        "can_run_again": True,
        "active_count": 0,
        "pending_count": 4,
        "retryable_count": 0,
        "unavailable_count": 0,
        "recoverable_count": 0,
        "retryable_estimated_usd": Decimal(0),
        "regradable_count": 0,
        "regrade_skipped_details": {},
        "regrade_on_newest": False,
        "void_rerun_count": 0,
        "newer_version_task_ids": [],
    }

    await session.execute(
        sa.update(RunGroupAttemptExecution)
        .where(RunGroupAttemptExecution.group_id == group_id)
        .values(
            automatic_retry_decision="retry_count_exhausted",
            automatic_retry_evaluated_at=datetime.now(UTC),
        )
    )
    await session.flush()
    retryable = await client.get(
        f"/run-groups/{group_id}/retry-state", headers=as_user(USER)
    )
    assert _retry_state(retryable) == {
        "can_run_again": True,
        "active_count": 0,
        "pending_count": 0,
        "retryable_count": 4,
        "unavailable_count": 0,
        "recoverable_count": 0,
        "retryable_estimated_usd": Decimal(0),
        "regradable_count": 0,
        "regrade_skipped_details": {},
        "regrade_on_newest": False,
        "void_rerun_count": 0,
        "newer_version_task_ids": [],
    }

    # 445 reverses 182 here: a failure the registry will not retry is still the
    # operator's to rerun, a model's own failure included; only a cancel is final.
    source.failure_retryable = False
    await session.flush()
    narrowed = await client.get(
        f"/run-groups/{group_id}/retry-state", headers=as_user(USER)
    )
    assert _retry_state(narrowed) == {
        "can_run_again": True,
        "active_count": 0,
        "pending_count": 0,
        "retryable_count": 4,
        "unavailable_count": 0,
        "recoverable_count": 0,
        "retryable_estimated_usd": Decimal(0),
        "regradable_count": 0,
        "regrade_skipped_details": {},
        "regrade_on_newest": False,
        "void_rerun_count": 0,
        "newer_version_task_ids": [],
    }

    source.failure_reason = "agent_execution"
    await session.flush()
    model_failure = await client.get(
        f"/run-groups/{group_id}/retry-state", headers=as_user(USER)
    )
    assert model_failure.json()["retryable_count"] == 4

    source.cancel_requested_at = datetime.now(UTC)
    await session.flush()
    unavailable = await client.get(
        f"/run-groups/{group_id}/retry-state", headers=as_user(USER)
    )
    assert _retry_state(unavailable) == {
        "can_run_again": True,
        "active_count": 0,
        "pending_count": 0,
        "retryable_count": 0,
        "unavailable_count": 4,
        "recoverable_count": 0,
        "retryable_estimated_usd": Decimal(0),
        "regradable_count": 0,
        "regrade_skipped_details": {},
        "regrade_on_newest": False,
        "void_rerun_count": 0,
        "newer_version_task_ids": [],
    }
    hidden = await client.get(
        f"/run-groups/{group_id}/retry-state", headers=as_user("dev-reviewer")
    )
    assert hidden.status_code == 404


async def test_group_lineage_cursor_ignores_an_earlier_intervening_retry(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request_with_retry(
            dataset_id,
            tasks,
            key="public-lineage-stable-cursor",
            max_retries=2,
            spend_ceiling="5.00",
        ),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    group_id = UUID(created.json()["group_id"])
    slots = tuple(
        await session.scalars(
            sa.select(RunGroupAttemptSlot)
            .where(RunGroupAttemptSlot.group_id == group_id)
            .order_by(RunGroupAttemptSlot.sample_ordinal)
        )
    )
    source = await session.get(
        JobSubmission, UUID(created.json()["children"][0]["job_id"])
    )
    assert len(slots) == 4 and source is not None

    first_page = await client.get(
        f"/run-groups/{group_id}/lineage?limit=2",
        headers=as_user(USER),
    )
    assert first_page.status_code == 200, first_page.text
    original_first_ids = [row["slot_id"] for row in first_page.json()["items"]]
    cursor = first_page.json()["next_cursor"]
    assert cursor is not None

    source.status = RunStatus.FAILED
    source.terminal_status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    await create_run_group_attempt_replacement(
        session,
        slots[0].slot_id,
        Principal(user_id=USER, role=Role.CONTRIBUTOR),
        idempotency_key="earlier-intervening-replacement",
        policy=_retry_policy(2, "5.00"),
        now=datetime.now(UTC),
    )

    second_page = await client.get(
        f"/run-groups/{group_id}/lineage?limit=2&cursor={cursor}",
        headers=as_user(USER),
    )
    assert second_page.status_code == 200, second_page.text
    traversed_ids = original_first_ids + [
        row["slot_id"] for row in second_page.json()["items"]
    ]
    assert traversed_ids == [str(slot.slot_id) for slot in slots]


async def test_group_lineage_route_is_owner_scoped_and_admin_readable(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="public-lineage-authorization"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    group_id = created.json()["group_id"]

    outsider = await client.get(
        f"/run-groups/{group_id}/lineage", headers=as_user("dev-reviewer")
    )
    admin = await client.get(
        f"/run-groups/{group_id}/lineage", headers=as_user("dev-admin")
    )

    assert outsider.status_code == 404
    assert admin.status_code == 200, admin.text
    assert admin.json()["total"] == 4


async def test_concurrent_retry_replay_creates_one_physical_replacement(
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
            created = await independent_client.post(
                "/run-groups",
                json=_request_with_retry(
                    dataset_id,
                    tasks,
                    key="concurrent-retry-group",
                    max_retries=2,
                    spend_ceiling="3.00",
                ),
                headers=as_user(USER),
            )
    finally:
        api_app.dependency_overrides[get_session] = previous
    assert created.status_code == 202, created.text
    source_id = UUID(created.json()["children"][0]["job_id"])
    group_id = UUID(created.json()["group_id"])
    async with factory.begin() as seed:
        source = await seed.get(JobSubmission, source_id)
        slot = await seed.scalar(
            sa.select(RunGroupAttemptSlot).where(
                RunGroupAttemptSlot.group_id == group_id
            )
        )
        assert source is not None and slot is not None
        source.status = RunStatus.FAILED
        source.terminal_status = RunStatus.FAILED
        source.failure_stage = "agent"
        source.failure_reason = "runner_transport"
        source.failure_retryable = True
        slot_id = slot.slot_id

    now = datetime.now(UTC)

    async def create():
        async with factory.begin() as db:
            return await create_run_group_attempt_replacement(
                db,
                slot_id,
                Principal(user_id=USER, role=Role.CONTRIBUTOR),
                idempotency_key="same-concurrent-retry",
                policy=_retry_policy(2, "3.00"),
                now=now,
            )

    first, second = await asyncio.gather(create(), create())

    assert first.execution.job_id == second.execution.job_id
    assert {first.replayed, second.replayed} == {False, True}
    async with factory() as check:
        assert (
            await check.scalar(
                sa.select(sa.func.count())
                .select_from(RunGroupAttemptExecution)
                .where(RunGroupAttemptExecution.predecessor_job_id == source_id)
            )
            == 1
        )
    first_replacement_id = first.execution.job_id
    async with factory.begin() as seed:
        replacement = await seed.get(JobSubmission, first_replacement_id)
        assert replacement is not None
        replacement.status = RunStatus.FAILED
        replacement.terminal_status = RunStatus.FAILED
        replacement.failure_stage = "agent"
        replacement.failure_reason = "runner_transport"
        replacement.failure_retryable = True

    async def create_with_key(key: str):
        async with factory.begin() as db:
            return await create_run_group_attempt_replacement(
                db,
                slot_id,
                Principal(user_id=USER, role=Role.CONTRIBUTOR),
                idempotency_key=key,
                policy=_retry_policy(2, "3.00"),
                now=now,
            )

    raced = await asyncio.gather(
        create_with_key("different-concurrent-retry-a"),
        create_with_key("different-concurrent-retry-b"),
        return_exceptions=True,
    )
    assert sum(isinstance(outcome, RunGroupRefused) for outcome in raced) == 1
    assert sum(not isinstance(outcome, Exception) for outcome in raced) == 1
    async with factory() as check:
        assert (
            await check.scalar(
                sa.select(sa.func.count())
                .select_from(RunGroupAttemptExecution)
                .where(
                    RunGroupAttemptExecution.predecessor_job_id == first_replacement_id
                )
            )
            == 1
        )


# These integration tests use API-created rows to exercise worker recovery
# against the same run-group retry contract as the scheduler.
async def test_startup_drain_decides_more_than_one_batch_and_a_held_source(
    api_app, isolated_engine, bundle_storage
) -> None:
    """Startup drains every stranded source; one locked past the decision's lock
    timeout fails its wait, and the drain decides it after the failure backoff."""
    from functools import partial
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from ge_worker.main import _drain_automatic_retries
    from ge_worker.service import JobService
    from ge_worker.settings import WorkerSettings

    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add_all(
            [
                User(user_id=USER, role=Role.CONTRIBUTOR),
                User(user_id="dev-admin", role=Role.ADMIN),
            ]
        )
        await seed.commit()
        dataset_id, tasks = await _benchmark(seed, count=18)

    async def independent_session():
        """Give the request its own committed session."""
        async with factory() as db:
            try:
                yield db
                await db.commit()
            except Exception:
                await db.rollback()
                raise

    previous = api_app.dependency_overrides[get_session]
    api_app.dependency_overrides[get_session] = independent_session
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api_app), base_url="http://testserver"
        ) as independent_client:
            request = _request_with_retry(
                dataset_id,
                tasks,
                key="startup-retry-drain",
                max_retries=0,
                spend_ceiling="0",
            )
            created = await independent_client.post(
                "/run-groups", json=request, headers=as_user(USER)
            )
    finally:
        api_app.dependency_overrides[get_session] = previous
    assert created.status_code == 202, created.text
    source_ids = [UUID(child["job_id"]) for child in created.json()["children"]]
    assert len(source_ids) > 16
    async with factory.begin() as seed:
        for index, source_id in enumerate(source_ids):
            source = await seed.get(JobSubmission, source_id)
            assert source is not None
            source.status = RunStatus.FAILED
            source.failure_stage = "agent"
            source.failure_reason = "runner_transport"
            source.failure_retryable = True
            source.finished_at = datetime(2026, 1, 1, tzinfo=UTC) + timedelta(
                seconds=index
            )
        deployment = source.deployment

    worker = SimpleNamespace(
        _sessionmaker=factory,
        _settings=WorkerSettings(_env_file=None),
        _services=SimpleNamespace(gateway_route_lifecycle=None, storage=bundle_storage),
        deployment=deployment,
        prepare_human_reviews=AsyncMock(),
    )
    worker._schedule_automatic_retries = partial(
        JobService._schedule_automatic_retries, worker
    )
    worker.automatic_retry_batch = partial(JobService.automatic_retry_batch, worker)
    delays = []
    async with factory() as blocker:
        await blocker.begin()
        assert (
            await blocker.scalar(
                sa.select(RunGroupAttemptCurrentExecution)
                .where(RunGroupAttemptCurrentExecution.job_id == source_ids[0])
                .limit(1)
                .with_for_update()
            )
            is not None
        )

        async def release_after_failure(delay):
            """Release the held row at the first wait, the timed-out lock's backoff."""
            delays.append(delay)
            await blocker.rollback()

        await asyncio.wait_for(
            _drain_automatic_retries(worker, sleep=release_after_failure), 30
        )

    async with factory() as check:
        decisions = list(
            await check.scalars(
                sa.select(RunGroupAttemptExecution.automatic_retry_decision).where(
                    RunGroupAttemptExecution.job_id.in_(source_ids)
                )
            )
        )
    assert decisions and all(decision is not None for decision in decisions)
    assert delays == [5]


async def test_startup_drain_continues_after_another_finish_decides_its_batch(
    api_app, isolated_engine, bundle_storage
) -> None:
    """A stale candidate decided after selection must not strand the next source."""
    from functools import partial
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from sqlalchemy.ext.asyncio import AsyncSession

    from ge_worker.main import _drain_automatic_retries
    from ge_worker.service import JobService
    from ge_worker.settings import WorkerSettings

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

    async def independent_session():
        """Commit the real API request on its own connection."""
        async with factory() as db:
            try:
                yield db
                await db.commit()
            except Exception:
                await db.rollback()
                raise

    previous = api_app.dependency_overrides[get_session]
    api_app.dependency_overrides[get_session] = independent_session
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api_app), base_url="http://testserver"
        ) as client:
            created = await client.post(
                "/run-groups",
                json=_request_with_retry(
                    dataset_id,
                    tasks,
                    key="drain-race",
                    max_retries=0,
                    spend_ceiling="0",
                ),
                headers=as_user(USER),
            )
    finally:
        api_app.dependency_overrides[get_session] = previous
    assert created.status_code == 202, created.text
    source_ids = [UUID(child["job_id"]) for child in created.json()["children"]]
    assert len(source_ids) == 2
    async with factory.begin() as seed:
        for index, source_id in enumerate(source_ids):
            source = await seed.get(JobSubmission, source_id)
            assert source is not None
            source.status = RunStatus.FAILED
            source.failure_stage = "agent"
            source.failure_reason = "runner_transport"
            source.failure_retryable = True
            source.finished_at = datetime(2026, 1, 1, tzinfo=UTC) + timedelta(
                seconds=index
            )
        deployment = source.deployment

    race_happened = False

    class RacingSession(AsyncSession):
        """Let another finish commit its decision after the candidate query."""

        async def scalars(self, statement, *args, **kwargs):
            """Commit the first source decision before the scheduler locks its group."""
            nonlocal race_happened
            result = await super().scalars(statement, *args, **kwargs)
            sql = str(statement)
            if not race_happened and "job_submissions.job_id" in sql and "LIMIT" in sql:
                race_happened = True
                async with factory.begin() as other:
                    await other.execute(
                        sa.update(RunGroupAttemptExecution)
                        .where(RunGroupAttemptExecution.job_id == source_ids[0])
                        .values(
                            automatic_retry_decision="retry_count_exhausted",
                            automatic_retry_evaluated_at=datetime.now(UTC),
                        )
                    )
            return result

    racing_factory = async_sessionmaker(
        isolated_engine, class_=RacingSession, expire_on_commit=False
    )
    worker = SimpleNamespace(
        _sessionmaker=racing_factory,
        _settings=WorkerSettings(
            _env_file=None, max_run_group_retry_sources_per_tick=1
        ),
        _services=SimpleNamespace(gateway_route_lifecycle=None, storage=bundle_storage),
        deployment=deployment,
        prepare_human_reviews=AsyncMock(),
    )
    worker._schedule_automatic_retries = partial(
        JobService._schedule_automatic_retries, worker
    )
    worker.automatic_retry_batch = partial(JobService.automatic_retry_batch, worker)
    await asyncio.wait_for(_drain_automatic_retries(worker), 30)
    async with factory() as check:
        decisions = list(
            await check.scalars(
                sa.select(RunGroupAttemptExecution.automatic_retry_decision).where(
                    RunGroupAttemptExecution.job_id == source_ids[1]
                )
            )
        )
    assert race_happened
    assert decisions and all(decision is not None for decision in decisions)


async def test_drain_progresses_past_held_source(
    api_app, isolated_engine, caplog, bundle_storage
) -> None:
    """Startup drains past a locked source, then waits in Postgres for its lock and
    decides it as the holder ends, never sleeping on a timer."""
    from functools import partial
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from ge_worker.main import _drain_automatic_retries
    from ge_worker.service import JobService
    from ge_worker.settings import WorkerSettings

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

    async def independent_session():
        """Give the request its own committed session."""
        async with factory() as db:
            try:
                yield db
                await db.commit()
            except Exception:
                await db.rollback()
                raise

    previous = api_app.dependency_overrides[get_session]
    api_app.dependency_overrides[get_session] = independent_session
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api_app), base_url="http://testserver"
        ) as independent_client:
            request = _request_with_retry(
                dataset_id,
                tasks,
                key="startup-retry-drain",
                max_retries=0,
                spend_ceiling="0",
            )
            created = await independent_client.post(
                "/run-groups", json=request, headers=as_user(USER)
            )
    finally:
        api_app.dependency_overrides[get_session] = previous
    assert created.status_code == 202, created.text
    source_ids = [UUID(child["job_id"]) for child in created.json()["children"]]
    assert len(source_ids) == 2
    async with factory.begin() as seed:
        for index, source_id in enumerate(source_ids):
            source = await seed.get(JobSubmission, source_id)
            assert source is not None
            source.status = RunStatus.FAILED
            source.failure_stage = "agent"
            source.failure_reason = "runner_transport"
            source.failure_retryable = True
            source.finished_at = datetime(2026, 1, 1, tzinfo=UTC) + timedelta(
                seconds=index
            )
        deployment = source.deployment

    worker = SimpleNamespace(
        _sessionmaker=factory,
        _settings=WorkerSettings(
            _env_file=None, max_run_group_retry_sources_per_tick=1
        ),
        _services=SimpleNamespace(gateway_route_lifecycle=None, storage=bundle_storage),
        deployment=deployment,
        prepare_human_reviews=AsyncMock(),
    )
    worker._schedule_automatic_retries = partial(
        JobService._schedule_automatic_retries, worker
    )
    worker.automatic_retry_batch = partial(JobService.automatic_retry_batch, worker)
    async with factory() as blocker:
        await blocker.begin()
        assert (
            await blocker.scalar(
                sa.select(RunGroupAttemptCurrentExecution)
                .where(RunGroupAttemptCurrentExecution.job_id == source_ids[0])
                .limit(1)
                .with_for_update()
            )
            is not None
        )

        async def no_timer(delay):
            """No batch fails here, so the drain has no reason to sleep."""
            raise AssertionError(f"the drain slept {delay}s")

        async def decisions_of(job_id):
            """The automatic decisions recorded on *job_id*'s executions."""
            async with factory() as check:
                return list(
                    await check.scalars(
                        sa.select(
                            RunGroupAttemptExecution.automatic_retry_decision
                        ).where(RunGroupAttemptExecution.job_id == job_id)
                    )
                )

        caplog.set_level("INFO", logger="ge_worker")
        drain = asyncio.create_task(_drain_automatic_retries(worker, sleep=no_timer))
        await _until_lock_waits(factory, 1, drain)
        later = await decisions_of(source_ids[1])
        assert later and None not in later
        await blocker.rollback()
        await asyncio.wait_for(drain, 30)
    held = await decisions_of(source_ids[0])
    assert held and None not in held
    assert any("progress_past_held=" in record.message for record in caplog.records)
    assert any("held_retried=1" in record.message for record in caplog.records)


async def test_terminal_retry_orphan_restarts_after_real_workflow_termination(
    api_app, isolated_engine, tmp_path, caplog
) -> None:
    """A terminated finish workflow is recovered after the startup pass has ended."""
    import shutil

    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import UnsandboxedWorkflowRunner, Worker

    from ge_core.adapters.factory import build_services
    from ge_core.config import Settings, TemporalSettings
    from ge_worker.activities import JobActivities, job_workflow_id
    from ge_worker.service import JobService
    from ge_worker.settings import WorkerSettings
    from ge_worker.workflows.job_workflow import JobWorkflow
    from ge_worker.workflows.payloads import JobInput

    binary = shutil.which("temporal")
    if binary is None:
        pytest.skip("the temporal CLI is not installed")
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
        """Commit the API request before the worker reads the row."""
        async with factory() as db:
            try:
                yield db
                await db.commit()
            except Exception:
                await db.rollback()
                raise

    previous = api_app.dependency_overrides[get_session]
    api_app.dependency_overrides[get_session] = independent_session
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api_app), base_url="http://testserver"
        ) as client:
            responses = []
            for key in ("terminated-finish", "foreign-finish", "nonretry-finish"):
                responses.append(
                    await client.post(
                        "/run-groups",
                        json=_request_with_retry(
                            dataset_id, tasks, key=key, max_retries=0, spend_ceiling="0"
                        ),
                        headers=as_user(USER),
                    )
                )
    finally:
        api_app.dependency_overrides[get_session] = previous
    assert all(response.status_code == 202 for response in responses)
    source_id, foreign_id, nonretry_id = (
        UUID(response.json()["children"][0]["job_id"]) for response in responses
    )
    foreign_group_id = UUID(responses[1].json()["group_id"])
    queue = "terminal-orphan-test"
    async with await WorkflowEnvironment.start_local(
        dev_server_existing_path=binary, ui=False
    ) as env:
        handle = await env.client.start_workflow(
            JobWorkflow.run,
            JobInput(job_id=str(source_id)),
            id=job_workflow_id(source_id),
            task_queue=queue,
        )
        async with factory.begin() as seed:
            source = await seed.get(JobSubmission, source_id)
            assert source is not None
            source.workflow_run_id = handle.first_execution_run_id
            source.status = RunStatus.FAILED
            source.failure_stage = "agent"
            source.failure_reason = "runner_transport"
            source.failure_retryable = True
            deployment = source.deployment
            foreign = await seed.get(JobSubmission, foreign_id)
            foreign_group = await seed.get(RunGroup, foreign_group_id)
            nonretry = await seed.get(JobSubmission, nonretry_id)
            assert (
                foreign is not None
                and foreign_group is not None
                and nonretry is not None
            )
            foreign.deployment = foreign_group.deployment = "another-deployment"
            foreign.workflow_run_id = "foreign-owner"
            foreign.status = RunStatus.FAILED
            foreign.failure_stage = "agent"
            foreign.failure_reason = "runner_transport"
            foreign.failure_retryable = True
            nonretry.workflow_run_id = "nonretry-owner"
            nonretry.status = RunStatus.FAILED
            nonretry.failure_stage = "agent"
            nonretry.failure_reason = "model_execution"
            nonretry.failure_retryable = False
        settings = WorkerSettings(_env_file=None)
        services = build_services(
            Settings(data_dir=tmp_path / "data", deployment_name=deployment)
        )
        service = JobService(factory, services, settings)
        activities = JobActivities(
            service, env.client, TemporalSettings(), host_queue=queue
        )
        assert await activities.reconcile_orphans() == 0
        await handle.terminate()
        caplog.set_level("INFO", logger="ge_worker.activities")
        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[JobWorkflow],
            activities=[
                activities.bind,
                activities.state,
                activities.finish,
                activities.release_gateway,
            ],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            assert await activities.reconcile_orphans() == 1
            assert await activities.start_workflows() == 1
            await asyncio.wait_for(
                env.client.get_workflow_handle(job_workflow_id(source_id)).result(), 30
            )
    async with factory() as check:
        foreign = await check.get(JobSubmission, foreign_id)
        nonretry = await check.get(JobSubmission, nonretry_id)
        assert foreign is not None and foreign.workflow_run_id == "foreign-owner"
        assert nonretry is not None and nonretry.workflow_run_id == "nonretry-owner"
        decisions = list(
            await check.scalars(
                sa.select(RunGroupAttemptExecution.automatic_retry_decision).where(
                    RunGroupAttemptExecution.job_id == source_id
                )
            )
        )
    assert decisions and all(decision is not None for decision in decisions)
    assert any(
        "terminal_retry_seen=1" in record.message
        and "terminal_retry_released=1" in record.message
        for record in caplog.records
    )


async def test_concurrently_decided_source_is_excluded_from_held(
    api_app, isolated_engine
) -> None:
    """A candidate decided concurrently after selection is not reported as held."""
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
        """Commit run-group seeding separately so concurrent retries can lock rows."""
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
            created = await independent_client.post(
                "/run-groups",
                json=_request_with_retry(
                    dataset_id,
                    tasks,
                    key="concurrent-decision-not-held",
                    max_retries=1,
                    spend_ceiling="1",
                ),
                headers=as_user(USER),
            )
    finally:
        api_app.dependency_overrides[get_session] = previous
    assert created.status_code == 202, created.text
    source_id = UUID(created.json()["children"][0]["job_id"])
    async with factory.begin() as seed:
        source = await seed.get(JobSubmission, source_id)
        assert source is not None
        source.status = RunStatus.FAILED
        source.terminal_status = RunStatus.FAILED
        source.failure_stage = "agent"
        source.failure_reason = "runner_transport"
        source.failure_retryable = True

    async with factory.begin() as retry:
        original_scalars = retry.scalars
        decided_concurrently = False

        async def decide_after_selection(*args, **kwargs):
            """Settle the source concurrently right after candidate selection."""
            nonlocal decided_concurrently
            result = await original_scalars(*args, **kwargs)
            if not decided_concurrently:
                decided_concurrently = True
                async with factory.begin() as competitor:
                    concurrent = await schedule_automatic_run_group_retries(
                        competitor, now=datetime.now(UTC), limit=10
                    )
                    assert concurrent.sources == (source_id,)
            return result

        retry.scalars = decide_after_selection  # type: ignore[method-assign]
        batch = await schedule_automatic_run_group_retries(
            retry, now=datetime.now(UTC), limit=10
        )

    assert decided_concurrently
    assert batch == AutomaticRetryBatchResult(0, 0, 0, 0)
    assert batch.held == ()
    assert batch.decided_elsewhere == (source_id,)
