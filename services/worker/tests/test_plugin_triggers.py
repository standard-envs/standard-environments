"""The trigger consumer and renewal deadline loop: unit tests without a database."""

from __future__ import annotations

import asyncio
import json
import threading
from collections import Counter
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import Analysis
from ge_api.services import plugin_events, plugin_runs
from ge_api.services.plugin_events import trigger_renew_subject
from ge_api.services.plugin_runs import PluginRunRefused
from ge_api.services.worker_wakes import QUEUE_CHANNEL, WorkerWakes
from ge_api.testing import (
    write_triggered_plugin,
)
from ge_core.plugin_trigger import (
    RENEW_AT_KEY,
    RenewResult,
    StateEntry,
    TriggerBatch,
    TriggerEvent,
)
from ge_core.run_plugins import Plugin, plugin
from ge_worker import plugin_triggers
from ge_worker.batch_events import Received
from ge_worker.plugin_triggers import (
    LAST_RENEW_BACKOFF_SECONDS,
    Trigger,
    TriggerConsumer,
    _renew_step,
    renew_triggers,
    trigger_renewals,
    triggered_plugins,
)

PLUGIN = "event-demo"
#: A Gmail watch notice as Pub/Sub carries it: a pointer, never the mail itself.
NOTICE = json.dumps(
    {"emailAddress": "recipient@example.com", "historyId": "3867730"}
).encode()
VERDICT = {
    "gmail_message_id": "1a185c8971a79804",
    "sender": "hello@aikido.dev",
    "auth_result": "dmarc=pass (p=REJECT) header.from=aikido.dev",
    "source": "aikido",
}


@pytest.fixture(autouse=True)
def _plugin_root(tmp_path, monkeypatch) -> None:  # noqa: ANN001
    """The one plugin is the triggered fixture; the credential's catalog admits."""
    write_triggered_plugin(tmp_path / "plugins")
    monkeypatch.setenv("GE_PLUGINS_ROOT", str(tmp_path / "plugins"))

    async def admit(session, **_):  # noqa: ANN001, ANN202
        """The credential's catalog, admitting the model."""
        return {}

    monkeypatch.setattr(plugin_runs, "validate_models_for_selected_credential", admit)


def _batch(*ids: str) -> list[Received]:
    """Pulled notices with these ack ids."""
    return [Received(ack, {}, NOTICE) for ack in ids]


async def _runs(session) -> list[Analysis]:  # noqa: ANN001
    """Every analysis stored now."""
    return list(
        await session.scalars(
            sa.select(Analysis).execution_options(populate_existing=True)
        )
    )


def _session_factory():  # noqa: ANN202
    """An async session factory yielding a mock session whose commits are tracked."""
    session = SimpleNamespace(commit=AsyncMock())

    @asynccontextmanager
    async def factory():  # noqa: ANN202
        yield session

    return factory, session


def _renewable_plugin(tmp_path, name: str = "mail-demo"):  # noqa: ANN001, ANN202
    """A minimal plugin whose manifest names `intake:renew`."""
    folder = write_triggered_plugin(tmp_path / "renew_plugins", name)
    manifest = folder / "plugin.toml"
    manifest.write_text(
        manifest.read_text().replace('ingest"\n', 'ingest"\nrenew = "intake:renew"\n')
    )
    (folder / "intake" / "__init__.py").write_text(
        "def ingest(context, messages):\n    return None\n"
        "def renew(context):\n    return None\n"
    )
    return plugin(name, tmp_path / "renew_plugins")


def test_a_triggered_plugin_is_found_by_its_manifest() -> None:
    """The shipped plugins that declare a trigger are the ones consumed."""
    assert [item.name for item in triggered_plugins()] == [PLUGIN]


async def test_renew_step_renews_when_missing_or_past_and_waits_when_future(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Missing or past `renew-at` renews once; future `renew-at` sleeps until due."""
    now = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
    future = now + timedelta(days=4)
    stored: dict[str, StateEntry] = {}
    calls: list[dict[str, StateEntry]] = []

    def fake_renew(context) -> RenewResult:  # noqa: ANN001
        calls.append(dict(context.state))
        return RenewResult(state={RENEW_AT_KEY: future.isoformat()})

    async def fake_load(_session, _name: str) -> dict[str, StateEntry]:
        return dict(stored)

    async def fake_store(
        _session, _name: str, values: dict[str, str], _seen: str | None = None
    ) -> None:
        for k, v in values.items():
            stored[k] = StateEntry(v, now)

    monkeypatch.setattr(plugin_triggers, "load_trigger_state", fake_load)
    monkeypatch.setattr(plugin_triggers, "store_renewal_state", fake_store)
    monkeypatch.setattr(plugin_triggers, "database_now", AsyncMock(return_value=now))

    factory, session = _session_factory()
    item = _renewable_plugin(tmp_path)

    # Missing renew-at: renews at once.
    delay = await _renew_step(factory, item, fake_renew, project="p", token=lambda: "t")
    assert (delay, len(calls)) == (pytest.approx(4 * 86400), 1)
    assert stored[RENEW_AT_KEY].value == future.isoformat()
    session.commit.assert_awaited_once()

    # Future renew-at: does not call renew, returns delay to deadline.
    delay2 = await _renew_step(
        factory, item, fake_renew, project="p", token=lambda: "t"
    )
    assert (delay2, len(calls)) == (pytest.approx(4 * 86400), 1)

    # Past renew-at: renews again.
    stored[RENEW_AT_KEY] = StateEntry((now - timedelta(seconds=1)).isoformat(), now)
    delay3 = await _renew_step(
        factory, item, fake_renew, project="p", token=lambda: "t"
    )
    assert (delay3, len(calls)) == (pytest.approx(4 * 86400), 2)


async def test_renew_step_stores_state_on_failure_and_keeps_renew_triggers_failing(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`RenewResult.state` is persisted even when `error` is set."""
    now = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
    stored: dict[str, str] = {}

    def failing_renew(_context) -> RenewResult:  # noqa: ANN001
        return RenewResult(
            state={"renew-slack-alerted-at": now.isoformat()},
            error=RuntimeError("invalid_grant"),
        )

    async def fake_store(
        _session, _name: str, values: dict[str, str], _seen: str | None = None
    ) -> None:
        stored.update(values)

    monkeypatch.setattr(plugin_triggers, "load_renew", lambda _item: failing_renew)
    monkeypatch.setattr(
        plugin_triggers, "load_trigger_state", AsyncMock(return_value={})
    )
    monkeypatch.setattr(plugin_triggers, "store_renewal_state", fake_store)
    monkeypatch.setattr(plugin_triggers, "database_now", AsyncMock(return_value=now))

    factory, session = _session_factory()
    item = _renewable_plugin(tmp_path)

    with pytest.raises(RuntimeError, match="invalid_grant"):
        await _renew_step(factory, item, failing_renew, project="p", token=lambda: "t")
    assert stored == {"renew-slack-alerted-at": now.isoformat()}
    session.commit.assert_awaited_once()

    stored.clear()
    with pytest.raises(RuntimeError, match="invalid_grant"):
        await renew_triggers(factory, "p", lambda: "t", plugins=[item])
    assert stored == {"renew-slack-alerted-at": now.isoformat()}


async def test_renew_step_drops_non_future_renew_at_while_storing_rest(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A past `renew-at` is never stored (no self-notify) and fails either pass."""
    now = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
    stored: dict[str, str] = {}

    def stale_renew(_context) -> RenewResult:  # noqa: ANN001
        return RenewResult(
            state={
                RENEW_AT_KEY: (now - timedelta(seconds=1)).isoformat(),
                "renew-slack-alerted-at": now.isoformat(),
            }
        )

    async def fake_store(
        _session, _name: str, values: dict[str, str], _seen: str | None = None
    ) -> None:
        stored.update(values)

    monkeypatch.setattr(
        plugin_triggers, "load_trigger_state", AsyncMock(return_value={})
    )
    monkeypatch.setattr(plugin_triggers, "store_renewal_state", fake_store)
    monkeypatch.setattr(plugin_triggers, "database_now", AsyncMock(return_value=now))

    factory, session = _session_factory()
    item = _renewable_plugin(tmp_path)

    with pytest.raises(ValueError, match="no future renew-at"):
        await _renew_step(factory, item, stale_renew, project="p", token=lambda: "t")
    assert stored == {"renew-slack-alerted-at": now.isoformat()}
    assert RENEW_AT_KEY not in stored
    session.commit.assert_awaited_once()

    monkeypatch.setattr(plugin_triggers, "load_renew", lambda _item: stale_renew)
    with pytest.raises(ValueError, match="no future renew-at"):
        await renew_triggers(factory, "p", lambda: "t", plugins=[item])


async def test_trigger_renewals_backoff_doubles_to_one_hour_and_wakes_on_notify(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Failed passes double backoff up to 3600 s and wait_for_change wakes at once."""
    wakes = WorkerWakes()
    wakes.resync()
    stop = asyncio.Event()
    waits: list[float | None] = []
    # None fails: 1, 2, 4, ..., 2048, 3600 -> wake -> 4d -> 1.
    outcomes = iter([None] * 13 + [345600.0, None])

    async def fake_step(*_args, **_kwargs) -> float:
        if (delay := next(outcomes)) is None:
            raise RuntimeError("invalid_grant")
        return delay

    real_wait = plugin_triggers.wait_for_change

    async def tracking_wait(
        changed: asyncio.Event, stop_ev: asyncio.Event, delay: float | None
    ) -> None:
        waits.append(delay)
        if len(waits) == 13:
            # Simulate sign-in notify interrupting the 1-hour wait.
            wakes.receive(None, 0, QUEUE_CHANNEL, trigger_renew_subject("mail-demo"))
            await real_wait(changed, stop_ev, delay)
        if len(waits) == 15:
            stop_ev.set()

    monkeypatch.setattr(plugin_triggers, "worker_wakes", wakes)
    monkeypatch.setattr(plugin_triggers, "_renew_step", fake_step)
    monkeypatch.setattr(plugin_triggers, "wait_for_change", tracking_wait)

    factory, _ = _session_factory()
    item = _renewable_plugin(tmp_path)
    await asyncio.wait_for(
        trigger_renewals(factory, stop, project="p", token=lambda: "t", plugins=[item]),
        1.0,
    )

    assert waits[:13] == [
        1.0,
        2.0,
        4.0,
        8.0,
        16.0,
        32.0,
        64.0,
        128.0,
        256.0,
        512.0,
        1024.0,
        2048.0,
        LAST_RENEW_BACKOFF_SECONDS,
    ]
    assert waits[13:] == [345600.0, 1.0]


NOW = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
FOUR_DAYS = 345600.0


def _renewed(_context) -> RenewResult:  # noqa: ANN001
    """A renewal that holds for four days."""
    return RenewResult(state={RENEW_AT_KEY: (NOW + timedelta(days=4)).isoformat()})


def _stub_renewals(
    monkeypatch: pytest.MonkeyPatch,
    renews: dict[str, Callable[..., RenewResult] | Exception],
) -> tuple[WorkerWakes, Counter[str], list[float | None]]:
    """Stub each plugin's renew (an exception fails it) over mocked stored state; return
    the wakes, each plugin's tries and the timeout of every wait."""
    wakes, tries, waits = WorkerWakes(), Counter[str](), []
    wakes.resync()
    stored: dict[str, dict[str, StateEntry]] = {}
    real_wait = plugin_triggers.wait_for_change

    def load_renew(item: Plugin) -> Callable[..., RenewResult] | None:
        """The plugin's stubbed renew, counted as one try."""
        tries[item.name] += 1
        renew = renews.get(item.name)
        if isinstance(renew, Exception):
            raise renew
        return renew

    async def load_state(_session, name: str) -> dict[str, StateEntry]:  # noqa: ANN001
        """What an earlier renewal stored."""
        return stored.get(name, {})

    async def store(_session, name: str, values, _seen) -> None:  # noqa: ANN001
        """Keep the renewal's state."""
        stored[name] = {key: StateEntry(value, NOW) for key, value in values.items()}

    async def wait(changed, stop, delay) -> None:  # noqa: ANN001
        """Record the timeout, then wait for real."""
        waits.append(delay)
        await real_wait(changed, stop, delay)

    monkeypatch.setattr(plugin_triggers, "worker_wakes", wakes)
    monkeypatch.setattr(plugin_triggers, "load_renew", load_renew)
    monkeypatch.setattr(plugin_triggers, "load_trigger_state", load_state)
    monkeypatch.setattr(plugin_triggers, "store_renewal_state", store)
    monkeypatch.setattr(plugin_triggers, "database_now", AsyncMock(return_value=NOW))
    monkeypatch.setattr(plugin_triggers, "wait_for_change", wait)
    return wakes, tries, waits


async def _until(check: Callable[[], bool]) -> None:
    """Let the loops run until *check* holds, then long enough for one more step."""
    async with asyncio.timeout(0.5):
        while not check():
            await asyncio.sleep(0.001)
    await asyncio.sleep(0.02)


@asynccontextmanager
async def _renewing(*plugins: Plugin, factory=None):  # noqa: ANN001, ANN202
    """Run the renewals of *plugins*, and stop them all at the end."""
    stop = asyncio.Event()
    factory = factory or _session_factory()[0]
    task = asyncio.create_task(
        trigger_renewals(factory, stop, project="p", token=lambda: "t", plugins=plugins)
    )
    try:
        yield task
    finally:
        stop.set()
        await asyncio.wait_for(task, 0.5)


async def test_a_failing_plugin_backs_off_alone(tmp_path, monkeypatch) -> None:  # noqa: ANN001
    """A plugin that fails waits its backoff; one that renewed waits its deadline."""
    bad, good = (_renewable_plugin(tmp_path, name) for name in ("bad", "good"))
    _wakes, _tries, waits = _stub_renewals(
        monkeypatch, {"bad": RuntimeError("boom"), "good": _renewed}
    )

    async with _renewing(bad, good):
        await _until(lambda: len(waits) == 2)

    assert sorted(waits) == [1.0, FOUR_DAYS]


async def test_a_hung_renewal_holds_up_no_other_plugin(tmp_path, monkeypatch) -> None:  # noqa: ANN001
    """A renew call that never answers leaves the next plugin renewing."""
    hung, good = (_renewable_plugin(tmp_path, name) for name in ("hung", "good"))
    release = threading.Event()

    def hang(context) -> RenewResult:  # noqa: ANN001
        """Answer only once the test lets go."""
        release.wait()
        return _renewed(context)

    _wakes, _tries, waits = _stub_renewals(
        monkeypatch, {"hung": hang, "good": _renewed}
    )

    async with _renewing(hung, good):
        try:
            await _until(lambda: FOUR_DAYS in waits)
        finally:
            release.set()


async def test_a_notice_for_one_plugin_leaves_anothers_backoff(
    tmp_path, monkeypatch
) -> None:  # noqa: ANN001
    """A save or sign-in of one plugin retries that plugin and no other."""
    saved, failing = (
        _renewable_plugin(tmp_path, name) for name in ("saved", "failing")
    )
    boom = RuntimeError("boom")
    wakes, tries, _waits = _stub_renewals(monkeypatch, {"saved": boom, "failing": boom})

    async with _renewing(saved, failing):
        await _until(lambda: tries.total() == 2)
        wakes.receive(None, 0, QUEUE_CHANNEL, trigger_renew_subject("saved"))
        await _until(lambda: tries["saved"] == 2)

    assert tries == {"saved": 2, "failing": 1}


@pytest.mark.parametrize("names", [[], ["plain"], ["plain", "good"]])
async def test_a_plugin_that_names_no_renew_ends_only_its_own_loop(
    tmp_path, monkeypatch, names: list[str]
) -> None:  # noqa: ANN001
    """Renewals run until stopped, even with none to make, or the worker would stop."""
    plugins = [_renewable_plugin(tmp_path, name) for name in names]
    _wakes, tries, waits = _stub_renewals(monkeypatch, {"good": _renewed})

    async with _renewing(*plugins) as task:
        await _until(lambda: tries.total() == len(names))
        assert not task.done()

    assert waits == [FOUR_DAYS] * names.count("good")
    assert tries == Counter(names)


class _RenewAtRow:
    """A mocked session over one stored `renew-at`: each statement stores on the row
    Postgres would match, and each notice reaches the loop's wakes."""

    def __init__(self, wakes: WorkerWakes) -> None:
        """Start a day past due."""
        self.value = (datetime.now(UTC) - timedelta(days=1)).isoformat()
        self.written: list[str] = []
        self._wakes = wakes

    async def scalar(self, statement) -> str | None:  # noqa: ANN001
        """Store through an insert on the value seen, or an update on any other."""
        params = statement.compile(dialect=postgresql.dialect()).params
        unmoved = self.value == params.get("value_1")
        if unmoved is not isinstance(statement, sa.Insert):
            return None
        self.value = params["value"]
        self.written.append(self.value)
        return RENEW_AT_KEY

    async def execute(self, statement) -> None:  # noqa: ANN001
        """Deliver the notice."""
        channel, subject = statement.compile(
            dialect=postgresql.dialect()
        ).params.values()
        self._wakes.receive(None, 0, channel, subject)

    async def commit(self) -> None:
        """Nothing is held back until a commit."""


def _stub_renew_at(
    monkeypatch: pytest.MonkeyPatch, renew: Callable[..., RenewResult]
) -> tuple[_RenewAtRow, list[float | None], Callable[[], object]]:
    """Run the real state store over a `_RenewAtRow`, on the real clock; return the row,
    the timeout of every wait and the session factory."""
    wakes, waits = WorkerWakes(), []
    wakes.resync()
    row = _RenewAtRow(wakes)
    real_wait = plugin_triggers.wait_for_change

    @asynccontextmanager
    async def factory():  # noqa: ANN202
        """Every session is the row."""
        yield row

    async def load_state(_session, _name: str) -> dict[str, StateEntry]:  # noqa: ANN001
        """The row as a pass reads it."""
        return {RENEW_AT_KEY: StateEntry(row.value, NOW)}

    async def wait(changed, stop, delay) -> None:  # noqa: ANN001
        """Record the timeout, then wait for real."""
        waits.append(delay)
        await real_wait(changed, stop, delay)

    async def now(_session) -> datetime:  # noqa: ANN001
        """The time the store's own "now" is compared with."""
        return datetime.now(UTC)

    monkeypatch.setattr(plugin_triggers, "worker_wakes", wakes)
    monkeypatch.setattr(plugin_triggers, "load_renew", lambda _item: renew)
    monkeypatch.setattr(plugin_triggers, "load_trigger_state", load_state)
    monkeypatch.setattr(plugin_triggers, "database_now", now)
    monkeypatch.setattr(plugin_events, "database_now", now)
    monkeypatch.setattr(plugin_triggers, "wait_for_change", wait)
    return row, waits, factory


@pytest.mark.parametrize("error", [None, TimeoutError("no answer")])
async def test_a_renewal_that_ends_after_a_newer_one_renews_again(
    tmp_path, monkeypatch, error: Exception | None
) -> None:  # noqa: ANN001
    """A save and a sign-in commit while the worker renews: its late call put Gmail back
    on the old labels, worked or failed, so it renews from the new ones."""
    sources, watched = ["old"], []

    def renew(_context) -> RenewResult:  # noqa: ANN001
        """Watch the sources read at the start; the first call ends last."""
        labels = sources[-1]
        due = (datetime.now(UTC) + timedelta(days=4)).isoformat()
        first = not watched
        if first:
            sources.append("new")
            row.value = due
        watched.append(labels)
        if first and error is not None:
            return RenewResult(error=error)
        return RenewResult(state={RENEW_AT_KEY: due})

    row, _waits, factory = _stub_renew_at(monkeypatch, renew)

    async with _renewing(_renewable_plugin(tmp_path), factory=factory):
        await _until(lambda: len(watched) > 1)

    assert watched == ["old", "new"]


async def test_a_renewal_that_fails_again_unmoved_writes_nothing_and_backs_off(
    tmp_path, monkeypatch
) -> None:  # noqa: ANN001
    """Only the failure that found `renew-at` moved makes the plugin due now."""
    tries: list[str] = []

    def renew(_context) -> RenewResult:  # noqa: ANN001
        """Fail every time; a sign-in commits during the first."""
        if not tries:
            row.value = (datetime.now(UTC) + timedelta(days=4)).isoformat()
        tries.append(row.value)
        return RenewResult(error=TimeoutError("no answer"))

    row, waits, factory = _stub_renew_at(monkeypatch, renew)

    async with _renewing(_renewable_plugin(tmp_path), factory=factory):
        await _until(lambda: len(waits) > 1)

    assert (len(tries), waits) == (2, [1.0, 2.0])
    assert row.written == [tries[1]]


UNUSABLE = PluginRunRefused(
    "the analysis credential is not usable; an admin must replace it",
    code="credential_unusable",
    detail="credential 'anthropic_2_api_key' was revoked (picked for triage)",
)
SWITCHED_OFF = PluginRunRefused("event-demo may not start a run: off", code="off")
#: What the hook hears for each refusal above: the launcher's words, then the detail.
TOLD = {
    "unusable": "the analysis credential is not usable; an admin must replace it"
    " (credential 'anthropic_2_api_key' was revoked (picked for triage))",
    "off": "event-demo may not start a run: off",
}
#: An outcome for a read that finds no mail, as a Gmail quota stop returns.
NO_MAIL = PluginRunRefused("unused", code="unused")
#: An outcome for an event whose run an earlier read queued, which `launch_event`
#: returns before any credential check.
EXISTING = "existing"
#: The state namespace the consumer keeps its told refusal in, apart from the intake's.
CONSUMER = f"{PLUGIN}/consumer"
EVENT = TriggerEvent("gmail:1a185c8971a79804", VERDICT, "issue-1")


def _mocked(monkeypatch, outcomes, refused):  # noqa: ANN001, ANN202
    """A consumer whose reads launch one event per outcome (None queues its run,
    EXISTING returns an older one, NO_MAIL reads nothing), over state dicts by name."""
    rows: dict[str, dict[str, StateEntry]] = {}

    async def answer(value):  # noqa: ANN001, ANN202
        """An awaitable stand-in returning *value*."""
        return value

    async def load(_session, name):  # noqa: ANN001, ANN202
        """The rows stored under *name*, as one read sees them."""
        return dict(rows.get(name, {}))

    async def store(_session, name, values):  # noqa: ANN001, ANN202
        """Upsert each value under *name*, as `store_trigger_state` does."""
        now = datetime.now(UTC)
        rows.setdefault(name, {}).update(
            {k: StateEntry(v, now) for k, v in values.items()}
        )

    async def launch(_session, _name, _event):  # noqa: ANN001, ANN202
        """Queue the run or return the older one, or raise this call's refusal."""
        outcome = outcomes.pop(0)
        if outcome is not None and outcome is not EXISTING:
            raise outcome
        return SimpleNamespace(fresh=outcome is None)

    @asynccontextmanager
    async def sessions():  # noqa: ANN202
        """A session nothing reads but commit."""
        yield AsyncMock()

    monkeypatch.setattr(plugin_triggers, "event_launcher", lambda *_: answer((1, None)))
    monkeypatch.setattr(plugin_triggers, "load_issue_records", lambda *_: answer({}))
    monkeypatch.setattr(plugin_triggers, "load_trigger_state", load)
    monkeypatch.setattr(plugin_triggers, "store_trigger_state", store)
    monkeypatch.setattr(
        plugin_triggers, "launched_now", lambda _s, run: answer(run.fresh)
    )

    def intake(*_):  # noqa: ANN002, ANN202
        """One event per read, or none for a NO_MAIL outcome."""
        if outcomes[0] is NO_MAIL:
            outcomes.pop(0)
            return TriggerBatch((), {"cursor": "2"})
        return TriggerBatch((EVENT,), {"cursor": "2"})

    subscription = SimpleNamespace(ack=AsyncMock(), nack=AsyncMock())
    trigger = Trigger(PLUGIN, intake, subscription, refused)
    return TriggerConsumer(sessions, launch, "p", lambda: "t", [trigger]), trigger, rows


async def test_a_refusal_with_no_hook_to_tell_is_acked(monkeypatch) -> None:  # noqa: ANN001
    """A plugin that names no `refused` hook keeps its state and loses no message."""
    consumer, trigger, rows = _mocked(monkeypatch, [UNUSABLE], None)

    await consumer.handle(trigger, [Received("ack-1", {}, b"")])

    trigger.subscription.ack.assert_awaited_once_with(["ack-1"])
    trigger.subscription.nack.assert_not_awaited()
    assert rows == {}


@pytest.mark.parametrize(
    ("outcomes", "told"),
    [
        ([UNUSABLE, UNUSABLE, SWITCHED_OFF], ["unusable", "off"]),
        ([UNUSABLE, None, UNUSABLE], ["unusable", "unusable"]),
        ([UNUSABLE, NO_MAIL, UNUSABLE], ["unusable"]),
        ([UNUSABLE, EXISTING, UNUSABLE], ["unusable"]),
    ],
    ids=[
        "same-reason-once-new-reason-again",
        "told-again-after-a-launch",
        "a-read-with-no-mail-launches-nothing",
        "a-run-queued-before-proves-nothing",
    ],
)
async def test_a_refused_launch_is_told_once_until_its_reason_changes_or_one_launches(
    monkeypatch, outcomes, told
) -> None:  # noqa: ANN001
    """STA-446: alert-triage's credential was refused for 8 days, nobody told; the
    hook hears each new reason once, and again after a read that queues a new run."""
    heard: list[str] = []
    read = None in outcomes or NO_MAIL in outcomes or EXISTING in outcomes
    consumer, trigger, rows = _mocked(
        monkeypatch, list(outcomes), lambda _context, reason: heard.append(reason)
    )
    for _ in outcomes:
        await consumer.handle(trigger, _batch("a"))
    assert heard == [TOLD[key] for key in told]
    assert ("cursor" in rows.get(PLUGIN, {})) is read


async def test_a_refusal_notice_that_fails_fails_its_batch_so_it_is_told_again(
    monkeypatch,
) -> None:  # noqa: ANN001
    """STA-446 review: a hook that raises nacks the batch, so its redelivery tells it
    again with no new mail; the reason is stored only after the hook succeeds."""
    heard: list[str] = []

    def flaky(_context, reason):  # noqa: ANN001, ANN202
        """Fail the first notice, then take it."""
        heard.append(reason)
        if len(heard) == 1:
            raise RuntimeError("slack is down")

    consumer, trigger, rows = _mocked(monkeypatch, [UNUSABLE] * 3, flaky)
    with pytest.raises(RuntimeError, match="slack is down"):
        await consumer.handle(trigger, _batch("a"))
    trigger.subscription.nack.assert_awaited_once_with(["a"])
    assert "trigger-refused" not in rows.get(CONSUMER, {})
    for _ in range(2):
        await consumer.handle(trigger, _batch("a"))
    assert heard == [TOLD["unusable"], TOLD["unusable"]]
    assert rows[CONSUMER]["trigger-refused"].value == TOLD["unusable"]


async def test_a_new_run_clears_the_told_refusal_though_the_read_then_fails(
    monkeypatch,
) -> None:  # noqa: ANN001
    """STA-446 review: the read's state write failed after its new run, so redelivery
    found only that older run; the refusal after it is still told again."""
    heard: list[str] = []
    consumer, trigger, _rows = _mocked(
        monkeypatch,
        [UNUSABLE, None, EXISTING, UNUSABLE],
        lambda _context, reason: heard.append(reason),
    )
    store = plugin_triggers.store_trigger_state
    lost: list[str] = []

    async def flaky(session, name, values):  # noqa: ANN001, ANN202
        """Lose the first cursor write, as a dropped connection would."""
        if "cursor" in values and not lost:
            lost.append(name)
            raise RuntimeError("connection lost")
        await store(session, name, values)

    monkeypatch.setattr(plugin_triggers, "store_trigger_state", flaky)
    await consumer.handle(trigger, _batch("a"))
    with pytest.raises(RuntimeError, match="connection lost"):
        await consumer.handle(trigger, _batch("a"))
    for _ in range(2):
        await consumer.handle(trigger, _batch("a"))
    assert heard == [TOLD["unusable"], TOLD["unusable"]]


async def test_a_read_with_no_refusal_told_makes_no_new_run_query(
    monkeypatch,
) -> None:  # noqa: ANN001
    """STA-446 review: `launched_now` is a query per event, so it runs only while a
    refusal is told, and not after a new run clears it."""
    checked: list[bool] = []
    consumer, trigger, _rows = _mocked(
        monkeypatch, [None, UNUSABLE, None, None], lambda *_: None
    )

    async def counted(_session, run):  # noqa: ANN001, ANN202
        """Answer from the run, recording each query."""
        checked.append(run.fresh)
        return run.fresh

    monkeypatch.setattr(plugin_triggers, "launched_now", counted)
    for _ in range(4):
        await consumer.handle(trigger, _batch("a"))
    assert checked == [True]


async def test_a_refusal_after_a_new_run_in_the_same_read_is_told_again(
    monkeypatch,
) -> None:  # noqa: ANN001
    """STA-446 review: one read's first event queues a new run and its second is
    refused; that refusal is told again though it came in the same read."""
    heard: list[str] = []
    consumer, trigger, _rows = _mocked(
        monkeypatch,
        [UNUSABLE, None, UNUSABLE],
        lambda _context, reason: heard.append(reason),
    )
    await consumer.handle(trigger, _batch("a"))
    two = replace(trigger, intake=lambda *_: TriggerBatch((EVENT, EVENT), {}))
    await consumer.handle(two, _batch("b"))
    assert heard == [TOLD["unusable"], TOLD["unusable"]]


async def test_an_intake_neither_sees_nor_overwrites_the_told_refusal(
    monkeypatch,
) -> None:  # noqa: ANN001
    """STA-446 review: the told refusal shared the intake's own keys, so an intake
    keeping `trigger-refused` lost its value to the notice and was shown the notice."""
    heard: list[str] = []
    shown: list[dict[str, str]] = []
    consumer, trigger, rows = _mocked(
        monkeypatch,
        [UNUSABLE, UNUSABLE],
        lambda _context, reason: heard.append(reason),
    )
    rows[PLUGIN] = {"trigger-refused": StateEntry("cursor-7", datetime.now(UTC))}

    def intake(context, _messages):  # noqa: ANN001, ANN202
        """Record the state this intake is shown, then read one event."""
        shown.append({key: entry.value for key, entry in context.state.items()})
        return TriggerBatch((EVENT,), {})

    for _ in range(2):
        await consumer.handle(replace(trigger, intake=intake), _batch("a"))
    assert heard == [TOLD["unusable"]]
    assert shown == [{"trigger-refused": "cursor-7"}] * 2
    assert rows[PLUGIN]["trigger-refused"].value == "cursor-7"
