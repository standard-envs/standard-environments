"""The "Sign in again" link a failed renewal posts to Slack: the API sends the admin to
Google's consent page and back, and this stores the new refresh token with its client."""

from __future__ import annotations

import httpx

from ge_core.plugin_trigger import TriggerContext

from .gmail.consent import OAuthClient, consent_url, exchange_code
from .secret_store import GMAIL_CLIENT_SECRET, GMAIL_TOKEN_SECRET, GMAIL_WEB_CLIENT_SECRET, SecretStore
from .settings import load_settings


def callback_url() -> str:
    """Where Google returns: the sign-in link's own callback, registered on the Web client."""
    return f"{load_settings().sign_in_url}/callback"


def sign_in_url(context: TriggerContext, state: str) -> str:
    """Google's consent page for the Web client, returning to the callback with `state`."""
    with SecretStore(context.project, token=context.token) as secrets:
        client = OAuthClient.from_json(secrets.read(GMAIL_WEB_CLIENT_SECRET))
    return consent_url(client, callback_url(), state)


def finish_sign_in(context: TriggerContext, code: str) -> None:
    """Trade the code for a refresh token and store it beside the client that issued it, so
    the intake, the renewal and the job's `after` all refresh with a matching pair."""
    with SecretStore(context.project, token=context.token) as secrets:
        config = secrets.read(GMAIL_WEB_CLIENT_SECRET)
        with httpx.Client(timeout=30.0) as http:
            refresh = exchange_code(http, OAuthClient.from_json(config), code, callback_url())
        # Review note: Secret Manager cannot write two secrets as one, and either order leaves a
        # mismatched pair if the second write fails. The callback then shows a 502, and opening
        # the link again (Slack carries it on every failed renewal) writes both; no laptop needed.
        secrets.add_version(GMAIL_TOKEN_SECRET, refresh)
        secrets.add_version(GMAIL_CLIENT_SECRET, config)
