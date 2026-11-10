"""Where Google returns after the "Sign in again" link's consent page."""

from step_world import step_module

sign_in = step_module("intake.sign_in")


def test_google_returns_to_the_sign_in_links_own_callback() -> None:
    """The Web client registers exactly this redirect, so the two must match."""
    assert sign_in.callback_url() == ("https://dev.standardenvs.com/api/ge/plugin-events/alert-triage/sign-in/callback")
