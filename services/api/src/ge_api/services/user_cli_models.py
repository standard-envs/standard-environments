"""Read and write `user_cli_models`: readers enqueue listings, the main VM's
sweep claims and records them, and credential changes drop stale entries."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ge_api.db.clock import database_now
from ge_api.db.tables.identity import User
from ge_api.db.tables.user_cli_models import UserCliModels
from ge_core.ports.model_gateway import CatalogUnavailableReason

__all__ = [
    "last_attempt",
    "LISTING_TIMED_OUT",
    "ListingClaim",
    "claim_listings",
    "drop_credential_listings",
    "listings_waiting",
    "next_listing_delay",
    "read_listing",
    "record_listing",
    "request_listing",
    "request_relisting",
]

#: The reason recorded when every claim of a request expired without a result.
LISTING_TIMED_OUT = CatalogUnavailableReason.LISTING_TIMED_OUT.value


@dataclass(frozen=True, slots=True)
class ListingClaim:
    """One leased request the sweep must list and then record."""

    user_id: str
    harness: str
    credential_id: UUID
    version: str
    attempts: int


def _entry(
    *,
    models: Sequence[dict[str, Any]],
    reason: str | None,
    reported_version: str | None,
    listed_at: datetime,
) -> dict[str, Any]:
    """One sign-in's listing at one version, as stored in `versions`."""
    return {
        "models": list(models),
        "listed_at": listed_at.isoformat(),
        "reason": reason,
        "reported_version": reported_version,
    }


def _with_entry(
    versions: dict[str, Any], version: str, credential_id: str, entry: dict[str, Any]
) -> dict[str, Any]:
    """`versions` with this sign-in's entry at `version` set, the rest untouched."""
    return {**versions, version: {**versions.get(version, {}), credential_id: entry}}


def _checked(entry: dict[str, Any], now: datetime) -> dict[str, Any]:
    """A kept list stamped with this failed attempt, so readers wait to ask again."""
    return {**entry, "checked_at": now.isoformat()}


def _kept_list(
    versions: dict[str, Any], version: str, credential_id: str
) -> tuple[str, dict[str, Any]] | None:
    """The list a failure at `version` would keep: its own, else the sign-in's newest
    good list at another release, since a relist may be asked under a new release."""
    own = versions.get(version, {}).get(credential_id)
    if own is not None and own["models"]:
        return version, own
    good = [
        (listed, sign_ins[credential_id])
        for listed, sign_ins in versions.items()
        if credential_id in sign_ins and sign_ins[credential_id]["models"]
    ]
    return max(good, key=lambda item: item[1]["listed_at"]) if good else None


def _keeps_last_list(previous: dict[str, Any] | None, reason: str | None) -> bool:
    """True when a failed result leaves the last good list in place; a dead sign-in
    replaces it, since the user has to act on that."""
    return (
        reason is not None
        and reason != CatalogUnavailableReason.CREDENTIAL_UNUSABLE.value
        and previous is not None
        and bool(previous["models"])
    )


def _serves(request: dict[str, Any], credential_id: UUID) -> bool:
    """True when `request` is this sign-in's; one listing of the CLI the main VM
    baked answers every version a card asked for (plan revision 2026-10-02)."""
    return request["credential_id"] == str(credential_id)


def last_attempt(entry: dict[str, Any]) -> datetime:
    """When this entry was last listed or, for a kept list, last tried."""
    return datetime.fromisoformat(entry.get("checked_at") or entry["listed_at"])


async def _locked_row(
    session: AsyncSession, *, user_id: str, harness: str, create: bool
) -> UserCliModels | None:
    """The row under `FOR UPDATE`, re-read past the identity map; with `create`,
    an empty row is inserted first so concurrent first writers share it."""
    if create:
        await session.execute(
            insert(UserCliModels)
            .values(user_id=user_id, harness=harness)
            .on_conflict_do_nothing(index_elements=["user_id", "harness"])
        )
    return await session.scalar(
        sa.select(UserCliModels)
        .where(UserCliModels.user_id == user_id, UserCliModels.harness == harness)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


async def read_listing(
    session: AsyncSession, *, user_id: str, harness: str
) -> UserCliModels | None:
    """The user's row for `harness`, or None; a plain read with no lock."""
    return await session.scalar(
        sa.select(UserCliModels)
        .where(UserCliModels.user_id == user_id, UserCliModels.harness == harness)
        .execution_options(populate_existing=True)
    )


async def request_listing(
    session: AsyncSession,
    *,
    user_id: str,
    harness: str,
    credential_id: UUID,
    version: str,
) -> bool:
    """Queue a listing for this sign-in, noting `version`; False when one is already
    queued for it. Takes the row `FOR UPDATE`, creating it if absent."""
    row = await _locked_row(session, user_id=user_id, harness=harness, create=True)
    assert row is not None
    if any(_serves(r, credential_id) for r in row.requested):
        return False
    now = await database_now(session)
    row.requested = [
        *row.requested,
        {
            "credential_id": str(credential_id),
            "version": version,
            "requested_at": now.isoformat(),
            "claimed_until": None,
            "attempts": 0,
        },
    ]
    row.updated_at = now
    await session.flush()
    return True


async def record_listing(
    session: AsyncSession,
    *,
    user_id: str,
    harness: str,
    credential_id: UUID,
    version: str,
    models: Sequence[dict[str, Any]],
    reason: str | None,
    reported_version: str | None,
) -> None:
    """Store this sign-in's list at `version` (a failure keeps a good list) and drop
    its queued request; takes the row `FOR UPDATE`, after any credential lock."""
    row = await _locked_row(session, user_id=user_id, harness=harness, create=True)
    assert row is not None
    now = await database_now(session)
    entry = _entry(
        models=models, reason=reason, reported_version=reported_version, listed_at=now
    )
    kept = _kept_list(row.versions, version, str(credential_id))
    if kept is not None and _keeps_last_list(kept[1], reason):
        row.versions = _with_entry(
            row.versions, kept[0], str(credential_id), _checked(kept[1], now)
        )
    else:
        row.versions = _with_entry(row.versions, version, str(credential_id), entry)
    row.requested = [r for r in row.requested if not _serves(r, credential_id)]
    row.updated_at = now
    await session.flush()


def _unleased_request(now: datetime) -> sa.TextClause:
    """SQL true when a `candidate` row holds a request with no live lease at *now*."""
    return sa.text("""EXISTS (
        SELECT 1 FROM jsonb_array_elements(candidate.requested) request
        WHERE (request->>'claimed_until')::timestamptz IS NULL
        OR (request->>'claimed_until')::timestamptz <= :listing_now
    )""").bindparams(sa.bindparam("listing_now", now, type_=sa.DateTime(timezone=True)))


async def listings_waiting(session: AsyncSession) -> bool:
    """Whether any request has no live lease, so a claim pass owes it a turn."""
    candidate = aliased(UserCliModels, name="candidate")
    waiting = (
        sa.exists()
        .select_from(candidate)
        .where(candidate.requested != sa.text("'[]'::jsonb"))
        .where(_unleased_request(await database_now(session)))
    )
    return bool(await session.scalar(sa.select(waiting)))


async def claim_listings(
    session: AsyncSession,
    *,
    lease: timedelta,
    limit: int,
    max_attempts: int = 2,
) -> list[ListingClaim]:
    """Lease one request per principal with no active lease, up to `limit`."""
    now = await database_now(session)
    candidate = aliased(UserCliModels, name="candidate")
    eligible = (
        sa.select(
            candidate.user_id,
            candidate.harness,
            candidate.updated_at,
            sa.func.row_number()
            .over(
                partition_by=candidate.user_id,
                order_by=(candidate.updated_at, candidate.harness),
            )
            .label("position"),
        )
        .where(candidate.requested != sa.text("'[]'::jsonb"))
        .where(_unleased_request(now))
        .where(
            sa.text("""NOT EXISTS (
                SELECT 1 FROM user_cli_models held,
                LATERAL jsonb_array_elements(held.requested) active
                WHERE held.user_id = candidate.user_id
                AND (active->>'claimed_until')::timestamptz > :listing_now
            )""").bindparams(
                sa.bindparam("listing_now", now, type_=sa.DateTime(timezone=True))
            )
        )
        .subquery()
    )
    # Lock principals before a fresh snapshot; the ranked query can go stale.
    # NO KEY UPDATE leaves foreign-key checks for new CLI rows unblocked.
    principals = list(
        await session.scalars(
            sa.select(User.user_id)
            .join(
                eligible,
                sa.and_(User.user_id == eligible.c.user_id, eligible.c.position == 1),
            )
            .order_by(eligible.c.updated_at, User.user_id, eligible.c.harness)
            .limit(limit)
            .with_for_update(of=User, key_share=True, skip_locked=True)
        )
    )
    if not principals:
        return []
    now = await database_now(session)
    rows = list(
        await session.scalars(
            sa.select(UserCliModels)
            .join(
                eligible,
                sa.and_(
                    UserCliModels.user_id == eligible.c.user_id,
                    UserCliModels.harness == eligible.c.harness,
                    eligible.c.position == 1,
                ),
            )
            .where(UserCliModels.user_id.in_(principals))
            .order_by(
                UserCliModels.updated_at, UserCliModels.user_id, UserCliModels.harness
            )
            .limit(limit)
            .with_for_update(of=UserCliModels, skip_locked=True)
            .params(listing_now=now)
            .execution_options(populate_existing=True)
        )
    )
    claims: list[ListingClaim] = []
    for row in rows:
        # A concurrent writer may commit after the query's snapshot but before its lock.
        if any(
            request["claimed_until"] is not None
            and datetime.fromisoformat(request["claimed_until"]) > now
            for request in row.requested
        ):
            continue
        kept: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        claimed_row = False
        for request in row.requested:
            leased = request["claimed_until"]
            if (
                claimed_row
                or len(claims) >= limit
                or (leased is not None and datetime.fromisoformat(leased) > now)
            ):
                kept.append(request)
            elif request["attempts"] >= max_attempts:
                failed.append(request)
            else:
                attempts = request["attempts"] + 1
                kept.append(
                    {
                        **request,
                        "claimed_until": (now + lease).isoformat(),
                        "attempts": attempts,
                    }
                )
                claims.append(
                    ListingClaim(
                        user_id=row.user_id,
                        harness=row.harness,
                        credential_id=UUID(request["credential_id"]),
                        version=request["version"],
                        attempts=attempts,
                    )
                )
                claimed_row = True
        versions = dict(row.versions)
        for request in failed:
            last = _kept_list(versions, request["version"], request["credential_id"])
            if last is not None and _keeps_last_list(last[1], LISTING_TIMED_OUT):
                versions = _with_entry(
                    versions, last[0], request["credential_id"], _checked(last[1], now)
                )
                continue
            timed_out = _entry(
                models=(),
                reason=LISTING_TIMED_OUT,
                reported_version=None,
                listed_at=now,
            )
            versions = _with_entry(
                versions, request["version"], request["credential_id"], timed_out
            )
        if kept != row.requested or failed:
            row.requested = kept
            row.versions = versions
            row.updated_at = now
    await session.flush()
    return claims


async def next_listing_delay(session: AsyncSession) -> float | None:
    """Read the earliest pending request's lease deadline; contention must retry."""
    deadline = sa.literal_column(
        "COALESCE((SELECT max((active->>'claimed_until')::timestamptz) "
        "FROM user_cli_models held, "
        "LATERAL jsonb_array_elements(held.requested) active "
        "WHERE held.user_id = user_cli_models.user_id "
        "AND (active->>'claimed_until')::timestamptz > clock_timestamp()), "
        "(SELECT min(COALESCE((request->>'claimed_until')::timestamptz, "
        "clock_timestamp())) FROM "
        "jsonb_array_elements(user_cli_models.requested) request))",
        type_=sa.DateTime(timezone=True),
    )
    delay = await session.scalar(
        sa.select(sa.extract("epoch", deadline - sa.func.clock_timestamp()))
        .select_from(UserCliModels)
        .join(User, User.user_id == UserCliModels.user_id)
        .where(UserCliModels.requested != sa.text("'[]'::jsonb"))
        .order_by(deadline, UserCliModels.user_id, UserCliModels.harness)
        .limit(1)
        # NOWAIT backs off on locked principals or requests; SKIP LOCKED
        # misses an unchanged unlock, while a plain read spins.
        .with_for_update(of=(User, UserCliModels), key_share=True, nowait=True)
    )
    return max(0.0, float(delay)) if delay is not None else None


async def drop_credential_listings(
    session: AsyncSession, *, user_id: str, credential_id: UUID
) -> None:
    """Remove a sign-in's lists and requests from every one of the user's rows.
    Locks those rows `FOR UPDATE` in primary-key order."""
    key = str(credential_id)
    rows = await session.scalars(
        sa.select(UserCliModels)
        .where(UserCliModels.user_id == user_id)
        .order_by(UserCliModels.harness)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    for row in rows:
        versions = {
            version: {k: v for k, v in sign_ins.items() if k != key}
            for version, sign_ins in row.versions.items()
        }
        versions = {
            version: entries for version, entries in versions.items() if entries
        }
        requested = [r for r in row.requested if r["credential_id"] != key]
        if versions != row.versions or requested != row.requested:
            row.versions = versions
            row.requested = requested
            row.updated_at = await database_now(session)
    await session.flush()


async def request_relisting(
    session: AsyncSession, *, user_id: str, credential_id: UUID
) -> list[tuple[str, str]]:
    """Queue one fresh listing per CLI this sign-in has a list for, noting its newest
    listed version; returns the `(harness, version)` pairs queued."""
    # Reviewed (L4 #10): a sign-in with no stored list is skipped on purpose. Its
    # first read already queued the listing (`user_listed_catalog`), so a refresh
    # has nothing to add; queuing here would only guess a version for it.
    key = str(credential_id)
    listed: list[tuple[str, str]] = []
    for row in await session.scalars(
        sa.select(UserCliModels)
        .where(UserCliModels.user_id == user_id)
        .order_by(UserCliModels.harness)
    ):
        mine = {v: s[key] for v, s in row.versions.items() if key in s}
        if mine:
            newest = max(mine, key=lambda version: mine[version]["listed_at"])
            listed.append((row.harness, newest))
    for harness, version in listed:
        await request_listing(
            session,
            user_id=user_id,
            harness=harness,
            credential_id=credential_id,
            version=version,
        )
    return listed
