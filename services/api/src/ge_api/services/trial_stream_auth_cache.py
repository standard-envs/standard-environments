"""Short-lived authorization reuse for open trial streams."""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from uuid import UUID

AuthorizationKey = tuple[str, UUID]


@dataclass(frozen=True, slots=True)
class _Entry:
    allowed: bool
    expires_at: float


class TrialStreamAuthorizationCache:
    def __init__(self, *, ttl_seconds: float = 1.0) -> None:
        self._ttl_seconds = ttl_seconds
        self._entries: dict[AuthorizationKey, _Entry] = {}
        self._generation = 0

    async def authorize(
        self,
        key: AuthorizationKey,
        check: Callable[[], Awaitable[bool]],
    ) -> bool:
        now = time.monotonic()
        self._entries = {
            cached_key: entry
            for cached_key, entry in self._entries.items()
            if entry.expires_at > now
        }
        cached = self._entries.get(key)
        if cached is not None:
            return cached.allowed
        while True:
            generation = self._generation
            allowed = await check()
            if generation == self._generation:
                break
        self._entries[key] = _Entry(
            allowed=allowed,
            expires_at=time.monotonic() + self._ttl_seconds,
        )
        return allowed

    def invalidate(self) -> None:
        self._generation += 1
        self._entries.clear()

    def invalidate_key(self, key: AuthorizationKey) -> None:
        self._generation += 1
        self._entries.pop(key, None)


trial_stream_authorization_cache = TrialStreamAuthorizationCache()


def invalidate_trial_stream_authorization(key: AuthorizationKey) -> None:
    trial_stream_authorization_cache.invalidate_key(key)
