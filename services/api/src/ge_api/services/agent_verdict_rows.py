"""Store each viewer's deferred roster verdicts, rebuilt on source commits (STA-224)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.adapters.harbor_roster import (
    discovery_degraded,
    native_agent_definitions,
)
from ge_api.db.tables import (
    AgentVerdict,
    AgentVerdictInputs,
    AgentVerdictViewer,
    ModelEndpoint,
    User,
    UserCredential,
)
from ge_api.db.tables.agent_verdicts import VerdictContext
from ge_api.services.agent_pick_cards import viewer_cards, write_cards
from ge_api.services.agents import ViewerRosterReads, viewer_roster
from ge_api.services.ask_consumer import (
    FIRST_BACKOFF_SECONDS,
    LAST_BACKOFF_SECONDS,
    rest,
)
from ge_api.services.credentials import list_credentials
from ge_api.services.endpoints import (
    effective_status,
    endpoint_catalog,
    endpoint_is_live,
    list_endpoints,
    live_until,
    reprobe_candidate,
)
from ge_api.services.harness_registry_rows import (
    PostgresRegistrySnapshots,
    admitted_registry,
    registry_identity,
)
from ge_api.services.judge_catalogs import build_judge_catalogs
from ge_api.services.judge_source_rows import write_judge_sources
from ge_api.services.platform_catalogs import catalogs_on_session
from ge_api.services.relay_slots import RELAY_LIVE
from ge_api.services.worker_wakes import wait_for_change, worker_wakes
from ge_api.settings import CredentialModelCatalog
from ge_cli_core.models.model_providers import (
    ModelSurface,
    judge_billed_by_platform_gateway,
)
from ge_core.adapters.model_catalogs import OPENROUTER_PROVIDER_ID, ModelCatalogService
from ge_core.build_info import worker_source_commit
from ge_core.config import IdentityBackend, Settings
from ge_core.harbor.harness_registry import (
    MAX_SNAPSHOT_AGE_SECONDS,
    HarnessRegistryView,
)
from ge_core.ports.identity import Principal, Role

logger = logging.getLogger(__name__)

AGENT_VERDICT_SUBJECT = "queue:agent-verdicts"
#: Serializes catalog watch changes before viewer marker locks (ADR-0054).
CATALOG_WATCH_LOCK = (1920, 1)
#: Each stored context and the `plugin_picks` its roster read passes.
CONTEXTS: tuple[tuple[VerdictContext, bool], ...] = (("trial", False), ("plugin", True))
#: The credential columns a deferred verdict reads; a change re-marks the owner.
CREDENTIAL_COLUMNS = (
    "user_id",
    "provider",
    "kind",
    "label",
    "secret_ref",
    "is_default",
    "created_at",
    "last_used_at",
    "expires_at",
    "revoked_at",
)
#: `last_seen_at` stays out: a lapse is stored as a status write (`relay_lapses`), and
#: only a heartbeat reviving a lapsed relay marks. `probe_reason` ends a reprobe.
ENDPOINT_COLUMNS = (
    "user_id",
    "access",
    "label",
    "status",
    "revoked_at",
    "last_probe_at",
    "probe_reason",
)
#: The model columns `endpoint_catalog` reads.
MODEL_COLUMNS = (
    "endpoint_id",
    "model_id",
    "gateway_alias",
    "display_name",
    "context_length",
    "reasoning_efforts",
    "default_reasoning_effort",
    "supports_tools",
    "supports_vision",
    "supports_reasoning",
    "model_format",
    "quantization",
    "quantization_unrecognized",
    "declared_quantization",
    "disappeared_at",
    "judge_certified_at",
)
#: Tables whose rows name their owner in `user_id`.
OWNER_SOURCES = (
    ("user_credentials", CREDENTIAL_COLUMNS),
    ("model_endpoints", ENDPOINT_COLUMNS),
    ("users", ("role",)),
)
#: Deployment-wide rows: row filter, watched columns, events that re-mark every
#: viewer, and JSON keys a compared column drops.
SHARED_SOURCES: tuple[
    tuple[
        str,
        tuple[str, str] | None,
        tuple[str, ...],
        tuple[str, ...],
        Mapping[str, tuple[str, ...]],
    ],
    ...,
] = (
    # Review (#3419, "bound catalog rebuild fan-out"), shown invalid: `GET /agents`
    # reads this same stored list per request; a changed list rebuilds every viewer
    # once, as the PR body measures, and Code rule 12 bars a budget with no incident.
    (
        "platform_catalogs",
        None,
        ("provider_id", "endpoint", "models"),
        ("INSERT", "DELETE", "UPDATE"),
        {},
    ),
    (
        "gateway_platform_catalogs",
        None,
        ("gateway_id", "provider_id", "models"),
        ("INSERT", "DELETE", "UPDATE"),
        {},
    ),
    # A registry DELETE drops another image's row a day after its use; a rebuild of
    # unchanged harnesses or a repeated failure moves only these stamps and the digest.
    (
        "harness_registry_snapshots",
        None,
        ("snapshot", "error"),
        ("INSERT", "UPDATE"),
        {"snapshot": ("generated_at", "refresh_attempted_at", "digest")},
    ),
)
_NOTIFY = f"PERFORM pg_notify('ge_worker_queues', '{AGENT_VERDICT_SUBJECT}');"
#: Every mark runs at commit, so no marker lock outlives a write's network calls.
_AT_COMMIT = "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW"
_MARK = f"""CREATE FUNCTION agent_verdict_mark(owner text) RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO agent_verdict_viewers (user_id, dirty_version)
        SELECT user_id, gen_random_uuid() FROM users WHERE user_id = owner
        ON CONFLICT (user_id) DO UPDATE SET dirty_version = EXCLUDED.dirty_version;
    {_NOTIFY}
END;
$$"""
_SHARED = f"""CREATE FUNCTION agent_verdict_shared_changed() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    watched text[];
    address text;
    is_gateway boolean := TG_TABLE_NAME = 'gateway_platform_catalogs';
    matches boolean;
BEGIN
    IF TG_TABLE_NAME = 'platform_catalogs' OR is_gateway THEN
        PERFORM pg_advisory_xact_lock({CATALOG_WATCH_LOCK[0]}, {CATALOG_WATCH_LOCK[1]});
        SELECT CASE WHEN is_gateway THEN gateway_provider_ids
                    ELSE platform_provider_ids END,
               gateway_address INTO watched, address
        FROM agent_verdict_inputs WHERE scope = 'deployment';
        IF watched IS NOT NULL THEN
            IF is_gateway THEN
                matches := (OLD.gateway_id = address AND OLD.provider_id = ANY(watched))
                    OR (NEW.gateway_id = address AND NEW.provider_id = ANY(watched));
            ELSE
                matches := OLD.provider_id = ANY(watched)
                    OR NEW.provider_id = ANY(watched);
            END IF;
            IF matches IS NOT TRUE THEN
                RETURN NULL;
            END IF;
        END IF;
    END IF;
    -- Locked in one order, so two deployment-wide marks never deadlock.
    UPDATE agent_verdict_viewers SET dirty_version = gen_random_uuid()
    WHERE user_id IN (
        SELECT user_id FROM agent_verdict_viewers ORDER BY user_id FOR UPDATE
    );
    {_NOTIFY}
    RETURN NULL;
END;
$$"""


def _owner_function(name: str, owner: Callable[[str], str], key: str) -> str:
    """A trigger function marking the owner *owner* finds from the row, and on an
    update that moves *key*, the new owner too."""
    return f"""CREATE FUNCTION {name}() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        {owner("NEW")}
    ELSIF TG_OP = 'DELETE' THEN
        {owner("OLD")}
    ELSE
        {owner("OLD")}
        IF NEW.{key} IS DISTINCT FROM OLD.{key} THEN
            {owner("NEW")}
        END IF;
    END IF;
    RETURN NULL;
END;
$$"""


def _changed(
    columns: Sequence[str], dropped: Mapping[str, tuple[str, ...]] | None = None
) -> str:
    """Compare watched columns while preserving SQL null semantics; a JSON column
    in *dropped* is compared without its named keys."""

    removed = {
        column: f" - ARRAY[{', '.join(f"'{key}'" for key in keys)}]"
        for column, keys in (dropped or {}).items()
    }

    def side(record: str) -> str:
        """The watched values of *record*, `OLD` or `NEW`."""
        return ", ".join(
            f"{record}.{column}{removed.get(column, '')}" for column in columns
        )

    return f"ROW({side('OLD')}) IS DISTINCT FROM ROW({side('NEW')})"


def _triggers(table: str, function: str, columns: Sequence[str]) -> tuple[str, ...]:
    """Insert and delete always fire; an update fires when a watched column moved."""
    return (
        f"CREATE CONSTRAINT TRIGGER agent_verdict_{table}_insert_delete "
        f"AFTER INSERT OR DELETE ON {table} "
        f"{_AT_COMMIT} EXECUTE FUNCTION {function}()",
        f"CREATE CONSTRAINT TRIGGER agent_verdict_{table}_update "
        f"AFTER UPDATE OF {', '.join(columns)} ON {table} "
        f"{_AT_COMMIT} WHEN ({_changed(columns)}) EXECUTE FUNCTION {function}()",
    )


def _shared_triggers(
    table: str,
    row: tuple[str, str] | None,
    columns: Sequence[str],
    events: Sequence[str],
    dropped: Mapping[str, tuple[str, ...]],
) -> tuple[str, ...]:
    """One trigger per event on a deployment-wide table, limited to its *row*."""
    statements = []
    for event in events:
        record = "OLD" if event == "DELETE" else "NEW"
        conditions = [f"{record}.{row[0]} = '{row[1]}'"] if row else []
        of = ""
        if event == "UPDATE":
            of = f" OF {', '.join(columns)}"
            conditions.append(_changed(columns, dropped))
        when = f"WHEN ({' AND '.join(conditions)}) " if conditions else ""
        statements.append(
            f"CREATE CONSTRAINT TRIGGER agent_verdict_{table}_{event.lower()} "
            f"AFTER {event}{of} ON {table} {_AT_COMMIT} {when}"
            "EXECUTE FUNCTION agent_verdict_shared_changed()"
        )
    return tuple(statements)


# Review (#3419, "heartbeat at the liveness cutoff"), shown invalid: reads count a relay
# lapsed only once `now - last_seen_at > RELAY_LIVE` (`effective_status`), so `>=` would
# add just the instant at which every read still counts the relay live; the boundary
# test pins both comparisons together.
def _revival_trigger(lapse: timedelta) -> str:
    """A heartbeat landing over *lapse* after the last revives a relay reads counted
    as lapsed, which `relay_lapses` may not have stored as a status yet."""
    return (
        "CREATE CONSTRAINT TRIGGER agent_verdict_model_endpoints_revival "
        f"AFTER UPDATE OF last_seen_at ON model_endpoints {_AT_COMMIT} WHEN "
        "(NEW.last_seen_at > COALESCE(OLD.last_seen_at, '-infinity') "
        f"+ interval '{int(lapse.total_seconds())} seconds') "
        "EXECUTE FUNCTION agent_verdict_owner_changed()"
    )


def verdict_trigger_sql() -> tuple[str, ...]:
    """Every statement that installs the marking functions and source triggers."""
    endpoint_owner = (
        "PERFORM agent_verdict_mark(user_id) FROM model_endpoints "
        "WHERE endpoint_id = {}.endpoint_id;"
    )
    return (
        _MARK,
        _SHARED,
        _owner_function(
            "agent_verdict_owner_changed",
            lambda record: f"PERFORM agent_verdict_mark({record}.user_id);",
            "user_id",
        ),
        _owner_function(
            "agent_verdict_model_changed", endpoint_owner.format, "endpoint_id"
        ),
        *(
            statement
            for table, columns in OWNER_SOURCES
            for statement in _triggers(table, "agent_verdict_owner_changed", columns)
        ),
        _revival_trigger(RELAY_LIVE),
        *_triggers("endpoint_models", "agent_verdict_model_changed", MODEL_COLUMNS),
        *(
            statement
            for table, row, columns, events, dropped in SHARED_SOURCES
            for statement in _shared_triggers(table, row, columns, events, dropped)
        ),
    )


@dataclass(frozen=True)
class VerdictRow:
    """One stored verdict: its context, harness, roster position, REST body, and
    whether its reader should ask for a stale endpoint's re-probe."""

    context: VerdictContext
    harness: str
    position: int
    verdict: dict[str, Any]
    # Review (#3433, "no reader observes the flag"), shown invalid: by ruling Q3 the
    # reader is STA-228's Zero query over these rows; until then `GET /agents` keeps
    # queuing the re-probe itself, so nothing waits on this flag.
    reprobe_due: bool = False


async def viewer_verdicts(
    session: AsyncSession,
    reads: ViewerRosterReads,
    user_id: str,
    role: Role,
    *,
    endpoints: Sequence[ModelEndpoint],
    credentials: Sequence[UserCredential],
) -> list[VerdictRow]:
    """Both contexts' rows as `GET /agents?defer_models=true` serialises them, from
    the vault the caller read; self-hosted trial rows ask for a pending re-probe."""
    principal = Principal(user_id=user_id, role=role)
    reprobe = any(reprobe_candidate(endpoint) for endpoint in endpoints)
    self_hosted = await endpoint_catalog(session, user_id=user_id, endpoints=endpoints)
    built: list[VerdictRow] = []
    for context, plugin_picks in CONTEXTS:
        # Review (#3419, "bound credential fan-out"), shown invalid: Code rule 12 bars
        # a cap with no recorded incident, and `GET /agents` builds this same roster on
        # every read; a stored row builds it once per marked write instead.
        roster = await viewer_roster(
            session,
            reads,
            principal,
            self_hosted_catalog=self_hosted,
            include_models=False,
            plugin_picks=plugin_picks,
            credentials=credentials,
        )
        built.extend(
            VerdictRow(
                context,
                row.name,
                position,
                row.model_dump(mode="json", exclude_unset=True),
                # The roster's own condition for offering self-hosted models.
                reprobe
                and not plugin_picks
                and reads.gateway_available
                and row.routing.self_hosted_smoke_proven,
            )
            for position, row in enumerate(roster)
        )
    return built


def verdict_changes(
    stored: Mapping[tuple[str, str], tuple[int, dict[str, Any], bool]],
    built: Sequence[VerdictRow],
) -> tuple[list[VerdictRow], list[tuple[str, str]]]:
    """The rows that are new or differ, and the stored keys no longer built."""
    upserts = [
        row
        for row in built
        if stored.get((row.context, row.harness))
        != (row.position, row.verdict, row.reprobe_due)
    ]
    keys = {(row.context, row.harness) for row in built}
    return upserts, [key for key in stored if key not in keys]


def registry_expiry(registry: HarnessRegistryView) -> datetime | None:
    """When a fresh registry's routing evidence stops counting, as the roster's
    `retained_platform_litellm_model` measures it; None for any other registry."""
    if registry.freshness != "fresh" or registry.generated_at is None:
        return None
    return registry.generated_at + timedelta(seconds=MAX_SNAPSHOT_AGE_SECONDS)


def verdict_deadline(
    credentials: Sequence[UserCredential],
    endpoints: Sequence[ModelEndpoint],
    registry: HarnessRegistryView,
    now: datetime,
) -> datetime | None:
    """The first moment a verdict changes with no write: a live probe aging out,
    a key reaching its `expires_at`, or the registry expiring."""
    expires = registry_expiry(registry)
    moments = [expires] if expires is not None and expires > now else []
    moments += [
        credential.expires_at
        for credential in credentials
        if credential.revoked_at is None
        and credential.expires_at is not None
        and credential.expires_at > now
    ]
    moments += (
        until
        for endpoint in endpoints
        if endpoint_is_live(endpoint, now) and (until := live_until(endpoint))
    )
    return min(moments, default=None)


def _lapsed_relays(read: Sequence[ModelEndpoint], now: datetime) -> list[UUID]:
    """Relays lapsed by heartbeat age at *now* but not stored so; *now* is no earlier
    than the build's clock, so these include every relay it counted lapsed."""
    return [
        endpoint.endpoint_id
        for endpoint in read
        if effective_status(endpoint, now) is not endpoint.status
    ]


async def rebuild_viewer(
    session: AsyncSession,
    reads: ViewerRosterReads,
    user_id: str,
    version: UUID | None,
    *,
    now: datetime,
    cards_version: UUID | None = None,
    judge_catalogs: ModelCatalogService | None = None,
) -> bool:
    """Write the viewer's cards, judge sources and due verdicts under their marks."""
    role = await session.scalar(sa.select(User.role).where(User.user_id == user_id))
    if role is None:
        return False
    endpoints = await list_endpoints(session, user_id=user_id)
    built: list[VerdictRow] = []
    credentials = await list_credentials(session, user_id=user_id)
    principal = Principal(user_id=user_id, role=Role(role))
    if version is not None:
        built = await viewer_verdicts(
            session,
            reads,
            user_id,
            Role(role),
            endpoints=endpoints,
            credentials=credentials,
        )
    deadline = verdict_deadline(credentials, endpoints, reads.registry, now)
    # Review (a card's model list ages out with no write), shown invalid: its lists are
    # stored rows, read as fresh at any age; the one that expires by the clock, the
    # self-hosted list, reaches no card.
    # Review (build no cards for a `dirty_version` mark alone), shown invalid: keys,
    # roles, the registry and a deployment change cards too, and the mark names none.
    cards = await viewer_cards(session, reads, principal, credentials)
    judges = await build_judge_catalogs(
        session,
        judge_catalogs if judge_catalogs is not None else reads.catalogs,
        principal,
        credentials,
        settings=reads.settings,
        gateway_available=reads.gateway_available,
        gateway_id=reads.gateway_id,
        credential_ids={row.credential_id for row in credentials},
        endpoints=endpoints,
    )
    # Lock order: account (as an account deletion does), relays, marker (as a heartbeat
    # marks at commit), so neither deadlocks; a deleted account writes nothing.
    account = await session.scalar(
        sa.select(User.user_id)
        .where(User.user_id == user_id)
        .with_for_update(read=True, key_share=True)
    )
    if account is None:
        await session.rollback()
        return False
    if lapsed := _lapsed_relays(endpoints, datetime.now(UTC)):
        # In `endpoint_id` order, as the lapse pass locks them; a healthy relay is never
        # held, so its pings and refreshes never wait on a rebuild.
        heartbeats = await session.execute(
            sa.select(ModelEndpoint.endpoint_id, ModelEndpoint.last_seen_at)
            .where(ModelEndpoint.endpoint_id.in_(lapsed))
            .order_by(ModelEndpoint.endpoint_id)
            .with_for_update(read=True)
        )
        read = {endpoint.endpoint_id: endpoint.last_seen_at for endpoint in endpoints}
        if any(read[endpoint_id] != at for endpoint_id, at in heartbeats.all()):
            # A heartbeat under the cutoff landed during the build and marks no one.
            await session.execute(sa.select(sa.func.agent_verdict_mark(user_id)))
            await session.commit()
            return False
    marker = await session.execute(
        sa.select(AgentVerdictViewer.dirty_version, AgentVerdictViewer.cards_version)
        .where(AgentVerdictViewer.user_id == user_id)
        .with_for_update()
    )
    held, held_cards = marker.one_or_none() or (None, None)
    cards_hold = held_cards == cards_version
    if held != version or (version is None and not cards_hold):
        # A source commit landed during the build; its own mark rebuilds again.
        await session.rollback()
        return False
    built_marks: dict[str, Any] = {}
    if version is not None:
        await _write_verdicts(session, user_id, built, now)
        built_marks |= {"dirty_version": None, "next_at": deadline}
    # Written even when a card mark landed during the build, for the next pass to take:
    # the stored cards may name a key whose revoke set the mark cleared here.
    await write_cards(session, user_id, cards, now)
    if cards_hold:
        await write_judge_sources(session, user_id, judges, now)
        built_marks |= {"cards_version": None}
    await session.execute(
        sa.update(AgentVerdictViewer)
        .where(AgentVerdictViewer.user_id == user_id)
        .values(built_marks)
    )
    await session.commit()
    return True


async def _write_verdicts(
    session: AsyncSession, user_id: str, built: Sequence[VerdictRow], now: datetime
) -> None:
    """Upsert the viewer's new and changed verdicts and delete those no longer built."""
    stored = await session.execute(
        sa.select(
            AgentVerdict.context,
            AgentVerdict.harness,
            AgentVerdict.position,
            AgentVerdict.verdict,
            AgentVerdict.reprobe_due,
        ).where(AgentVerdict.user_id == user_id)
    )
    upserts, gone = verdict_changes(
        {
            (context, harness): (position, verdict, due)
            for context, harness, position, verdict, due in stored.all()
        },
        built,
    )
    if upserts:
        insert = pg_insert(AgentVerdict).values(
            [
                {
                    "user_id": user_id,
                    "context": row.context,
                    "harness": row.harness,
                    "position": row.position,
                    "verdict": row.verdict,
                    "reprobe_due": row.reprobe_due,
                    "updated_at": now,
                }
                for row in upserts
            ]
        )
        await session.execute(
            insert.on_conflict_do_update(
                index_elements=["user_id", "context", "harness"],
                set_={
                    "position": insert.excluded.position,
                    "verdict": insert.excluded.verdict,
                    "reprobe_due": insert.excluded.reprobe_due,
                    "updated_at": insert.excluded.updated_at,
                },
            )
        )
    if gone:
        await session.execute(
            sa.delete(AgentVerdict).where(
                AgentVerdict.user_id == user_id,
                sa.tuple_(AgentVerdict.context, AgentVerdict.harness).in_(gone),
            )
        )


def _mark_in_user_order(*conditions: sa.ColumnElement[bool]) -> sa.Update:
    """Re-mark the viewers *conditions* select, locked in `user_id` order as the
    deployment-wide trigger locks them, so two marks queue instead of deadlocking."""
    locked = (
        sa.select(AgentVerdictViewer.user_id)
        .where(*conditions)
        .order_by(AgentVerdictViewer.user_id)
        .with_for_update()
    )
    return (
        sa.update(AgentVerdictViewer)
        .where(AgentVerdictViewer.user_id.in_(locked))
        .values(dirty_version=sa.func.gen_random_uuid())
    )


SessionFactory = Callable[[], AbstractAsyncContextManager[AsyncSession]]


async def rebuild_agent_verdicts(
    factory: SessionFactory, reads: Callable[[], Awaitable[ViewerRosterReads]]
) -> float | None:
    """Mark viewers past their deadline, rebuild every marked viewer, and return
    the wait until the next deadline; a degraded Harbor discovery fails the pass."""
    if discovery_degraded(await asyncio.to_thread(native_agent_definitions)):
        # Harbor retries a failed agent import, so the backoff retries discovery alone.
        raise RuntimeError("Harbor agent discovery is degraded; marked viewers wait")
    # The deadline is read on this process's clock, the one `endpoint_is_live` uses.
    now = datetime.now(UTC)
    async with factory() as session:
        await session.execute(
            _mark_in_user_order(AgentVerdictViewer.next_at <= now).values(next_at=None)
        )
        await session.commit()
    # The first read absorbs a registry rebuild, which marks every viewer; the read
    # after the select is no older than any version it took.
    await reads()
    async with factory() as session:
        pending = (
            await session.execute(
                sa.select(
                    AgentVerdictViewer.user_id,
                    AgentVerdictViewer.dirty_version,
                    AgentVerdictViewer.cards_version,
                ).where(
                    sa.or_(
                        AgentVerdictViewer.dirty_version.is_not(None),
                        AgentVerdictViewer.cards_version.is_not(None),
                    )
                )
            )
        ).all()
        await session.commit()
    deployment = await reads()
    failed = 0
    # Review (pre-push, no stop check per viewer), shown invalid: stop is checked
    # between passes, as in the other row consumers, and a kill mid-pass loses
    # nothing: each viewer's write is one transaction, and an unwritten viewer keeps
    # its marker.
    for user_id, version, cards_version in pending:
        # One instant per viewer: the deadline counts from the expiry check's instant.
        now = datetime.now(UTC)
        expiry = registry_expiry(deployment.registry)
        if expiry is not None and expiry <= now:
            # Past its day the roster refuses its routing proof, so read it again.
            deployment = await reads()
        # A session per viewer, so no row a previous viewer loaded is reused.
        try:
            async with factory() as session:
                await rebuild_viewer(
                    session,
                    deployment,
                    user_id,
                    version,
                    now=now,
                    cards_version=cards_version,
                    judge_catalogs=catalogs_on_session(
                        deployment.catalogs, factory, session
                    ),
                )
        except Exception:  # noqa: BLE001 -- its marker stays set for the retry
            logger.exception("agent verdict rebuild failed for %s", user_id)
            failed += 1
    if failed:
        raise RuntimeError(
            f"agent verdict rebuild failed for {failed} of {len(pending)}"
        )
    registry = deployment.registry
    if registry.freshness != "fresh":
        # A failed registry build heals through the worker's failure backoff.
        raise RuntimeError(
            f"harness registry is {registry.freshness}: {registry.error}"
        )
    async with factory() as session:
        next_at = await session.scalar(
            sa.select(sa.func.min(AgentVerdictViewer.next_at))
        )
    if next_at is None:
        return None
    return max(0.0, (next_at - datetime.now(UTC)).total_seconds())


async def registry_key(seed: Path | None) -> str | None:
    """This image's registry key, or None when its proof ledger cannot be read."""
    try:
        key, _ = await asyncio.to_thread(registry_identity, seed)
    except Exception:  # noqa: BLE001 -- the start pass then marks every viewer
        logger.exception("harness registry has no identity")
        return None
    return key


def deployment_fingerprint(
    settings: Settings,
    catalogs: ModelCatalogService,
    model_catalogs: Sequence[CredentialModelCatalog],
    gateway_available: bool,
    registry_key: str | None,
    *,
    gateway_id: str | None = None,
) -> str | None:
    """Digest the projection's inputs when both commit and registry are known."""
    commit = worker_source_commit()
    if commit is None or registry_key is None:
        return None
    facts = {
        "commit": commit,
        "registry": registry_key,
        "gateway": gateway_available,
        "byok": settings.cheaperinference_byok_enabled,
        "versions": settings.harness_versions_enabled,
        "local_owner": settings.is_local_environment
        and settings.identity.backend is IdentityBackend.DEV_HEADER,
        "providers": sorted(catalogs.providers),
        "catalog_watch": _catalog_watch(catalogs, gateway_id),
        "catalogs": [catalog.model_dump(mode="json") for catalog in model_catalogs],
    }
    digest = hashlib.sha256(json.dumps(facts, sort_keys=True).encode()).hexdigest()
    return f"sha256:{digest}"


def _catalog_watch(
    catalogs: ModelCatalogService, gateway_id: str | None
) -> dict[str, list[str] | str | None]:
    """The stored provider lists these projections can read under this deployment."""
    judges = catalogs.providers_for(ModelSurface.JUDGE)
    gateway = {
        provider.id for provider in judges if judge_billed_by_platform_gateway(provider)
    }
    platform = ({provider.id for provider in judges} - gateway).intersection(
        catalogs.stored_provider_ids()
    )
    return {
        "platform_provider_ids": sorted(platform | {OPENROUTER_PROVIDER_ID}),
        "gateway_provider_ids": sorted(gateway) if gateway_id is not None else [],
        "gateway_address": gateway_id,
    }


async def mark_new_deployment(
    session: AsyncSession,
    fingerprint: str | None,
    *,
    catalogs: ModelCatalogService,
    gateway_id: str | None = None,
) -> None:
    """Persist the catalog watch with the deployment's viewer marks."""
    await session.execute(sa.select(sa.func.pg_advisory_xact_lock(*CATALOG_WATCH_LOCK)))
    await session.execute(
        pg_insert(AgentVerdictViewer)
        .from_select(
            ["user_id", "dirty_version"],
            sa.select(User.user_id, sa.func.gen_random_uuid()),
        )
        .on_conflict_do_nothing(index_elements=["user_id"])
    )
    stored = await session.scalar(
        sa.select(AgentVerdictInputs.fingerprint).where(
            AgentVerdictInputs.scope == "deployment"
        )
    )
    if fingerprint is None or stored != fingerprint:
        await session.execute(_mark_in_user_order())
        # An unidentified build stores its watch without matching any known fingerprint.
        values = {
            "fingerprint": fingerprint or "",
            **_catalog_watch(catalogs, gateway_id),
        }
        upsert = pg_insert(AgentVerdictInputs).values(scope="deployment", **values)
        await session.execute(
            upsert.on_conflict_do_update(
                index_elements=["scope"],
                set_={key: upsert.excluded[key] for key in values},
            )
        )
    await session.commit()


async def agent_verdict_rows(
    factory: async_sessionmaker[AsyncSession],
    stop: asyncio.Event,
    *,
    catalogs: ModelCatalogService,
    settings: Settings,
    model_catalogs: Sequence[CredentialModelCatalog],
    gateway_available: bool,
    gateway_id: str | None = None,
) -> None:
    """Start by marking what a new deployment changed, then rebuild on committed
    source changes and on each viewer's deadline."""

    seed = settings.registry.smoke_proof_seed
    registries = PostgresRegistrySnapshots(factory)
    rebuilding = asyncio.Lock()

    async def reads() -> ViewerRosterReads:
        """This pass's deployment reads, the registry as the API dependency reads it."""
        registry = await admitted_registry(registries, rebuilding, seed)
        return ViewerRosterReads(
            catalogs, registry, settings, model_catalogs, gateway_available, gateway_id
        )

    backoff = FIRST_BACKOFF_SECONDS
    started = False
    with worker_wakes.subscription([AGENT_VERDICT_SUBJECT]) as changed:
        while not stop.is_set():
            changed.clear()
            delay = None
            if worker_wakes.available:
                try:
                    if not started:
                        fingerprint = deployment_fingerprint(
                            settings,
                            catalogs,
                            model_catalogs,
                            gateway_available,
                            await registry_key(seed),
                            gateway_id=gateway_id,
                        )
                        async with factory() as session:
                            await mark_new_deployment(
                                session,
                                fingerprint,
                                catalogs=catalogs,
                                gateway_id=gateway_id,
                            )
                        started = True
                    delay = await rebuild_agent_verdicts(factory, reads)
                    backoff = FIRST_BACKOFF_SECONDS
                except Exception:  # noqa: BLE001 -- markers stay set until a rebuild
                    logger.exception("agent verdict rebuild failed")
                    await rest(stop, backoff)
                    backoff = min(LAST_BACKOFF_SECONDS, backoff * 2)
                    continue
            await wait_for_change(changed, stop, delay)
