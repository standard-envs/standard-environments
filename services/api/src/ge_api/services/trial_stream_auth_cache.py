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


@dataclass(slots=True)
class _InFlightState:
    generation: int = 0
    users: int = 0


class TrialStreamAuthorizationCache:
    """Cache stream grants with global, per-user and per-key invalidation."""

    def __init__(self, *, ttl_seconds: float = 1.0) -> None:
        self._ttl_seconds = ttl_seconds
        self._entries: dict[AuthorizationKey, _Entry] = {}
        self._global_generation = 0
        self._in_flight: dict[AuthorizationKey, _InFlightState] = {}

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
        state = self._in_flight.setdefault(key, _InFlightState())
        state.users += 1
        try:
            while True:
                global_generation = self._global_generation
                key_generation = state.generation
                allowed = await check()
                if (
                    global_generation == self._global_generation
                    and key_generation == state.generation
                ):
                    break
            self._entries[key] = _Entry(
                allowed=allowed,
                expires_at=time.monotonic() + self._ttl_seconds,
            )
            return allowed
        finally:
            state.users -= 1
            if state.users == 0 and self._in_flight.get(key) is state:
                del self._in_flight[key]

    def invalidate(self) -> None:
        self._global_generation += 1
        self._entries.clear()

    def invalidate_user(self, user_id: str) -> None:
        """Drop cached and in-flight grants for one account across its trial streams."""
        for key in set(self._entries) | set(self._in_flight):
            if key[0] == user_id:
                self.invalidate_key(key)

    def invalidate_key(self, key: AuthorizationKey) -> None:
        self._entries.pop(key, None)
        state = self._in_flight.get(key)
        if state is not None:
            state.generation += 1


trial_stream_authorization_cache = TrialStreamAuthorizationCache()


def invalidate_trial_stream_authorization(key: AuthorizationKey) -> None:
    trial_stream_authorization_cache.invalidate_key(key)
