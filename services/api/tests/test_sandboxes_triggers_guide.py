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


def test_sandbox_guide_explains_connect_and_reported_ports():
    """Readers can connect from their computer and forward a reported port."""
    setup = _text(_block("sandboxes", "sandboxes-ssh-setup-p"))
    connect = _text(_block("sandboxes", "sandboxes-ssh-connect-p"))
    ports = _text(_block("sandboxes", "sandboxes-ports"))
    assert "install" in setup and "sign in" in setup
    assert (
        setup.index("install")
        < setup.index("sign in")
        < setup.index("se sandbox setup ssh")
    )
    for phrase in ("Settings", "API keys", "SSH apps", "se sandbox ssh NAME"):
        assert phrase in setup
    for phrase in ("Connect", "ssh://SANDBOX_ID.sandbox", "new address", "same name"):
        assert phrase in connect
    assert ports.index("reported") < ports.index("Port in the sandbox")
    assert (
        "For another port, enter a number from 1 to 65535 except 7070 and 7071" in ports
    )
    for phrase in (
        "name",
        "forwarding command",
        "local address",
        "7070",
        "7071",
        "1024",
    ):
        assert phrase in ports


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
        {"key": "sandboxes-guide", "block_id": "sandboxes-setup-guide"},
        {"key": "sandboxes-list", "block_id": "sandboxes-list-head"},
        {"key": "sandboxes-launch-setup", "block_id": "sandboxes-launch-setup"},
        {"key": "sandboxes-launch-repo", "block_id": "sandboxes-launch-repo"},
        {"key": "sandboxes-launch-prompt", "block_id": "sandboxes-launch-prompt"},
        {"key": "sandboxes-launch-size", "block_id": "sandboxes-launch-size"},
        {"key": "sandboxes-launch-mcp", "block_id": "sandboxes-launch-mcp"},
        {"key": "sandboxes-launch-secrets", "block_id": "sandboxes-launch-secrets"},
        {"key": "sandboxes-launch-network", "block_id": "sandboxes-launch-network"},
        {"key": "sandboxes-launch-expiry", "block_id": "sandboxes-launch-expiry"},
        {"key": "sandboxes-launch-end", "block_id": "sandboxes-launch-at-end"},
        {"key": "sandboxes-launch-name", "block_id": "sandboxes-launch-name"},
        {
            "key": "sandboxes-launch-privileged",
            "block_id": "sandboxes-launch-privileged",
        },
        {"key": "sandboxes-detail-status", "block_id": "sandboxes-detail-head"},
        {"key": "sandboxes-detail-files", "block_id": "sandboxes-detail-files"},
        {"key": "sandboxes-detail-connect", "block_id": "sandboxes-ssh"},
        {"key": "sandboxes-detail-info", "block_id": "sandboxes-detail-info"},
        {"key": "sandboxes-detail-network", "block_id": "sandboxes-network-detail"},
        {"key": "sandboxes-detail-terminal", "block_id": "sandboxes-terminal"},
        {"key": "sandboxes-detail-ports", "block_id": "sandboxes-ports"},
        {"key": "sandboxes-detail-mcp", "block_id": "sandboxes-detail-mcp"},
        {"key": "sandboxes-detail-calls", "block_id": "sandboxes-detail-calls"},
        {"key": "sandboxes-mcp-address", "block_id": "sandboxes-mcp-address"},
        {"key": "sandboxes-mcp-add", "block_id": "sandboxes-mcp-add"},
        {"key": "sandboxes-mcp-servers", "block_id": "sandboxes-mcp-servers"},
        {"key": "sandboxes-mcp-tools", "block_id": "sandboxes-mcp-tools"},
        {"key": "sandboxes-mcp-outside", "block_id": "sandboxes-mcp-outside"},
        {"key": "sandboxes-triggers-cards", "block_id": "sandboxes-trig-command-card"},
        {"key": "sandboxes-triggers-command", "block_id": "sandboxes-trig-command"},
        {"key": "sandboxes-triggers-webhook", "block_id": "sandboxes-trig-webhook"},
        {"key": "sandboxes-triggers-linear", "block_id": "sandboxes-trig-linear-head"},
        {"key": "sandboxes-triggers-github", "block_id": "sandboxes-trig-github"},
        {"key": "sandboxes-triggers-delete", "block_id": "sandboxes-trig-delete"},
        {"key": "sandboxes-triggers-history", "block_id": "sandboxes-trig-history"},
        {"key": "sandboxes-schedules-form", "block_id": "sandboxes-schedules-new-p"},
        {"key": "sandboxes-schedules-run", "block_id": "sandboxes-schedules-run-p"},
        {"key": "sandboxes-setups-upload", "block_id": "sandboxes-setups-upload"},
        {"key": "sandboxes-setups-image", "block_id": "sandboxes-setups-image"},
        {"key": "sandboxes-setups-build", "block_id": "sandboxes-setups-build"},
        {"key": "sandboxes-setups-pull", "block_id": "sandboxes-setups-pull"},
        {"key": "sandboxes-setups-edit", "block_id": "sandboxes-setups-edit"},
        {"key": "sandboxes-setups-revisions", "block_id": "sandboxes-setups-revisions"},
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
        "Sandbox command lane-start {name}",
        "Starting command Review",
        "Saved prompt the changes",
        "Review the changes",
        "Check 42",
        "Review the changes Check 42",
        "SE_PROMPT",
        "text prepended once to the first message",
        "Clear",
        "Extra text for this run",
    ):
        assert phrase in example, phrase
    after = _inline(
        _block("sandboxes", "sandboxes-trig-command-example-after")["content"]
    )
    for phrase in (
        "Open",
        "Connect",
        "se sandbox setup ssh",
        "se sandbox ssh review",
        "review.sandbox",
        "SSH and terminals",
        "copy the command shown in Connect",
        "actual name or ID",
        "if its name is still review",
        "review-2",
    ):
        assert phrase in after, phrase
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
    assert braces.startswith("In Sandbox command, write bare")
    assert "braces typed in Saved prompt stay literal" in braces

    message = _inline(_block("sandboxes", "sandboxes-trig-command-message")["content"])
    for phrase in (
        "Saved prompt",
        "After the sent edit is acknowledged",
        "instead of the previous press",
        "initially empty",
        "Extra text for this run",
        "one space",
        "stay literal",
        "Clear",
    ):
        assert phrase in message, phrase
    assert "last press" not in message
    authority = _inline(
        _block("sandboxes", "sandboxes-trig-command-authority")["content"]
    )
    assert (
        "Play is disabled while the trigger is Off, and withheld while its press "
        "or its sandbox is busy." in authority
    )
    card = _inline(_block("sandboxes", "sandboxes-trig-command-card")["content"])
    assert "Retry" in card and "same press ID and payload" in card and "409" in card
    assert "stays through Retry and until the press is acknowledged" in card
    assert "only the edit that was sent is cleared" in card
    prompt_block = _inline(_block("sandboxes", "sandboxes-trig-prompt")["content"])
    assert "literal Saved prompt" in prompt_block
    command_field = _inline(
        _block("sandboxes", "sandboxes-trig-command-cmd")["content"]
    )
    assert "that setup's own start command" in command_field
    assert "settings go in front of it as environment variables" in command_field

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
        "Saved prompt",
        "Extra text for this run",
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
        "sandboxes-trig-command-example-after",
    }
    for block_id in new_ids:
        assert "—" not in _text(_block("sandboxes", block_id)), block_id
