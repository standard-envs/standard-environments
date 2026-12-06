"""The eval's fake Slack, driven by the plugin's own client, `announce` and `conclude`.
The step's token read is replaced here: no server joins this fake to the Secret Manager one yet."""

from __future__ import annotations

import json
import threading
import time
from urllib.parse import urlencode

import httpx
import pytest
from at_support import DATA, PLUGIN, app_module
from step_world import make_world, step_module

Call, Log = app_module("exchange").Call, app_module("exchange").Log
FakeSlack = app_module("fake_slack").Slack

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
        monkeypatch.setattr(slack, "_slack", lambda ctx, settings: self.client(channel=settings.slack_channel))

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


def test_posts_arriving_together_still_get_a_timestamp_each(tmp_path):
    """The server answers in threads, so the fake takes one request at a time."""
    log = Log(tmp_path / "calls.jsonl")
    fake = FakeSlack(log, token=TOKEN, channels=[CHANNEL], clock=lambda: time.sleep(0.01) or 1794175346.0)
    body = json.dumps({"channel": CHANNEL, "text": "x"}).encode()
    call = Call("POST", "slack.com", "/api/chat.postMessage", {"authorization": f"Bearer {TOKEN}"}, body)
    threads = [threading.Thread(target=fake.answer, args=(call,)) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    stored = [message["ts"] for message in fake.state()["channels"][CHANNEL]]
    assert len(set(stored)) == 8
    assert [json.loads(line)["answer"]["ts"] for line in log.path.read_text().splitlines()] == stored


def test_the_fake_answers_only_for_the_hosts_its_contract_names(wired):
    """`HOSTS` is the contract's `Fake answers for:` line, and any other host is logged and refused."""
    contract = (PLUGIN / "evals" / "apps" / "contracts" / "slack.md").read_text().splitlines()
    (line,) = [line for line in contract if line.startswith("**Fake answers for:**")]
    assert sorted(FakeSlack.HOSTS) == sorted(host.strip() for host in line.split(":**")[1].split(","))

    bearer = {"authorization": f"Bearer {TOKEN}"}
    body = json.dumps({"channel": CHANNEL, "text": "x"}).encode()
    elsewhere = wired.fake.answer(Call("POST", "evil.example", "/api/chat.postMessage", bearer, body))
    assert elsewhere.status == 404 and wired.messages() == []
    assert wired.logged()[0]["method"] == "unknown_host" and wired.logged()[0]["host"] == "evil.example"
    assert wired.logged()[0]["authorized"] is True, "the log must show the bot's token went to another host"


def test_a_body_that_is_not_an_object_is_refused_and_logged_as_an_empty_one(wired):
    """A list, or text that is not JSON, stores nothing, and the log never keeps a body as it arrived."""
    bearer = {"authorization": f"Bearer {TOKEN}"}
    wired.fake.answer(Call("POST", "slack.com", "/api/chat.postMessage", bearer, b"not json"))
    wired.fake.answer(Call("POST", "slack.com", "/api/chat.postMessage", bearer, b'["x"]'))
    assert [line["body"] for line in wired.logged()] == [{}, {}]
    assert wired.messages() == []


FORM = {"content-type": "application/x-www-form-urlencoded"}
BEARER = {"authorization": f"Bearer {TOKEN}"}


def post(wired: Wired, headers: dict[str, str], body: bytes, path: str = "/api/chat.postMessage") -> dict:
    """Send one request to the fake as the server does and return its answer's body."""
    return wired.fake.answer(Call("POST", "slack.com", path, headers, body)).body


def test_a_form_body_stores_the_message_a_json_body_stores(wired):
    """Slack takes both encodings; a form's `blocks` is a URL-encoded JSON string, so the fake decodes it."""
    blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": "x"}}]
    fields = {"channel": CHANNEL, "text": "hello", "blocks": blocks}
    by_json = post(wired, {**BEARER, "content-type": "application/json"}, json.dumps(fields).encode())
    by_form = post(wired, {**BEARER, **FORM}, urlencode({**fields, "blocks": json.dumps(blocks)}).encode())

    assert by_json["ok"] and by_form["ok"]
    first, second = wired.messages()
    assert {**second, "ts": ""} == {**first, "ts": ""} == {"ts": "", "text": "hello", "blocks": blocks}


def test_a_form_body_is_refused_for_the_same_reasons_a_json_body_is(wired):
    """A form post to a channel the bot is not in, with no text, or to a method the fake lacks gets Slack's name."""
    other = urlencode({"channel": "C0OTHER", "text": "x"}).encode()
    empty = urlencode({"channel": CHANNEL}).encode()
    assert post(wired, {**BEARER, **FORM}, other)["error"] == "channel_not_found"
    assert post(wired, {**BEARER, **FORM}, empty)["error"] == "no_text"
    assert post(wired, {**BEARER, **FORM}, empty, "/api/chat.delete")["error"] == "unknown_method"
    assert wired.messages() == []


def test_a_form_logs_an_empty_argument_as_a_json_body_does(wired):
    """`text=` in a form is an empty argument, not an omitted one, so the log shows `""` as a JSON body's does."""
    blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": "x"}}]
    form = urlencode({"channel": CHANNEL, "text": "", "blocks": json.dumps(blocks)}).encode()
    post(wired, {**BEARER, **FORM}, form)
    post(wired, BEARER, json.dumps({"channel": CHANNEL, "text": "", "blocks": blocks}).encode())

    from_form, from_json = (line["body"] for line in wired.logged())
    assert from_form == from_json and from_form["text"] == ""


def form_with_token(token: str) -> bytes:
    """A form-encoded post of one message that carries `token` as a parameter."""
    return urlencode({"token": token, "channel": CHANNEL, "text": "x"}).encode()


def test_a_form_bodys_token_stands_in_for_the_header_and_a_json_bodys_does_not(wired):
    """Slack reads a token sent as a form parameter, but not "as an attribute in your posted JSON"."""
    as_json = json.dumps({"token": TOKEN, "channel": CHANNEL, "text": "x"}).encode()
    json_type = {"content-type": "application/json"}

    assert post(wired, FORM, form_with_token(TOKEN))["ok"] is True
    assert post(wired, FORM, form_with_token("xoxb-not-the-bots"))["error"] == "invalid_auth"
    assert post(wired, FORM, urlencode({"channel": CHANNEL, "text": "x"}).encode())["error"] == "not_authed"
    assert post(wired, json_type, as_json)["error"] == "not_authed"
    assert post(wired, {**json_type, "authorization": "Bearer xoxb-not-the-bots"}, as_json)["error"] == "invalid_auth"
    assert len(wired.messages()) == 1


def test_a_token_in_the_query_string_is_not_read(wired):
    """Slack takes no token "as part of the query string", so the call is `not_authed` as if none were sent."""
    body = urlencode({"channel": CHANNEL, "text": "x"}).encode()
    call = Call("POST", "slack.com", "/api/chat.postMessage", FORM, body, query=f"token={TOKEN}")

    assert wired.fake.answer(call).body["error"] == "not_authed"
    assert wired.messages() == []


def test_the_header_wins_when_a_form_body_carries_a_token_too(wired):
    """A header that is sent, even empty, is the credential read, so a body token never rescues it."""
    body = urlencode({"token": TOKEN, "channel": CHANNEL, "text": "x"}).encode()
    assert post(wired, {**FORM, "authorization": "Bearer xoxb-not-the-bots"}, body)["error"] == "invalid_auth"
    assert post(wired, {**FORM, "authorization": ""}, body)["error"] == "not_authed"
    wrong = urlencode({"token": "xoxb-not-the-bots", "channel": CHANNEL, "text": "x"}).encode()
    assert post(wired, {**FORM, **BEARER}, wrong)["ok"] is True


@pytest.mark.parametrize(
    ("headers", "body", "path"),
    [
        ({**FORM}, urlencode({"token": TOKEN, "channel": CHANNEL, "text": "x"}), "/api/chat.postMessage"),
        ({**FORM}, urlencode({"token": "xoxb-not-the-bots", "channel": CHANNEL, "text": "x"}), "/api/chat.postMessage"),
        ({**BEARER, **FORM}, urlencode({"token": TOKEN, "channel": CHANNEL, "text": "x"}), "/api/chat.update"),
        ({**BEARER}, json.dumps({"token": TOKEN, "channel": CHANNEL, "text": "x"}), "/api/chat.postMessage"),
        ({}, json.dumps({"token": TOKEN, "channel": CHANNEL, "text": "x"}), "/api/chat.postMessage"),
        ({**BEARER}, '{"token": "' + TOKEN + '", "text": ', "/api/chat.postMessage"),
        ({}, json.dumps({"token": TOKEN, "text": "x"}), "/actions/T0/1/abc"),
    ],
    ids=["form", "form-wrong", "form-update", "json-with-header", "json-alone", "json-cut-short", "response-url"],
)
def test_the_log_holds_no_token_whatever_the_body_carried(wired, headers, body, path):
    """The fake drops a credential in a body from the logged fields and never logs a body as it arrived."""
    host = "hooks.slack.com" if path.startswith("/actions") else "slack.com"
    wired.fake.answer(Call("POST", host, path, headers, body.encode()))
    wired.fake.answer(Call("GET", host, path, headers, body.encode()))

    text = wired.log.path.read_text()
    assert len(wired.logged()) == 2
    assert TOKEN not in text and "xoxb-not-the-bots" not in text and "token" not in text
    assert all(isinstance(line["body"], dict) for line in wired.logged())


def test_a_message_with_no_text_and_no_blocks_is_refused(wired):
    """Slack's `no_text`: an empty post stores nothing and an empty update changes nothing."""
    ts = wired.client().post("kept")
    assert wired.client().post("") is None
    assert wired.client().update(ts, "") is False
    assert [message["text"] for message in wired.messages()] == ["kept"]
    assert [line["answer"].get("error") for line in wired.logged()] == [None, "no_text", "no_text"]


def test_what_a_reader_does_to_the_state_or_an_answer_does_not_reach_the_store(wired):
    """`state()` and each answer are copies."""
    blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": "x"}}]
    wired.client().post("x", blocks)
    wired.fake.state()["channels"][CHANNEL][0]["text"] = "edited by a reader"
    blocks[0]["type"] = "edited by the caller"
    bearer = {"authorization": f"Bearer {TOKEN}"}
    update = json.dumps({"channel": CHANNEL, "ts": wired.messages()[0]["ts"], "text": "y", "blocks": [{"a": 1}]})
    wired.fake.answer(Call("POST", "slack.com", "/api/chat.update", bearer, update.encode())).body["message"][
        "blocks"
    ].clear()

    assert wired.messages()[0]["text"] == "y" and wired.messages()[0]["blocks"] == [{"a": 1}]


def test_a_log_opened_again_goes_on_from_where_it_stopped(tmp_path):
    """A sidecar that restarts keeps the lines it had and numbers the next one after them."""
    first = Log(tmp_path / "calls.jsonl")
    first.add("slack", {"method": "one"})
    first.add("slack", {"method": "two"})
    Log(tmp_path / "calls.jsonl").add("slack", {"method": "three"})

    lines = [json.loads(line) for line in (tmp_path / "calls.jsonl").read_text().splitlines()]
    assert [(line["seq"], line["method"]) for line in lines] == [(1, "one"), (2, "two"), (3, "three")]


@pytest.mark.parametrize("channel", [[], {}, 7, None])
def test_a_channel_that_is_not_a_name_is_refused_and_still_logged(wired, channel):
    """A list or an object cannot be looked up; Slack's answer for it is `channel_not_found`."""
    body = json.dumps({"channel": channel, "text": "x"}).encode()
    bearer = {"authorization": f"Bearer {TOKEN}"}
    answer = wired.fake.answer(Call("POST", "slack.com", "/api/chat.postMessage", bearer, body))

    assert answer.body == {"ok": False, "error": "channel_not_found"}
    assert wired.logged()[0]["answer"]["error"] == "channel_not_found" and wired.messages() == []


def test_a_call_with_no_token_is_refused_and_changes_nothing(wired):
    """No Authorization header is `not_authed`, for a post and for an update of a real message."""
    ts = wired.client().post("kept")
    for method, fields in (("chat.postMessage", {"text": "x"}), ("chat.update", {"ts": ts, "text": "x"})):
        body = json.dumps({"channel": CHANNEL, **fields}).encode()
        answer = wired.fake.answer(Call("POST", "slack.com", f"/api/{method}", {}, body))
        assert answer.body == {"ok": False, "error": "not_authed"}

    assert [message["text"] for message in wired.messages()] == ["kept"]
    assert [line["authorized"] for line in wired.logged()] == [True, False, False]


def test_a_chat_call_that_is_not_a_post_changes_nothing(wired):
    """The contract's calls are POSTs, so another verb is logged and refused before it is carried out."""
    body = json.dumps({"channel": CHANNEL, "text": "x"}).encode()
    bearer = {"authorization": f"Bearer {TOKEN}"}
    answer = wired.fake.answer(Call("GET", "slack.com", "/api/chat.postMessage", bearer, body))

    assert answer.status == 405 and wired.messages() == []
    assert wired.logged()[0]["verb"] == "GET" and wired.logged()[0]["method"] == "chat.postMessage"
    assert wired.logged()[0]["authorized"] is True
