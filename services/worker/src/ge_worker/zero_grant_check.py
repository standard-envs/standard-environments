"""The one-shot check that every account reads exactly what the rule allows, started
by the first control worker of a deployment with no finished check; B2's gate."""

from __future__ import annotations

import dataclasses
import logging
from collections.abc import Callable
from typing import Any

import sqlalchemy as sa
from temporalio import activity
from temporalio.client import Client
from temporalio.common import WorkflowIDConflictPolicy, WorkflowIDReusePolicy

from ge_api.db.tables import ZeroGrantCheck
from ge_api.services.zero_grants import (
    GRANT_KINDS,
    AccountCheck,
    account_drift,
    settle_queued,
)
from ge_worker.activity_heartbeat import heartbeating
from ge_worker.workflows.zero_grant_check import ZeroGrantCheckInput

logger = logging.getLogger(__name__)


class ZeroGrantCheckActivities:
    """The check's one activity, which records its result as a `zero_grant_checks`
    row the B2 gate reads."""

    def __init__(self, sessions: Any, deployment: str) -> None:
        """The worker's sessionmaker and the deployment the result is recorded for."""
        self.sessions = sessions
        self.deployment = deployment

    @activity.defn(name="zero_grant_account_check")
    async def check(self) -> int:
        """Settle what is queued (the migration's `all:` included), then check every
        active account after the last one a previous attempt reported; record it."""
        await settle_queued(self.sessions)
        details = activity.info().heartbeat_details
        progress = AccountCheck(**details[0]) if details else AccountCheck()
        async with heartbeating(lambda: dataclasses.asdict(progress)):
            await account_drift(self.sessions, progress)
        mismatches = sum(extra + missing for extra, missing in progress.found.values())
        async with self.sessions() as session, session.begin():
            session.add(
                ZeroGrantCheck(
                    deployment=self.deployment,
                    accounts=progress.accounts,
                    kinds=len(GRANT_KINDS),
                    mismatches=mismatches,
                    found=progress.found,
                )
            )
        log = logger.warning if mismatches else logger.info
        log(
            "zero grant account check: %d accounts, %s",
            progress.accounts,
            progress.found,
        )
        return mismatches

    def all(self) -> list[Callable[..., Any]]:
        """Every activity this class registers."""
        return [self.check]


async def ensure_zero_grant_check(
    client: Client,
    task_queue: str,
    sessions: Any,
    *,
    deployment: str,
    heartbeat_seconds: float,
) -> None:
    """Start the check when this deployment has no finished one, joining a running
    one; a hand rerun starts `ZeroGrantCheckWorkflow` under another id."""
    async with sessions() as session:
        done = await session.scalar(
            sa.select(sa.exists().where(ZeroGrantCheck.deployment == deployment))
        )
    if done:
        return
    await client.start_workflow(
        "ZeroGrantCheckWorkflow",
        ZeroGrantCheckInput(heartbeat_seconds),
        id=f"zero-grant-check.{deployment}",
        task_queue=task_queue,
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
        id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE,
    )


__all__ = ["ZeroGrantCheckActivities", "ensure_zero_grant_check"]
