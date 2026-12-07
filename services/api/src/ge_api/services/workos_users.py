"""Bounded WorkOS profile lookups for verified identities with missing fields."""

from __future__ import annotations

import asyncio
import logging
import re

import httpx
from pydantic import BaseModel, Field, ValidationError, field_validator

from ge_api.profile_schemas import normalize_profile_name
from ge_api.services.workos_http import WorkOSUnavailable, workos_request

logger = logging.getLogger(__name__)


class WorkOSUser(BaseModel):
    """Identity fields supplied by WorkOS; application profile links stay local."""

    id: str
    email: str = Field(min_length=1, max_length=320)
    first_name: str | None = None
    last_name: str | None = None
    email_verified: bool = False

    @field_validator("email_verified", mode="before")
    @classmethod
    def only_true(cls, value: object) -> bool:
        """Only a literal true is verified; any other value still keeps the profile."""
        return value is True

    @property
    def verified_email(self) -> str | None:
        """The email as invitations store it, or None unless WorkOS verified it."""
        return self.email.strip().lower() if self.email_verified else None

    @field_validator("first_name", "last_name")
    @classmethod
    def valid_name(cls, value: str | None) -> str | None:
        """Use the same name validation as the editable profile."""
        try:
            return normalize_profile_name(value) if value else None
        except ValueError:
            return None


class WorkOSUsers:
    """Fetch only subjects from the configured provider; never trust a typed email."""

    def __init__(
        self,
        api_key: str,
        provider: str,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        """Keep the trusted provider and server-side transport."""
        self.provider = provider
        self._api_key = api_key
        self._transport = transport

    async def get(
        self, provider: str, subject: str, *, raise_on_error: bool = False
    ) -> WorkOSUser | None:
        """Read a verified subject; sign-in ignores faults while webhooks retry."""
        if provider != self.provider or not re.fullmatch(
            r"user_[A-Za-z0-9]{1,250}", subject
        ):
            return None
        return await self._fetch(subject, raise_on_error=raise_on_error)

    async def _fetch(
        self, subject: str, *, raise_on_error: bool = False
    ) -> WorkOSUser | None:
        """Validate the returned subject within a two-second total deadline."""
        try:
            async with asyncio.timeout(2):
                status, body = await workos_request(
                    self._api_key,
                    self._transport,
                    "GET",
                    f"https://api.workos.com/user_management/users/{subject}",
                )
            if status == 404:
                return None
            if status != 200:
                raise WorkOSUnavailable(f"WorkOS profile lookup answered HTTP {status}")
            profile = WorkOSUser.model_validate_json(body)
            if profile.id != subject:
                raise WorkOSUnavailable("WorkOS profile subject did not match")
            return profile
        except (WorkOSUnavailable, TimeoutError, ValidationError) as exc:
            if raise_on_error:
                if isinstance(exc, WorkOSUnavailable):
                    raise
                raise WorkOSUnavailable(
                    f"WorkOS profile lookup failed ({type(exc).__name__})"
                ) from None
            logger.warning(
                "WorkOS profile lookup failed; keeping stored identity fields"
            )
            return None
