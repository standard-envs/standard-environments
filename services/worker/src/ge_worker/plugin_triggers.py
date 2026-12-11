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
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.clock import database_now
from ge_api.db.tables import Analysis
from ge_api.services.ask_consumer import FIRST_BACKOFF_SECONDS
from ge_api.services.plugin_events import (
    checked_renewal,
    event_launcher,
    launched_now,
    load_issue_records,
    load_trigger_state,
    parse_renew_at,
    renew_at_value,
    store_renewal_state,
    store_trigger_state,
    trigger_renew_subject,
)
from ge_api.services.plugin_runs import PluginRunRefused
from ge_api.services.worker_wakes import wait_for_change, worker_wakes
from ge_cli_core.scrubber import scrub
from ge_core.plugin_trigger import (
    RENEW_AT_KEY,
    Intake,
    Refused,
    Renew,
    RenewResult,
    StateEntry,
    TriggerContext,
    TriggerEvent,
    TriggerMessage,
    google_token,
    load_intake,
    load_refused,
    load_renew,
    subscription_path,
)
from ge_core.run_plugins import Plugin, load_plugins, plugins_root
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


#: The consumer's row holding the refusal a plugin's `refused` hook was last told, set
#: to "" by the first new run (STA-446).
_REFUSED_KEY = "trigger-refused"


def _consumer(name: str) -> str:
    """Where the consumer keeps its own rows for plugin *name*: plugins are named by
    folder, which cannot hold "/", so no plugin's state shares it."""
    return f"{name}/consumer"


@dataclass(frozen=True)
class Trigger:
    """One triggered plugin: its name, the intake its manifest names, the subscription
    this deployment pulls for it, and the hook told of a refused launch."""

    plugin: str
    intake: Intake
    subscription: Subscription
    refused: Refused | None = None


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
            own = (
                await load_trigger_state(session, _consumer(trigger.plugin))
                if launcher
                else {}
            )
            issues = (
                await load_issue_records(session, trigger.plugin) if launcher else {}
            )
        if launcher is None:
            logger.info("%s trigger not read: %s", trigger.plugin, why)
            await trigger.subscription.ack(ack_ids)
            return None
        context = TriggerContext(
            trigger.plugin, self._project, state, self._token, issues
        )
        try:
            result = await asyncio.to_thread(
                trigger.intake,
                context,
                [TriggerMessage(m.attributes, m.data) for m in batch],
            )
            refused, told = await self._launch_all(
                trigger.plugin, result.events, _told(own)
            )
            if refused is None:
                async with self._sessions() as session:
                    await store_trigger_state(session, trigger.plugin, result.state)
                    await session.commit()
            elif trigger.refused is not None and refused != told:
                await self._tell(trigger.plugin, trigger.refused, context, refused)
        except Exception:
            await trigger.subscription.nack(ack_ids)
            raise
        if result.retry_after is not None:
            await trigger.subscription.nack(ack_ids)
            return result.retry_after
        await trigger.subscription.ack(ack_ids)
        return None

    async def _launch_all(
        self, name: str, events: Sequence[TriggerEvent], told: str
    ) -> tuple[str | None, str]:
        """Launch each event in its own commit; a new run clears a *told* refusal in it.
        Return why a refusal stopped them (detail logged) and the refusal still told."""
        for event in events:
            try:
                async with self._sessions() as session:
                    run = await self._launch(session, name, event)
                    # Only a new run passed the credential checks: `launch_event`
                    # returns an older run before them, proving nothing.
                    if told and await launched_now(session, run):
                        await store_trigger_state(
                            session, _consumer(name), {_REFUSED_KEY: ""}
                        )
                        told = ""
                    await session.commit()
            except PluginRunRefused as exc:
                reason = scrub(f"{exc} ({exc.detail})" if exc.detail else str(exc))
                logger.warning("%s trigger refused: %s", name, reason)
                return reason, told
        return None, told

    async def _tell(
        self, name: str, notice: Refused, context: TriggerContext, reason: str
    ) -> None:
        """Hand a new refusal to the plugin's hook, then keep it as told; a hook or a
        write that raises fails the batch, and its redelivery tells it again."""
        await asyncio.to_thread(notice, context, reason)
        async with self._sessions() as session:
            await store_trigger_state(session, _consumer(name), {_REFUSED_KEY: reason})
            await session.commit()


def _told(own: Mapping[str, StateEntry]) -> str:
    """The refusal the plugin's hook was last told, from the consumer's own rows, or
    "" once a new run has started."""
    entry = own.get(_REFUSED_KEY)
    return entry.value if entry is not None else ""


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
            Trigger(
                item.name,
                load_intake(item),
                PubSubSubscription(client, path),
                load_refused(item),
            )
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
) -> RenewResult:
    """Invoke *renew*, store how it ended, and return that, its deadline checked."""
    result = await asyncio.to_thread(
        renew, TriggerContext(item.name, project, state, token)
    )
    async with sessionmaker() as session:
        result = checked_renewal(result, await database_now(session))
        await store_renewal_state(
            session, item.name, result.state, renew_at_value(state)
        )
        await session.commit()
    return result


async def _renew_step(
    sessionmaker: async_sessionmaker[AsyncSession],
    item: Plugin,
    renew: Renew,
    *,
    project: str,
    token: Callable[[], str],
) -> float:
    """Renew *item* if it is due, and return the seconds until it is next due."""
    async with sessionmaker() as session:
        state = await load_trigger_state(session, item.name)
        now = await database_now(session)
    due_at = parse_renew_at(renew_at_value(state))
    if due_at is None or due_at <= now:
        result = await _run_plugin_renew(
            sessionmaker, item, renew, project, token, state
        )
        if result.error is not None:
            raise result.error
        due_at = parse_renew_at(result.state[RENEW_AT_KEY])
        assert due_at is not None
        async with sessionmaker() as session:
            now = await database_now(session)
    return max(0.0, (due_at - now).total_seconds())


async def _renew_loop(
    factory: async_sessionmaker[AsyncSession],
    stop: asyncio.Event,
    item: Plugin,
    *,
    project: str,
    token: Callable[[], str],
) -> None:
    """Renew *item* at its own deadline and back off alone when that fails; the loop of
    a plugin that names no renew ends."""
    # Review (local): `main.py` holds `acquire_control_lease`, so one control worker
    # runs per deployment; a sign-in or save of *item* ends its failure backoff.
    backoff = FIRST_BACKOFF_SECONDS
    with worker_wakes.subscription([trigger_renew_subject(item.name)]) as changed:
        while not stop.is_set():
            changed.clear()
            delay: float | None = None
            if worker_wakes.available:
                try:
                    renew = load_renew(item)
                    if renew is None:
                        return
                    delay = await _renew_step(
                        factory, item, renew, project=project, token=token
                    )
                    backoff = FIRST_BACKOFF_SECONDS
                except Exception as exc:  # noqa: BLE001 -- retried after the backoff
                    logger.warning(
                        "%s trigger renew failed: %s", item.name, scrub(str(exc))
                    )
                    delay = backoff
                    backoff = min(LAST_RENEW_BACKOFF_SECONDS, backoff * 2)
            await wait_for_change(changed, stop, delay)


async def trigger_renewals(
    factory: async_sessionmaker[AsyncSession],
    stop: asyncio.Event,
    *,
    project: str,
    token: Callable[[], str],
    plugins: Sequence[Plugin] | None = None,
) -> None:
    """Renew each triggered plugin in its own loop until *stop*, so one plugin's failure
    or slow call never delays another's deadline."""
    found = triggered_plugins() if plugins is None else plugins
    await asyncio.gather(
        # The worker fails when a consumer returns, so this waits even with no loop.
        stop.wait(),
        *(_renew_loop(factory, stop, p, project=project, token=token) for p in found),
    )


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
            result = await _run_plugin_renew(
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
