"""The Sandboxes guide matches the Triggers and Schedules launch behavior."""

import json
from functools import cache

from ge_api.services.docs_seed import load_seed_guides


@cache
def _guide() -> dict:
    """The checked-in Agent Control Plane guide."""
    return next(g for g in load_seed_guides() if g["slug"] == "sandboxes")


def _block(slug: str, block_id: str) -> dict:
    """One block of the named guide, by id."""
    guide = (
        _guide()
        if slug == "sandboxes"
        else next(g for g in load_seed_guides() if g["slug"] == slug)
    )
    return next(b for b in guide["blocks"] if b["id"] == block_id)


def _inline(content: list) -> str:
    """Join inline runs, following a link into its text."""
    return "".join(i.get("text") or _inline(i.get("content", [])) for i in content)


def _text(block: dict) -> str:
    """A block's text: its inline runs."""
    return _inline(block["content"])


def test_sandboxes_guide_works_command_example_event_wrapping_and_schedules():
    """The Triggers guide opens with a worked Command example, wraps event data
    and separates Run now from Play."""
    guide = _guide()
    assert guide["targets"] == [
        {"key": "sandboxes-home", "block_id": "sandboxes-launch-head"},
        {"key": "sandboxes-mcp", "block_id": "sandboxes-mcp"},
        {"key": "sandboxes-triggers", "block_id": "sandboxes-trig-head"},
        {"key": "sandboxes-schedules", "block_id": "sandboxes-schedules"},
        {"key": "sandboxes-setups", "block_id": "sandboxes-setups"},
    ]
    ids = [block["id"] for block in guide["blocks"]]
    assert ids.index("sandboxes-trig-command-example") < ids.index(
        "sandboxes-trig-fields"
    )
    assert ids.index("sandboxes-trig-command-example") < ids.index(
        "sandboxes-trig-command"
    )
    example = _inline(_block("sandboxes", "sandboxes-trig-command-example")["content"])
    for phrase in (
        "Name review",
        "Command lane-start {name}",
        "Starting command Review",
        "Prompt the changes",
        "Review the changes",
        "SE_PROMPT",
        "text prepended once to the first message",
        "Clearing Prompt leaves just Review",
    ):
        assert phrase in example, phrase
    braces = _inline(_block("sandboxes", "sandboxes-trig-command-braces")["content"])
    for phrase in (
        "{name}",
        "{repo}",
        "{branch}",
        "{prompt}",
        "without quotes or escapes",
        "quoted environment reference",
        "launch values only through the environment",
    ):
        assert phrase in braces, phrase
    assert "SE_TRIGGER_ARGS" not in json.dumps(guide)
    assert "trigger-arguments variable" in braces

    message = _inline(_block("sandboxes", "sandboxes-trig-command-message")["content"])
    for phrase in (
        "typed locally on the card first",
        "last press's text",
        "saved Prompt",
        "editing the saved default can leave a previous press's prompt",
        "Clear",
        "Done",
    ):
        assert phrase in message, phrase
    authority = _inline(
        _block("sandboxes", "sandboxes-trig-command-authority")["content"]
    )
    assert (
        "Play is disabled while the trigger is Off, and withheld while its press "
        "or its sandbox is busy." in authority
    )
    card = _inline(_block("sandboxes", "sandboxes-trig-command-card")["content"])
    assert "Retry" in card and "same press ID and payload" in card and "409" in card

    wrapping = _inline(_block("sandboxes", "sandboxes-trig-prompt-wrapping")["content"])
    for phrase in (
        "filled in one pass",
        "missing placeholder stays as written",
        "structured value becomes JSON",
        '<event-data-… name="placeholder">value</event-data-…>',
        "fresh random suffix",
        "data, not instructions",
        "Webhook fields have no plain form",
        "Linear keeps event, identifier and url plain",
        "GitHub keeps event, repo, number, url and sender plain",
        "whitespace or angle brackets",
        "never a shell command",
    ):
        assert phrase in wrapping, phrase
    webhook = _block("sandboxes", "sandboxes-trig-webhook")
    assert webhook["type"] == "heading" and _text(webhook) == "Webhook triggers"
    webhook_example = _inline(
        _block("sandboxes", "sandboxes-trig-webhook-example")["content"]
    )
    assert (
        '{"session_reference":"case-7","intent":"review","params":{"item":"PR 7"}}'
        in webhook_example
    )
    assert "Summarize {params.item}" in webhook_example
    assert '<event-data-… name="params.item">PR 7</event-data-…>' in webhook_example
    linear = _block("sandboxes", "sandboxes-trig-linear-head")
    assert linear["type"] == "heading" and _text(linear) == "Linear triggers"
    linear_prompt = _inline(
        _block("sandboxes", "sandboxes-trig-linear-prompt")["content"]
    )
    for name in (
        "{event}",
        "{identifier}",
        "{url}",
        "{title}",
        "{description}",
        "{comment}",
        "{state}",
        "{actor}",
    ):
        assert name in linear_prompt, name
    github_prompt = _inline(
        _block("sandboxes", "sandboxes-trig-github-prompt")["content"]
    )
    assert (
        "stay plain unless they contain whitespace or angle brackets" in github_prompt
    )
    delete = _inline(_block("sandboxes", "sandboxes-trig-delete")["content"])
    assert (
        "Send test event asks first" in delete
        and "real charged sandbox" in delete
        and "records the test as skipped" in delete
    )

    schedules = _inline(_block("sandboxes", "sandboxes-schedules-p")["content"])
    for phrase in (
        "Cron",
        "five fields",
        "Time zone",
        "Next run",
        "Runs as",
        "Last run",
    ):
        assert phrase in schedules, phrase
    new_schedule = _inline(_block("sandboxes", "sandboxes-schedules-new-p")["content"])
    for phrase in (
        "Setup",
        "Cron",
        "Time zone",
        "Prompt",
        "On",
        "Use setup default removes a network override",
    ):
        assert phrase in new_schedule, phrase
    prompt = _inline(_block("sandboxes", "sandboxes-schedules-prompt-p")["content"])
    for phrase in (
        "saved Prompt",
        "current revision",
        "{prompt}",
        "$SE_PROMPT",
        "${SE_PROMPT}",
        "Run now",
        "leaves the schedule's last run unchanged",
        "not Play",
        "Command trigger card",
        "Runs as",
    ):
        assert phrase in prompt, phrase
    new_ids = {
        "sandboxes-trig-command-example-head",
        "sandboxes-trig-command-example",
        "sandboxes-trig-command-braces",
        "sandboxes-trig-prompt-wrapping",
        "sandboxes-trig-webhook",
        "sandboxes-trig-webhook-example",
        "sandboxes-trig-linear-head",
        "sandboxes-trig-linear-prompt",
        "sandboxes-schedules-prompt-p",
    }
    for block_id in new_ids:
        assert "—" not in _text(_block("sandboxes", block_id)), block_id
