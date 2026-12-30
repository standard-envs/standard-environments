"""Store the viewer's saved plugin and workflow picker cards beside their verdicts."""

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
from ge_api.services.refinement_credentials import offered_credentials
from ge_api.services.refinement_roles import RefinementRefused
from ge_api.services.roster_payload import dedupe_roster_models
from ge_core.models.credential import CredentialKind
from ge_core.pinned_clis import plugin_harnesses_for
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


async def viewer_cards(
    session: AsyncSession,
    reads: ViewerRosterReads,
    principal: Principal,
    credentials: Sequence[UserCredential],
) -> dict[str, dict[str, Any]]:
    """Build separate plugin and workflow views from this viewer's held credentials."""
    owned = [key for key in credentials if key.user_id == principal.user_id]
    held = {key.credential_id for key in owned}
    cards: dict[str, dict[str, Any]] = {}
    saved = await _picked_keys(session, principal)
    sign_ins = [key for key in owned if key.kind is CredentialKind.OAUTH_SUBSCRIPTION]
    workflow_harnesses = plugin_harnesses_for(()) if sign_ins else ()
    for harness in dict.fromkeys((*saved, *workflow_harnesses)):
        keys = frozenset(held & saved.get(harness, set()))
        plugin = (
            await _build_card(session, reads, principal, owned, harness, keys)
            if harness in saved
            else None
        )
        try:
            offered = (
                await offered_credentials(
                    session, principal.user_id, harness, (), credentials=sign_ins
                )
                if harness in workflow_harnesses
                else []
            )
        except RefinementRefused:
            offered = []  # A refused CLI has no offers in the workflow settings.
        workflow_keys = frozenset(key.credential_id for key in offered)
        workflow = None
        if workflow_keys:
            workflow = (
                plugin
                if len(sign_ins) == len(owned)
                and keys == workflow_keys
                and plugin is not None
                else await _build_card(
                    session, reads, principal, sign_ins, harness, workflow_keys
                )
            )
        if plugin is not None or workflow is not None:
            cards[harness] = dict(plugin or {})
            if workflow is not None:
                cards[harness]["workflow"] = workflow
    return cards


async def _build_card(
    session: AsyncSession,
    reads: ViewerRosterReads,
    principal: Principal,
    credentials: Sequence[UserCredential],
    harness: str,
    keys: frozenset[UUID],
) -> dict[str, Any] | None:
    """Serialize the stored full row for one harness and requested key scope."""
    try:
        roster = await viewer_roster(
            session,
            reads,
            principal,
            only=harness,
            plugin_picks=True,
            credential_ids=keys,
            credentials=credentials,
            for_pick_card=True,
        )
        rows, shared = dedupe_roster_models(roster)
    except SQLAlchemyError:
        raise  # The transaction is spent: both marks stay for the retry.
    except Exception:  # noqa: BLE001 -- its page reads GET /agents instead
        logger.exception("no %s pick card for %s", harness, principal.user_id)
        return None
    for row in rows:
        if row.name != harness:
            continue
        return {
            "row": row.model_dump(mode="json", exclude_unset=True),
            "shared_models": {
                ref: [
                    model.model_dump(mode="json", exclude_unset=True)
                    for model in models
                ]
                for ref, models in shared.items()
            },
            "credential_ids": sorted(map(str, keys)),
        }
    return None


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
