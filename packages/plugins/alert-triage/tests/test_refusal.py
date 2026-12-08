"""What Slack is told when the worker cannot launch alert-triage's runs (STA-446)."""

from types import SimpleNamespace

import pytest
from step_world import step_module

refusal = step_module("intake.refusal")
REASON = (
    "the analysis credential is not usable; an admin must replace it"
    " (credential 'anthropic_2_api_key' was revoked (picked for triage)) <!channel>"
)


def test_a_refusal_names_its_reason_and_cannot_mention() -> None:
    """The reason reaches the channel as the worker gave it, escaped so it cannot ping."""
    text = refusal.refused_text(REASON)
    assert "credential 'anthropic_2_api_key' was revoked (picked for triage)" in text
    assert "&lt;!channel&gt;" in text and "<!channel>" not in text


def test_a_notice_slack_refuses_raises_so_the_worker_tells_it_again(monkeypatch) -> None:
    """`Slack.post` answers None on a refusal; the hook raises, so it is not kept as told."""

    class Store:
        """The secret store, holding the bot token."""

        def __init__(self, *_args, **_kwargs) -> None:
            """Take the project and token the hook passes."""

        def __enter__(self):
            """Open as the hook does."""
            return self

        def __exit__(self, *_exc) -> None:
            """Close as the hook does."""

        def read(self, _name: str) -> str:
            """The bot token."""
            return "xoxb-test"

    class Refusing(Store):
        """A Slack client whose post Slack refused."""

        def post(self, _text: str) -> None:
            """Slack's refusal, as `Slack.post` reports it."""
            return None

    monkeypatch.setattr(refusal, "SecretStore", Store)
    monkeypatch.setattr(refusal, "Slack", Refusing)
    monkeypatch.setattr(refusal, "load_settings", lambda: SimpleNamespace(slack_channel="C1"))
    with pytest.raises(RuntimeError, match="slack refused"):
        refusal.on_refused(SimpleNamespace(project="p", token=lambda: "t"), REASON)


def test_a_notice_slack_takes_reaches_the_settings_channel_escaped(monkeypatch) -> None:
    """STA-446 review: the hook opens Slack with the stored bot token and the settings'
    channel, and posts the reason escaped so it cannot ping."""
    opened: list[tuple[str, str]] = []
    posted: list[str] = []

    class Store:
        """The secret store, holding one value per secret name."""

        def __init__(self, *_args, **_kwargs) -> None:
            """Take the project and token the hook passes."""

        def __enter__(self):
            """Open as the hook does."""
            return self

        def __exit__(self, *_exc) -> None:
            """Close as the hook does."""

        def read(self, name: str) -> str:
            """The value stored under *name*."""
            return f"value-of:{name}"

    class Taking(Store):
        """A Slack client that records where it posts and takes every post."""

        def __init__(self, token: str, channel: str) -> None:
            """Record the token and channel the hook opens Slack with."""
            opened.append((token, channel))

        def post(self, text: str) -> str:
            """Keep the post and answer its timestamp, as Slack does."""
            posted.append(text)
            return "1733443200.000100"

    monkeypatch.setattr(refusal, "SecretStore", Store)
    monkeypatch.setattr(refusal, "Slack", Taking)
    monkeypatch.setattr(refusal, "load_settings", lambda: SimpleNamespace(slack_channel="C1"))
    refusal.on_refused(SimpleNamespace(project="p", token=lambda: "t"), REASON)
    assert opened == [("value-of:alert-triage-slack-bot-token", "C1")]
    assert len(posted) == 1
    assert "credential 'anthropic_2_api_key' was revoked (picked for triage)" in posted[0]
    assert "&lt;!channel&gt;" in posted[0] and "<!channel>" not in posted[0]
