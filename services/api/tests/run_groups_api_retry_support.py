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










































