"""One read that says whether a gateway cleanup pass would find a row."""

from __future__ import annotations

from datetime import timedelta

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    GatewayLoginModel,
    JobGatewayRoute,
    JobLogRedactionContext,
    JobSubmission,
    PluginRunGatewayRoute,
    UserCredential,
)
from ge_api.services.gateway_login_models import login_entry_in_use
from ge_api.services.job_log_redaction import revoked_log_context
from ge_core.adapters.litellm_proxy import VIRTUAL_KEY_DAYS
from ge_core.ports.runner import RunStatus
from ge_core.run_plugins import JUDGE_ROLE


def _finished_here(deployment: str) -> tuple[sa.ColumnElement[bool], ...]:
    """A job this deployment has finished: the rows a cleanup pass may release."""
    return (
        JobSubmission.deployment == deployment,
        JobSubmission.status.in_(
            (RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED)
        ),
    )


async def has_pending_gateway_cleanup(
    session: AsyncSession, deployment: str, gateway_id: str | None
) -> bool:
    """One read for every row a cleanup pass would take; no lifecycle
    sweeps no plugin keys."""
    finished = _finished_here(deployment)
    arms = [
        sa.exists().where(
            PluginRunGatewayRoute.run_id == JobSubmission.job_id,
            PluginRunGatewayRoute.role == JUDGE_ROLE,
            PluginRunGatewayRoute.ended_at.is_(None),
            PluginRunGatewayRoute.released_at.is_(None),
            *finished,
        ),
        sa.exists().where(
            JobGatewayRoute.job_id == JobSubmission.job_id,
            JobGatewayRoute.released_at.is_(None),
            *finished,
        ),
        sa.exists().where(
            JobLogRedactionContext.purged_at.is_(None),
            sa.or_(
                JobLogRedactionContext.invalidated_at.is_not(None),
                revoked_log_context(),
            ),
        ),
    ]
    # Review (STA-766): plugin keys and login entries are swept only with a lifecycle,
    # so naming them without one starts a pass that cannot reach the rows it found.
    if gateway_id is not None:
        arms[2:2] = [
            sa.exists().where(
                PluginRunGatewayRoute.released_at.is_(None),
                PluginRunGatewayRoute.ended_at.is_not(None),
            ),
            sa.exists().where(
                UserCredential.credential_id == GatewayLoginModel.credential_id,
                sa.or_(
                    UserCredential.revoked_at.is_not(None),
                    UserCredential.secret_ref
                    != GatewayLoginModel.credential_secret_ref,
                ),
                ~login_entry_in_use(sa.func.now() - timedelta(days=VIRTUAL_KEY_DAYS)),
                GatewayLoginModel.removed_at.is_(None),
                GatewayLoginModel.gateway_id == gateway_id,
            ),
        ]
    return bool(await session.scalar(sa.select(sa.or_(*arms))))
