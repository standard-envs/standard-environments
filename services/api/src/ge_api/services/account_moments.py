"""The four moments each account reaches once, told to PostHog and Google (ADR-0116)."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from enum import StrEnum
from functools import partial
from typing import Any, Final
from urllib.parse import parse_qs

import httpx
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.background import run_beside
from ge_api.db.tables.identity import User
from ge_core.config import get_settings

logger = logging.getLogger(__name__)

#: How the web server passes on the browser's choice (`web/src/lib/account-source.ts`).
CHOICE_HEADER: Final = "x-ge-analytics"
POSTHOG_URL: Final = "https://us.i.posthog.com/i/v0/e/"
GOOGLE_URL: Final = "https://www.google-analytics.com/mp/collect"

#: Each stored source field and Google's name for it; ADR-0112 keeps its click ID back.
SOURCE_FIELDS: Final[dict[str, str | None]] = {
    "utm_source": "source",
    "utm_medium": "medium",
    "utm_campaign": "campaign",
    "utm_term": "term",
    "utm_content": "content",
    "gclid": None,
    "referring_site": "referring_site",
}
_SAVED: Final = ("google_client_id", *SOURCE_FIELDS)
#: The session.info key holding the moments a transaction asks for at its commit.
MOMENTS_KEY: Final = "ge_account_moments"


class AccountMoment(StrEnum):
    """One event name; `<name>_at` on the account says when it was claimed."""

    SIGNED_UP = "signed_up"
    CLI_CONNECTED = "cli_connected"
    FIRST_RUN_FINISHED = "first_run_finished"
    #: Asked for by the build that takes payments; this repository takes none.
    PAID = "paid"


type Sessions = async_sessionmaker[AsyncSession]


def _hide_secret(record: logging.LogRecord) -> bool:
    """Drop httpx's INFO line for Google's address, whose query holds the API secret."""
    return GOOGLE_URL not in record.getMessage()


logging.getLogger("httpx").addFilter(_hide_secret)


def note_moment(
    user_id: str, moment: AccountMoment, sessions: Sessions | None = None
) -> None:
    """Send *moment* once, beside the caller, for an account whose Allow is saved."""
    keys = get_settings().analytics
    if keys.posthog_key or (keys.google_measurement_id and keys.google_api_secret):
        run_beside(partial(_reach, user_id, moment, sessions), f"account {moment}")


def note_moment_on_commit(
    session: AsyncSession, user_id: str, moment: AccountMoment
) -> None:
    """Ask as `note_moment` does once *session* commits; a rollback drops the ask."""
    session.sync_session.info.setdefault(MOMENTS_KEY, set()).add((user_id, moment))


def note_sign_up(
    user_id: str, header: str | None, sessions: Sessions | None = None
) -> None:
    """Mark a new account signed up, saving its source after Allow, beside the caller;
    on an older account, No thanks clears what was saved."""
    run_beside(partial(_sign_up, user_id, header, sessions), "account sign-up")


async def _sign_up(user_id: str, header: str | None, sessions: Sessions | None) -> None:
    """Claim the sign-up with the browser's choice, or apply a later No thanks."""
    # Review finding shown invalid: the header reaches only its sender's own row, which
    # their own cookies fill anyway. A value PostgreSQL refuses is logged and not sent.
    given = {name: values[0] for name, values in parse_qs(header or "").items()}
    choice = given.get("choice")
    saved: dict[str, Any] = {}
    if choice == "allow":
        saved = {name: given.get(name) for name in SOURCE_FIELDS}
        saved["google_client_id"] = given.get("client_id")
        saved["analytics_allowed_at"] = sa.func.now()
    claimed = await _claim(user_id, AccountMoment.SIGNED_UP, sessions, saved)
    if claimed is not None and choice == "allow":
        await _send(user_id, AccountMoment.SIGNED_UP, claimed)
    elif claimed is None and choice == "deny":
        nothing = dict.fromkeys(("analytics_allowed_at", *_SAVED))
        await _update(
            user_id, User.analytics_allowed_at.is_not(None), nothing, sessions
        )


async def _reach(
    user_id: str, moment: AccountMoment, sessions: Sessions | None
) -> None:
    """Claim *moment* and send it when this call is the one that got it."""
    source = await _claim(user_id, moment, sessions)
    if source is not None:
        await _send(user_id, moment, source)


async def _claim(
    user_id: str,
    moment: AccountMoment,
    sessions: Sessions | None,
    saved: Mapping[str, Any] | None = None,
) -> Mapping[str, Any] | None:
    """Stamp *moment* and return the account's source, or None if it is not ours to
    send. *saved* is what a sign-up stores; any other moment needs a saved Allow."""
    stamp = getattr(User, f"{moment}_at")
    unclaimed = stamp.is_(None)
    if saved is None:
        unclaimed = sa.and_(
            unclaimed, User.analytics_allowed_at.is_not(None), User.is_active.is_(True)
        )
    return await _update(
        user_id, unclaimed, {stamp.key: sa.func.now(), **(saved or {})}, sessions
    )


async def _update(
    user_id: str,
    where: sa.ColumnElement[bool],
    values: Mapping[str, Any],
    sessions: Sessions | None,
) -> Mapping[str, Any] | None:
    """Write one account in its own transaction; return its source if *where* held."""
    # Imported here: `db.session` imports the services its commit hooks start.
    from ge_api.db.session import get_sessionmaker

    async with (sessions or get_sessionmaker())() as session, session.begin():
        row = (
            await session.execute(
                sa.update(User)
                .where(User.user_id == user_id, where)
                .values(**values)
                .returning(*(getattr(User, name) for name in _SAVED))
                .execution_options(synchronize_session=False)
            )
        ).one_or_none()
    return None if row is None else dict(row._mapping)


async def _send(user_id: str, moment: AccountMoment, saved: Mapping[str, Any]) -> None:
    """Tell each configured service once. A failure is logged and not retried, since a
    retry could count the account twice."""
    keys = get_settings().analytics
    source = {name: saved[name] for name in SOURCE_FIELDS if saved[name]}
    if keys.posthog_key:
        # The account ID is what the app's own PostHog client identifies (ADR-0114);
        # our server's address says nothing about where the person is.
        await _post(
            "PostHog",
            moment,
            POSTHOG_URL,
            {
                "api_key": keys.posthog_key,
                "event": moment,
                "distinct_id": user_id,
                "properties": {
                    **source,
                    "$geoip_disable": True,
                    "$set_once": source,
                },
            },
        )
    secret = keys.google_api_secret and keys.google_api_secret.get_secret_value()
    visitor = saved["google_client_id"]
    if keys.google_measurement_id and secret and visitor:
        params = {
            google: source[name]
            for name, google in SOURCE_FIELDS.items()
            if google and name in source
        }
        await _post(
            "Google",
            moment,
            GOOGLE_URL,
            {"client_id": visitor, "events": [{"name": moment, "params": params}]},
            {"measurement_id": keys.google_measurement_id, "api_secret": secret},
        )


async def _post(
    service: str,
    moment: AccountMoment,
    url: str,
    body: dict[str, Any],
    query: dict[str, str] | None = None,
) -> None:
    """Send one event, logging a refusal by its class: its text can hold the address."""
    try:
        async with httpx.AsyncClient() as http:
            (await http.post(url, params=query, json=body)).raise_for_status()
    except httpx.HTTPError as exc:
        logger.warning("%s not sent to %s: %s", moment, service, type(exc).__name__)
