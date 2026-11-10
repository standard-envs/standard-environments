"""Slack, over the two responses its API recorded: one message per run, posted and then updated."""

from __future__ import annotations

import json

import httpx
import pytest
from at_support import DATA
from step_world import step_module

slack = step_module("step.slack")
POSTED = json.loads((DATA / "slack/post-message.json").read_text())
UPDATED = json.loads((DATA / "slack/update.json").read_text())


def client(handler) -> object:
    """A Slack client with a test token and channel, answering through `handler`."""
    return slack.Slack("xoxb-test", "C0CFMNLB1PF", transport=httpx.MockTransport(handler))


def test_posting_a_message_gives_the_timestamp_that_names_it():
    """Posting a message gives the timestamp that names it."""
    seen = []

    def handler(request):
        """Record the request and answer with the recorded post response."""
        seen.append(request)
        return httpx.Response(200, json=POSTED)

    assert client(handler).post("looking") == POSTED["ts"]
    assert seen[0].url.path == "/api/chat.postMessage" or seen[0].url.path == "/chat.postMessage"
    assert json.loads(seen[0].content) == {"channel": "C0CFMNLB1PF", "text": "looking"}
    assert seen[0].headers["authorization"] == "Bearer xoxb-test"


def test_updating_names_the_message_by_its_timestamp():
    """Updating names the message by its timestamp."""
    seen = []

    def handler(request):
        """Record the request body and answer with the recorded update response."""
        seen.append(json.loads(request.content))
        return httpx.Response(200, json=UPDATED)

    assert client(handler).update(POSTED["ts"], "done") is True
    assert seen == [{"channel": "C0CFMNLB1PF", "ts": POSTED["ts"], "text": "done"}]


def test_an_answer_that_is_not_ok_is_no_message():
    """An answer that is not ok is no message."""
    refused = {**POSTED, "ok": False}
    assert client(lambda request: httpx.Response(200, json=refused)).post("x") is None


def test_a_refusal_is_logged_with_slacks_reason(caplog):
    """A refusal is logged with slacks reason."""
    refused = {"ok": False, "error": "not_in_channel"}
    assert client(lambda request: httpx.Response(200, json=refused)).post("x") is None
    assert "not_in_channel" in caplog.text


def test_a_refusal_that_echoes_a_token_is_logged_masked(caplog):
    """Slack's error text goes through the plugin's scrubber before it is logged."""
    echoed = "invalid_auth for xoxb-" + "1234567890abcdef" * 2
    refused = {"ok": False, "error": echoed}
    assert client(lambda request: httpx.Response(200, json=refused)).post("x") is None
    assert "invalid_auth" in caplog.text
    assert "xoxb-1234567890" not in caplog.text


def test_an_http_error_is_no_message():
    """An http error is no message."""
    assert client(lambda request: httpx.Response(500, json={})).post("x") is None


def test_markup_in_alert_text_cannot_mention_or_link():
    """Markup in alert text cannot mention or link."""
    assert slack.escape("<!channel> <https://x|y> & z") == "&lt;!channel&gt; &lt;https://x|y&gt; &amp; z"


class Wiring:
    """The bot token and the client the step's two functions would use."""

    def __init__(self, ctx):
        """Start with nothing posted or updated, and keep the world's context."""
        self.posted: list[str] = []
        self.updated: list[tuple[str, str]] = []
        self.blocks: list[object] = []
        self.ctx = ctx


@pytest.fixture
def wired(tmp_path, monkeypatch):
    """A world whose Slack client is a fake recording its posts and updates."""
    from step_world import make_world

    world = make_world(tmp_path)
    state = Wiring(world.ctx)

    class Fake:
        """A Slack client that records posts and updates and always succeeds."""

        def post(self, text, blocks=None):
            """Record the text and return the recorded message timestamp."""
            state.posted.append(text)
            state.blocks.append(blocks)
            return POSTED["ts"]

        def update(self, ts, text, blocks=None):
            """Record the timestamp and text, and report success."""
            state.updated.append((ts, text))
            state.blocks.append(blocks)
            return True

    monkeypatch.setattr(slack, "_slack", lambda ctx, settings: Fake())
    return state


def test_the_opening_message_is_kept_for_the_closing_update(wired):
    """The opening message is kept for the closing update."""
    settings = step_module("step.settings").load_settings()
    slack.announce(wired.ctx, settings, "looking")
    slack.conclude(wired.ctx, settings, "done")
    assert wired.posted == ["looking"]
    assert wired.updated == [(POSTED["ts"], "done")]


def test_a_run_whose_opening_message_never_posted_posts_its_ending_fresh(wired):
    """A run whose opening message never posted posts its ending fresh."""
    settings = step_module("step.settings").load_settings()
    slack.conclude(wired.ctx, settings, "done")
    assert wired.posted == ["done"] and wired.updated == []


def test_a_slack_failure_is_logged_masked_and_never_raised(wired, monkeypatch, caplog):
    """A slack failure is logged masked and never raised."""
    settings = step_module("step.settings").load_settings()

    def down(ctx, settings):
        """Fail as if Slack were unreachable, with a token-shaped string in the message."""
        raise httpx.ConnectError("could not reach slack with xoxb-" + "1234567890abcdef" * 2)

    monkeypatch.setattr(slack, "_slack", down)
    slack.announce(wired.ctx, settings, "looking")
    slack.conclude(wired.ctx, settings, "done")
    assert "slack post failed" in caplog.text and "slack update failed" in caplog.text
    assert "xoxb-1234567890" not in caplog.text


def test_a_needs_you_ending_carries_the_two_buttons_naming_this_run(wired):
    """The API reads the plugin and run from each button's value; other endings get none."""
    settings = step_module("step.settings").load_settings()
    slack.announce(wired.ctx, settings, "looking")
    slack.conclude(wired.ctx, settings, "Needs you: the push failed", ask=True)
    slack.conclude(wired.ctx, settings, "No change: nothing warranted")

    asked, plain = wired.blocks[1], wired.blocks[2]
    assert plain is None
    section, actions = asked
    assert section["text"]["text"] == "Needs you: the push failed"
    assert [b["action_id"] for b in actions["elements"]] == ["run_again", "close"]
    values = {json.loads(b["value"])["analysis_id"] for b in actions["elements"]}
    assert values == {str(wired.ctx.analysis_id)}
    assert json.loads(actions["elements"][0]["value"])["plugin"] == wired.ctx.plugin


def test_a_needs_you_message_past_slacks_section_limit_still_carries_its_buttons():
    """Slack refuses a section over 3,000 characters, which would lose the ending and the buttons."""
    from types import SimpleNamespace

    ctx = SimpleNamespace(plugin="alert-triage", analysis_id="a-1")
    [section, actions] = slack.buttons(ctx, "x" * 5000)
    assert len(section["text"]["text"]) <= 3000
    assert section["text"]["text"].endswith("…")
    assert actions["type"] == "actions"
