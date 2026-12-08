"""A plugin's `[trigger]`: the manifest table and the intake the worker imports."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from test_run_plugins import _write_plugin

from ge_core.plugin_trigger import (
    RENEW_AT_KEY,
    RenewResult,
    SlackPress,
    StateEntry,
    TriggerBatch,
    TriggerContext,
    TriggerMessage,
    load_intake,
    load_refused,
    load_renew,
    load_slack_action,
    load_sources,
    subscription_path,
)
from ge_core.run_plugins import PluginManifestError, load_plugins, plugin

TRIGGER = '[trigger]\nsubscription = "alert-mail"\nintake = "src/intake:ingest"\n'
INTAKE = (
    "from .rules import KEY\n\n\n"
    "def ingest(context, messages):\n"
    '    """Name the plugin and message count under one stored key."""\n'
    "    from ge_core.plugin_trigger import TriggerBatch\n\n"
    "    return TriggerBatch(state={KEY: f'{context.plugin}:{len(messages)}'})\n"
)


def _triggered(
    root: Path,
    name: str = "alerts",
    *,
    trigger: str = TRIGGER,
    targets: str = '["jobs", "event"]',
    package: bool = True,
) -> Path:
    """A plugin reading events, with trigger table *trigger* and an intake package."""
    folder = _write_plugin(root, name, trigger, targets)
    manifest = folder / "plugin.toml"
    manifest.write_text(
        manifest.read_text().replace(
            'jobs = "-j {id}"\n', 'jobs = "-j {id}"\nevent = "-e {id}"\n'
        )
    )
    if package:
        (folder / "src" / "intake").mkdir()
        (folder / "src" / "intake" / "__init__.py").write_text(INTAKE)
        (folder / "src" / "intake" / "rules.py").write_text('KEY = "cursor"\n')
    return folder


def test_a_trigger_names_a_subscription_and_an_intake_package(tmp_path: Path) -> None:
    """The manifest carries both, and the plugin reads `event` targets."""
    _triggered(tmp_path)

    found = plugin("alerts", tmp_path)

    spec = found.manifest.trigger
    assert spec is not None
    assert (spec.subscription, spec.package, spec.function) == (
        "alert-mail",
        "src/intake",
        "ingest",
    )
    assert "event" in found.targets
    assert found.instruction("event", ["abc"], model="m", skill_dir="/s", out="/o")


def test_a_plugin_with_no_trigger_has_none(tmp_path: Path) -> None:
    """A plugin that declares no trigger is unchanged."""
    _write_plugin(tmp_path, "plain")

    assert plugin("plain", tmp_path).manifest.trigger is None


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"targets": '["jobs"]'}, "reads events"),
        ({"trigger": '[trigger]\nsubscription = "alert-mail"\n'}, "intake"),
        (
            {"trigger": TRIGGER + 'extra = "x"\n'},
            "Extra inputs are not permitted",
        ),
        ({"package": False}, "is not a package"),
        (
            {"trigger": '[trigger]\nsubscription = "a-b"\nintake = "a/../../x:i"\n'},
            "outside the plugin folder",
        ),
    ],
)
def test_a_trigger_the_loader_cannot_use_is_refused(
    tmp_path: Path, kwargs: dict[str, object], message: str
) -> None:
    """A trigger with no event target, a missing key, a typo, no package or a path out
    of the folder fails at load, naming the plugin."""
    _triggered(tmp_path, **kwargs)  # type: ignore[arg-type]

    with pytest.raises(PluginManifestError, match=message) as refused:
        load_plugins(tmp_path)
    assert "alerts" in str(refused.value)


def test_a_conversational_plugin_cannot_declare_a_trigger(tmp_path: Path) -> None:
    """A trigger starts one-shot runs, so a chat plugin refuses one."""
    from test_run_plugins import _write_chat_plugin

    _write_chat_plugin(tmp_path, "chat", TRIGGER + 'targets = ["event"]\n')

    with pytest.raises(PluginManifestError):
        load_plugins(tmp_path)


def test_the_intake_loads_from_the_plugin_folder_with_its_own_imports(
    tmp_path: Path,
) -> None:
    """The worker calls the function the manifest names, and the package's relative
    imports resolve."""
    _triggered(tmp_path)
    intake = load_intake(plugin("alerts", tmp_path))
    now = StateEntry("1", datetime.now(UTC))

    batch = intake(
        TriggerContext("alerts", "p", {"k": now}, lambda: "t"),
        [TriggerMessage({}, b"")],
    )

    assert isinstance(batch, TriggerBatch)
    assert batch.state == {"cursor": "alerts:1"}


def test_two_plugins_with_one_name_in_different_roots_keep_their_own_intake(
    tmp_path: Path,
) -> None:
    """The module name carries the folder, so a second root keeps its own intake."""
    first, second = tmp_path / "a", tmp_path / "b"
    first.mkdir()
    second.mkdir()
    _triggered(first)
    _triggered(second)
    (second / "alerts" / "src" / "intake" / "rules.py").write_text('KEY = "other"\n')

    one = load_intake(plugin("alerts", first))
    two = load_intake(plugin("alerts", second))
    context = TriggerContext("alerts", "p", {}, lambda: "t")

    assert one(context, []).state == {"cursor": "alerts:0"}
    assert two(context, []).state == {"other": "alerts:0"}


def test_a_missing_intake_function_is_named(tmp_path: Path) -> None:
    """A manifest naming a function the package lacks fails with the plugin's name."""
    _triggered(
        tmp_path,
        trigger='[trigger]\nsubscription = "alert-mail"\nintake = "src/intake:nope"\n',
    )

    with pytest.raises(PluginManifestError, match="alerts: src/intake has no function"):
        load_intake(plugin("alerts", tmp_path))


def test_a_deployment_pulls_its_own_subscription() -> None:
    """The manifest names the base, and the deployment completes the subscription."""
    assert (
        subscription_path("proj-1", "alert-mail", "prod")
        == "projects/proj-1/subscriptions/alert-mail-prod"
    )


def test_a_trigger_may_name_a_renew_function_its_lease_keepalive(
    tmp_path: Path,
) -> None:
    """A source whose watch expires names `renew`, returning `RenewResult`."""
    folder = _triggered(
        tmp_path,
        trigger=TRIGGER.replace('ingest"\n', 'ingest"\nrenew = "src/intake:renew"\n'),
    )
    intake = folder / "src" / "intake" / "__init__.py"
    intake.write_text(
        intake.read_text()
        + "\n\ndef renew(context):\n"
        + '    """Return state naming the plugin under `renew-at`."""\n'
        + "    from ge_core.plugin_trigger import RENEW_AT_KEY, RenewResult\n\n"
        + "    return RenewResult(state={RENEW_AT_KEY: context.plugin})\n"
    )
    found = plugin("alerts", tmp_path)
    renew = load_renew(found)

    assert renew is not None
    assert renew(TriggerContext("alerts", "p", {}, lambda: "t")) == RenewResult(
        state={RENEW_AT_KEY: "alerts"}
    )


def test_a_trigger_with_no_renew_has_none(tmp_path: Path) -> None:
    """A push source that never expires names no renew, and the worker skips it."""
    _triggered(tmp_path)

    assert load_renew(plugin("alerts", tmp_path)) is None


def test_a_trigger_with_no_refused_hook_has_none(tmp_path: Path) -> None:
    """A trigger naming no `refused` hook loads as None, so the worker builds its
    consumer and tells no one of a refused launch."""
    _triggered(tmp_path)

    assert load_refused(plugin("alerts", tmp_path)) is None


SLACK = '\n[slack]\nallowed_users = ["U0ABCDE12"]\naction = "src/intake:on_slack"\n'


def test_a_slack_table_names_who_may_press_and_the_function_that_answers(
    tmp_path: Path,
) -> None:
    """The API loads the answering function the way the worker loads the intake."""
    folder = _triggered(tmp_path, trigger=TRIGGER + SLACK)
    intake = folder / "src" / "intake" / "__init__.py"
    intake.write_text(
        intake.read_text()
        + "\n\ndef on_slack(context, press):\n"
        + '    """Answer with the button pressed."""\n'
        + "    from ge_core.plugin_trigger import SlackAnswer\n\n"
        + "    return SlackAnswer(reply=press.action)\n"
    )
    found = plugin("alerts", tmp_path)
    action = load_slack_action(found)
    press = SlackPress("close", "U0ABCDE12", "a-1", "m-1", {}, None, None)

    assert found.manifest.slack is not None
    assert found.manifest.slack.allowed_users == ("U0ABCDE12",)
    assert action is not None
    assert (
        action(TriggerContext("alerts", "p", {}, lambda: "t"), press).reply == "close"
    )


@pytest.mark.parametrize(
    ("table", "why"),
    [
        (
            TRIGGER + SLACK.replace("U0ABCDE12", "dave@example.com"),
            "not a Slack user id",
        ),
        (SLACK, "need a trigger"),
    ],
)
def test_a_slack_table_the_api_cannot_use_is_refused(
    tmp_path: Path, table: str, why: str
) -> None:
    """A name or address is not an id Slack sends; a button acts on a triggered run."""
    _triggered(tmp_path, trigger=table)

    with pytest.raises(PluginManifestError, match=why):
        plugin("alerts", tmp_path)


SOURCES = (
    '\n[sources]\ntitle = "Mail sources"\nkey = "address"\n'
    'read = "src/intake:read_sources"\nsave = "src/intake:save_sources"\n'
    '\n[[sources.fields]]\nname = "address"\nlabel = "Sender address"\n'
    "required = true\n"
    '\n[[sources.fields]]\nname = "ignored"\nlabel = "Ignore"\nkind = "list"\n'
)


def test_a_sources_table_names_its_fields_and_the_functions_that_read_and_save(
    tmp_path: Path,
) -> None:
    """The API loads both functions; a plugin naming no `suggest` gets None for it."""
    folder = _triggered(tmp_path, trigger=TRIGGER + SOURCES)
    intake = folder / "src" / "intake" / "__init__.py"
    intake.write_text(
        intake.read_text()
        + "\n\ndef read_sources(context):\n"
        + '    """No sources."""\n'
        + "    from ge_core.plugin_trigger import SourcesView\n\n"
        + "    return SourcesView(())\n"
        + "\n\ndef save_sources(context, rows):\n"
        + '    """Store nothing."""\n'
        + "    from ge_core.plugin_trigger import SourcesSaved, SourcesView\n\n"
        + "    return SourcesSaved({}, SourcesView(()))\n"
    )
    found = plugin("alerts", tmp_path)
    functions = load_sources(found)

    assert found.manifest.sources is not None
    assert [f.kind for f in found.manifest.sources.fields] == ["text", "list"]
    assert functions is not None and functions.suggest is None
    context = TriggerContext("alerts", "p", {}, lambda: "t")
    assert functions.read(context).rows == ()


@pytest.mark.parametrize(
    ("table", "why"),
    [
        (SOURCES, "need a trigger"),
        (
            TRIGGER + SOURCES.replace('key = "address"', 'key = "ignored"'),
            "required text fields",
        ),
        (TRIGGER + SOURCES.replace("required = true\n", ""), "required text fields"),
        (
            TRIGGER + SOURCES.replace('name = "ignored"', 'name = "address"'),
            "names repeat",
        ),
    ],
)
def test_a_sources_table_the_settings_form_cannot_use_is_refused(
    tmp_path: Path, table: str, why: str
) -> None:
    """Sources feed a trigger, and a row is named by a field the form always fills."""
    _triggered(tmp_path, trigger=table)

    with pytest.raises(PluginManifestError, match=why):
        plugin("alerts", tmp_path)
