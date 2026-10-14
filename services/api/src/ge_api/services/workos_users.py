"""Bounded WorkOS profile lookups for verified identities, cached for five minutes."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import OrderedDict

import httpx
from pydantic import BaseModel, Field, ValidationError, field_validator

from ge_api.profile_schemas import ProfileWrite
from ge_api.services.workos_http import WorkOSUnavailable, workos_request

logger = logging.getLogger(__name__)


class WorkOSUser(BaseModel):
    """Identity fields supplied by WorkOS; application profile links stay local."""

    id: str
    email: str = Field(min_length=1, max_length=320)
    first_name: str | None = None
    last_name: str | None = None

    @field_validator("first_name", "last_name")
    @classmethod
    def valid_name(cls, value: str | None) -> str | None:
        """Use the same name validation as the editable profile."""
        try:
            return ProfileWrite._name(value) if value else None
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
        """Keep the provider and a bounded cache, including failed lookups."""
        self.provider = provider
        self._api_key = api_key
        self._transport = transport
        self._cache: OrderedDict[str, tuple[float, WorkOSUser | None]] = OrderedDict()
        self._lock = asyncio.Lock()

    async def get(self, provider: str, subject: str) -> WorkOSUser | None:
        """Read a verified subject; lookup failures never prevent account access."""
        if provider != self.provider or not re.fullmatch(
            r"user_[A-Za-z0-9]{1,250}", subject
        ):
            return None
        cached = self._cache.get(subject)
        if cached and cached[0] > time.monotonic():
            return cached[1]
        try:
            async with asyncio.timeout(5), self._lock:
                cached = self._cache.get(subject)
                if cached and cached[0] > time.monotonic():
                    return cached[1]
                profile = await self._fetch(subject)
                self._cache[subject] = (time.monotonic() + 300, profile)
                self._cache.move_to_end(subject)
                if len(self._cache) > 1024:
                    self._cache.popitem(last=False)
                return profile
        except TimeoutError:
            logger.warning(
                "WorkOS profile lookup timed out; keeping stored identity fields"
            )
            return None

    async def _fetch(self, subject: str) -> WorkOSUser | None:
        """Validate the returned subject within a five-second total deadline."""
        try:
            async with asyncio.timeout(5):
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
        except (WorkOSUnavailable, TimeoutError, ValidationError):
            logger.warning(
                "WorkOS profile lookup failed; keeping stored identity fields"
            )
            return None
