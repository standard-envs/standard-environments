"""Maintain credential display health on committed changes and actual deadlines."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import load_only

from ge_api.db.clock import database_now
from ge_api.db.tables import UserCredential
from ge_api.services.ask_consumer import (
    FIRST_BACKOFF_SECONDS,
    LAST_BACKOFF_SECONDS,
    rest,
)
from ge_api.services.credentials import store_credential_display
from ge_api.services.worker_wakes import wait_for_change, worker_wakes
from ge_core.credentials import oauth_refresh
from ge_core.models.credential import (
    CredentialHealth,
    CredentialProvider,
    usable_kinds_for,
)

logger = logging.getLogger(__name__)

CREDENTIAL_DISPLAY_SUBJECT = "queue:credential-display"


def _support_changed(now: datetime) -> sa.ColumnElement[bool]:
    """Find stored answers that disagree with provider and refresh registries."""
    pair = sa.tuple_(UserCredential.provider, UserCredential.kind)
    supported = pair.in_(
        [
            (provider, kind)
            for provider in CredentialProvider
            for kind in usable_kinds_for(provider)
        ]
    )
    refreshable = pair.in_(list(oauth_refresh.SUBSCRIPTION_REFRESH))
    was_supported = UserCredential.display_health != CredentialHealth.UNSUPPORTED
    expires_at = UserCredential.expires_at
    warning = UserCredential.display_health == CredentialHealth.EXPIRING_SOON
    # Revocation and expiry take precedence over provider support in health_of.
    return sa.and_(
        UserCredential.display_health.is_not(None),
        UserCredential.revoked_at.is_(None),
        sa.or_(
            sa.and_(
                sa.or_(expires_at.is_(None), expires_at > now),
                was_supported != supported,
            ),
            sa.and_(expires_at <= now, warning != refreshable),
            sa.and_(
                expires_at > now,
                supported,
                warning,
                UserCredential.display_next_at.is_(None) != refreshable,
            ),
        ),
    )


async def advance_credential_displays(
    session: AsyncSession, *, now: datetime, reconcile_support: bool = False
) -> None:
    """Repair due rows and, on startup, answers affected by a support change."""
    due = UserCredential.display_next_at <= now
    if reconcile_support:
        # Changes to health rules such as the warning window must also mark
        # affected rows due in their migration to refresh stored deadlines.
        due = sa.or_(due, _support_changed(now))
    credential_ids = await session.scalars(
        sa.select(UserCredential.credential_id)
        .where(due)
        .order_by(UserCredential.display_next_at, UserCredential.credential_id)
    )
    for credential_id in credential_ids:
        # Recheck under the lock: an edit can move the deadline or another
        # deployment can repair the row after the ID read.
        credential = await session.scalar(
            sa.select(UserCredential)
            .where(UserCredential.credential_id == credential_id, due)
            .options(
                load_only(
                    UserCredential.provider,
                    UserCredential.kind,
                    UserCredential.label,
                    UserCredential.expires_at,
                    UserCredential.revoked_at,
                )
            )
            .execution_options(populate_existing=True)
            # Lock one row per commit: CLI imports lock rows in caller order,
            # so a deadline-ordered lock batch could deadlock against an import.
            .with_for_update()
        )
        if credential is not None:
            store_credential_display(credential, now=now)
            await session.commit()


async def _next_delay(session: AsyncSession) -> float | None:
    """Get the wait from the stored earliest deadline and the database clock."""
    deadline = UserCredential.display_next_at
    delay = await session.scalar(
        sa.select(sa.extract("epoch", deadline - sa.func.clock_timestamp()))
        .where(deadline.is_not(None))
        .order_by(deadline, UserCredential.credential_id)
        .limit(1)
    )
    return None if delay is None else max(0.0, float(delay))


async def credential_display_deadlines(
    factory: async_sessionmaker[AsyncSession], stop: asyncio.Event
) -> None:
    """Recover due rows on start or reconnect, then wait for one deadline or wake."""
    backoff = FIRST_BACKOFF_SECONDS
    reconcile_support = True
    with worker_wakes.subscription([CREDENTIAL_DISPLAY_SUBJECT]) as changed:
        while not stop.is_set():
            changed.clear()
            delay = None
            if worker_wakes.available:
                try:
                    async with factory() as session:
                        await advance_credential_displays(
                            session,
                            now=await database_now(session),
                            reconcile_support=reconcile_support,
                        )
                        reconcile_support = False
                        delay = await _next_delay(session)
                    backoff = FIRST_BACKOFF_SECONDS
                except Exception:  # noqa: BLE001 -- an uncommitted display remains due
                    logger.exception("credential display deadline pass failed")
                    await rest(stop, backoff)
                    backoff = min(LAST_BACKOFF_SECONDS, backoff * 2)
                    continue
            await wait_for_change(changed, stop, delay)
