"""A press of a button on a triggered run's Slack message: Slack signs it, only the
users the plugin's `[slack]` table names may press, and the plugin's code answers."""

from __future__ import annotations

import json
import time
from urllib.parse import urlencode

import httpx
import pytest

from ge_api.routers import plugin_slack as route
from ge_api.services import plugin_runs
from ge_api.services.plugin_slack import signature_matches, slack_signature
from ge_api.testing import write_triggered_plugin

PLUGIN = "event-demo"
SECRET = "8f742231b10e8888abcd99yyyzzz85a5"
ALLOWED = "U0ADMIN01"
VERDICT = {
    "gmail_message_id": "1a185c8971a79804",
    "source": "aikido",
    "subject": "undici",
}
TEXT = "*Alert triage* · Needs you: the push failed"
ON_SLACK = '''

def on_slack(context, press):
    """Close records the label; run again starts a new run of the same issue."""
    from ge_core.plugin_trigger import SlackAnswer, TriggerEvent

    if press.action == "close":
        closed = {"label": "triage/no-action"}
        return SlackAnswer("Closed as no action.", outcome=closed)
    ended = press.ended_at.isoformat() if press.ended_at else None
    verdict = {**press.verdict, "ended": ended}
    again = TriggerEvent(f"{press.event_key}~again", verdict, press.issue)
    return SlackAnswer("Running again.", event=again)
'''


def test_slacks_published_example_verifies_and_a_changed_byte_does_not() -> None:
    """The vector in Slack's "Verifying requests" guide, at its own timestamp."""
    body = (
        b"token=xyzz0WbapA4vBCDEFasx0q6G&team_id=T1DC2JH3J&team_domain=testteamnow"
        b"&channel_id=G8PSS9T3V&channel_name=foobar&user_id=U2CERLKJA&user_name=roadrunner"
        b"&command=%2Fwebhook-collect&text=&response_url=https%3A%2F%2Fhooks.slack.com"
        b"%2Fcommands%2FT1DC2JH3J%2F397700885554%2F96rGlfmibIGlgcZRskXaIFfN"
        b"&trigger_id=398738663015.47445629121.803a0bc887a14d10d2c447fce8b6703c"
    )
    claimed = "v0=a2114d57b48eac39b9ad189dd8316235a7b4a8d21a10bd27519666489c69b503"

    assert signature_matches(SECRET, "1531420618", claimed, body, 1531420618)
    assert not signature_matches(SECRET, "1531420618", claimed, body + b"x", 1531420618)
    assert not signature_matches(SECRET, "1531420618", claimed, body, 1531420618 + 301)


def test_a_timestamp_too_long_to_be_a_number_is_refused_not_raised() -> None:
    """Python refuses to convert a digit string past its limit; that must be a 401."""
    assert not signature_matches(SECRET, "9" * 5000, "v0=00", b"body", 1531420618)


@pytest.fixture
def plugin_root(tmp_path, monkeypatch) -> None:  # noqa: ANN001
    """The triggered fixture with a `[slack]` table and an answering function."""
    folder = write_triggered_plugin(tmp_path / "plugins")
    manifest = folder / "plugin.toml"
    manifest.write_text(
        manifest.read_text()
        + f'\n[slack]\nallowed_users = ["{ALLOWED}"]\naction = "intake:on_slack"\n'
    )
    intake = folder / "intake" / "__init__.py"
    intake.write_text(intake.read_text() + ON_SLACK)
    monkeypatch.setenv("GE_PLUGINS_ROOT", str(tmp_path / "plugins"))

    async def admit(session, **_):  # noqa: ANN001, ANN202
        """The credential's catalog, admitting the model."""
        return {}

    monkeypatch.setattr(plugin_runs, "validate_models_for_selected_credential", admit)


async def _send(client, body: bytes, secret: str = SECRET):  # noqa: ANN001, ANN202
    """POST the body the way Slack does, signed with *secret* now."""
    stamp = str(int(time.time()))
    headers = {
        "Content-Type": "application/x-www-form-urlencoded",
        "X-Slack-Request-Timestamp": stamp,
        "X-Slack-Signature": slack_signature(secret, stamp, body),
    }
    return await client.post("/plugin-events/slack", content=body, headers=headers)


async def test_a_reply_slack_refuses_is_logged_without_its_url(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A press's `response_url` is the right to answer it, so it is never logged."""
    url = "https://hooks.slack.com/actions/T0TEAM/1/secret-part"
    refused = httpx.MockTransport(
        lambda request: httpx.Response(404, text="expired_url")
    )

    assert await route.post_reply(url, {"text": "x"}, transport=refused) is False
    assert "slack reply failed" in caplog.text and "secret-part" not in caplog.text


def _unreachable(request: httpx.Request) -> httpx.Response:
    """Slack's hooks host does not answer."""
    raise httpx.ConnectError("down", request=request)


@pytest.mark.parametrize(
    "transport",
    [
        httpx.MockTransport(lambda request: httpx.Response(404, text="no_service")),
        httpx.MockTransport(_unreachable),
    ],
    ids=["refused", "unreachable"],
)
async def test_a_reply_slack_will_not_take_is_logged_not_raised(
    transport: httpx.MockTransport, caplog: pytest.LogCaptureFixture
) -> None:
    """The press already changed state, so a lost reply is a warning, never a 500."""
    delivered = await route.post_reply(
        "https://hooks.slack.com/actions/T0TEAM/1/abc",
        {"text": "x"},
        transport=transport,
    )

    assert delivered is False
    assert "slack reply failed" in caplog.text


def _press_body(
    *,
    actions=None,
    value=None,
    response_url: str = "https://hooks.slack.com/actions/T1/2/3",
    message=None,
) -> bytes:
    """A Slack `block_actions` interaction body around one press."""
    chosen = value or {
        "plugin": PLUGIN,
        "analysis_id": "6f1d2c3b-4a5e-4f60-8b71-9c2d3e4f5061",
    }
    payload = {
        "type": "block_actions",
        "user": {"id": ALLOWED},
        "response_url": response_url,
        "actions": actions
        if actions is not None
        else [{"action_id": "close", "value": json.dumps(chosen)}],
        "message": {"text": TEXT} if message is None else message,
    }
    return urlencode({"payload": json.dumps(payload)}).encode()


def test_a_press_body_becomes_the_fields_the_api_acts_on() -> None:
    """The plugin, run, action, presser and response URL are read from the form body,
    with the message text when Slack sends one."""
    press = route.read_press(_press_body())

    assert press is not None
    assert (press.plugin, press.action, press.user) == (PLUGIN, "close", ALLOWED)
    assert str(press.analysis_id) == "6f1d2c3b-4a5e-4f60-8b71-9c2d3e4f5061"
    assert press.response_url == "https://hooks.slack.com/actions/T1/2/3"
    assert press.text == TEXT
    empty = route.read_press(_press_body(message={}))
    assert empty is not None and empty.text == ""


def test_a_body_that_is_not_one_press_is_ignored() -> None:
    """No payload, two buttons, a value that is not JSON, a run id that is not a UUID
    or a URL off Slack's host all read as no press rather than an error."""
    assert route.read_press(b"payload=%7Bbroken") is None
    assert route.read_press(_press_body(actions=[])) is None
    assert (
        route.read_press(
            _press_body(
                actions=[
                    {"action_id": "close", "value": json.dumps({"plugin": PLUGIN})},
                    {"action_id": "reopen", "value": json.dumps({"plugin": PLUGIN})},
                ]
            )
        )
        is None
    )
    assert route.read_press(_press_body(value={"plugin": PLUGIN})) is None
    assert (
        route.read_press(
            _press_body(actions=[{"action_id": "close", "value": "not json"}])
        )
        is None
    )
    assert (
        route.read_press(
            _press_body(value={"plugin": PLUGIN, "analysis_id": "not-a-uuid"})
        )
        is None
    )
    assert (
        route.read_press(_press_body(response_url="https://evil.test/actions/T1/2/3"))
        is None
    )


def test_only_slacks_own_hooks_host_is_answered() -> None:
    """A response URL is answered only on Slack's hooks host; another host, or plain
    HTTP, is refused."""
    from ge_api.services.plugin_slack import _slack_url

    assert _slack_url("https://hooks.slack.com/actions/T1/2/3") == (
        "https://hooks.slack.com/actions/T1/2/3"
    )
    with pytest.raises(ValueError, match="not Slack's"):
        _slack_url("https://hooks.slack.com.evil.test/actions/T1/2/3")
    with pytest.raises(ValueError, match="not Slack's"):
        _slack_url("http://hooks.slack.com/actions/T1/2/3")


def test_an_answered_press_replaces_the_buttons_and_a_refused_one_only_answers() -> (
    None
):
    """A done reply replaces the message with the original and the line; a reply that
    did nothing is ephemeral and leaves the buttons."""
    from ge_api.services.plugin_slack import Reply

    assert Reply("Closed.", done=True).message("Alert") == {
        "replace_original": True,
        "text": "Alert\nClosed.",
    }
    assert Reply("Only admins.", done=False).message("Alert") == {
        "replace_original": False,
        "response_type": "ephemeral",
        "text": "Only admins.",
    }


def test_a_signature_is_refused_outside_the_replay_window() -> None:
    """A signature exactly five minutes old is accepted; one over five minutes either
    way, including a stamp in the future, is not."""
    body = b"payload=x"
    stamp = "1531420618"
    claimed = slack_signature(SECRET, stamp, body)

    assert signature_matches(SECRET, stamp, claimed, body, 1531420618 + 300)
    assert not signature_matches(SECRET, stamp, claimed, body, 1531420618 - 301)


def test_a_stamp_of_non_ascii_digits_is_not_a_time_slack_sent() -> None:
    """Only ASCII digits name a time; a numeral in another script is refused."""
    stamp = "١٥٣١٤٢٠٦١٨"
    body = b"payload=x"
    claimed = slack_signature(SECRET, stamp, body)

    assert not signature_matches(SECRET, stamp, claimed, body, 1531420618)
