"""Store the card each saved plugin pick opens on, beside its verdicts (STA-230)."""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    AgentPickCard,
    PluginRoleSettings,
    PluginSettings,
    UserCredential,
    UserPluginPick,
)
from ge_api.services.agents import ViewerRosterReads, viewer_roster
from ge_api.services.credentials import credential_health
from ge_api.services.model_catalogs import credential_live_account_catalog
from ge_api.services.roster_payload import dedupe_roster_models
from ge_core.models.credential import RUNNABLE_HEALTH
from ge_core.ports.identity import ADMIN_ROLES, Principal

logger = logging.getLogger(__name__)


async def _picked_keys(
    session: AsyncSession, principal: Principal
) -> dict[str, set[UUID | None]]:
    """The keys saved picks name, by harness: the viewer's own picks, and for an admin
    or dev the shared ones, whose cards only they open."""
    picks = [
        sa.select(UserPluginPick.agent, UserPluginPick.credential_id).where(
            UserPluginPick.user_id == principal.user_id
        )
    ]
    if principal.role in ADMIN_ROLES:
        picks += [
            sa.select(table.agent, table.credential_id)
            for table in (PluginSettings, PluginRoleSettings)
        ]
    found: dict[str, set[UUID | None]] = {}
    for harness, key in (await session.execute(sa.union_all(*picks))).all():
        if harness is not None:
            found.setdefault(harness, set()).add(key)
    return found


def _lists_live(
    session: AsyncSession,
    reads: ViewerRosterReads,
    credentials: Sequence[UserCredential],
) -> bool:
    """Whether a card of these keys would call a provider: an OpenRouter key's list is
    stored nowhere yet, so its viewer keeps the page's own read."""
    # Review (check only the keys the picks name), shown invalid: every card build lists
    # each provider's default own key, picked or not (`own_key_catalogs`), so one
    # runnable OpenRouter key makes every build call OpenRouter.
    return reads.settings.cheaperinference_byok_enabled and any(
        credential_health(credential) in RUNNABLE_HEALTH
        and credential_live_account_catalog(session, reads.catalogs, credential)
        for credential in credentials
    )


async def viewer_cards(
    session: AsyncSession,
    reads: ViewerRosterReads,
    principal: Principal,
    credentials: Sequence[UserCredential],
) -> dict[str, dict[str, Any]]:
    """Each picked harness's card as the page reads it, from the vault the caller read:
    another account's key adds nothing, and a card that fails to build is left out."""
    if _lists_live(session, reads, credentials):
        return {}
    held = {credential.credential_id for credential in credentials}
    cards: dict[str, dict[str, Any]] = {}
    for harness, picked in (await _picked_keys(session, principal)).items():
        keys = held & picked
        try:
            roster = await viewer_roster(
                session,
                reads,
                principal,
                only=harness,
                plugin_picks=True,
                credential_ids=frozenset(keys),
                credentials=credentials,
            )
            rows, shared = dedupe_roster_models(roster)
        except SQLAlchemyError:
            raise  # The transaction is spent: both marks stay for the retry.
        except Exception:  # noqa: BLE001 -- its page reads `GET /agents` instead
            logger.exception("no %s pick card for %s", harness, principal.user_id)
            continue
        for row in rows:
            cards[row.name] = {
                "row": row.model_dump(mode="json", exclude_unset=True),
                # Review (store shared lists once per viewer), shown invalid: the lists
                # are short, 12 to 31 KB a card in a stand-in build (2026-12-08).
                "shared_models": {
                    ref: [
                        model.model_dump(mode="json", exclude_unset=True)
                        for model in models
                    ]
                    for ref, models in shared.items()
                },
                "credential_ids": sorted(map(str, keys)),
            }
    return cards


async def write_cards(
    session: AsyncSession,
    user_id: str,
    cards: Mapping[str, dict[str, Any]],
    now: datetime,
) -> None:
    """Upsert the viewer's new and changed cards and delete those no pick opens."""
    rows = await session.execute(
        sa.select(AgentPickCard.harness, AgentPickCard.card).where(
            AgentPickCard.user_id == user_id
        )
    )
    stored = {harness: card for harness, card in rows.all()}
    changed = {
        harness: card for harness, card in cards.items() if stored.get(harness) != card
    }
    if changed:
        insert = pg_insert(AgentPickCard).values(
            [
                {
                    "user_id": user_id,
                    "harness": harness,
                    "card": card,
                    "updated_at": now,
                }
                for harness, card in changed.items()
            ]
        )
        await session.execute(
            insert.on_conflict_do_update(
                index_elements=["user_id", "harness"],
                set_={
                    "card": insert.excluded.card,
                    "updated_at": insert.excluded.updated_at,
                },
            )
        )
    if gone := stored.keys() - cards.keys():
        await session.execute(
            sa.delete(AgentPickCard).where(
                AgentPickCard.user_id == user_id, AgentPickCard.harness.in_(gone)
            )
        )
