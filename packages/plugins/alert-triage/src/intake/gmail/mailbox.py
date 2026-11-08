"""Opens the mailbox with the credentials held in Secret Manager."""

import json

import httpx

from ..secret_store import GMAIL_CLIENT_SECRET, GMAIL_TOKEN_SECRET, SecretStore
from .client import GmailClient
from .consent import OAuthClient, access_token


def gmail_client(secrets: SecretStore) -> GmailClient:
    """Open a mailbox client that trades the stored refresh token for each call."""
    client = OAuthClient.from_config(json.loads(secrets.read(GMAIL_CLIENT_SECRET)))
    refresh_token = secrets.read(GMAIL_TOKEN_SECRET)

    def token() -> str:
        """A fresh access token for one call."""
        with httpx.Client(timeout=30.0) as http:
            return access_token(http, client, refresh_token)

    return GmailClient(token=token)
