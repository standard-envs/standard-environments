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

from ge_api.db.tables.identity import ApiKey, ApiKeyEvent
from ge_api.services.identity import DatabasePrincipalRepository
from ge_core.ports.identity import Principal, PrincipalRepository

_SECRET_BYTES = 32
_SALT_BYTES = 16
#: Collision odds at 6 raw bytes (12 hex chars) are negligible;
#: retried anyway so a collision is a retry, never a 500.
_PREFIX_ATTEMPTS = 5
#: `last_used_at` is a health signal, not an audit log -- one write per
#: window keeps a hot CLI key from writing on every single request.
_LAST_USED_THROTTLE = timedelta(minutes=5)
#: Self-service bounds (TM-01): live keys one user may hold, and keys made per hour.
MAX_ACTIVE_KEYS = 10
MAX_KEYS_PER_HOUR = 5
_RATE_WINDOW = timedelta(hours=1)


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


class ApiKeyLimited(ApiKeyRefused):
    """Self-service issuance refused by the active-key cap or the hourly rate."""

    def __init__(self, message: str, *, rate: bool) -> None:
        """Carry whether the hourly rate (429) or the active cap (409) refused it."""
        super().__init__(message)
        self.rate = rate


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
                    # Locked on this session, never a nested one (PR 276).
                    if (
                        await DatabasePrincipalRepository.locked_principal(
                            session, user_id
                        )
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
                    session.add(_event(prefix, user_id, "created", "operator"))
            except IntegrityError as exc:
                # 23505 is unique_violation -- the colliding prefix, not an
                # unknown user_id's FK violation, which must still raise.
                if getattr(exc.orig, "sqlstate", None) != "23505":
                    raise
                continue
            return f"{self._key_prefix}{prefix}.{secret}"
        raise RuntimeError("could not allocate a unique API key prefix")

    async def revoke(self, prefix: str) -> bool:
        """Revoke a live key for the operator CLI; False if unknown or revoked."""
        async with self._sessions() as session, session.begin():
            # Locked and rechecked as in revoke_own_key: one revocation, one audit row.
            row = await session.scalar(
                sa.select(ApiKey).where(ApiKey.prefix == prefix).with_for_update()
            )
            if row is None or row.revoked_at is not None:
                return False
            row.revoked_at = datetime.now(UTC)
            session.add(_event(prefix, row.user_id, "revoked", "operator"))
        return True


def _event(prefix: str, user_id: str, action: str, actor: str) -> ApiKeyEvent:
    """The audit row for one create or revoke."""
    return ApiKeyEvent(prefix=prefix, user_id=user_id, action=action, actor=actor)


async def list_own_keys(session: AsyncSession, user_id: str) -> list[ApiKey]:
    """*user_id*'s live keys, newest first; the live cap bounds the list."""
    now = datetime.now(UTC)
    rows = await session.scalars(
        sa.select(ApiKey)
        .where(
            ApiKey.user_id == user_id,
            ApiKey.revoked_at.is_(None),
            sa.or_(ApiKey.expires_at.is_(None), ApiKey.expires_at > now),
        )
        .order_by(ApiKey.created_at.desc(), ApiKey.prefix)
    )
    return list(rows)


async def issue_own_key(
    session: AsyncSession,
    user_id: str,
    *,
    key_prefix: str,
    label: str,
    expires_in_days: int | None,
) -> tuple[ApiKey, str]:
    """Issue a key for its owner from Settings: capped, rate-limited and audited.

    A per-user advisory lock serializes one user's creates, so the counts hold."""
    if await DatabasePrincipalRepository.locked_principal(session, user_id) is None:
        raise ApiKeyRefused(f"{user_id!r} cannot authenticate")
    await session.execute(
        sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"),
        {"scope": f"ge:api-key-issue:{user_id}"},
    )
    now = datetime.now(UTC)
    active, recent = (
        await session.execute(
            sa.select(
                sa.func.count().filter(
                    ApiKey.revoked_at.is_(None),
                    sa.or_(ApiKey.expires_at.is_(None), ApiKey.expires_at > now),
                ),
                sa.func.count().filter(ApiKey.created_at > now - _RATE_WINDOW),
            ).where(
                ApiKey.user_id == user_id,
                # Keys the platform issued, job keys among them, are not owner creates.
                ~sa.exists().where(
                    ApiKeyEvent.prefix == ApiKey.prefix,
                    ApiKeyEvent.action == "created",
                    ApiKeyEvent.actor == "operator",
                ),
            )
        )
    ).one()
    if active >= MAX_ACTIVE_KEYS:
        raise ApiKeyLimited(
            f"you hold {MAX_ACTIVE_KEYS} active keys; revoke one first", rate=False
        )
    if recent >= MAX_KEYS_PER_HOUR:
        raise ApiKeyLimited(
            f"at most {MAX_KEYS_PER_HOUR} keys an hour; try again later", rate=True
        )
    return await _allocate(
        session,
        user_id,
        key_prefix=key_prefix,
        label=label,
        expires_at=(
            now + timedelta(days=expires_in_days)
            if expires_in_days is not None
            else None
        ),
        actor="owner",
    )


async def issue_job_key(
    session: AsyncSession,
    user_id: str,
    *,
    key_prefix: str,
    label: str,
    expires_at: datetime,
) -> tuple[ApiKey, str]:
    """A key the platform issues *user_id* for one job and revokes when it ends;
    outside the owner's cap and rate, audited as the operator's."""
    if await DatabasePrincipalRepository.locked_principal(session, user_id) is None:
        raise ApiKeyRefused(f"{user_id!r} cannot authenticate")
    return await _allocate(
        session,
        user_id,
        key_prefix=key_prefix,
        label=label,
        expires_at=expires_at,
        actor="operator",
    )


async def revoke_job_key(session: AsyncSession, prefix: str) -> bool:
    """Revoke a job's key by prefix; False when it is unknown or already revoked."""
    row = await session.scalar(
        sa.select(ApiKey).where(ApiKey.prefix == prefix).with_for_update()
    )
    if row is None or row.revoked_at is not None:
        return False
    row.revoked_at = datetime.now(UTC)
    session.add(_event(prefix, row.user_id, "revoked", "operator"))
    await session.flush()
    return True


async def _allocate(
    session: AsyncSession,
    user_id: str,
    *,
    key_prefix: str,
    label: str,
    expires_at: datetime | None,
    actor: str,
) -> tuple[ApiKey, str]:
    """Insert one key row under a fresh unique prefix and its audit row; return it
    with the whole key, which exists nowhere else."""
    secret = secrets.token_urlsafe(_SECRET_BYTES)
    salt = secrets.token_hex(_SALT_BYTES)
    for _ in range(_PREFIX_ATTEMPTS):
        row = ApiKey(
            prefix=_generate_prefix(),
            user_id=user_id,
            salt=salt,
            key_hash=_hash(secret, salt),
            label=label,
            expires_at=expires_at,
        )
        try:
            async with session.begin_nested():
                session.add(row)
                await session.flush()
        except IntegrityError as exc:
            if getattr(exc.orig, "sqlstate", None) != "23505":
                raise
            continue
        session.add(_event(row.prefix, user_id, "created", actor))
        await session.flush()
        return row, f"{key_prefix}{row.prefix}.{secret}"
    raise RuntimeError("could not allocate a unique API key prefix")


async def revoke_own_key(session: AsyncSession, user_id: str, prefix: str) -> bool:
    """Revoke one of *user_id*'s live keys; False when not theirs or already gone."""
    row = await session.scalar(
        sa.select(ApiKey)
        .where(ApiKey.prefix == prefix, ApiKey.user_id == user_id)
        .with_for_update()
    )
    if row is None or row.revoked_at is not None:
        return False
    row.revoked_at = datetime.now(UTC)
    session.add(_event(prefix, user_id, "revoked", "owner"))
    await session.flush()
    return True
