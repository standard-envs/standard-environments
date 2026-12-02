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


























def test_a_triggered_plugin_is_found_by_its_manifest() -> None:
    """The shipped plugins that declare a trigger are the ones consumed."""
    assert [item.name for item in triggered_plugins()] == [PLUGIN]


async def _no_launch(session, name, event):  # noqa: ANN001, ANN202
    """A launch no test of the build step reaches."""
    raise AssertionError("nothing launches while building")








