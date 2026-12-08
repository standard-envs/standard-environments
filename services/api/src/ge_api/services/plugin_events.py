"""Runs a plugin's trigger starts with no click: the admin who saved its settings is the
launcher, and the intake's event key is unique per plugin."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.analysis_targets import AnalysisStatus, AnalysisTarget, PluginLaunch
from ge_api.db.clock import database_now
from ge_api.db.tables import (
    Analysis,
    AnalysisEvent,
    PluginSettings,
    PluginTriggerState,
)
from ge_api.services.analyses import AnalysisTargetSpec
from ge_api.services.plugin_runs import (
    PluginRunRefused,
    launch_options,
    launch_plugin_run,
    parties_active,
)
from ge_api.services.run_group_retries import owner_principal
from ge_api.services.worker_wakes import QUEUE_CHANNEL
from ge_api.settings import ApiSettings
from ge_core.adapters.factory import Services
from ge_core.adapters.model_catalogs import ModelCatalogService
from ge_core.plugin_trigger import (
    RENEW_AT_KEY,
    RENEW_NOW,
    IssueRecord,
    RenewResult,
    StateEntry,
    TriggerContext,
    TriggerEvent,
    lazy_worker_token,
)
from ge_core.ports.identity import Principal


def trigger_renew_subject(name: str) -> str:
    """The subject that wakes plugin *name*'s renewal loop, and no other plugin's."""
    return f"queue:plugin-trigger-renew:{name}"


async def event_launcher(
    session: AsyncSession, name: str
) -> tuple[Principal | None, str | None]:
    """The admin who saved *name*'s settings, acting as themselves, or the code of why
    an event may not start a run now: off, not set up, or a launcher not active."""
    row = await session.get(PluginSettings, name)
    if row is None or row.updated_by is None:
        return None, "not_set_up"
    if row.launch == PluginLaunch.OFF:
        return None, "off"
    if not await parties_active(session, row.updated_by):
        return None, "launcher_unusable"
    principal = await owner_principal(session, row.updated_by)
    return (
        (principal, None)
        if (refusal := (await launch_options(session, principal, name)).refusal) is None
        else (None, refusal)
    )


async def launch_event(
    session: AsyncSession,
    services: Services,
    api: ApiSettings,
    catalogs: ModelCatalogService | None,
    name: str,
    event: TriggerEvent,
) -> Analysis:
    """Queue one run of plugin *name* for *event*, as its settings' admin; an event
    already launched returns its run, whatever its status. A refusal raises."""
    principal, why = await event_launcher(session, name)
    if principal is None:
        raise PluginRunRefused(
            f"{name} may not start a run from an event: {why}", code=why or "off"
        )
    spec = AnalysisTargetSpec(
        kind=AnalysisTarget.EVENT,
        event_key=event.key,
        event_verdict=dict(event.verdict),
        event_issue=event.issue,
    )
    return await launch_plugin_run(
        session, services, api, spec, principal, name, catalogs=catalogs
    )


async def launched_now(session: AsyncSession, run: Analysis) -> bool:
    """Whether *session*'s transaction queued *run*, not an earlier launch: a new run's
    server-set `created_at` is this transaction's `now()`, an older run's is earlier."""
    # Review (2026-12-06): a run another transaction began in the same microsecond
    # also reads as new; it is new, so its own launch clears the row anyway, and at
    # worst a refusal told between the two commits is posted once more, which the
    # hook's at-least-once delivery already allows.
    fresh = await session.scalar(
        sa.select(Analysis.created_at == sa.func.now()).where(
            Analysis.analysis_id == run.analysis_id
        )
    )
    return bool(fresh)


async def load_trigger_state(session: AsyncSession, name: str) -> dict[str, StateEntry]:
    """Every value *name*'s intake stored, with when it was written."""
    rows = await session.execute(
        sa.select(
            PluginTriggerState.key,
            PluginTriggerState.value,
            PluginTriggerState.updated_at,
        ).where(PluginTriggerState.plugin == name)
    )
    return {key: StateEntry(value, at) for key, value, at in rows.all()}


async def plugin_context(
    session: AsyncSession, services: Services, name: str
) -> TriggerContext:
    """Read the plugin's state and release the connection before provider I/O."""
    batch = services.settings.gcpbatch
    state = await load_trigger_state(session, name)
    await session.commit()
    return TriggerContext(
        name,
        batch.project or "",
        state,
        lazy_worker_token(batch.worker_service_account or ""),
    )


async def load_issue_records(
    session: AsyncSession, name: str
) -> dict[str, IssueRecord]:
    """The latest run for each issue *name*'s events have named."""
    rows = await session.execute(
        sa.select(
            AnalysisEvent.issue,
            Analysis.status,
            Analysis.ended_at,
            AnalysisEvent.outcome,
            AnalysisEvent.event_key,
        )
        .join(Analysis, Analysis.analysis_id == AnalysisEvent.analysis_id)
        .where(AnalysisEvent.plugin == name, AnalysisEvent.issue.is_not(None))
        .distinct(AnalysisEvent.issue)
        .order_by(AnalysisEvent.issue, AnalysisEvent.created_at.desc())
    )
    return {
        issue: IssueRecord(status == AnalysisStatus.QUEUED, ended_at, outcome, key)
        for issue, status, ended_at, outcome, key in rows.all()
    }


async def _stored_renew_at(session: AsyncSession, value: str) -> str:
    """*value*, with `RENEW_NOW` as a time on the clock the worker compares it with."""
    return (await database_now(session)).isoformat() if value == RENEW_NOW else value


async def store_trigger_state(
    session: AsyncSession, name: str, values: Mapping[str, str]
) -> None:
    """Write *values* as *name*'s state, waking its renewal when `renew-at` changes."""
    # Every writer locks its rows in this order, `renew-at` last, so none deadlock.
    for key in sorted(values, key=lambda key: (key == RENEW_AT_KEY, key)):
        value = values[key]
        if key == RENEW_AT_KEY:
            value = await _stored_renew_at(session, value)
        stmt = insert(PluginTriggerState).values(plugin=name, key=key, value=value)
        await session.execute(
            stmt.on_conflict_do_update(
                index_elements=["plugin", "key"],
                set_={"value": value, "updated_at": sa.func.now()},
            )
        )
    if RENEW_AT_KEY in values:
        await session.execute(
            sa.select(sa.func.pg_notify(QUEUE_CHANNEL, trigger_renew_subject(name)))
        )


def renew_at_value(state: Mapping[str, StateEntry]) -> str | None:
    """The `renew-at` string read at the start of a pass, or None when absent."""
    entry = state.get(RENEW_AT_KEY)
    return entry.value if entry is not None else None


def parse_renew_at(value: str | None) -> datetime | None:
    """The UTC deadline a `renew-at` string names, or None when missing or invalid."""
    if not value:
        return None
    try:
        due = datetime.fromisoformat(value)
    except ValueError:
        return None
    return due.replace(tzinfo=UTC) if due.tzinfo is None else due


def checked_renewal(result: RenewResult, now: datetime) -> RenewResult:
    """*result*, or a failure without its `renew-at` when that is not after *now*."""
    due = parse_renew_at(result.state.get(RENEW_AT_KEY))
    if due is not None and due > now:
        return result
    return RenewResult(
        {key: value for key, value in result.state.items() if key != RENEW_AT_KEY},
        result.error or ValueError(f"the renewal returned no future {RENEW_AT_KEY}"),
    )


async def store_renewal_state(
    session: AsyncSession,
    name: str,
    values: Mapping[str, str],
    seen_renew_at: str | None,
) -> None:
    """Store how a renewal ended. If `renew-at` is not the *seen_renew_at* it started
    from, its late call may have undone a newer one, so the plugin is due now."""
    others = {key: value for key, value in values.items() if key != RENEW_AT_KEY}
    # Review: "a stale failure's Slack marker hides a reminder" was shown invalid: the
    # marker is written only for a post Slack took, and one post a day is the rule.
    if others:
        await store_trigger_state(session, name, others)
    written = None
    if RENEW_AT_KEY in values:
        due = await _stored_renew_at(session, values[RENEW_AT_KEY])
        stmt = insert(PluginTriggerState).values(
            plugin=name, key=RENEW_AT_KEY, value=due
        )
        written = await session.scalar(
            (
                stmt.on_conflict_do_nothing(index_elements=["plugin", "key"])
                if seen_renew_at is None
                else stmt.on_conflict_do_update(
                    index_elements=["plugin", "key"],
                    set_={"value": due, "updated_at": sa.func.now()},
                    where=PluginTriggerState.value == seen_renew_at,
                )
            ).returning(PluginTriggerState.key)
        )
    if written is None:
        due = await _stored_renew_at(session, RENEW_NOW)
        written = await session.scalar(
            sa.update(PluginTriggerState)
            .where(
                PluginTriggerState.plugin == name,
                PluginTriggerState.key == RENEW_AT_KEY,
                PluginTriggerState.value.is_distinct_from(seen_renew_at),
            )
            .values(value=due, updated_at=sa.func.now())
            .returning(PluginTriggerState.key)
            .execution_options(synchronize_session=False)
        )
    if written is not None:
        await session.execute(
            sa.select(sa.func.pg_notify(QUEUE_CHANNEL, trigger_renew_subject(name)))
        )


__all__ = [
    "checked_renewal",
    "event_launcher",
    "launch_event",
    "launched_now",
    "load_issue_records",
    "load_trigger_state",
    "parse_renew_at",
    "renew_at_value",
    "store_renewal_state",
    "store_trigger_state",
]
