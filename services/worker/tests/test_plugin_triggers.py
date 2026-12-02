"""The trigger consumer: a batch is one intake call, each verified event starts one
run for the settings admin, and the intake's state is kept after they launch."""

from __future__ import annotations

import json

import pytest
import sqlalchemy as sa

from ge_api.db.tables import Analysis
from ge_api.services import plugin_runs
from ge_api.services.plugin_events import launch_event
from ge_api.settings import get_api_settings
from ge_api.testing import (
    worker_sessions,
    write_triggered_plugin,
)
from ge_worker.batch_events import Received
from ge_worker.plugin_triggers import (
    Trigger,
    TriggerConsumer,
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
