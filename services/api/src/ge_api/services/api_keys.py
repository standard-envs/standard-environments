"""Durable, hashed API keys (SPEC 402): issue, authenticate, revoke."""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import secrets
from datetime import UTC, datetime, timedelta
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables import TraceFolder, User
from ge_api.db.tables.gateway_routes import SeKeyAccess
from ge_api.db.tables.identity import ApiKey, ApiKeyEvent
from ge_api.schemas import ApiKeyRead
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.last_used import LAST_USED_WINDOW, stamp_last_used
from ge_api.services.se_key_access import se_key_reaches_models_expr
from ge_core.ports.identity import Principal

_SECRET_BYTES = 32
_SALT_BYTES = 16
#: Collision odds at 6 raw bytes (12 hex chars) are negligible;
#: retried anyway so a collision is a retry, never a 500.
_PREFIX_ATTEMPTS = 5
#: Self-service bound (TM-01): keys one user may make per hour.
MAX_KEYS_PER_HOUR = 5
_RATE_WINDOW = timedelta(hours=1)


def _hash(secret: str, salt: str) -> str:
    return hashlib.sha256((salt + secret).encode()).hexdigest()


def _generate_prefix() -> str:
    # Hex only: a url-safe prefix can start with '-', which argparse rejects
    # as an option when an operator passes it to `api-key revoke` (PR 276).
    return secrets.token_hex(6)


def _new_secret() -> tuple[str, str]:
    """A fresh key secret and the salt its hash is stored under."""
    return secrets.token_urlsafe(_SECRET_BYTES), secrets.token_hex(_SALT_BYTES)


def _key_row(
    user_id: str,
    secret: str,
    salt: str,
    *,
    label: str | None,
    expires_at: datetime | None,
    workflow_id: UUID | None = None,
) -> ApiKey:
    """*user_id*'s row for *secret* under a fresh prefix; a prefix collision retries
    with another row, and each caller keeps its own transaction and audit."""
    return ApiKey(
        prefix=_generate_prefix(),
        user_id=user_id,
        workflow_id=workflow_id,
        salt=salt,
        key_hash=_hash(secret, salt),
        label=label,
        expires_at=expires_at,
    )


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
    """Self-service issuance refused by the hourly rate."""


class ApiKeyWorkflowNotFound(Exception):
    """The named workflow does not exist or is not owned by the caller."""


def _live_key_at(now: datetime | sa.ColumnElement[datetime]) -> sa.ColumnElement[bool]:
    """Whether a key is neither revoked nor expired at the check time."""
    return sa.and_(
        ApiKey.revoked_at.is_(None),
        sa.or_(ApiKey.expires_at.is_(None), ApiKey.expires_at > now),
    )


class ApiKeyRepository:
    """Issue, authenticate and revoke API keys through the application's sessions."""

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        *,
        key_prefix: str = "ge-sk-",
    ) -> None:
        """Keep the session factory and configured key prefix."""
        self._sessions = sessions
        self._key_prefix = key_prefix

    async def authenticate(self, presented: str) -> Principal | None:
        """Verify the key and read its owner's current principal on one checkout."""
        parsed = _parse(presented, self._key_prefix)
        if parsed is None:
            return None
        prefix, secret = parsed
        async with self._sessions() as session, session.begin():
            row = await session.scalar(
                sa.select(ApiKey).where(
                    ApiKey.prefix == prefix, _live_key_at(sa.func.statement_timestamp())
                )
            )
            if row is None or not hmac.compare_digest(
                _hash(secret, row.salt), row.key_hash
            ):
                return None
            # Review (2026-11-19), shown invalid: main wires only
            # DatabasePrincipalRepository. Its principal_for calls this method in a
            # new session. Reusing this session keeps the lookup on one checkout.
            principal = await DatabasePrincipalRepository.locked_principal(
                session, row.user_id
            )
            now = datetime.now(UTC)
            if row.last_used_at is None or now - row.last_used_at >= LAST_USED_WINDOW:
                with contextlib.suppress(Exception):
                    async with session.begin_nested():
                        await self._touch_last_used(session, prefix, now)
            return principal

    @staticmethod
    async def _touch_last_used(
        session: AsyncSession, prefix: str, now: datetime
    ) -> int:
        """Update usage for a live cold key only when its row lock is available."""
        live = _live_key_at(sa.func.statement_timestamp())
        # The request holds identity locks. Skip a key-row holder such as revoke.
        lockable = (
            sa.select(ApiKey.prefix)
            .where(ApiKey.prefix == prefix, live)
            .with_for_update(key_share=True, skip_locked=True)
            .scalar_subquery()
        )
        return int(
            await stamp_last_used(
                session,
                ApiKey.last_used_at,
                sa.and_(ApiKey.prefix == lockable, live),
                now,
            )
        )

    async def issue(
        self,
        user_id: str,
        *,
        label: str | None = None,
        expires_in_days: int | None = None,
    ) -> str:
        secret, salt = _new_secret()
        expires_at = (
            datetime.now(UTC) + timedelta(days=expires_in_days)
            if expires_in_days is not None
            else None
        )
        for _ in range(_PREFIX_ATTEMPTS):
            row = _key_row(user_id, secret, salt, label=label, expires_at=expires_at)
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
                    session.add(row)
                    session.add(_event(row.prefix, user_id, "created", "operator"))
            except IntegrityError as exc:
                # 23505 is unique_violation -- the colliding prefix, not an
                # unknown user_id's FK violation, which must still raise.
                if getattr(exc.orig, "sqlstate", None) != "23505":
                    raise
                continue
            return f"{self._key_prefix}{row.prefix}.{secret}"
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


def api_key_read(
    row: ApiKey, key_prefix: str, *, reaches_models: bool = False
) -> ApiKeyRead:
    """Build the public `ApiKeyRead` projection from an `ApiKey` row."""
    return ApiKeyRead(
        prefix=row.prefix,
        starts_with=f"{key_prefix}{row.prefix}",
        label=row.label,
        workflow_id=row.workflow_id,
        created_at=row.created_at,
        last_used_at=row.last_used_at,
        expires_at=row.expires_at,
        revoked_at=row.revoked_at,
        reaches_models=reaches_models,
    )


async def _require_owned_workflow(
    session: AsyncSession,
    user_id: str,
    workflow_id: UUID,
    *,
    for_key_share: bool = False,
) -> None:
    """Ensure *workflow_id* exists and is owned by *user_id*, optionally locking it."""
    stmt = sa.select(TraceFolder.folder_id).where(
        TraceFolder.folder_id == workflow_id,
        TraceFolder.owner_id == user_id,
    )
    if for_key_share:
        stmt = stmt.with_for_update(read=True, key_share=True)
    if await session.scalar(stmt) is None:
        raise ApiKeyWorkflowNotFound("Workflow not found")


async def _list_keys_with_gateway_access(
    session: AsyncSession, user_id: str, *, workflow_id: UUID | None = None
) -> list[tuple[ApiKey, bool]]:
    """*user_id*'s live keys, optionally scoped to *workflow_id*, newest first."""
    now = datetime.now(UTC)
    stmt = (
        sa.select(
            ApiKey,
            se_key_reaches_models_expr(now).label("reaches_models"),
        )
        .join(User, User.user_id == ApiKey.user_id)
        .outerjoin(SeKeyAccess, SeKeyAccess.prefix == ApiKey.prefix)
        .where(ApiKey.user_id == user_id, _live_key_at(now))
    )
    if workflow_id is not None:
        stmt = stmt.where(ApiKey.workflow_id == workflow_id)
    rows = (
        await session.execute(stmt.order_by(ApiKey.created_at.desc(), ApiKey.prefix))
    ).all()
    return [(row, bool(reaches)) for row, reaches in rows]


async def list_own_keys_with_gateway_access(
    session: AsyncSession, user_id: str
) -> list[tuple[ApiKey, bool]]:
    """*user_id*'s live keys, newest first, paired with gateway model readiness."""
    return await _list_keys_with_gateway_access(session, user_id)


async def list_workflow_keys_with_gateway_access(
    session: AsyncSession, user_id: str, workflow_id: UUID
) -> list[tuple[ApiKey, bool]]:
    """Owner-only live keys mapped to *workflow_id*, newest first."""
    await _require_owned_workflow(session, user_id, workflow_id)
    return await _list_keys_with_gateway_access(
        session, user_id, workflow_id=workflow_id
    )


async def issue_own_key(
    session: AsyncSession,
    user_id: str,
    *,
    key_prefix: str,
    label: str,
    expires_in_days: int | None,
    workflow_id: UUID | None = None,
) -> tuple[ApiKey, str]:
    """Issue a key for its owner from Settings: rate-limited and audited.

    A per-user advisory lock serializes one user's creates, so the count holds."""
    if await DatabasePrincipalRepository.locked_principal(session, user_id) is None:
        raise ApiKeyRefused(f"{user_id!r} cannot authenticate")
    if workflow_id is not None:
        await _require_owned_workflow(session, user_id, workflow_id, for_key_share=True)
    await session.execute(
        sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"),
        {"scope": f"ge:api-key-issue:{user_id}"},
    )
    now = datetime.now(UTC)
    recent = (
        await session.execute(
            sa.select(sa.func.count()).where(
                ApiKey.user_id == user_id, ApiKey.created_at > now - _RATE_WINDOW
            )
        )
    ).scalar_one()
    if recent >= MAX_KEYS_PER_HOUR:
        raise ApiKeyLimited(
            f"at most {MAX_KEYS_PER_HOUR} keys an hour; try again later"
        )
    secret, salt = _new_secret()
    expires_at = (
        now + timedelta(days=expires_in_days) if expires_in_days is not None else None
    )
    for _ in range(_PREFIX_ATTEMPTS):
        row = _key_row(
            user_id,
            secret,
            salt,
            label=label,
            expires_at=expires_at,
            workflow_id=workflow_id,
        )
        try:
            async with session.begin_nested():
                session.add(row)
                await session.flush()
        except IntegrityError as exc:
            if getattr(exc.orig, "sqlstate", None) != "23505":
                raise
            continue
        session.add(_event(row.prefix, user_id, "created", "owner"))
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
