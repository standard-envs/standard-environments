"""A press of a button on a triggered run's Slack message: Slack signs it, only the
users the plugin's `[slack]` table names may press, and the plugin's code answers."""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlencode

import httpx
import pytest
import sqlalchemy as sa
from pydantic import SecretStr

from ge_api.analysis_targets import AnalysisStatus
from ge_api.db.tables import Analysis, AnalysisEvent
from ge_api.routers import plugin_slack as route
from ge_api.services import plugin_runs
from ge_api.services.plugin_events import launch_event
from ge_api.services.plugin_slack import signature_matches, slack_signature
from ge_api.settings import get_api_settings
from ge_api.testing import save_triggered_plugin_settings, write_triggered_plugin
from ge_core.plugin_trigger import TriggerEvent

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


@pytest.fixture
def answered(api_app, monkeypatch) -> list[tuple[str, dict[str, Any]]]:  # noqa: ANN001
    """Slack's signing secret set on the app; what is posted to `response_url` kept."""
    api_app.state.api_settings = get_api_settings().model_copy(
        update={"slack_signing_secret": SecretStr(SECRET)}
    )
    posted: list[tuple[str, dict[str, Any]]] = []

    async def post_reply(url: str, body: dict[str, Any]) -> bool:
        """Keep the answer instead of calling Slack."""
        posted.append((url, body))
        return True

    monkeypatch.setattr(route, "post_reply", post_reply)
    monkeypatch.setattr(
        route, "lazy_worker_token", lambda account: lambda: "google-token"
    )
    return posted


async def _event_run(api_app, client, session) -> Analysis:  # noqa: ANN001
    """One event run of the fixture plugin, as the trigger consumer launches it."""
    await save_triggered_plugin_settings(client, PLUGIN, "admins", "dev-admin")
    event = TriggerEvent("m-1", VERDICT, "aikido:52083655")
    run = await launch_event(
        session, api_app.state.services, get_api_settings(), None, PLUGIN, event
    )
    await session.commit()
    return run


def _press(run: Analysis, action: str, user: str = ALLOWED) -> bytes:
    """A `block_actions` body as Slack sends it: its JSON form-encoded as `payload`."""
    payload = {
        "type": "block_actions",
        "user": {"id": user, "username": "someone", "team_id": "T0TEAM"},
        "response_url": "https://hooks.slack.com/actions/T0TEAM/1/abc",
        "message": {
            "type": "message",
            "text": "*Alert triage* · Needs you: the push failed",
        },
        "actions": [
            {
                "action_id": action,
                "block_id": "needs-you",
                "type": "button",
                "value": json.dumps(
                    {"plugin": PLUGIN, "analysis_id": str(run.analysis_id)}
                ),
            }
        ],
    }
    return urlencode({"payload": json.dumps(payload)}).encode()


async def _send(client, body: bytes, secret: str = SECRET):  # noqa: ANN001, ANN202
    """POST the body the way Slack does, signed with *secret* now."""
    stamp = str(int(time.time()))
    headers = {
        "Content-Type": "application/x-www-form-urlencoded",
        "X-Slack-Request-Timestamp": stamp,
        "X-Slack-Signature": slack_signature(secret, stamp, body),
    }
    return await client.post("/plugin-events/slack", content=body, headers=headers)


async def _event_row(session, run: Analysis) -> AnalysisEvent:  # noqa: ANN001
    """The run's event row as stored now."""
    return await session.scalar(
        sa.select(AnalysisEvent)
        .where(AnalysisEvent.analysis_id == run.analysis_id)
        .execution_options(populate_existing=True)
    )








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


