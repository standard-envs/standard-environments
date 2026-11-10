"""Opens the mailbox with the credentials held in Secret Manager."""

import json

import httpx

from ..secret_store import GMAIL_CLIENT_SECRET, GMAIL_TOKEN_SECRET, SecretStore
from .client import GmailClient
from .consent import OAuthClient, access_token, granted_scopes


def gmail_client(secrets: SecretStore) -> GmailClient:
    """Open a mailbox client that trades the stored refresh token for each call."""
    client = OAuthClient.from_config(json.loads(secrets.read(GMAIL_CLIENT_SECRET)))
    refresh_token = secrets.read(GMAIL_TOKEN_SECRET)

    def token() -> str:
        """A fresh access token for one call."""
        with httpx.Client(timeout=30.0) as http:
            return access_token(http, client, refresh_token)

    return GmailClient(token=token)


def stored_scopes(secrets: SecretStore) -> set[str]:
    """The scopes the stored Gmail sign-in grants."""
    client = OAuthClient.from_config(json.loads(secrets.read(GMAIL_CLIENT_SECRET)))
    with httpx.Client(timeout=30.0) as http:
        return granted_scopes(http, client, secrets.read(GMAIL_TOKEN_SECRET))
