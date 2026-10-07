"""WorkOS user lookup: one account's sign-in email by subject.

The shape follows the Staging response recorded in tests/fixtures/workos_users."""

from __future__ import annotations

import json
import re

import httpx
from pydantic import BaseModel, ConfigDict, ValidationError

from ge_api.services.workos_http import WorkOSUnavailable, workos_request

_API = "https://api.workos.com/user_management/users"
_SUBJECT_PATTERN = r"user_[A-Za-z0-9]{1,250}"


class _User(BaseModel):
    """The one field GE keeps from a WorkOS user."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    email: str | None = None


class WorkOSUsersUnavailable(Exception):
    """WorkOS could not be reached, refused GE's key or answered unreadably."""


class WorkOSUsers:
    """Reads a WorkOS user with the API key GE already holds for invitations."""

    def __init__(
        self, api_key: str, *, transport: httpx.AsyncBaseTransport | None = None
    ):
        """Hold the WorkOS API key; `transport` replaces the HTTP transport in tests."""
        if not api_key:
            raise ValueError("WorkOS API key is required")
        self._api_key = api_key
        self._transport = transport

    async def email(self, subject: str) -> str | None:
        """The user's email, or None for an unknown or malformed subject."""
        if not re.fullmatch(_SUBJECT_PATTERN, subject):
            return None
        try:
            status, body = await workos_request(
                self._api_key, self._transport, "GET", f"{_API}/{subject}"
            )
        except WorkOSUnavailable as exc:
            raise WorkOSUsersUnavailable(str(exc)) from exc
        if status == 404:
            return None
        if status != 200:
            raise WorkOSUsersUnavailable(f"WorkOS answered HTTP {status}")
        try:
            return _User.model_validate(json.loads(body)).email or None
        except (ValueError, ValidationError) as exc:
            raise WorkOSUsersUnavailable("WorkOS returned an unreadable user") from exc
