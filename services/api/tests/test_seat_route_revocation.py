"""A hosted seat's gateway route is found wherever a job judge's is: a login's revoke
and the cleanup of finished jobs, with plugin and chat routes left alone."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from credential_vault_support import stored_key
from selected_reads_support import passes
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import visitors

from ge_api.db.tables import JobSubmission, PluginRunGatewayRoute
from ge_api.services import credentials
from ge_api.services.gateway_cleanup_predicates import unended_job_role_route
from ge_core.ports.runner import RunStatus
from ge_core.run_plugins import DEFAULT_ROLE, JUDGE_ROLE

NOW = datetime(2026, 12, 22, 12, tzinfo=UTC)
#: Every role a job owns, one of them a seat that is itself named judge.
JOB_ROLES = {JUDGE_ROLE, "seat/a", "seat/judge"}
#: A one-role plugin or chat run, a named plugin role, and near-misses of the prefix.
OTHER_ROLES = {DEFAULT_ROLE, "reviewer", "seat", "seats", "a-seat"}


def _route(role: str, credential_id: UUID, **values: Any) -> PluginRunGatewayRoute:
    """One stored route, live unless *values* end or release it."""
    return PluginRunGatewayRoute(
        run_id=uuid4(), role=role, credential_id=credential_id, **values
    )


def _role_routes(statement: Any) -> sa.Select[Any]:
    """The one read of role routes nested in *statement*."""
    [found] = [
        part
        for part in visitors.iterate(statement)
        if isinstance(part, sa.Select)
        and part is not statement
        and part.get_final_froms() == [PluginRunGatewayRoute.__table__]
    ]
    return found


async def test_revoking_a_login_cancels_the_jobs_its_seats_and_judges_run_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The revoke picks jobs by every live job-owned role on this login, and by no
    plugin role, other login or released key."""
    key = stored_key(secret_ref="file:" + "1" * 32)
    session = AsyncMock(spec=AsyncSession)
    session.get.return_value = session.scalar.return_value = key
    session.scalars.return_value = []
    session.sync_session = SimpleNamespace(info={})
    for name in (
        "lock_credential_admission_scope",
        "lock_secret_registry",
        "mark_access_looks",
        "forget_sign_in",
    ):
        monkeypatch.setattr(credentials, name, AsyncMock())
    monkeypatch.setattr(credentials, "wake_dispatcher_on_commit", MagicMock())

    await credentials.revoke_credential(
        session, credential_id=key.credential_id, user_id="owner"
    )

    mine = key.credential_id
    # Not shared: a launch in flight commits its route before the jobs are read.
    taken: Any = credentials.lock_credential_admission_scope
    taken.assert_awaited_once_with(session, credential_id=mine)
    picked = _role_routes(session.scalars.await_args.args[0])
    assert {
        role for role in JOB_ROLES | OTHER_ROLES if passes(_route(role, mine), picked)
    } == JOB_ROLES
    assert not passes(_route("seat/a", uuid4()), picked)
    assert not passes(_route("seat/a", mine, released_at=NOW), picked)
    # A refused revoke leaves the key live, so its login still counts as in use.
    assert passes(_route("seat/a", mine, ended_at=NOW), picked)


def test_cleanup_ends_every_role_of_this_deployments_finished_jobs() -> None:
    """A finish step that never ran leaves the judge and each seat for the pass; a
    running job, another deployment and a run that is no job keep their keys."""
    finished, running, elsewhere = jobs = [
        JobSubmission(job_id=uuid4(), status=status, deployment=deployment)
        for status, deployment in (
            (RunStatus.FAILED, "prod"),
            (RunStatus.RUNNING, "prod"),
            (RunStatus.FAILED, "staging"),
        )
    ]
    login = uuid4()
    routes = [_route("seat/a", login)]
    for job in jobs:
        for role in JOB_ROLES | OTHER_ROLES:
            routes.append(_route(role, login))
            routes[-1].run_id = job.job_id
    for ended in ({"ended_at": NOW}, {"released_at": NOW}):
        routes.append(_route("seat/done", login, **ended))
        routes[-1].run_id = finished.job_id
    read = sa.select(PluginRunGatewayRoute).where(unended_job_role_route("prod"))

    taken = {
        (route.run_id, route.role)
        for route in routes
        for job in jobs
        if passes((route, job), read)
    }

    assert taken == {(finished.job_id, role) for role in JOB_ROLES}
