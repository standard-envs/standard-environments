"""Plugin event decisions: who may start a run with no click, what the intake stores,
and how stored state and issues read back."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql

from ge_api.analysis_targets import AnalysisStatus, PluginLaunch
from ge_api.db.tables import Analysis
from ge_api.services import plugin_events
from ge_api.services.plugin_events import (
    checked_renewal,
    event_launcher,
    launch_event,
    launched_now,
    load_issue_records,
    load_trigger_state,
    store_trigger_state,
)
from ge_api.services.plugin_runs import PluginRunRefused
from ge_api.services.worker_wakes import QUEUE_CHANNEL
from ge_core.plugin_trigger import (
    RENEW_AT_KEY,
    RENEW_NOW,
    IssueRecord,
    RenewResult,
    StateEntry,
    TriggerEvent,
)
from ge_core.ports.identity import Principal, Role

ADMIN = Principal(user_id="admin", role=Role.ADMIN)
SAVED_AT = datetime(2026, 12, 1, 9, 30, tzinfo=UTC)


@pytest.mark.parametrize(
    "renew_at",
    [None, "", "soon", "2026-12-01T09:30:00+00:00", "2026-12-01T09:29:59"],
    ids=["missing", "empty", "invalid", "now", "past-with-no-zone"],
)
@pytest.mark.parametrize("refused", [None, RuntimeError("watch refused")])
def test_a_renewal_with_no_future_renew_at_failed(
    renew_at: str | None, refused: Exception | None
) -> None:
    """It fails without that `renew-at`, keeping its other state and its own error."""
    state = {"told-at": "x"} | ({} if renew_at is None else {RENEW_AT_KEY: renew_at})

    result = checked_renewal(RenewResult(state, refused), SAVED_AT)

    assert result.state == {"told-at": "x"}
    if refused is not None:
        assert result.error is refused
    else:
        assert "no future renew-at" in str(result.error)


@pytest.mark.parametrize("refused", [None, RuntimeError("watch refused")])
def test_a_renewal_with_a_future_renew_at_stands(refused: Exception | None) -> None:
    """Its state, deadline and error, if any, are what the plugin returned."""
    due = {RENEW_AT_KEY: "2026-12-01T09:30:01+00:00", "told-at": "x"}
    assert checked_renewal(RenewResult(due, refused), SAVED_AT) == RenewResult(
        due, refused
    )


async def test_an_event_starts_as_the_admin_who_saved_the_card(monkeypatch):
    """No card or no saver is not set up; off says off; an inactive saver is unusable;
    a card that refuses its launch answers with that code; otherwise the saver acts."""
    row = SimpleNamespace(launch=PluginLaunch.EVERYONE, updated_by="admin")
    session = AsyncMock()

    session.get.return_value = None
    assert await event_launcher(session, "review") == (None, "not_set_up")
    session.get.return_value = SimpleNamespace(
        launch=PluginLaunch.EVERYONE, updated_by=None
    )
    assert await event_launcher(session, "review") == (None, "not_set_up")
    session.get.return_value = SimpleNamespace(launch=PluginLaunch.OFF, updated_by="a")
    assert await event_launcher(session, "review") == (None, "off")

    async def inactive(*_user_ids):
        """The saver's account no longer resolves."""
        return False

    async def active(*_user_ids):
        """The saver's account still resolves."""
        return True

    monkeypatch.setattr(plugin_events, "parties_active", inactive)
    session.get.return_value = row
    assert await event_launcher(session, "review") == (None, "launcher_unusable")

    monkeypatch.setattr(plugin_events, "parties_active", active)

    asked: list[object] = []

    async def owner(_session, user_id):
        """The saver acting as themselves, recorded with the id asked for."""
        asked.append(user_id)
        return ADMIN

    async def refuses(_session, principal, name):
        """The launch form's own refusal code, recorded with who asked."""
        asked.append(("launch", principal, name))
        return SimpleNamespace(refusal="not_picked")

    async def allows(_session, principal, name):
        """A launch the card allows, recorded with who asked."""
        asked.append(("launch", principal, name))
        return SimpleNamespace(refusal=None)

    monkeypatch.setattr(plugin_events, "owner_principal", owner)
    monkeypatch.setattr(plugin_events, "launch_options", refuses)
    assert await event_launcher(session, "review") == (None, "not_picked")

    monkeypatch.setattr(plugin_events, "launch_options", allows)
    assert await event_launcher(session, "review") == (ADMIN, None)
    assert asked == [
        "admin",
        ("launch", ADMIN, "review"),
        "admin",
        ("launch", ADMIN, "review"),
    ]


async def test_stored_state_is_one_write_per_value() -> None:
    """Each value the intake returns is written as its own row under the plugin and
    key, with the value it carries."""
    session = AsyncMock()

    await store_trigger_state(session, "review", {"last_seen": "1", "cursor": "2"})

    assert session.execute.await_count == 2
    params = [
        call.args[0].compile(dialect=postgresql.dialect()).params
        for call in session.execute.await_args_list
    ]
    assert [(item["plugin"], item["key"], item["value"]) for item in params] == [
        ("review", "cursor", "2"),
        ("review", "last_seen", "1"),
    ]


async def test_stored_state_is_written_in_one_order_with_renew_at_last() -> None:
    """A save and a renewal that overlap lock their shared rows in the same order,
    however their mappings were built."""
    orders = []
    for keys in (
        (RENEW_AT_KEY, "renew-slack-alerted-at", "cursor"),
        ("cursor", "renew-slack-alerted-at", RENEW_AT_KEY),
    ):
        session = AsyncMock()
        await store_trigger_state(session, "alerts", dict.fromkeys(keys, "1"))
        orders.append(
            [
                call.args[0].compile(dialect=postgresql.dialect()).params["key"]
                for call in session.execute.await_args_list[:3]
            ]
        )

    assert orders == [["cursor", "renew-slack-alerted-at", RENEW_AT_KEY]] * 2


async def test_storing_renew_at_wakes_that_plugins_renewal() -> None:
    """Writing `renew-at` sends the plugin's own subject on `QUEUE_CHANNEL`."""
    session = AsyncMock()

    await store_trigger_state(
        session, "alerts", {RENEW_AT_KEY: "2026-12-08T00:00:00+00:00"}
    )

    assert session.execute.await_count == 2
    notify = (
        session.execute.await_args_list[1]
        .args[0]
        .compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
    )
    assert f"pg_notify('{QUEUE_CHANNEL}', 'queue:plugin-trigger-renew:alerts')" in str(
        notify
    )


async def test_a_plugin_due_now_is_stored_on_the_databases_clock(monkeypatch) -> None:
    """The worker compares `renew-at` with that clock; another key's value stays."""
    monkeypatch.setattr(plugin_events, "database_now", AsyncMock(return_value=SAVED_AT))
    session = AsyncMock()

    await store_trigger_state(
        session, "alerts", {RENEW_AT_KEY: RENEW_NOW, "cursor": RENEW_NOW}
    )

    written = [
        made.args[0].compile(dialect=postgresql.dialect()).params
        for made in session.execute.await_args_list[:2]
    ]
    assert [(row["key"], row["value"], row["param_1"]) for row in written] == [
        ("cursor", RENEW_NOW, RENEW_NOW),
        (RENEW_AT_KEY, SAVED_AT.isoformat(), SAVED_AT.isoformat()),
    ]


async def test_loaded_state_is_each_value_with_when_it_was_written() -> None:
    """The intake reads every stored value back with its timestamp."""
    session = AsyncMock()
    session.execute.return_value = SimpleNamespace(
        all=lambda: [("last_seen", "1", SAVED_AT)]
    )

    assert await load_trigger_state(session, "review") == {
        "last_seen": StateEntry("1", SAVED_AT)
    }


async def test_issue_records_map_each_rows_status_and_outcome() -> None:
    """A queued row reads as running and every ended row as not, each with its ended
    time, outcome and the key that started it."""
    session = AsyncMock()
    session.execute.return_value = SimpleNamespace(
        all=lambda: [
            ("issue-1", AnalysisStatus.QUEUED, None, None, "key-1"),
            ("issue-2", AnalysisStatus.READY, SAVED_AT, {"label": "fixed"}, "key-2"),
            ("issue-3", AnalysisStatus.CANCELLED, SAVED_AT, None, "key-3"),
        ]
    )

    records = await load_issue_records(session, "review")

    assert records == {
        "issue-1": IssueRecord(
            running=True, ended_at=None, outcome=None, event_key="key-1"
        ),
        "issue-2": IssueRecord(
            running=False,
            ended_at=SAVED_AT,
            outcome={"label": "fixed"},
            event_key="key-2",
        ),
        "issue-3": IssueRecord(
            running=False, ended_at=SAVED_AT, outcome=None, event_key="key-3"
        ),
    }


async def test_an_event_is_launched_or_refused_with_its_code(monkeypatch):
    """A refused event raises with the launcher's code; an allowed one hands the event
    spec to the launch as the saver's principal."""
    event = TriggerEvent(key="key-1", verdict={"label": "broken"}, issue="issue-1")

    async def refused(*_args, **_kwargs):
        """An event the card may not start."""
        return None, "not_set_up"

    monkeypatch.setattr(plugin_events, "event_launcher", refused)
    with pytest.raises(
        PluginRunRefused, match="review may not start a run from an event"
    ) as stopped:
        await launch_event(AsyncMock(), None, None, None, "review", event)
    assert stopped.value.code == "not_set_up"

    async def allowed(*_args, **_kwargs):
        """An event the card may start."""
        return ADMIN, None

    recorded: dict[str, object] = {}

    async def launches(_session, _services, _api, spec, principal, name, *, catalogs):
        """The run the event asks for."""
        recorded.update(spec=spec, principal=principal, name=name, catalogs=catalogs)
        return "analysis"

    monkeypatch.setattr(plugin_events, "event_launcher", allowed)
    monkeypatch.setattr(plugin_events, "launch_plugin_run", launches)
    catalogs = object()

    assert (
        await launch_event(AsyncMock(), None, None, catalogs, "review", event)
        == "analysis"
    )
    spec = recorded["spec"]
    assert (spec.kind.value, spec.event_key, spec.event_verdict, spec.event_issue) == (
        "event",
        "key-1",
        {"label": "broken"},
        "issue-1",
    )
    assert (recorded["principal"], recorded["name"], recorded["catalogs"]) == (
        ADMIN,
        "review",
        catalogs,
    )


@pytest.mark.parametrize(
    ("answer", "fresh"),
    [(True, True), (False, False), (None, False)],
    ids=["queued-here", "older-run", "run-gone"],
)
async def test_launched_now_is_true_only_for_a_run_created_in_this_transaction(
    answer: bool | None, fresh: bool
) -> None:
    """STA-446 review: a run is new only when its server-set `created_at` equals this
    transaction's `now()`; an older run, or a run no longer there, is not."""
    run = Analysis(analysis_id=uuid4())
    session = AsyncMock()
    session.scalar.return_value = answer

    assert await launched_now(session, run) is fresh

    compiled = session.scalar.await_args.args[0].compile(dialect=postgresql.dialect())
    assert "analyses.created_at = now()" in str(compiled)
    assert "WHERE analyses.analysis_id = %(analysis_id_1)s" in str(compiled)
    assert compiled.params["analysis_id_1"] == run.analysis_id
    created = Analysis.__table__.c.created_at.server_default
    assert str(created.arg) == "now()"
