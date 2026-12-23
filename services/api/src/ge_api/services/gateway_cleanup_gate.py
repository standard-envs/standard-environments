"""One read that says whether a gateway cleanup pass would find a row."""

from __future__ import annotations

from datetime import timedelta

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    GatewayLoginModel,
    JobLogRedactionContext,
    UserCredential,
)
from ge_api.services.gateway_cleanup_predicates import (
    ended_plugin_route,
    expired_refinement_route,
    unended_job_role_route,
    unreleased_job_route,
)
from ge_api.services.gateway_login_models import login_entry_in_use
from ge_api.services.job_log_redaction import revoked_log_context
from ge_core.adapters.litellm_proxy import VIRTUAL_KEY_DAYS


async def has_pending_gateway_cleanup(
    session: AsyncSession, deployment: str, gateway_id: str | None
) -> bool:
    """One read for every row a cleanup pass would take; *gateway_id* is None
    when no lifecycle can reach plugin keys or login entries."""
    arms = [
        sa.exists().where(unended_job_role_route(deployment)),
        sa.exists().where(unreleased_job_route(deployment)),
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
            sa.exists().where(ended_plugin_route()),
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
            sa.exists().where(expired_refinement_route()),
        ]
    return bool(await session.scalar(sa.select(sa.or_(*arms))))
