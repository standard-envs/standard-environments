"""The rows a gateway cleanup pass takes, shared by the pass and its gate."""

from __future__ import annotations

import sqlalchemy as sa

from ge_api.db.tables import JobGatewayRoute, JobSubmission, PluginRunGatewayRoute
from ge_core.ports.runner import RunStatus
from ge_core.run_plugins import JUDGE_ROLE

# A running job keeps its key: an entry gone under a live key falls through
# to the operator's key.
FINISHED = JobSubmission.status.in_(
    (RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED)
)


def unended_judge_route(deployment: str) -> sa.ColumnElement[bool]:
    """A finished job's judge route this deployment never marked ended."""
    return sa.and_(
        PluginRunGatewayRoute.run_id == JobSubmission.job_id,
        PluginRunGatewayRoute.role == JUDGE_ROLE,
        PluginRunGatewayRoute.ended_at.is_(None),
        PluginRunGatewayRoute.released_at.is_(None),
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
