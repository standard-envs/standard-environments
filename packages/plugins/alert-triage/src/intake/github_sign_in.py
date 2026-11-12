"""The card's "Sign in to GitHub": GitHub's OAuth web flow for the principal's OAuth App.
Its token never expires, and the executor and fixer push, comment and resolve with it."""

from __future__ import annotations

import json
import re
from urllib.parse import urlencode

import httpx

from ge_core.plugin_trigger import TriggerContext

from .secret_store import GITHUB_CLIENT_SECRET, GITHUB_TOKEN_SECRET, SecretStore
from .settings import load_settings

AUTHORIZE = "https://github.com/login/oauth/authorize"
ACCESS_TOKEN = "https://github.com/login/oauth/access_token"
#: Repositories only: no `workflow`, so GitHub refuses a push editing `.github/workflows/`.
SCOPE = "repo"


def github_callback_url() -> str:
    """Where GitHub returns: this sign-in's callback, registered on the OAuth App."""
    return f"{load_settings().sign_in_url}/github/callback"


def _client(context: TriggerContext) -> dict[str, str]:
    """The OAuth App's id and secret, as stored."""
    with SecretStore(context.project, token=context.token) as secrets:
        return dict(json.loads(secrets.read(GITHUB_CLIENT_SECRET)))


def github_sign_in_url(context: TriggerContext, state: str) -> str:
    """GitHub's authorize page for the OAuth App, returning to the callback with *state*."""
    query = {
        "client_id": _client(context)["client_id"],
        "redirect_uri": github_callback_url(),
        "scope": SCOPE,
        "state": state,
        "allow_signup": "false",
    }
    return f"{AUTHORIZE}?{urlencode(query)}"


def exchange(http: httpx.Client, client: dict[str, str], code: str) -> str:
    """Trade *code* for the access token; a refusal or a `workflow` grant is an error."""
    response = http.post(
        ACCESS_TOKEN,
        data={
            "client_id": client["client_id"],
            "client_secret": client["client_secret"],
            "code": code,
            "redirect_uri": github_callback_url(),
        },
        headers={"Accept": "application/json"},
    )
    response.raise_for_status()
    body = response.json()
    if "access_token" not in body:
        raise ValueError(f"GitHub refused the code: {body.get('error', 'no token')}")
    # GitHub lists scopes comma-separated; spaces are split too, so no spelling lets `workflow` through.
    if "workflow" in re.split(r"[,\s]+", str(body.get("scope", ""))):
        raise ValueError("the token may edit workflows; sign in with `repo` only")
    return str(body["access_token"])


def finish_github_sign_in(context: TriggerContext, code: str) -> None:
    """Store the token the code is worth, replacing the one before it."""
    client = _client(context)
    with httpx.Client(timeout=30.0) as http:
        token = exchange(http, client, code)
    with SecretStore(context.project, token=context.token) as secrets:
        secrets.add_version(GITHUB_TOKEN_SECRET, token)
