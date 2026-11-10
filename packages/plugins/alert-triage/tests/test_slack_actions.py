"""The buttons the closing step posts and the functions the manifest names, checked
against the intake that answers them."""

import tomllib
from types import SimpleNamespace

from at_support import PLUGIN
from step_world import step_module

actions = step_module("intake.slack_actions")
intake = step_module("intake")
slack = step_module("step.slack")


def test_the_buttons_carry_the_action_ids_the_press_handler_answers() -> None:
    """A button whose id the handler does not know would answer "Nothing is done"."""
    ctx = SimpleNamespace(plugin="alert-triage", analysis_id="a-1")
    [_, row] = slack.buttons(ctx, "Needs you")
    assert [button["action_id"] for button in row["elements"]] == [actions.RUN_AGAIN, actions.CLOSE]


def test_the_intake_package_has_every_function_the_manifest_names() -> None:
    """The worker and the API load these by name, so a missing one fails only at runtime."""
    manifest = tomllib.loads((PLUGIN / "plugin.toml").read_text())
    named = [
        entry.split(":", 1)[1]
        for table in (manifest["trigger"], manifest["slack"], manifest["sign_in"])
        for entry in table.values()
        if isinstance(entry, str) and entry.startswith("src/intake:")
    ]
    assert sorted(named) == sorted(intake.__all__)
    assert all(callable(getattr(intake, name)) for name in named)
