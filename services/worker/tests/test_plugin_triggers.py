"""The trigger consumer and renewal deadline loop: unit tests without a database."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa

from ge_api.db.tables import Analysis
from ge_api.services import plugin_runs
from ge_api.services.plugin_events import TRIGGER_RENEW_SUBJECT
from ge_api.services.worker_wakes import QUEUE_CHANNEL, WorkerWakes
from ge_api.testing import (
    write_triggered_plugin,
)
from ge_core.plugin_trigger import RENEW_AT_KEY, RenewResult, StateEntry
from ge_core.run_plugins import plugin
from ge_worker import plugin_triggers
from ge_worker.batch_events import Received
from ge_worker.plugin_triggers import (
    LAST_RENEW_BACKOFF_SECONDS,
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
    ) -> bool:
        for k, v in values.items():
            stored[k] = StateEntry(v, now)
        return True

    monkeypatch.setattr(plugin_triggers, "load_renew", lambda _item: fake_renew)
    monkeypatch.setattr(plugin_triggers, "load_trigger_state", fake_load)
    monkeypatch.setattr(plugin_triggers, "store_renewal_state", fake_store)
    monkeypatch.setattr(plugin_triggers, "database_now", AsyncMock(return_value=now))

    factory, session = _session_factory()
    item = _renewable_plugin(tmp_path)

    # Missing renew-at: renews at once.
    delay, failed = await _renew_step(
        factory, project="p", token=lambda: "t", plugins=[item]
    )
    assert (failed, delay, len(calls)) == (False, pytest.approx(4 * 86400), 1)
    assert stored[RENEW_AT_KEY].value == future.isoformat()
    session.commit.assert_awaited_once()

    # Future renew-at: does not call renew, returns delay to deadline.
    delay2, failed2 = await _renew_step(
        factory, project="p", token=lambda: "t", plugins=[item]
    )
    assert (failed2, delay2, len(calls)) == (False, pytest.approx(4 * 86400), 1)

    # Past renew-at: renews again.
    stored[RENEW_AT_KEY] = StateEntry((now - timedelta(seconds=1)).isoformat(), now)
    delay3, failed3 = await _renew_step(
        factory, project="p", token=lambda: "t", plugins=[item]
    )
    assert (failed3, delay3, len(calls)) == (False, pytest.approx(4 * 86400), 2)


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
    ) -> bool:
        stored.update(values)
        return True

    monkeypatch.setattr(plugin_triggers, "load_renew", lambda _item: failing_renew)
    monkeypatch.setattr(
        plugin_triggers, "load_trigger_state", AsyncMock(return_value={})
    )
    monkeypatch.setattr(plugin_triggers, "store_renewal_state", fake_store)
    monkeypatch.setattr(plugin_triggers, "database_now", AsyncMock(return_value=now))

    factory, session = _session_factory()
    item = _renewable_plugin(tmp_path)

    delay, failed = await _renew_step(
        factory, project="p", token=lambda: "t", plugins=[item]
    )
    assert (delay, failed) == (None, True)
    assert stored == {"renew-slack-alerted-at": now.isoformat()}
    session.commit.assert_awaited_once()

    stored.clear()
    with pytest.raises(RuntimeError, match="invalid_grant"):
        await renew_triggers(factory, "p", lambda: "t", plugins=[item])
    assert stored == {"renew-slack-alerted-at": now.isoformat()}


async def test_renew_step_drops_non_future_renew_at_while_storing_rest(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A past or missing `renew-at` is never stored (no self-notify) and fails pass."""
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
    ) -> bool:
        stored.update(values)
        return True

    monkeypatch.setattr(plugin_triggers, "load_renew", lambda _item: stale_renew)
    monkeypatch.setattr(
        plugin_triggers, "load_trigger_state", AsyncMock(return_value={})
    )
    monkeypatch.setattr(plugin_triggers, "store_renewal_state", fake_store)
    monkeypatch.setattr(plugin_triggers, "database_now", AsyncMock(return_value=now))

    factory, session = _session_factory()
    item = _renewable_plugin(tmp_path)

    delay, failed = await _renew_step(
        factory, project="p", token=lambda: "t", plugins=[item]
    )
    assert (delay, failed) == (None, True)
    assert stored == {"renew-slack-alerted-at": now.isoformat()}
    assert RENEW_AT_KEY not in stored
    session.commit.assert_awaited_once()


async def test_renew_step_isolates_load_renew_failure_across_plugins(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One plugin failing to load its renew callable still lets later plugins renew."""
    now = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
    future = now + timedelta(days=4)
    stored: dict[str, dict[str, str]] = {}

    def good_renew(_context) -> RenewResult:  # noqa: ANN001
        return RenewResult(state={RENEW_AT_KEY: future.isoformat()})

    def fake_load_renew(item):  # noqa: ANN001, ANN202
        if item.name == "bad-demo":
            raise RuntimeError("boom")
        return good_renew

    async def fake_store(
        _session, name: str, values: dict[str, str], _seen: str | None = None
    ) -> bool:
        stored[name] = values
        return True

    monkeypatch.setattr(plugin_triggers, "load_renew", fake_load_renew)
    monkeypatch.setattr(
        plugin_triggers, "load_trigger_state", AsyncMock(return_value={})
    )
    monkeypatch.setattr(plugin_triggers, "store_renewal_state", fake_store)
    monkeypatch.setattr(plugin_triggers, "database_now", AsyncMock(return_value=now))

    factory, _session = _session_factory()
    bad = _renewable_plugin(tmp_path, name="bad-demo")
    good = _renewable_plugin(tmp_path, name="good-demo")

    delay, failed = await _renew_step(
        factory, project="p", token=lambda: "t", plugins=[bad, good]
    )
    assert (delay, failed) == (None, True)
    assert stored == {"good-demo": {RENEW_AT_KEY: future.isoformat()}}


async def test_renew_step_keeps_moved_renew_at_and_is_due_again(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When `renew-at` moved before commit, renewal keeps it and is immediately due."""
    now = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
    old = (now - timedelta(days=1)).isoformat()
    future = now + timedelta(days=4)
    seen_values: list[str | None] = []

    def fake_renew(_context) -> RenewResult:  # noqa: ANN001
        return RenewResult(state={RENEW_AT_KEY: future.isoformat()})

    async def moved_store(
        _session, _name: str, _values: dict[str, str], seen_renew_at: str | None
    ) -> bool:
        seen_values.append(seen_renew_at)
        return False

    monkeypatch.setattr(plugin_triggers, "load_renew", lambda _item: fake_renew)
    monkeypatch.setattr(
        plugin_triggers,
        "load_trigger_state",
        AsyncMock(return_value={RENEW_AT_KEY: StateEntry(old, now)}),
    )
    monkeypatch.setattr(plugin_triggers, "store_renewal_state", moved_store)
    monkeypatch.setattr(plugin_triggers, "database_now", AsyncMock(return_value=now))

    factory, session = _session_factory()
    item = _renewable_plugin(tmp_path)

    delay, failed = await _renew_step(
        factory, project="p", token=lambda: "t", plugins=[item]
    )
    assert (delay, failed) == (0.0, False)
    assert seen_values == [old]
    session.commit.assert_awaited_once()


async def test_trigger_renewals_backoff_doubles_to_one_hour_and_wakes_on_notify(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Failed passes double backoff up to 3600 s and wait_for_change wakes at once."""
    wakes = WorkerWakes()
    wakes.resync()
    stop = asyncio.Event()
    waits: list[float | None] = []
    outcomes = iter(
        [(None, True)] * 13 + [(345600.0, False)]
    )  # 1, 2, 4, ..., 2048, 3600, 3600 -> wake -> 4d

    async def fake_step(*_args, **_kwargs) -> tuple[float | None, bool]:
        return next(outcomes)

    real_wait = plugin_triggers.wait_for_change

    async def tracking_wait(
        changed: asyncio.Event, stop_ev: asyncio.Event, delay: float | None
    ) -> None:
        waits.append(delay)
        if len(waits) < 13:
            return
        if len(waits) == 13:
            # Simulate sign-in notify interrupting the 1-hour wait.
            wakes.receive(None, 0, QUEUE_CHANNEL, TRIGGER_RENEW_SUBJECT)
            await real_wait(changed, stop_ev, delay)
            return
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
    assert waits[13] == 345600.0
