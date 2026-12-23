"""The rows a gateway cleanup pass takes, shared by the pass and its gate."""

from __future__ import annotations

from datetime import timedelta

import sqlalchemy as sa

from ge_api.db.tables import (
    JobGatewayRoute,
    JobSubmission,
    PluginRunGatewayRoute,
    RefinementJob,
)
from ge_core.adapters.litellm_proxy import VIRTUAL_KEY_DAYS
from ge_core.ports.runner import RunStatus
from ge_core.run_plugins import JUDGE_ROLE, REFINEMENT_ROLE_PREFIX, SEAT_ROLE_PREFIX

# A running job keeps its key: an entry gone under a live key falls through
# to the operator's key.
FINISHED = JobSubmission.status.in_(
    (RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED)
)


def job_owned_role() -> sa.ColumnElement[bool]:
    """A role a job holds, its judge or a hosted seat, never a plugin's or a chat's."""
    # No `autoescape`: its escape character is the slash this prefix ends in.
    return sa.or_(
        PluginRunGatewayRoute.role == JUDGE_ROLE,
        PluginRunGatewayRoute.role.startswith(SEAT_ROLE_PREFIX),
    )


def open_job_role_route() -> sa.ColumnElement[bool]:
    """A job's judge or seat route not yet marked ended."""
    return sa.and_(
        job_owned_role(),
        PluginRunGatewayRoute.ended_at.is_(None),
        PluginRunGatewayRoute.released_at.is_(None),
    )


def open_refinement_route() -> sa.ColumnElement[bool]:
    """A refinement job's key not yet marked ended."""
    return sa.and_(
        PluginRunGatewayRoute.role.startswith(REFINEMENT_ROLE_PREFIX),
        PluginRunGatewayRoute.ended_at.is_(None),
        PluginRunGatewayRoute.released_at.is_(None),
    )


def expired_refinement_route() -> sa.ColumnElement[bool]:
    """A refinement job's key not marked ended though the job's access is over, since
    nobody finished the job."""
    lasts = timedelta(days=VIRTUAL_KEY_DAYS)
    return sa.and_(
        PluginRunGatewayRoute.run_id == RefinementJob.job_id,
        open_refinement_route(),
        RefinementJob.admitted_at <= sa.func.now() - lasts,
    )


def unended_job_role_route(deployment: str) -> sa.ColumnElement[bool]:
    """A finished job's judge or seat route this deployment never marked ended."""
    return sa.and_(
        PluginRunGatewayRoute.run_id == JobSubmission.job_id,
        open_job_role_route(),
        JobSubmission.deployment == deployment,
        FINISHED,
    )


def unreleased_job_route(deployment: str) -> sa.ColumnElement[bool]:
    """A finished job's key this deployment has not released."""
    return sa.and_(
        JobGatewayRoute.job_id == JobSubmission.job_id,
        JobGatewayRoute.released_at.is_(None),
        JobSubmission.deployment == deployment,
        FINISHED,
    )


def ended_plugin_route() -> sa.ColumnElement[bool]:
    """A plugin key whose run ended and whose revoke has not landed."""
    return sa.and_(
        PluginRunGatewayRoute.released_at.is_(None),
        PluginRunGatewayRoute.ended_at.is_not(None),
    )
