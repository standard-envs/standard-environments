"""What Slack is told when Gmail's watch cannot be renewed."""

from step_world import step_module

renewal = step_module("intake.renewal")
consent = step_module("intake.gmail.consent")
LINK = "https://dev.standardenvs.com/api/ge/plugin-events/alert-triage/sign-in"


def test_a_refused_token_ends_with_the_sign_in_link() -> None:
    """Only a new sign-in fixes a token Google refused, so that message carries the link."""
    text = renewal.failure_text(consent.ConsentError("token refresh refused: invalid_grant"), LINK)
    assert text.endswith(f"Sign in again: {LINK}")
    assert "invalid_grant" in text


def test_any_other_failure_names_itself_with_no_link_and_cannot_mention() -> None:
    """A quota or network failure needs no sign-in, and its text is escaped for Slack."""
    text = renewal.failure_text(RuntimeError("quota exceeded <!channel>"), LINK)
    assert "Sign in again" not in text
    assert "&lt;!channel&gt;" in text and "<!channel>" not in text
