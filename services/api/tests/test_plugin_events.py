"""A plugin's trigger starts runs with no click: one `event` run per event key, as the
admin who saved the plugin's settings, refused while its launch is off."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import sqlalchemy as sa

from ge_api.analysis_targets import AnalysisStatus, AnalysisTarget
from ge_api.db.tables import Analysis, AnalysisEvent, User, UserCredential
from ge_api.plugin_inputs import EVENT_FILE, record_inputs, staging_target
from ge_api.services import plugin_runs
from ge_api.services.plugin_events import (
    launch_event,
    load_issue_records,
    load_trigger_state,
    store_trigger_state,
)
from ge_api.services.plugin_runs import PluginRunRefused
from ge_api.settings import get_api_settings
from ge_api.testing import save_triggered_plugin_settings, write_triggered_plugin
from ge_core.plugin_trigger import IssueRecord, TriggerEvent
from ge_core.run_plugins import plugin, plugins_root

ADMIN = "dev-admin"
PLUGIN = "event-demo"
#: What the Gmail intake returns for a recorded Aikido alert (`ingest`'s verdict keys).
VERDICT = {
    "gmail_message_id": "1a185c8971a79804",
    "mailbox": "recipient@example.com",
    "sender": "hello@aikido.dev",
    "auth_result": "dmarc=pass (p=REJECT sp=REJECT dis=NONE) header.from=aikido.dev",
    "source": "aikido",
    "source_ref": "52083655",
    "subject": "davidbzyk: Aikido detected a new critical issue",
    "received_at": "2026-10-29T03:51:16+00:00",
    "text": "A new critical open-source issue was detected in undici.",
    "links": ["https://app.aikido.dev/issues/52083655/detail?groupId=1"],
}
ISSUE = "aikido:52083655"


@pytest.fixture(autouse=True)
def _plugin_root(tmp_path, monkeypatch) -> None:  # noqa: ANN001
    """The one plugin these runs read is the triggered fixture, and the credential's
    live catalog is the jobs suites' concern."""
    write_triggered_plugin(tmp_path / "plugins")
    monkeypatch.setenv("GE_PLUGINS_ROOT", str(tmp_path / "plugins"))

    async def admit(session, **_):  # noqa: ANN001, ANN202
        """The credential's catalog, admitting the model."""
        return {}

    monkeypatch.setattr(plugin_runs, "validate_models_for_selected_credential", admit)


async def _set_up(client, launch: str = "admins") -> str:  # noqa: ANN001
    """The admin's antigravity sign-in saved as the plugin's pick."""
    return await save_triggered_plugin_settings(client, PLUGIN, launch, ADMIN)


async def _launch(api_app, session, event: TriggerEvent, catalogs=None) -> Analysis:  # noqa: ANN001
    """What the worker's trigger consumer does for one event."""
    return await launch_event(
        session, api_app.state.services, get_api_settings(), catalogs, PLUGIN, event
    )


async def _count(session) -> tuple[int, int]:  # noqa: ANN001
    """How many analyses and event rows exist."""
    return (
        await session.scalar(sa.select(sa.func.count()).select_from(Analysis)),
        await session.scalar(sa.select(sa.func.count()).select_from(AnalysisEvent)),
    )


@pytest.mark.parametrize("launch", ["admins", "everyone"])
async def test_one_event_starts_one_queued_run_as_the_settings_admin(
    client, api_app, session, users, launch
) -> None:
    """The run is queued for the admin who saved the settings, on their pick, and its
    event row holds the key and the intake's verdict."""
    credential_id = await _set_up(client, launch)

    run = await _launch(api_app, session, TriggerEvent("1a185c8971a79804", VERDICT))

    assert run.target_kind == AnalysisTarget.EVENT
    assert run.status == AnalysisStatus.QUEUED
    assert str(run.credential_id) == credential_id
    assert (run.submitted_by, run.agent, run.picked_model) == (
        ADMIN,
        "antigravity-cli",
        "gemini-4-argon",
    )
    assert run.producer == f"{PLUGIN}@0.1.0"
    assert run.public_inputs is False
    stored = await session.get(AnalysisEvent, run.analysis_id)
    assert (stored.plugin, stored.event_key, stored.verdict) == (
        PLUGIN,
        "1a185c8971a79804",
        VERDICT,
    )
    assert await _count(session) == (1, 1)


async def test_a_redelivered_event_starts_no_second_run(
    client, api_app, session, users
) -> None:
    """The key is unique per plugin: a repeat returns the run, queued or finished."""
    await _set_up(client)
    first = await _launch(api_app, session, TriggerEvent("m1", VERDICT))

    again = await _launch(api_app, session, TriggerEvent("m1", VERDICT))
    first.status = AnalysisStatus.FAILED
    await session.flush()
    after_it_ended = await _launch(api_app, session, TriggerEvent("m1", VERDICT))

    assert again.analysis_id == after_it_ended.analysis_id == first.analysis_id
    assert await _count(session) == (1, 1)


async def test_another_event_starts_its_own_run(
    client, api_app, session, users
) -> None:
    """Two messages are two runs, each with its own verdict."""
    await _set_up(client)

    one = await _launch(api_app, session, TriggerEvent("m1", {**VERDICT, "n": 1}))
    two = await _launch(api_app, session, TriggerEvent("m2", {**VERDICT, "n": 2}))

    assert one.analysis_id != two.analysis_id
    assert await _count(session) == (2, 2)


async def test_a_second_email_about_a_running_issue_joins_its_run(
    client, api_app, session, users
) -> None:
    """Alerts repeat: while an issue's run is going, a new email starts nothing."""
    await _set_up(client)
    first = await _launch(api_app, session, TriggerEvent("m1", VERDICT, ISSUE))

    again = await _launch(api_app, session, TriggerEvent("m2", VERDICT, ISSUE))

    assert again.analysis_id == first.analysis_id
    assert await _count(session) == (1, 1)
    stored = await session.get(AnalysisEvent, first.analysis_id)
    assert stored.issue == ISSUE


async def test_an_issue_whose_run_ended_can_start_another(
    client, api_app, session, users
) -> None:
    """The join covers a running issue only: what happens next is the intake's call."""
    await _set_up(client)
    first = await _launch(api_app, session, TriggerEvent("m1", VERDICT, ISSUE))
    first.status = AnalysisStatus.FAILED
    await session.flush()

    second = await _launch(api_app, session, TriggerEvent("m2", VERDICT, ISSUE))

    assert second.analysis_id != first.analysis_id
    assert await _count(session) == (2, 2)


async def test_two_notices_about_one_issue_wait_on_one_lock(
    client, api_app, session, users, monkeypatch
) -> None:
    """Emails about one issue queue on the issue, so only one can start a run."""
    await _set_up(client)
    scopes: list[str] = []
    execute = session.execute

    async def spy(statement, params=None, **kwargs):  # noqa: ANN001, ANN202
        """Note each advisory lock's scope, then run the statement."""
        if "pg_advisory_xact_lock" in str(statement) and "plugin-run" in str(params):
            scopes.append(params["scope"])
        return await execute(statement, params, **kwargs)

    monkeypatch.setattr(session, "execute", spy)
    await _launch(api_app, session, TriggerEvent("m1", VERDICT, ISSUE))
    await _launch(api_app, session, TriggerEvent("m2", VERDICT, ISSUE))

    assert set(scopes) == {f"plugin-run:{PLUGIN}:event:{ISSUE}"}


async def test_the_log_keeps_the_latest_run_of_each_issue(
    client, api_app, session, users
) -> None:
    """Each issue reads as its newest run; an event with no issue is not in the log."""
    await _set_up(client)
    ended = datetime(2026, 11, 9, 12, tzinfo=UTC)
    outcome = {"label": "triage/pr", "pr_url": "https://github.com/o/r/pull/20"}
    old = await _launch(
        api_app, session, TriggerEvent("m1", VERDICT, "gcp:Failed jobs")
    )
    old.status = AnalysisStatus.FAILED
    old.ended_at = ended
    finished = await _launch(api_app, session, TriggerEvent("m2", VERDICT, ISSUE))
    finished.status = AnalysisStatus.FAILED
    finished.ended_at = ended
    await session.execute(
        sa.update(AnalysisEvent)
        .where(AnalysisEvent.analysis_id == finished.analysis_id)
        .values(outcome=outcome)
    )
    old_row = await session.get(AnalysisEvent, old.analysis_id)
    old_row.created_at = datetime(2026, 11, 1, tzinfo=UTC)
    await session.flush()
    await _launch(api_app, session, TriggerEvent("m3", VERDICT, "gcp:Failed jobs"))
    await _launch(api_app, session, TriggerEvent("m4", VERDICT))

    records = await load_issue_records(session, PLUGIN)

    assert records == {
        ISSUE: IssueRecord(False, ended, outcome, "m2"),
        "gcp:Failed jobs": IssueRecord(True, None, None, "m3"),
    }


@pytest.mark.parametrize("launch", ["off"])
async def test_an_off_launch_setting_starts_no_run(
    client, api_app, session, users, launch
) -> None:
    """With launching off the event is refused and nothing is stored."""
    await _set_up(client, launch)

    with pytest.raises(PluginRunRefused) as refused:
        await _launch(api_app, session, TriggerEvent("m1", VERDICT))

    assert refused.value.code == "off"
    assert await _count(session) == (0, 0)


async def test_an_event_before_the_settings_are_saved_starts_no_run(
    api_app, session, users
) -> None:
    """A plugin nobody has set up has no admin to launch as."""
    with pytest.raises(PluginRunRefused) as refused:
        await _launch(api_app, session, TriggerEvent("m1", VERDICT))

    assert refused.value.code == "not_set_up"
    assert await _count(session) == (0, 0)


async def test_a_suspended_settings_admin_starts_no_run(
    client, api_app, session, users
) -> None:
    """The launcher must still resolve as an active account."""
    await _set_up(client)
    (await session.get(User, ADMIN)).is_active = False
    await session.flush()

    with pytest.raises(PluginRunRefused) as refused:
        await _launch(api_app, session, TriggerEvent("m1", VERDICT))

    assert refused.value.code == "launcher_unusable"
    assert await _count(session) == (0, 0)


async def test_a_revoked_key_starts_no_run(client, api_app, session, users) -> None:
    """The plugin's credential must still be usable."""
    credential_id = await _set_up(client)
    (await session.get(UserCredential, credential_id)).revoked_at = datetime.now(UTC)
    await session.flush()

    with pytest.raises(PluginRunRefused) as refused:
        await _launch(api_app, session, TriggerEvent("m1", VERDICT))

    assert refused.value.code == "credential_unusable"
    assert await _count(session) == (0, 0)


async def test_staging_records_the_verdict_as_the_runs_input(
    client, api_app, session, users
) -> None:
    """The run reads the intake's verdict from `event.json`, as it was stored."""
    await _set_up(client)
    run = await _launch(api_app, session, TriggerEvent("m1", VERDICT))
    services = api_app.state.services

    target = await staging_target(session, run)
    entries = await record_inputs(
        session,
        SimpleNamespace(services=services),  # type: ignore[arg-type]
        target.principal,
        target.spec,
        plugin(PLUGIN, plugins_root() or Path()),
    )

    assert (target.spec.kind, target.spec.event_key) == (AnalysisTarget.EVENT, "m1")
    assert [entry.path for entry in entries] == [EVENT_FILE]
    assert json.loads(await services.storage.get_bytes(entries[0].digest)) == VERDICT


async def test_trigger_state_is_kept_per_plugin_and_overwritten(session) -> None:
    """A stored value is kept per plugin, and a rewrite replaces it."""
    await store_trigger_state(session, PLUGIN, {"cursor": "10"})
    await store_trigger_state(session, "other", {"cursor": "99"})
    first = (await load_trigger_state(session, PLUGIN))["cursor"]
    await store_trigger_state(session, PLUGIN, {"cursor": "11", "second": "x"})

    state: dict[str, Any] = await load_trigger_state(session, PLUGIN)

    assert first.value == "10"
    assert {key: entry.value for key, entry in state.items()} == {
        "cursor": "11",
        "second": "x",
    }
