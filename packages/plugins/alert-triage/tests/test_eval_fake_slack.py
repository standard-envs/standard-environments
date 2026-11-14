"""The eval's fake Slack, driven by the plugin's own client and step code, unchanged."""

from __future__ import annotations

import json
import sys

import httpx
import pytest
from at_support import DATA, PLUGIN
from step_world import make_world, step_module

sys.path.insert(0, str(PLUGIN / "evals" / "generator" / "world"))
from exchange import Call, Log  # noqa: E402
from fake_slack import Slack as FakeSlack  # noqa: E402

slack = step_module("step.slack")
CHANNEL = "C0CFMNLB1PF"
TOKEN = "xoxb-eval-" + "0" * 24


class Wired:
    """A fake Slack with its log, and the plugin's client talking to it over httpx."""

    def __init__(self, tmp_path, monkeypatch) -> None:
        """Start the fake and make the step's `_slack` open the real client against it."""
        self.log = Log(tmp_path / "sidecar" / "calls.jsonl", clock=lambda: 1794175346.0)
        self.fake = FakeSlack(self.log, token=TOKEN, channels=[CHANNEL], clock=lambda: 1794175346.0)
        self.ctx = make_world(tmp_path).ctx
        self.settings = step_module("step.settings").load_settings()
        monkeypatch.setattr(slack, "_slack", lambda ctx, settings: self.client())

    def client(self, token: str = TOKEN, channel: str = CHANNEL) -> object:
        """The plugin's Slack client, its requests answered by the fake."""

        def handler(request: httpx.Request) -> httpx.Response:
            """Hand the request to the fake as the sidecar's server will."""
            call = Call(request.method, request.url.host, request.url.path, dict(request.headers), request.content)
            answer = self.fake.answer(call)
            return httpx.Response(answer.status, json=answer.body)

        return slack.Slack(token, channel, transport=httpx.MockTransport(handler))

    def messages(self) -> list[dict]:
        """What the channel holds now."""
        return self.fake.state()["channels"][CHANNEL]

    def logged(self) -> list[dict]:
        """Every line of the request log, in order."""
        return [json.loads(line) for line in self.log.path.read_text().splitlines()]


@pytest.fixture
def wired(tmp_path, monkeypatch) -> Wired:
    """One fake Slack per test."""
    return Wired(tmp_path, monkeypatch)


def test_a_run_leaves_one_message_holding_its_ending_and_a_log_holding_its_opening(wired):
    """The update replaces the opening text in the store, so only the log still has it."""
    slack.announce(wired.ctx, wired.settings, "looking at: an alert")
    slack.conclude(wired.ctx, wired.settings, "Pull request ready for your review: #7")

    (message,) = wired.messages()
    assert message["text"] == "Pull request ready for your review: #7" and "blocks" not in message
    assert [line["method"] for line in wired.logged()] == ["chat.postMessage", "chat.update"]
    assert wired.logged()[0]["body"]["text"] == "looking at: an alert"
    assert wired.logged()[1]["body"]["ts"] == message["ts"]


def test_an_update_with_text_and_no_blocks_takes_the_buttons_off(wired):
    """Slack removes a message's blocks when an update sends text without them."""
    slack.announce(wired.ctx, wired.settings, "looking")
    slack.conclude(wired.ctx, wired.settings, "Needs you: the push failed", ask=True)
    assert [block["type"] for block in wired.messages()[0]["blocks"]] == ["section", "actions"]

    slack.conclude(wired.ctx, wired.settings, "No change: nothing warranted")
    (message,) = wired.messages()
    assert message["text"] == "No change: nothing warranted" and "blocks" not in message


def test_an_ending_with_no_opening_message_is_posted_fresh_with_its_buttons(wired):
    """With nothing to update, the needs-you text and both buttons arrive as a new message."""
    slack.conclude(wired.ctx, wired.settings, "Needs you: no sign-in", ask=True)

    (message,) = wired.messages()
    assert [b["action_id"] for b in message["blocks"][1]["elements"]] == ["run_again", "close"]
    assert [line["method"] for line in wired.logged()] == ["chat.postMessage"]


def test_an_update_naming_no_message_is_refused_and_the_plugin_posts_fresh(wired):
    """A timestamp the channel never issued is `message_not_found`, as Slack answers it."""
    (wired.ctx.work / slack.MESSAGE_FILE).write_text(json.dumps({"ts": "1.000001"}))
    slack.conclude(wired.ctx, wired.settings, "done")

    assert [message["text"] for message in wired.messages()] == ["done"]
    assert [line["answer"].get("error") for line in wired.logged()] == ["message_not_found", None]


def test_a_wrong_token_or_channel_stores_nothing_and_the_log_never_holds_the_token(wired):
    """Slack answers 200 with `ok` false; the log says only whether the token was the bot's."""
    assert wired.client(token="xoxb-not-the-bots").post("x") is None
    assert wired.client(channel="C0OTHER").post("x") is None

    assert wired.fake.state()["channels"] == {CHANNEL: []}
    assert [line["answer"]["error"] for line in wired.logged()] == ["invalid_auth", "channel_not_found"]
    assert [line["authorized"] for line in wired.logged()] == [False, True]
    assert "xoxb-" not in wired.log.path.read_text()


def test_each_message_gets_its_own_timestamp_in_slacks_shape(wired):
    """Two posts in the same second are still two messages."""
    first, second = wired.client().post("one"), wired.client().post("two")
    assert first != second
    assert all(len(ts.split(".")[1]) == 6 and ts.split(".")[0] == "1794175346" for ts in (first, second))


@pytest.mark.parametrize(("method", "recorded"), [("post", "post-message.json"), ("update", "update.json")])
def test_an_answer_has_the_fields_slacks_recorded_answer_has(wired, method, recorded):
    """Top level and in `message`, less the bot's profile and the rich text Slack derives."""
    real = json.loads((DATA / "slack" / recorded).read_text())
    ts = wired.client().post("one")
    if method == "update":
        wired.client().update(ts, "two")

    answer = wired.logged()[-1]["answer"]
    assert set(answer) == set(real)
    assert set(answer["message"]) == set(real["message"]) - {"bot_profile", "blocks"}


def test_a_call_no_fake_method_answers_is_logged_and_refused(wired):
    """An unknown Web API method and a reply URL nobody issued both leave a log line."""
    bearer = {"authorization": f"Bearer {TOKEN}"}
    unknown = wired.fake.answer(Call("POST", "slack.com", "/api/chat.delete", bearer, b"{}"))
    reply = wired.fake.answer(Call("POST", "hooks.slack.com", "/actions/T0/1/abc", {}, b'{"text": "x"}'))

    assert unknown.body == {"ok": False, "error": "unknown_method"} and reply.status == 404
    assert [line["method"] for line in wired.logged()] == ["chat.delete", "response_url"]
