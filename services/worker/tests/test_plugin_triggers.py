"""The trigger consumer: a batch is one intake call, each verified event starts one
run for the settings admin, and the intake's state is kept after they launch."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Sequence
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
import sqlalchemy as sa
from test_batch_events import FakeSubscription

from ge_api.db.tables import Analysis, AnalysisEvent, UserCredential
from ge_api.services import plugin_runs
from ge_api.services.plugin_events import launch_event, load_trigger_state
from ge_api.settings import get_api_settings
from ge_api.testing import (
    save_triggered_plugin_settings,
    worker_sessions,
    write_triggered_plugin,
)
from ge_core.plugin_trigger import (
    IssueRecord,
    TriggerBatch,
    TriggerContext,
    TriggerEvent,
    TriggerMessage,
)
from ge_worker import plugin_triggers
from ge_worker.batch_events import Received
from ge_worker.plugin_triggers import (
    Trigger,
    TriggerConsumer,
    build_trigger_consumer,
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


class FakeIntake:
    """An intake that returns scripted events and records what it was handed."""

    def __init__(self, *events: TriggerEvent, state: dict[str, str] | None = None):
        """Return *events* and ask for *state* to be stored."""
        self.events, self.state = events, state or {"cursor": "7"}
        self.calls: list[tuple[TriggerContext, list[TriggerMessage]]] = []

    def __call__(
        self, context: TriggerContext, messages: Sequence[TriggerMessage]
    ) -> TriggerBatch:
        """Record the call and return the scripted batch."""
        self.calls.append((context, list(messages)))
        return TriggerBatch(self.events, self.state)


@pytest.fixture(autouse=True)
def _plugin_root(tmp_path, monkeypatch) -> None:  # noqa: ANN001
    """The one plugin is the triggered fixture; the credential's catalog admits."""
    write_triggered_plugin(tmp_path / "plugins")
    monkeypatch.setenv("GE_PLUGINS_ROOT", str(tmp_path / "plugins"))

    async def admit(session, **_):  # noqa: ANN001, ANN202
        """The credential's catalog, admitting the model."""
        return {}

    monkeypatch.setattr(plugin_runs, "validate_models_for_selected_credential", admit)


def _consumer(api_app, session, intake, *subscriptions) -> TriggerConsumer:  # noqa: ANN001
    """A consumer whose launches are the real ones, over the test's connection."""
    services = api_app.state.services

    async def launch(db, name, event):  # noqa: ANN001, ANN202
        """The real launch, as the worker's main wires it."""
        return await launch_event(db, services, get_api_settings(), None, name, event)

    trigger = Trigger(PLUGIN, intake, subscriptions[0])
    return TriggerConsumer(
        worker_sessions(session), launch, "proj-1", lambda: "token", [trigger]
    )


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


async def test_one_message_starts_one_run_and_keeps_the_intakes_state(
    client, api_app, session, users
) -> None:
    """The event launches as the settings admin, the state is stored after it, and
    the message is acked, never nacked."""
    await save_triggered_plugin_settings(client, PLUGIN)
    sub = FakeSubscription()
    intake = FakeIntake(TriggerEvent("m1", VERDICT))

    await _consumer(api_app, session, intake, sub).handle(
        Trigger(PLUGIN, intake, sub), _batch("a1")
    )

    [run] = await _runs(session)
    assert (run.target_kind, run.submitted_by) == ("event", "dev-admin")
    stored = await session.get(AnalysisEvent, run.analysis_id)
    assert (stored.event_key, stored.verdict) == ("m1", VERDICT)
    state = await load_trigger_state(session, PLUGIN)
    assert {key: entry.value for key, entry in state.items()} == {"cursor": "7"}
    assert (sub.acked, sub.nacked) == (["a1"], [])


async def test_the_intake_is_handed_the_log_of_past_runs(
    client, api_app, session, users
) -> None:
    """An issue launched by one message is in the log the next intake reads."""
    await save_triggered_plugin_settings(client, PLUGIN)
    sub = FakeSubscription()
    intake = FakeIntake(TriggerEvent("m1", VERDICT, "aikido:1"))
    consumer = _consumer(api_app, session, intake, sub)

    await consumer.handle(Trigger(PLUGIN, intake, sub), _batch("a1"))
    await consumer.handle(Trigger(PLUGIN, intake, sub), _batch("a2"))

    assert intake.calls[0][0].issues == {}
    assert intake.calls[1][0].issues == {
        "aikido:1": IssueRecord(True, None, None, "m1")
    }


async def test_a_redelivered_message_starts_no_second_run(
    client, api_app, session, users
) -> None:
    """The same event key again returns the first run: one analysis, one event row."""
    await save_triggered_plugin_settings(client, PLUGIN)
    sub = FakeSubscription()
    intake = FakeIntake(TriggerEvent("m1", VERDICT))
    consumer = _consumer(api_app, session, intake, sub)
    trigger = Trigger(PLUGIN, intake, sub)

    await consumer.handle(trigger, _batch("a1"))
    await consumer.handle(trigger, _batch("a2"))

    assert len(await _runs(session)) == 1
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(AnalysisEvent)) == 1
    )
    assert sub.acked == ["a1", "a2"]


async def test_a_notice_with_nothing_verified_starts_no_run(
    client, api_app, session, users
) -> None:
    """An intake that returns no event (failed DMARC, unknown sender) starts none."""
    await save_triggered_plugin_settings(client, PLUGIN)
    sub = FakeSubscription()
    intake = FakeIntake(state={"cursor": "9"})

    await _consumer(api_app, session, intake, sub).handle(
        Trigger(PLUGIN, intake, sub), _batch("a1")
    )

    assert await _runs(session) == []
    state = await load_trigger_state(session, PLUGIN)
    assert state["cursor"].value == "9"
    assert sub.acked == ["a1"]


async def test_a_batch_of_notices_is_one_intake_call_over_the_stored_state(
    client, api_app, session, users
) -> None:
    """Notices are pointers, so three are read once, and the intake sees what the last
    call stored with the time it was written."""
    await save_triggered_plugin_settings(client, PLUGIN)
    sub = FakeSubscription()
    intake = FakeIntake()
    consumer = _consumer(api_app, session, intake, sub)
    trigger = Trigger(PLUGIN, intake, sub)

    await consumer.handle(trigger, _batch("a1", "a2", "a3"))
    await consumer.handle(trigger, _batch("a4"))

    first, second = intake.calls
    assert len(first[1]) == 3 and first[1][0] == TriggerMessage({}, NOTICE)
    assert first[0].state == {}
    assert (first[0].plugin, first[0].project, first[0].token()) == (
        PLUGIN,
        "proj-1",
        "token",
    )
    entry = second[0].state["cursor"]
    assert entry.value == "7" and entry.updated_at <= datetime.now(UTC)
    assert sub.acked == ["a1", "a2", "a3", "a4"]


async def test_a_launch_that_is_off_stops_the_intake(
    client, api_app, session, users
) -> None:
    """Nothing is read while launching is off: no intake call, no run, no state, and the
    message is acked, so switching it on reads the mail from the kept cursor."""
    await save_triggered_plugin_settings(client, PLUGIN, "off")
    sub = FakeSubscription()
    intake = FakeIntake(TriggerEvent("m1", VERDICT))

    await _consumer(api_app, session, intake, sub).handle(
        Trigger(PLUGIN, intake, sub), _batch("a1")
    )

    assert intake.calls == []
    assert await _runs(session) == []
    assert await load_trigger_state(session, PLUGIN) == {}
    assert (sub.acked, sub.nacked) == (["a1"], [])


async def test_a_refused_launch_keeps_the_state_so_the_next_read_retries(
    client, api_app, session, users
) -> None:
    """With the key revoked the event starts nothing and the cursor stays where it was;
    the message is acked, as the next notice reads the same mail again."""
    credential_id = await save_triggered_plugin_settings(client, PLUGIN)
    (await session.get(UserCredential, credential_id)).revoked_at = datetime.now(UTC)
    await session.flush()
    sub = FakeSubscription()
    intake = FakeIntake(TriggerEvent("m1", VERDICT))

    await _consumer(api_app, session, intake, sub).handle(
        Trigger(PLUGIN, intake, sub), _batch("a1")
    )

    assert len(intake.calls) == 1
    assert await _runs(session) == []
    assert await load_trigger_state(session, PLUGIN) == {}
    assert (sub.acked, sub.nacked) == (["a1"], [])


async def test_a_cut_short_read_that_asks_for_no_wait_is_still_read_again(
    client, api_app, session, users
) -> None:
    """Open Code Review, PR 1817: a wait of zero is still a cut-short read, so the
    notice is nacked for redelivery, not acked as finished."""
    await save_triggered_plugin_settings(client, PLUGIN)
    sub = FakeSubscription()

    def at_once(context, messages):  # noqa: ANN001, ANN202
        """An intake whose source can be read again immediately."""
        return TriggerBatch((), {"cursor": "7"}, 0.0)

    wait = await _consumer(api_app, session, at_once, sub).handle(
        Trigger(PLUGIN, at_once, sub), _batch("a1")
    )

    assert (wait, sub.acked, sub.nacked) == (0.0, [], ["a1"])


async def test_a_failure_nacks_the_batch_and_keeps_the_state(
    client, api_app, session, users
) -> None:
    """An intake that raises (Gmail is down) leaves the batch to be redelivered."""
    await save_triggered_plugin_settings(client, PLUGIN)
    sub = FakeSubscription()

    def down(context, messages):  # noqa: ANN001, ANN202
        """An intake whose source is unreachable."""
        raise ConnectionError("gmail is down")

    with pytest.raises(ConnectionError):
        await _consumer(api_app, session, down, sub).handle(
            Trigger(PLUGIN, down, sub), _batch("a1")
        )

    assert (sub.acked, sub.nacked) == ([], ["a1"])
    assert await load_trigger_state(session, PLUGIN) == {}


async def test_the_loop_handles_a_pulled_batch_then_stops_when_told(
    client, api_app, session, users
) -> None:
    """The consumer pulls, handles and stops on its event, with no timer of its own."""
    await save_triggered_plugin_settings(client, PLUGIN)
    stop = asyncio.Event()

    class StoppingSubscription(FakeSubscription):
        """Serves one batch, and sets the stop when it is asked for another."""

        async def pull(self) -> list[Received]:
            """The scripted batch, then the stop."""
            batch = await super().pull()
            if not batch:
                stop.set()
            return batch

    sub = StoppingSubscription(_batch("a1"))
    intake = FakeIntake(TriggerEvent("m1", VERDICT))

    await asyncio.wait_for(_consumer(api_app, session, intake, sub).run(stop), 5)

    assert len(await _runs(session)) == 1
    assert sub.acked == ["a1"]


async def test_a_failed_batch_backs_off_and_is_pulled_again(
    client, api_app, session, users, monkeypatch
) -> None:
    """A fault is logged and waited out once, then the redelivered batch is handled."""
    await save_triggered_plugin_settings(client, PLUGIN)
    monkeypatch.setattr(plugin_triggers, "_RETRY_SECONDS", 0.01)
    stop = asyncio.Event()
    attempts: list[int] = []

    def flaky(context, messages):  # noqa: ANN001, ANN202
        """An intake that fails the first time."""
        attempts.append(1)
        if len(attempts) == 1:
            raise ConnectionError("gmail is down")
        return TriggerBatch((TriggerEvent("m1", VERDICT),), {"cursor": "7"})

    class Redelivering(FakeSubscription):
        """Serves the same notice twice, as a nack makes Pub/Sub do."""

        async def pull(self) -> list[Received]:
            """The notice while it is unacked, then the stop."""
            if self.acked:
                stop.set()
                return []
            return _batch("a1")

    sub = Redelivering()

    await asyncio.wait_for(_consumer(api_app, session, flaky, sub).run(stop), 5)

    assert (sub.nacked, sub.acked) == (["a1"], ["a1"])
    assert len(await _runs(session)) == 1


async def test_a_read_its_source_cut_short_keeps_its_progress_and_is_read_again(
    client, api_app, session, users, monkeypatch
) -> None:
    """2026-11-12: a backlog over Gmail's per-minute allowance began again on every
    retry. What was read is launched and stored, and the notice is read again."""
    await save_triggered_plugin_settings(client, PLUGIN)
    stop = asyncio.Event()
    waits: list[float] = []

    def cut_short(context, messages):  # noqa: ANN001, ANN202
        """The first read stops at the source's limit; the second finishes."""
        if "cursor" not in context.state:
            return TriggerBatch((TriggerEvent("m1", VERDICT),), {"cursor": "7"}, 60.0)
        return TriggerBatch((), {"cursor": "9"})

    class Redelivering(FakeSubscription):
        """Serves the same notice until it is acked, as a nack makes Pub/Sub do."""

        async def pull(self) -> list[Received]:
            """The notice while it is unacked, then the stop."""
            if self.acked:
                stop.set()
                return []
            return _batch("a1")

    async def note(self, stop: asyncio.Event, seconds: float) -> None:  # noqa: ANN001
        """Record the wait the source asked for instead of sleeping through it."""
        waits.append(seconds)

    monkeypatch.setattr(TriggerConsumer, "_wait", note)
    sub = Redelivering()

    await asyncio.wait_for(_consumer(api_app, session, cut_short, sub).run(stop), 5)

    assert (sub.nacked, sub.acked) == (["a1"], ["a1"])
    assert waits == [60.0]
    assert len(await _runs(session)) == 1
    state = await load_trigger_state(session, PLUGIN)
    assert state["cursor"].value == "9"


def test_a_triggered_plugin_is_found_by_its_manifest() -> None:
    """The shipped plugins that declare a trigger are the ones consumed."""
    assert [item.name for item in triggered_plugins()] == [PLUGIN]


async def _no_launch(session, name, event):  # noqa: ANN001, ANN202
    """A launch no test of the build step reaches."""
    raise AssertionError("nothing launches while building")


async def test_no_project_means_no_trigger_consumer(session) -> None:
    """The switch is the project: unset, the worker consumes no trigger subscription."""
    settings: Any = type("Worker", (), {"plugin_trigger_project": None})()

    consumer = await build_trigger_consumer(
        settings, None, worker_sessions(session), _no_launch
    )

    assert consumer is None


async def test_an_event_run_stages_its_verdict_and_names_the_analysis_to_the_job(
    client, api_app, session, users, tmp_path
) -> None:
    """The workflow's own staging publishes the skill with `event.json` inside it, and
    the order's target ids are the analysis."""
    import hashlib

    from ge_worker.plugin_runs import PluginRunActivities, PluginRunDeps, _target_ids

    await save_triggered_plugin_settings(client, PLUGIN)
    sub = FakeSubscription()
    intake = FakeIntake(TriggerEvent("m1", VERDICT))
    await _consumer(api_app, session, intake, sub).handle(
        Trigger(PLUGIN, intake, sub), _batch("a1")
    )
    [run] = await _runs(session)
    services = api_app.state.services
    deps = PluginRunDeps(
        sessions=worker_sessions(session),
        reads=SimpleNamespace(services=services),  # type: ignore[arg-type]
        store=services.secrets,
        storage=services.storage,
        jobs=None,  # type: ignore[arg-type]
        secrets=None,  # type: ignore[arg-type]
        named=None,  # type: ignore[arg-type]
        job_account="job@p.iam.gserviceaccount.com",
        cas_bucket="cas",
        cas_project="p",
        secret_project="p",
    )

    skill = await PluginRunActivities(deps).stage(str(run.analysis_id))

    body = json.dumps(VERDICT, sort_keys=True).encode()
    digest = "sha256:" + hashlib.sha256(body).hexdigest()
    assert skill.startswith("cas:")
    assert await services.storage.get_bytes(digest) == body
    assert _target_ids(run, []) == (str(run.analysis_id),)


async def test_the_daily_renewal_calls_each_plugins_renew_on_its_stored_state(
    session, tmp_path, monkeypatch
) -> None:
    """Every plugin that names a renew is tried; one failing still lets the next renew,
    and the failure then fails the pass so the run shows it."""
    from ge_api.services.plugin_events import store_trigger_state

    first = write_triggered_plugin(tmp_path / "renewing", "first-demo")
    second = write_triggered_plugin(tmp_path / "renewing", "second-demo")
    for folder, body in (
        (first, "raise RuntimeError('invalid_grant')"),
        (second, "SEEN.append(context)"),
    ):
        manifest = folder / "plugin.toml"
        manifest.write_text(
            manifest.read_text().replace(
                'intake = "intake:ingest"\n',
                'intake = "intake:ingest"\nrenew = "intake:renew"\n',
            )
        )
        intake = folder / "intake" / "__init__.py"
        intake.write_text(
            intake.read_text()
            + "\n\nSEEN = []\n\n\ndef renew(context):\n"
            + f'    """A stub renew."""\n    {body}\n'
        )
    monkeypatch.setenv("GE_PLUGINS_ROOT", str(tmp_path / "renewing"))
    await store_trigger_state(session, "second-demo", {"history_id": "41"})
    await session.commit()
    found = plugin_triggers.triggered_plugins()

    with pytest.raises(RuntimeError, match="invalid_grant"):
        await plugin_triggers.renew_triggers(
            worker_sessions(session), "proj-1", lambda: "token", found
        )

    loaded = next(item for item in found if item.name == "second-demo")
    seen = plugin_triggers.load_renew(loaded).__globals__["SEEN"]
    assert [(c.plugin, c.project, c.state["history_id"].value) for c in seen] == [
        ("second-demo", "proj-1", "41")
    ]


async def test_a_renew_that_cannot_be_loaded_still_lets_the_next_plugin_renew(
    session, tmp_path, monkeypatch
) -> None:
    """A manifest naming a missing renew function fails its own plugin, not the pass."""
    from ge_core.run_plugins import PluginManifestError

    first = write_triggered_plugin(tmp_path / "renewing", "first-demo")
    second = write_triggered_plugin(tmp_path / "renewing", "second-demo")
    for folder, entry in ((first, "intake:missing"), (second, "intake:renew")):
        manifest = folder / "plugin.toml"
        manifest.write_text(
            manifest.read_text().replace(
                'intake = "intake:ingest"\n',
                f'intake = "intake:ingest"\nrenew = "{entry}"\n',
            )
        )
    intake = second / "intake" / "__init__.py"
    intake.write_text(
        intake.read_text()
        + '\n\nSEEN = []\n\n\ndef renew(context):\n    """A stub renew."""\n'
        + "    SEEN.append(context)\n"
    )
    monkeypatch.setenv("GE_PLUGINS_ROOT", str(tmp_path / "renewing"))
    found = plugin_triggers.triggered_plugins()

    with pytest.raises(PluginManifestError, match="missing"):
        await plugin_triggers.renew_triggers(
            worker_sessions(session), "proj-1", lambda: "token", found
        )

    loaded = next(item for item in found if item.name == "second-demo")
    assert len(plugin_triggers.load_renew(loaded).__globals__["SEEN"]) == 1
