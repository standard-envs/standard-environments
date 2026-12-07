"""Pub/Sub consumer for plugin triggers: each pulled batch is one call to the plugin's
own intake, its verified events launch runs as the admin who saved the plugin's
settings, and the intake's state is kept only once they are all launched. A message
is a pointer, so a repeat is cheap, and an event's key starts one run for good."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.clock import database_now
from ge_api.db.tables import Analysis
from ge_api.services.ask_consumer import FIRST_BACKOFF_SECONDS
from ge_api.services.plugin_events import (
    TRIGGER_RENEW_SUBJECT,
    event_launcher,
    load_issue_records,
    load_trigger_state,
    renew_at_value,
    store_renewal_state,
    store_trigger_state,
)
from ge_api.services.plugin_runs import PluginRunRefused
from ge_api.services.worker_wakes import wait_for_change, worker_wakes
from ge_core.plugin_trigger import (
    RENEW_AT_KEY,
    Intake,
    Renew,
    RenewResult,
    StateEntry,
    TriggerContext,
    TriggerEvent,
    TriggerMessage,
    google_token,
    load_intake,
    load_renew,
    subscription_path,
)
from ge_core.run_plugins import Plugin, load_plugins, plugins_root
from ge_core.scrubber import scrub
from ge_worker.batch_events import PubSubSubscription, Received, Subscription

logger = logging.getLogger(__name__)

# polling-allowed: retry TriggerConsumer._wait failure-only backoff before the next pull
# (a fault, or the wait a rate-limited source asked for in `TriggerBatch.retry_after`).
#: Seconds to wait after a failed pull, intake or launch before the next try.
_RETRY_SECONDS = 5.0
#: Longest retry wait after failed trigger renewals (Code rule 11 failure-only backoff).
# Review (local): failure-only backoff is a Code rule 11 wait, not a rule 12 cap;
# 3600 s avoids calling Google every 30 s while waiting for a new sign-in.
LAST_RENEW_BACKOFF_SECONDS = 3600.0

#: Launches one event as the plugin's settings admin, in the given session.
Launch = Callable[[AsyncSession, str, TriggerEvent], Awaitable[Analysis]]


@dataclass(frozen=True)
class Trigger:
    """One triggered plugin: its name, the intake its manifest names, and the
    subscription this deployment pulls for it."""

    plugin: str
    intake: Intake
    subscription: Subscription


class TriggerConsumer:
    """Reads each triggered plugin's subscription and turns its messages into runs."""

    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        launch: Launch,
        project: str,
        token: Callable[[], str],
        triggers: Sequence[Trigger],
    ) -> None:
        """*launch* starts one run per event; *token* is a Google access token of the
        worker's account, which an intake may use for its own source."""
        self._sessions, self._launch = sessionmaker, launch
        self._project, self._token = project, token
        self._triggers = triggers

    async def run(self, stop: asyncio.Event) -> None:
        """Consume every trigger's subscription until *stop* is set."""
        await asyncio.gather(*(self._loop(trigger, stop) for trigger in self._triggers))

    async def _loop(self, trigger: Trigger, stop: asyncio.Event) -> None:
        """Pull and handle batches; a failure leaves its messages to be redelivered, and
        a read its source cut short waits as long as the source asked."""
        while not stop.is_set():
            try:
                batch = await trigger.subscription.pull()
                if batch and (wait := await self.handle(trigger, batch)) is not None:
                    await self._wait(stop, wait)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 -- the consumer outlives one fault
                logger.warning("%s trigger failed: %s", trigger.plugin, scrub(str(exc)))
                await self._wait(stop, _RETRY_SECONDS)

    async def _wait(self, stop: asyncio.Event, seconds: float) -> None:
        """Wait before the next pull (a failure, a source limit), unless stopped."""
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), seconds)

    async def handle(self, trigger: Trigger, batch: Sequence[Received]) -> float | None:
        """Run the intake once for the batch and launch its events. While launching is
        off or the launcher unusable nothing is read; a refused launch keeps the
        intake's state, so the next message reads the same mail again. Any other
        failure nacks the batch. Returns the wait a cut-short read asked for, if any."""
        ack_ids = [message.ack_id for message in batch]
        async with self._sessions() as session:
            launcher, why = await event_launcher(session, trigger.plugin)
            state = (
                await load_trigger_state(session, trigger.plugin) if launcher else {}
            )
            issues = (
                await load_issue_records(session, trigger.plugin) if launcher else {}
            )
        if launcher is None:
            logger.info("%s trigger not read: %s", trigger.plugin, why)
            await trigger.subscription.ack(ack_ids)
            return None
        try:
            result = await asyncio.to_thread(
                trigger.intake,
                TriggerContext(
                    trigger.plugin, self._project, state, self._token, issues
                ),
                [TriggerMessage(m.attributes, m.data) for m in batch],
            )
            launched = await self._launch_all(trigger.plugin, result.events)
            if launched:
                async with self._sessions() as session:
                    await store_trigger_state(session, trigger.plugin, result.state)
                    await session.commit()
        except Exception:
            await trigger.subscription.nack(ack_ids)
            raise
        if result.retry_after is not None:
            await trigger.subscription.nack(ack_ids)
            return result.retry_after
        await trigger.subscription.ack(ack_ids)
        return None

    async def _launch_all(self, name: str, events: Sequence[TriggerEvent]) -> bool:
        """Launch each event in its own commit; False at the first refusal, which says
        why in the log and leaves the later events for the next read."""
        for event in events:
            try:
                async with self._sessions() as session:
                    await self._launch(session, name, event)
                    await session.commit()
            except PluginRunRefused as exc:
                logger.warning("%s trigger refused: %s", name, scrub(str(exc)))
                return False
        return True


def triggered_plugins() -> tuple[Plugin, ...]:
    """The shipped plugins that declare a trigger."""
    root = plugins_root()
    found = load_plugins(root) if root is not None else ()
    return tuple(item for item in found if item.manifest.trigger is not None)


async def build_trigger_consumer(
    worker: Any,
    core_settings: Any,
    sessionmaker: async_sessionmaker[AsyncSession],
    launch: Launch,
) -> TriggerConsumer | None:
    """The consumer of every triggered plugin's subscription for this deployment,
    pulling as the Batch worker account; None with no project or no trigger."""
    project = worker.plugin_trigger_project
    plugins = triggered_plugins()
    if not project or not plugins:
        return None
    from google.pubsub_v1 import SubscriberAsyncClient

    from ge_core.adapters.factory import gcp_worker_credentials

    credentials = await gcp_worker_credentials(core_settings)
    client = SubscriberAsyncClient(credentials=credentials)
    triggers = []
    for item in plugins:
        spec = item.manifest.trigger
        assert spec is not None
        path = subscription_path(project, spec.subscription, core_settings.deployment)
        triggers.append(
            Trigger(item.name, load_intake(item), PubSubSubscription(client, path))
        )
    return TriggerConsumer(
        sessionmaker, launch, project, google_token(credentials), triggers
    )


async def _run_plugin_renew(
    sessionmaker: async_sessionmaker[AsyncSession],
    item: Plugin,
    renew: Renew,
    project: str,
    token: Callable[[], str],
    state: Mapping[str, StateEntry],
) -> tuple[RenewResult, datetime | None]:
    """Invoke *renew*, keep non-stale state, and return `(result, future_renew_at)`."""
    result = await asyncio.to_thread(
        renew, TriggerContext(item.name, project, state, token)
    )
    to_store = dict(result.state)
    next_due: datetime | None = None
    if to_store:
        async with sessionmaker() as session:
            now: datetime | None = None
            if RENEW_AT_KEY in to_store:
                now = await database_now(session)
                parsed = _parse_renew_at(
                    {RENEW_AT_KEY: StateEntry(to_store[RENEW_AT_KEY], now)}
                )
                if parsed is None or parsed <= now:
                    del to_store[RENEW_AT_KEY]
                else:
                    next_due = parsed
            if to_store:
                stored = await store_renewal_state(
                    session, item.name, to_store, renew_at_value(state)
                )
                await session.commit()
                if not stored:
                    assert now is not None
                    next_due = now
    return result, next_due


def _parse_renew_at(state: Mapping[str, StateEntry]) -> datetime | None:
    """The UTC deadline stored under `renew-at`, or None when missing or invalid."""
    entry = state.get(RENEW_AT_KEY)
    if entry is None or not entry.value:
        return None
    try:
        due = datetime.fromisoformat(entry.value)
    except ValueError:
        return None
    return due.replace(tzinfo=UTC) if due.tzinfo is None else due


async def _renew_step(
    sessionmaker: async_sessionmaker[AsyncSession],
    *,
    project: str,
    token: Callable[[], str],
    plugins: Sequence[Plugin] | None = None,
) -> tuple[float | None, bool]:
    """Renew every due plugin once and return `(delay_seconds, any_failed)`."""
    earliest: datetime | None = None
    failed = False
    for item in triggered_plugins() if plugins is None else plugins:
        try:
            renew = load_renew(item)
            if renew is None:
                continue
            async with sessionmaker() as session:
                state = await load_trigger_state(session, item.name)
                now = await database_now(session)
            due_at = _parse_renew_at(state)
            if due_at is not None and due_at > now:
                earliest = due_at if earliest is None else min(earliest, due_at)
                continue
            result, next_due = await _run_plugin_renew(
                sessionmaker, item, renew, project, token, state
            )
            if result.error is not None:
                raise result.error
            if next_due is None:
                raise ValueError(f"{item.name} renew returned no future {RENEW_AT_KEY}")
            earliest = next_due if earliest is None else min(earliest, next_due)
        except Exception as exc:  # noqa: BLE001 -- the other plugins still renew
            logger.warning("%s trigger renew failed: %s", item.name, scrub(str(exc)))
            failed = True
    if failed or earliest is None:
        return None, failed
    async with sessionmaker() as session:
        now = await database_now(session)
    return max(0.0, (earliest - now).total_seconds()), False


async def trigger_renewals(
    factory: async_sessionmaker[AsyncSession],
    stop: asyncio.Event,
    *,
    project: str,
    token: Callable[[], str],
    plugins: Sequence[Plugin] | None = None,
) -> None:
    """Renew each triggered plugin at its stored `renew-at`, or at start if missing."""
    # Review (local): `main.py` holds `acquire_control_lease`, so one control worker
    # runs per deployment; failure backoff ends when sign-in or save moves `renew-at`.
    backoff = FIRST_BACKOFF_SECONDS
    with worker_wakes.subscription([TRIGGER_RENEW_SUBJECT]) as changed:
        while not stop.is_set():
            changed.clear()
            delay: float | None = None
            failed = False
            if worker_wakes.available:
                try:
                    delay, failed = await _renew_step(
                        factory, project=project, token=token, plugins=plugins
                    )
                except Exception:  # noqa: BLE001 -- retry on unexpected fault
                    logger.exception("plugin trigger renewal pass failed")
                    failed = True
            if failed:
                await wait_for_change(changed, stop, backoff)
                backoff = min(LAST_RENEW_BACKOFF_SECONDS, backoff * 2)
                continue
            backoff = FIRST_BACKOFF_SECONDS
            await wait_for_change(changed, stop, delay)


async def renew_triggers(
    sessionmaker: async_sessionmaker[AsyncSession],
    project: str,
    token: Callable[[], str],
    plugins: Sequence[Plugin] | None = None,
) -> int:
    """One keepalive pass for open housekeeping runs; stores state, raises on error."""
    renewed, failed = 0, None
    for item in triggered_plugins() if plugins is None else plugins:
        try:
            # Loading the function and reading its state fail one plugin, not the pass.
            renew = load_renew(item)
            if renew is None:
                continue
            async with sessionmaker() as session:
                state = await load_trigger_state(session, item.name)
            result, _ = await _run_plugin_renew(
                sessionmaker, item, renew, project, token, state
            )
            if result.error is not None:
                raise result.error
        except Exception as exc:  # noqa: BLE001 -- the other plugins still renew
            logger.warning("%s trigger renew failed: %s", item.name, scrub(str(exc)))
            failed = failed or exc
            continue
        renewed += 1
    if failed is not None:
        raise failed
    return renewed
