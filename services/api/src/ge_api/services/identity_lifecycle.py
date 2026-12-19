"""WorkOS event reconciliation and explicit existing-owner identity mapping."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any, Literal

import httpx
import sqlalchemy as sa
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables.identity import (
    Identity,
    IdentityDeletion,
    IdentityEventCursor,
    SessionRevocation,
    SessionRevocationCursor,
    User,
)
from ge_api.services.access_looks import (
    chat_parties,
    mark_access_looks,
    run_parties,
)

#: Events one Events API page holds; a shorter page means the feed has run out.
PAGE_SIZE = 100


class DeletedUser(BaseModel):
    """The user ID WorkOS deleted."""

    id: str = Field(pattern=r"^user_[A-Za-z0-9]+$")


class DeletionEvent(BaseModel):
    """A `user.deleted` event from the WorkOS Events API."""

    id: str = Field(pattern=r"^event_[A-Za-z0-9]+$")
    event: Literal["user.deleted"]
    data: DeletedUser
    created_at: datetime

    @field_validator("created_at")
    @classmethod
    def aware_time(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ValueError("Event timestamps require a timezone")
        return value


class RevokedSession(BaseModel):
    """The session ID WorkOS revoked."""

    id: str = Field(pattern=r"^session_[A-Za-z0-9]+$")


class WorkOSApplication(BaseModel):
    """Optional application attribution on a WorkOS event."""

    client_id: str | None = Field(default=None, pattern=r"^client_[A-Za-z0-9]+$")


class SessionRevokedEvent(BaseModel):
    """Use only the WorkOS fields needed for revocation and cursor advancement."""

    model_config = ConfigDict(hide_input_in_errors=True)

    id: str = Field(pattern=r"^event_[A-Za-z0-9]+$")
    event: Literal["session.revoked"]
    data: RevokedSession
    context: WorkOSApplication | None = None

    def may_match_application(self, client_id: str | None) -> bool:
        """Accept unattributed revocations or those for the configured application."""
        event_client = self.context.client_id if self.context is not None else None
        return client_id is not None and (
            event_client is None or event_client == client_id
        )


class OwnerMapping(BaseModel):
    """A WorkOS subject and the GE owner it is mapped to."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    subject: str = Field(pattern=r"^user_[A-Za-z0-9]+$")
    user_id: str = Field(min_length=1, max_length=256)


def _identity_lock(
    key: str | sa.ColumnElement[str], *, shared: bool
) -> sa.Function[Any]:
    """Derive the same transaction lock for both readers and writers of a key."""
    lock = (
        sa.func.pg_advisory_xact_lock_shared
        if shared
        else sa.func.pg_advisory_xact_lock
    )
    return lock(sa.func.hashtextextended(key, 0))


async def identity_lock(
    session: AsyncSession, key: str, *, shared: bool = False
) -> None:
    """Acquire one identity transaction lock."""
    await session.execute(sa.select(_identity_lock(key, shared=shared)))


async def lock_user_identities(session: AsyncSession, user_id: str) -> None:
    """Stabilize mappings, then lock each identity in provider and subject order."""
    await session.execute(
        sa.select(User.user_id)
        .where(User.user_id == user_id)
        .with_for_update(read=True, key_share=True)
    )
    # PostgreSQL locks after sorting. C matches the writers' Python string order.
    await session.execute(
        sa.select(
            _identity_lock(Identity.provider + "\n" + Identity.subject, shared=True)
        )
        .where(Identity.user_id == user_id)
        .order_by(Identity.provider.collate("C"), Identity.subject.collate("C"))
    )


class WorkOSEventFeed:
    """Read account deletion and session revocation pages from WorkOS."""

    def __init__(
        self, api_key: str, *, transport: httpx.AsyncBaseTransport | None = None
    ):
        """Keep the server-side API key and optional HTTP transport."""
        if not api_key:
            raise ValueError("WorkOS Events API key is required")
        self._api_key = api_key
        self._transport = transport

    async def fetch(self, after: str | None) -> list[DeletionEvent]:
        """One Events API page of `user.deleted` events after *after*, oldest first."""
        rows = await self._fetch("user.deleted", after)
        return [DeletionEvent.model_validate(row) for row in rows]

    async def fetch_revocations(self, after: str | None) -> list[SessionRevokedEvent]:
        """One Events API page of `session.revoked` events, oldest first."""
        rows = await self._fetch("session.revoked", after)
        return [SessionRevokedEvent.model_validate(row) for row in rows]

    async def _fetch(self, event: str, after: str | None) -> list[object]:
        """Read a bounded page from the authenticated WorkOS endpoint."""
        params = {"events": event, "limit": str(PAGE_SIZE), "order": "asc"}
        if after:
            params["after"] = after
        async with (
            httpx.AsyncClient(
                transport=self._transport, timeout=10, follow_redirects=False
            ) as client,
            client.stream(
                "GET",
                "https://api.workos.com/events",
                params=params,
                headers={"Authorization": f"Bearer {self._api_key}"},
            ) as response,
        ):
            response.raise_for_status()
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body.extend(chunk)
                if len(body) > 1_000_000:
                    raise ValueError("WorkOS event response exceeds size limit")
        document = json.loads(body)
        rows = document.get("data") if isinstance(document, dict) else None
        if not isinstance(rows, list) or len(rows) > PAGE_SIZE:
            raise ValueError("Invalid WorkOS event response")
        return rows


class IdentityLifecycle:
    def __init__(self, sessions: async_sessionmaker[AsyncSession], provider: str):
        self._sessions = sessions
        self._provider = provider

    async def reconcile(
        self, fetch: Callable[[str | None], Awaitable[list[DeletionEvent]]]
    ) -> int:
        """Apply one page of deletions and return how many events it held."""
        return (await self._page(fetch))[0]

    async def drain(
        self, fetch: Callable[[str | None], Awaitable[list[DeletionEvent]]]
    ) -> int:
        """Apply pages until one is short or leaves the cursor put; return events."""
        read = 0
        while True:
            count, moved = await self._page(fetch)
            read += count
            if count < PAGE_SIZE or not moved:
                return read

    async def drain_revocations(
        self, fetch: Callable[[str | None], Awaitable[list[SessionRevokedEvent]]]
    ) -> int:
        """Apply session events with a cursor independent of account deletions."""
        client_id = self._provider.rsplit(":", 1)[-1]
        read = 0
        while True:
            async with self._sessions() as session:
                cursor = await session.get(SessionRevocationCursor, self._provider)
                after = cursor.event_id if cursor is not None else None
            rows = await fetch(after)
            if not rows:
                return read
            session_ids = sorted(
                {row.data.id for row in rows if row.may_match_application(client_id)}
            )
            latest = rows[-1].id
            async with self._sessions() as session, session.begin():
                if session_ids:
                    await session.execute(
                        insert(SessionRevocation)
                        .values(
                            [
                                {"provider": self._provider, "session_id": sid}
                                for sid in session_ids
                            ]
                        )
                        .on_conflict_do_nothing()
                    )
                # If another pass advanced this cursor from `after`, keep its
                # position. Both pages' idempotent revocations still commit.
                await session.execute(
                    insert(SessionRevocationCursor)
                    .values(provider=self._provider, event_id=latest)
                    .on_conflict_do_update(
                        index_elements=[SessionRevocationCursor.provider],
                        set_={"event_id": latest},
                        where=SessionRevocationCursor.event_id == after,
                    )
                )
            read += len(session_ids)
            if len(rows) < PAGE_SIZE or latest == after:
                return read

    async def session_is_revoked(self, session_id: str) -> bool:
        """Confirm a matching signed hint was applied before acknowledging it."""
        async with self._sessions() as session:
            return (
                await session.get(SessionRevocation, (self._provider, session_id))
                is not None
            )

    async def _page(
        self, fetch: Callable[[str | None], Awaitable[list[DeletionEvent]]]
    ) -> tuple[int, bool]:
        """One page in one transaction: its event count and whether the cursor moved."""
        # Imported here: the board rule's modules read principals through this one.
        from ge_api.services.board_keys import (
            lock_board_keys,
            store_account_board_keys,
        )

        async with self._sessions() as session, session.begin():
            await identity_lock(session, f"workos-deletion-feed\n{self._provider}")
            cursor = await session.get(IdentityEventCursor, self._provider)
            before = cursor.event_id if cursor else None
            rows = await fetch(before)
            ordered = sorted(rows, key=lambda row: row.data.id)
            deleted = sa.select(Identity.user_id).where(
                Identity.provider == self._provider,
                Identity.subject.in_([row.data.id for row in rows]),
            )
            if rows:
                # Accounts before identities, as `map_owners` holds them: a tombstone
                # rewrites its account's stored keys (`services/user_permissions.py`).
                await session.execute(
                    sa.select(User.user_id)
                    .where(User.user_id.in_(deleted))
                    .order_by(User.user_id)
                    .with_for_update(read=True, key_share=True)
                )
            for row in ordered:
                await identity_lock(session, f"{self._provider}\n{row.data.id}")
            if rows:
                # Locked before the tombstones: an emptied list drops its account's keys
                # in that statement, rows a key write in flight may be about to delete.
                await lock_board_keys(session)
                # One statement, so its trigger locks the page's accounts in id order.
                await session.execute(
                    insert(IdentityDeletion)
                    .values(
                        [
                            {
                                "provider": self._provider,
                                "subject": row.data.id,
                                "event_id": row.id,
                                "deleted_at": row.created_at,
                            }
                            for row in ordered
                        ]
                    )
                    .on_conflict_do_nothing()
                )
                # A tombstone sends no event to the runs and chats its account is on.
                await mark_access_looks(
                    session, runs=run_parties(deleted), chats=chat_parties(deleted)
                )
                # A page's keys read its owner's stored keys, which a tombstone empties;
                # read under the subject locks, so an owner mapped just before is here.
                owners = sorted(set(await session.scalars(deleted)))
                await store_account_board_keys(session, *owners)
            if cursor is None:
                cursor = IdentityEventCursor(provider=self._provider)
                session.add(cursor)
            if rows:
                cursor.event_id = rows[-1].id
            cursor.checked_at = datetime.now(UTC)
            return len(rows), bool(rows) and rows[-1].id != before

    async def map_owners(
        self, rows: list[OwnerMapping], *, apply: bool = False
    ) -> list[str]:
        if len({row.subject for row in rows}) != len(rows):
            raise ValueError("Duplicate subjects in mapping")
        if len({row.user_id for row in rows}) != len(rows):
            raise ValueError(
                "Multiple subjects for an owner require a separate linking review"
            )
        results: list[str] = []
        async with self._sessions() as session, session.begin():
            for user_id in sorted(row.user_id for row in rows):
                await session.execute(
                    sa.select(User).where(User.user_id == user_id).with_for_update()
                )
            for row in sorted(rows, key=lambda row: row.subject):
                await identity_lock(session, f"{self._provider}\n{row.subject}")
                if await session.get(IdentityDeletion, (self._provider, row.subject)):
                    raise ValueError(f"Deleted subject: {row.subject}")
                user = await session.get(User, row.user_id)
                if user is None:
                    raise ValueError(f"Unknown GE owner: {row.user_id}")
                identity = await session.get(Identity, (self._provider, row.subject))
                if identity and identity.user_id != row.user_id:
                    raise ValueError(
                        f"Subject already belongs to another owner: {row.subject}"
                    )
                other = await session.scalar(
                    sa.select(Identity.subject)
                    .where(
                        Identity.provider == self._provider,
                        Identity.user_id == row.user_id,
                        Identity.subject != row.subject,
                    )
                    .limit(1)
                )
                if other:
                    raise ValueError(
                        f"Owner already has another identity: {row.user_id}"
                    )
                results.append("existing" if identity else "add")
                if apply and not identity:
                    session.add(
                        Identity(
                            provider=self._provider,
                            subject=row.subject,
                            user_id=row.user_id,
                        )
                    )
            return results
