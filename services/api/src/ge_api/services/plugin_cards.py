"""Each shipped plugin's card: the manifest facts REST answers and Zero stores."""

from __future__ import annotations

import re
from collections.abc import Sequence
from operator import itemgetter
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import Insert
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.analysis_targets import PluginLaunch
from ge_api.db.tables import (
    PluginCard,
    PluginRoleSettings,
    PluginSettings,
    UserCredential,
    UserPluginPick,
)
from ge_api.schemas import PluginSourcesRead
from ge_api.services.harbor_checks import PICK_PLUGIN, checker_clis, checks_launch
from ge_api.services.plugin_runs import (
    launch_levels,
    picks_through_gateway,
    plugin_clis,
    plugin_launch,
    plugin_settings,
)
from ge_core.pinned_clis import pinned_cli
from ge_core.run_plugins import Plugin, published_skill_files


def role_clis(found: Plugin, harnesses: Sequence[str]) -> list[str]:
    """What a role may pick: its own harnesses the plugin can run, or all it can."""
    runnable = plugin_clis(
        conversational=False,
        skill_files=published_skill_files(found),
        external=found.manifest.external,
    )
    names = {row.name for name in runnable if (row := pinned_cli(name)) is not None}
    if not harnesses:
        return list(runnable)
    return [
        harness
        for harness in harnesses
        if (row := pinned_cli(harness)) is not None and row.name in names
    ]


# Review finding (type this dict), shown invalid: the REST answer builds
# `PluginSettingsRead` from it, which validates every field it declares.
def card_facts(found: Plugin) -> dict[str, Any]:
    """What a card shows from the shipped manifest alone, roles apart, as JSON."""
    manifest = found.manifest
    sources = manifest.sources
    return {
        "plugin": found.name,
        "title": manifest.title,
        "version": found.version,
        "description": manifest.description,
        "targets": list(found.targets),
        "conversational": manifest.conversational,
        "external": manifest.external,
        "own_picks": manifest.own_picks,
        "launch_levels": [level.value for level in launch_levels(found)],
        "clis": list(
            plugin_clis(
                conversational=manifest.conversational,
                skill_files=published_skill_files(found),
                external=manifest.external,
            )
        ),
        "sources": PluginSourcesRead.model_validate(
            sources.model_dump(include={"title", "key", "fields"})
        ).model_dump(mode="json")
        if sources is not None
        else None,
        "service_credentials": [
            {
                "name": slot.name,
                "title": slot.title,
                "provider": slot.provider.credential_provider.value,
                "kinds": [kind.value for kind in slot.provider.credential_kinds],
            }
            for slot in manifest.service_credentials
        ],
        "sign_ins": [
            {"name": row.name, "title": row.title} for row in manifest.sign_ins
        ],
    }


# Review finding (a rolled-back release keeps the newer card), kept: a migration
# deletes its row when the older card must show (run-analysis plugin OKF note).
# Review finding (a part past int32 fails the write), kept: versions come from the
# shipped `plugin.toml` files, never from a date or input.
def version_order(version: str) -> list[int]:
    """A version's semver precedence as integers: release, then pre-release labels."""
    release, dash, early = version.partition("+")[0].partition("-")
    order = [*map(int, re.findall(r"\d+", release)), int(not dash)]
    for label in early.split(".") if dash else ():
        # A number sorts below a word, and the closing 0 keeps "a" below "ab".
        order += [0, int(label)] if label.isdigit() else [1, *map(ord, label), 0]
    return order


def _card_upsert(
    plugin: str, launch: PluginLaunch, card: dict[str, Any], order: list[int]
) -> Insert:
    """Insert or restate one card, unless a newer release already stored it."""
    statement = pg_insert(PluginCard).values(
        plugin=plugin, launch=launch, card=card, version_order=order
    )
    columns = ("launch", "card", "version_order")
    return statement.on_conflict_do_update(
        index_elements=[PluginCard.plugin],
        set_={name: statement.excluded[name] for name in columns},
        where=sa.and_(
            statement.excluded.version_order >= PluginCard.version_order,
            sa.or_(
                *(
                    PluginCard.__table__.c[name].is_distinct_from(
                        statement.excluded[name]
                    )
                    for name in columns
                )
            ),
        ),
    )


async def _restate_routes(sessions: async_sessionmaker[AsyncSession]) -> None:
    """Rewrite each route flag today's harness registry answers differently, one row a
    transaction and only while the pick is as read, so no save can deadlock with it."""
    for table in (PluginSettings, PluginRoleSettings, UserPluginPick):
        # Review finding (page this read), shown invalid: at most one row per person,
        # plugin and role, read once a start. No incident calls for a size limit
        # (CLAUDE.md, Code rule 12).
        async with sessions() as session:
            saved = list(
                await session.execute(
                    sa.select(table, UserCredential).join(
                        UserCredential,
                        UserCredential.credential_id == table.credential_id,
                    )
                )
            )
        for row, credential in saved:
            flag = picks_through_gateway(row.agent, credential)
            if flag == row.via_gateway:
                continue
            async with sessions() as session, session.begin():
                await session.execute(
                    sa.update(table)
                    .where(
                        *(
                            column == getattr(row, column.key)
                            for column in table.__table__.primary_key
                        ),
                        table.agent.is_not_distinct_from(row.agent),
                        table.credential_id == row.credential_id,
                    )
                    .values(via_gateway=flag)
                )


async def publish_plugin_cards(sessions: async_sessionmaker[AsyncSession]) -> None:
    """At start, store every card for Zero and restate which picks are gateway routes.
    No card is deleted here: a late older pod must not remove a newer release's."""
    async with sessions() as session, session.begin():
        # A switch save waits, so none falls between its read here and the card write.
        # Review finding (a save holding its row lock deadlocks here), shown invalid:
        # Postgres puts a holder's stronger request ahead of the waiters it blocks.
        await session.execute(sa.text("LOCK TABLE plugin_settings IN EXCLUSIVE MODE"))
        cards = [
            (
                found.name,
                plugin_launch(found, row),
                {
                    **card_facts(found),
                    "roles": [
                        {"role": spec.name, "clis": role_clis(found, spec.harnesses)}
                        for spec in found.manifest.roles
                    ],
                },
                version_order(found.version),
            )
            for found, row in await plugin_settings(session)
        ]
        harbor_launch, _ = await checks_launch(session)
        harbor = {"plugin": PICK_PLUGIN, "clis": list(checker_clis())}
        # Review finding (an older pod can restate this card's CLIs), kept: it has no
        # manifest and the API no ordered revision, so the last start wins, as at a tie.
        cards.append((PICK_PLUGIN, harbor_launch, harbor, []))
        # One order for every pod, so two starting together cannot deadlock.
        for card in sorted(cards, key=itemgetter(0)):
            await session.execute(_card_upsert(*card))
    await _restate_routes(sessions)
