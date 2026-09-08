"""Durable, hashed API keys (SPEC 402): issue, authenticate, revoke."""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import sqlalchemy as sa
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables.identity import ApiKey, Identity, User
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.identity_lifecycle import identity_lock
from ge_core.ports.identity import Principal, PrincipalRepository

_SECRET_BYTES = 32
_SALT_BYTES = 16
#: Collision odds at 6 raw bytes (12 hex chars) are negligible;
#: retried anyway so a collision is a retry, never a 500.
_PREFIX_ATTEMPTS = 5
#: `last_used_at` is a health signal, not an audit log -- one write per
#: window keeps a hot CLI key from writing on every single request.
_LAST_USED_THROTTLE = timedelta(minutes=5)


def _hash(secret: str, salt: str) -> str:
    return hashlib.sha256((salt + secret).encode()).hexdigest()


def _generate_prefix() -> str:
    # Hex only: a url-safe prefix can start with '-', which argparse rejects
    # as an option when an operator passes it to `api-key revoke` (PR 276).
    return secrets.token_hex(6)


def _parse(presented: str, key_prefix: str) -> tuple[str, str] | None:
    if not presented.startswith(key_prefix):
        return None
    remainder = presented[len(key_prefix) :]
    prefix, sep, secret = remainder.partition(".")
    if not sep or not prefix or not secret:
        return None
    return prefix, secret


class ApiKeyRefused(RuntimeError):
    """Issuance refused: the owner cannot authenticate (inactive or tombstoned)."""


class ApiKeyRepository:
    """Owns its own sessionmaker, matching `DatabasePrincipalRepository`."""

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        principals: PrincipalRepository,
        *,
        key_prefix: str = "ge-sk-",
    ) -> None:
        self._sessions = sessions
        self._principals = principals
        self._key_prefix = key_prefix

    async def authenticate(self, presented: str) -> Principal | None:
        parsed = _parse(presented, self._key_prefix)
        if parsed is None:
            return None
        prefix, secret = parsed
        async with self._sessions() as session, session.begin():
            row = await session.get(ApiKey, prefix)
            if row is None or row.revoked_at is not None:
                return None
            now = datetime.now(UTC)
            if row.expires_at is not None and row.expires_at <= now:
                return None
            if not hmac.compare_digest(_hash(secret, row.salt), row.key_hash):
                return None
            user_id = row.user_id
            # A warm key skips the second transaction; a possibly-stale one
            # still goes through the UPDATE's WHERE, so callers race in Postgres.
            maybe_stale = row.last_used_at is None or now - row.last_used_at >= (
                _LAST_USED_THROTTLE
            )
        if maybe_stale:
            # Best-effort: a failed touch must never fail authentication.
            with contextlib.suppress(Exception):
                await self._touch_last_used(prefix, now)
        return await self._principals.principal_for(user_id)

    async def _touch_last_used(self, prefix: str, now: datetime) -> int:
        cutoff = now - _LAST_USED_THROTTLE
        async with self._sessions() as session, session.begin():
            result = await session.execute(
                sa.update(ApiKey)
                .where(
                    ApiKey.prefix == prefix,
                    sa.or_(
                        ApiKey.last_used_at.is_(None),
                        ApiKey.last_used_at < cutoff,
                    ),
                )
                .values(last_used_at=now)
            )
            return cast(CursorResult[Any], result).rowcount or 0

    async def issue(
        self,
        user_id: str,
        *,
        label: str | None = None,
        expires_in_days: int | None = None,
    ) -> str:
        secret = secrets.token_urlsafe(_SECRET_BYTES)
        salt = secrets.token_hex(_SALT_BYTES)
        key_hash = _hash(secret, salt)
        expires_at = (
            datetime.now(UTC) + timedelta(days=expires_in_days)
            if expires_in_days is not None
            else None
        )
        for _ in range(_PREFIX_ATTEMPTS):
            prefix = _generate_prefix()
            try:
                async with self._sessions() as session, session.begin():
                    # Same lock order as principal_for(), on this session (a
                    # nested one would starve the pool) -- matches reconcile() (PR 276).
                    await session.execute(
                        sa.select(User.user_id)
                        .where(User.user_id == user_id)
                        .with_for_update(read=True, key_share=True)
                    )
                    identities = await session.scalars(
                        sa.select(Identity)
                        .where(Identity.user_id == user_id)
                        .order_by(Identity.provider, Identity.subject)
                    )
                    for identity in identities:
                        await identity_lock(
                            session,
                            f"{identity.provider}\n{identity.subject}",
                            shared=True,
                        )
                    if (
                        await DatabasePrincipalRepository._principal(session, user_id)
                        is None
                    ):
                        raise ApiKeyRefused(f"{user_id!r} cannot authenticate")
                    session.add(
                        ApiKey(
                            prefix=prefix,
                            user_id=user_id,
                            salt=salt,
                            key_hash=key_hash,
                            label=label,
                            expires_at=expires_at,
                        )
                    )
            except IntegrityError as exc:
                # 23505 is unique_violation -- the colliding prefix, not an
                # unknown user_id's FK violation, which must still raise.
                if getattr(exc.orig, "sqlstate", None) != "23505":
                    raise
                continue
            return f"{self._key_prefix}{prefix}.{secret}"
        raise RuntimeError("could not allocate a unique API key prefix")

    async def revoke(self, prefix: str) -> bool:
        async with self._sessions() as session, session.begin():
            row = await session.get(ApiKey, prefix)
            if row is None or row.revoked_at is not None:
                return False
            row.revoked_at = datetime.now(UTC)
        return True
