"""Private, rotating registry pull tokens for isolated source builders."""

from __future__ import annotations

import asyncio
import contextlib
import json
import tempfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from ge_cli_core.credential_channel import (
    RoleCredentialChannel,
    read_role_credential_channel,
)

_TOKEN = "registry_pull_token"
_REFRESH_MARGIN = timedelta(minutes=10)


@dataclass(frozen=True)
class PullToken:
    """A short-lived registry access token and the moment it stops working."""

    value: str
    expires_at: datetime


def read_source_token_channel(
    path: Path, hosts: tuple[str, ...], *, now: datetime | None = None
) -> tuple[str, PullToken]:
    """Read only a fresh token for a platform-approved dependency origin.

    Reuse the owner-private, bounded, no-symlink file contract. Its envelope is
    never applied to a process environment or passed to task containers.
    """
    try:
        channel = read_role_credential_channel(path)
        if (
            set(channel.env) != {_TOKEN}
            or channel.unset
            or set(channel.kwargs) != {"host", "expires_at"}
        ):
            raise ValueError("invalid pull-token envelope")
        host = channel.kwargs["host"]
        expires = datetime.fromisoformat(channel.kwargs["expires_at"])
        if (
            not isinstance(host, str)
            or host not in hosts
            or expires.utcoffset() is None
            or expires <= (now or datetime.now(UTC)) + timedelta(minutes=1)
        ):
            raise ValueError("unusable pull-token grant")
        return host, PullToken(channel.env[_TOKEN], expires)
    except (OSError, ValueError, TypeError):
        raise RuntimeError("source registry token is unavailable or invalid") from None


class SourceTokenChannel:
    """Own a source phase's token file and fail closed if renewal fails."""

    def __init__(
        self,
        host: str,
        mint: Callable[[], Awaitable[PullToken]],
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        """Initialize the grant owner and its one-shot renewal-failure event."""
        self.host, self.mint, self.clock, self.sleep = host, mint, clock, sleep
        self.path: Path | None = None
        self.failure = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._directory: tempfile.TemporaryDirectory[str] | None = None

    @property
    def failed(self) -> bool:
        """Report whether renewal failure has been delivered to the phase."""
        return self.failure.is_set()

    async def __aenter__(self) -> SourceTokenChannel:
        # The platform temp directory is outside every uploaded runner tree.
        self._directory = tempfile.TemporaryDirectory(
            prefix="ge-source-token-", dir="/tmp"
        )
        self.path = Path(self._directory.name) / "pull.json"
        try:
            token = await self._refresh()
            self._task = asyncio.create_task(self._maintain(token))
        except asyncio.CancelledError:
            self._directory.cleanup()
            raise
        except Exception:
            self._directory.cleanup()
            raise RuntimeError(
                "cannot refresh source registry authentication"
            ) from None
        return self

    async def __aexit__(self, *_: object) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        if self._directory is not None:
            self._directory.cleanup()

    async def _refresh(self) -> PullToken:
        async with asyncio.timeout(60):
            token = await self.mint()
        if (
            not isinstance(token.value, str)
            or not token.value
            or token.expires_at.utcoffset() is None
            or token.expires_at <= self.clock() + _REFRESH_MARGIN
        ):
            raise RuntimeError("source registry token has insufficient lifetime")
        assert self.path is not None
        payload = RoleCredentialChannel(
            env={_TOKEN: token.value},
            kwargs={"host": self.host, "expires_at": token.expires_at.isoformat()},
        )
        pending = self.path.with_suffix(".tmp")
        # No background mint thread writes files, including after cancellation.
        with pending.open("x", encoding="utf-8") as stream:
            pending.chmod(0o600)
            json.dump(payload.to_payload(), stream)
        pending.replace(self.path)
        return token

    async def _maintain(self, token: PullToken) -> None:
        """Refresh at the deadline and notify after attempting grant retirement."""
        try:
            while True:
                delay = (
                    token.expires_at - self.clock() - _REFRESH_MARGIN
                ).total_seconds()
                await self.sleep(max(1, delay))
                token = await self._refresh()
        except Exception:
            # Attempt retirement before waking the phase; unlink errors propagate.
            assert self.path is not None
            try:
                self.path.unlink(missing_ok=True)
            finally:
                self.failure.set()
