"""The buttons the closing step posts, checked against the handler that answers them."""

from types import SimpleNamespace

from step_world import step_module

actions = step_module("intake.slack_actions")
slack = step_module("step.slack")


def test_the_buttons_carry_the_action_ids_the_press_handler_answers() -> None:
    """A button whose id the handler does not know would answer "Nothing is done"."""
    ctx = SimpleNamespace(plugin="alert-triage", analysis_id="a-1")
    [_, row] = slack.buttons(ctx, "Needs you")
    assert [button["action_id"] for button in row["elements"]] == [actions.RUN_AGAIN, actions.CLOSE]

