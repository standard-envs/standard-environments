"""The one-shot per-account grant check: it resumes where a retried attempt's heartbeat
left off, records its result for the B2 gate, and starts once per deployment."""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest
import sqlalchemy as sa
from temporalio.common import WorkflowIDConflictPolicy
from temporalio.testing import ActivityEnvironment

from ge_api.db.tables import Task, ZeroGrantCheck
from ge_api.db.tables.zero_grants import ZeroGrantDirty, ZeroReadGrant
from ge_api.services.zero_grants import GRANT_KINDS, active_principals, reconcile
from ge_api.testing import worker_sessions
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskProvenance, TaskVisibility
from ge_worker.zero_grant_check import ZeroGrantCheckActivities, ensure_zero_grant_check

pytestmark = pytest.mark.usefixtures("users")


class _Client:
    """A Temporal client stand-in that records each workflow start."""

    def __init__(self) -> None:
        """No starts yet."""
        self.starts: list[tuple[Any, dict[str, Any]]] = []

    async def start_workflow(self, workflow: Any, *args: Any, **kwargs: Any) -> None:
        """Record the start."""
        self.starts.append((workflow, kwargs))


async def test_a_retried_check_resumes_and_records_its_result(session) -> None:  # noqa: ANN001
    """An attempt that reported its first account and two task mismatches checks only
    the rest, keeps those totals, beats its progress and records the row."""
    sessions = worker_sessions(session)
    await reconcile(sessions)
    accounts = sorted(p.user_id for p in await active_principals(session))
    environment = ActivityEnvironment()
    environment.info = dataclasses.replace(
        environment.info,
        heartbeat_details=[
            {"accounts": 1, "last": accounts[0], "found": {"task": [2, 0]}}
        ],
    )
    beats: list[tuple[Any, ...]] = []
    environment.on_heartbeat = lambda *details: beats.append(details)
    mismatches = await environment.run(
        ZeroGrantCheckActivities(sessions, "test-deployment").check
    )
    assert mismatches == 2
    # A worker another test starts records its own deployment's row in the lane db.
    [row] = await session.scalars(
        sa.select(ZeroGrantCheck).where(ZeroGrantCheck.deployment == "test-deployment")
    )
    assert row.accounts == len(accounts)
    assert row.kinds == len(GRANT_KINDS)
    assert row.mismatches == 2
    assert row.found["task"] == [2, 0]
    assert beats and beats[0][0]["last"] == accounts[0]


async def test_a_deployment_starts_the_check_until_one_finishes(session) -> None:  # noqa: ANN001
    """Startup with no finished check starts (or joins) the deployment's run; once a
    row is recorded, startup starts nothing."""
    sessions = worker_sessions(session)
    client = _Client()
    start = dict(
        sessions=sessions, deployment="test-deployment", heartbeat_seconds=60.0
    )
    await ensure_zero_grant_check(client, "control", **start)  # type: ignore[arg-type]
    [(workflow, kwargs)] = client.starts
    assert workflow == "ZeroGrantCheckWorkflow"
    assert kwargs["id"] == "zero-grant-check.test-deployment"
    assert kwargs["id_conflict_policy"] is WorkflowIDConflictPolicy.USE_EXISTING
    session.add(
        ZeroGrantCheck(
            deployment="test-deployment", accounts=1, kinds=1, mismatches=0, found={}
        )
    )
    await session.flush()
    await ensure_zero_grant_check(client, "control", **start)  # type: ignore[arg-type]
    assert len(client.starts) == 1


async def test_the_check_settles_the_migrations_queue_before_comparing(
    session, users
) -> None:  # noqa: ANN001
    """A check started before the reconcile's first pass compares the grants the
    queued `all:` fills, not the empty table the migration left."""
    sessions = worker_sessions(session)
    session.add(
        Task(
            org="zero-grants",
            name="queued",
            version=1,
            digest="sha256:" + "a" * 64,
            archive_digest="sha256:" + "b" * 64,
            contributor_id=next(iter(users.values())),
            title="Queued",
            domain="testing",
            state=ReviewState.ACCEPTED,
            provenance=TaskProvenance.BENCHMARK_REFERENCE,
            visibility=TaskVisibility.BENCHMARK,
        )
    )
    await session.flush()
    # As the migration leaves it: no grants, and only `all:` queued.
    await session.execute(sa.delete(ZeroReadGrant))
    await session.execute(sa.delete(ZeroGrantDirty))
    session.add(ZeroGrantDirty(subject="all:", xid="0"))
    await session.flush()
    mismatches = await ActivityEnvironment().run(
        ZeroGrantCheckActivities(sessions, "test-deployment").check
    )
    assert mismatches == 0
