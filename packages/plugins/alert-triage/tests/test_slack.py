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
    return slack.Slack("xoxb-test", "C0CFMNLB1PF", transport=httpx.MockTransport(handler))


def test_posting_a_message_gives_the_timestamp_that_names_it():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json=POSTED)

    assert client(handler).post("looking") == POSTED["ts"]
    assert seen[0].url.path == "/api/chat.postMessage" or seen[0].url.path == "/chat.postMessage"
    assert json.loads(seen[0].content) == {"channel": "C0CFMNLB1PF", "text": "looking"}
    assert seen[0].headers["authorization"] == "Bearer xoxb-test"


def test_updating_names_the_message_by_its_timestamp():
    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, json=UPDATED)

    assert client(handler).update(POSTED["ts"], "done") is True
    assert seen == [{"channel": "C0CFMNLB1PF", "ts": POSTED["ts"], "text": "done"}]


def test_an_answer_that_is_not_ok_is_no_message():
    refused = {**POSTED, "ok": False}
    assert client(lambda request: httpx.Response(200, json=refused)).post("x") is None


def test_a_refusal_is_logged_with_slacks_reason(caplog):
    refused = {"ok": False, "error": "not_in_channel"}
    assert client(lambda request: httpx.Response(200, json=refused)).post("x") is None
    assert "not_in_channel" in caplog.text


def test_an_http_error_is_no_message():
    assert client(lambda request: httpx.Response(500, json={})).post("x") is None


def test_markup_in_alert_text_cannot_mention_or_link():
    assert slack.escape("<!channel> <https://x|y> & z") == "&lt;!channel&gt; &lt;https://x|y&gt; &amp; z"


class Wiring:
    """The bot token and the client the step's two functions would use."""

    def __init__(self, ctx):
        self.posted: list[str] = []
        self.updated: list[tuple[str, str]] = []
        self.ctx = ctx


@pytest.fixture
def wired(tmp_path, monkeypatch):
    from step_world import make_world

    world = make_world(tmp_path)
    state = Wiring(world.ctx)

    class Fake:
        def post(self, text):
            state.posted.append(text)
            return POSTED["ts"]

        def update(self, ts, text):
            state.updated.append((ts, text))
            return True

    monkeypatch.setattr(slack, "_slack", lambda ctx, settings: Fake())
    return state


def test_the_opening_message_is_kept_for_the_closing_update(wired):
    settings = step_module("step.settings").load_settings()
    slack.announce(wired.ctx, settings, "looking")
    slack.conclude(wired.ctx, settings, "done")
    assert wired.posted == ["looking"]
    assert wired.updated == [(POSTED["ts"], "done")]


def test_a_run_whose_opening_message_never_posted_posts_its_ending_fresh(wired):
    settings = step_module("step.settings").load_settings()
    slack.conclude(wired.ctx, settings, "done")
    assert wired.posted == ["done"] and wired.updated == []


def test_a_slack_failure_is_logged_masked_and_never_raised(wired, monkeypatch, caplog):
    settings = step_module("step.settings").load_settings()

    def down(ctx, settings):
        raise httpx.ConnectError("could not reach slack with xoxb-" + "1234567890abcdef" * 2)

    monkeypatch.setattr(slack, "_slack", down)
    slack.announce(wired.ctx, settings, "looking")
    slack.conclude(wired.ctx, settings, "done")
    assert "slack post failed" in caplog.text and "slack update failed" in caplog.text
    assert "xoxb-1234567890" not in caplog.text
