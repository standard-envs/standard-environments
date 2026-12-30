"""Read and write `user_cli_models`: one list per user, CLI and credential kind.
Sign-in events and the start pass queue listings, which the sweep claims and records."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ge_api.db.clock import database_now
from ge_api.db.tables.credentials import UserCredential
from ge_api.db.tables.identity import User
from ge_api.db.tables.user_cli_models import UserCliModels
from ge_api.services.harness_releases import is_cataloged, newest_release
from ge_cli_core.models.model_providers import MODEL_PROVIDERS, ModelProvider
from ge_core.cli_listing import ListingCause, listing_provider_id, listing_row
from ge_core.harbor.harness_releases import harness_release
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.ports.model_gateway import (
    CatalogUnavailableReason,
    retryable_catalog_failure,
)

__all__ = [
    "asks_for",
    "LISTING_TIMED_OUT",
    "UNVERSIONED",
    "ListingClaim",
    "ListingGroup",
    "ListingVersionRefused",
    "bound_catalog_fields",
    "claim_listings",
    "drop_listing_group",
    "forget_sign_in",
    "group_entries",
    "group_key",
    "last_attempt",
    "last_listed_with",
    "legacy_request_sign_ins",
    "listing_groups",
    "listing_key",
    "listing_sign_in",
    "next_listing_delay",
    "read_listing",
    "record_listing",
    "request_covers",
    "request_listing",
    "request_sign_in_listings",
    "request_unlisted_groups",
    "unusable_sign_ins",
]

#: The reason recorded when every claim of a request expired without a result.
LISTING_TIMED_OUT = CatalogUnavailableReason.LISTING_TIMED_OUT.value
#: The version key of a list that does not vary by CLI version (Claude's API).
UNVERSIONED = "*"


class ListingVersionRefused(ValueError):
    """A picked version that is not a cataloged release of the CLI."""


@dataclass(frozen=True, slots=True)
class ListingGroup:
    """One user's list of one CLI for one credential kind, shared by its sign-ins, or
    for one key when the row lists each on its own (`ListingRow.per_credential`)."""

    # Review (PR 2579): current per-key writers supply sign_in; an outgoing old
    # writer's kind-only entry is recovered by the next worker start pass.
    user_id: str
    harness: str
    kind: CredentialKind
    #: The one key a per-credential row lists; None for a kind's shared group.
    sign_in: UUID | None = field(default=None, kw_only=True)

    @property
    def key(self) -> str:
        """The `versions` key of this group's entries."""
        return group_key(self.kind, self.sign_in)


@dataclass(frozen=True, slots=True)
class ListingClaim(ListingGroup):
    """One leased group listing the sweep must run and then record."""

    version: str
    attempts: int
    #: When its request was queued; with `attempts`, it names the lease this claim took.
    requested_at: str
    #: The sign-ins whose events queued it, tried first in the order they asked.
    asked: tuple[UUID, ...] = ()


def listing_groups(
    provider: CredentialProvider, kind: CredentialKind
) -> tuple[ModelProvider, ...]:
    """The rows with a stored listing that a sign-in of `provider` and `kind` belongs
    to; each keeps one list per user and kind, shared by every such sign-in."""
    # Direct API rows keep LIVE_ENUMERATED until the stored-list reader cutover.
    # Shared listing rows are locked in harness order across every writer.
    return tuple(
        sorted(
            (
                row
                for row in MODEL_PROVIDERS.values()
                if listing_row(listing_provider_id(row)) is not None
                and row.credential_provider is provider
                and kind in row.catalog_credential_kinds
            ),
            key=listing_provider_id,
        )
    )


def listing_sign_in(harness: str, credential_id: UUID) -> UUID | None:
    """`credential_id` when `harness` lists each key on its own, else None."""
    row = listing_row(harness)
    return credential_id if row is not None and row.per_credential else None


def group_key(kind: CredentialKind, sign_in: UUID | None) -> str:
    """The `versions` key of a group's entries: its kind, or its one key's id."""
    return kind.value if sign_in is None else str(sign_in)


async def listing_key(
    session: AsyncSession, provider: ModelProvider, version: str | None
) -> str | None:
    """The `versions` key a read of `provider` uses: `*` for an unversioned list,
    the picked version once it is a cataloged release, else the newest live one."""
    harness = listing_provider_id(provider)
    row = listing_row(harness)
    if row is not None and not row.per_version:
        return UNVERSIONED
    if version is None:
        newest = await newest_release(session, harness)
        return None if newest is None else newest.version
    release = harness_release(harness)
    # Withdrawn releases stay readable, so a retry at its frozen version still lists.
    if (
        release is None
        or not release.admits(version)
        or not await is_cataloged(session, harness, version)
    ):
        raise ListingVersionRefused(f"{harness} has no release {version!r}")
    return version


def _entry(
    *,
    models: Sequence[dict[str, Any]],
    reason: str | None,
    reported_version: str | None,
    listed_at: datetime,
    cause: ListingCause | None = None,
    listed_with: str | None = None,
    unusable: Iterable[str] = (),
    tried_catalog_fields: Iterable[str] = (),
) -> dict[str, Any]:
    """One group's listing at one version, as stored in `versions`."""
    return {
        "models": list(models),
        "listed_at": listed_at.isoformat(),
        "reason": reason,
        "cause": None if cause is None else cause.value,
        "reported_version": reported_version,
        "listed_with": listed_with,
        "unusable": sorted(set(unusable)),
        "tried_catalog_fields": sorted(set(tried_catalog_fields)),
    }


def _with_entry(
    versions: dict[str, Any], version: str, kind: str, entry: dict[str, Any]
) -> dict[str, Any]:
    """`versions` with this group's entry at `version` set, the rest untouched."""
    return {**versions, version: {**versions.get(version, {}), kind: entry}}


def _checked(
    entry: dict[str, Any],
    now: datetime,
    version: str,
    unusable: Iterable[str],
    tried_catalog_fields: Iterable[str] = (),
    checked_reason: str | None = None,
) -> dict[str, Any]:
    """A kept list stamped as the group's newest try: when it failed, the version it
    was recorded at (the worker's `_stored_version`) and the refusals in force."""
    # Review (2026-11-18), shown invalid: `checked_version` holds only the newest
    # failed release, so a worker started again on an older release whose listing
    # failed relists the group once (`_tried`); keeping every failed release would
    # store a history to save that one listing.
    return {
        **entry,
        "checked_at": now.isoformat(),
        "checked_version": version,
        "checked_reason": checked_reason or entry.get("checked_reason"),
        "unusable": sorted(set(unusable)),
        "tried_catalog_fields": sorted(
            {*entry.get("tried_catalog_fields", ()), *tried_catalog_fields}
        ),
    }


def bound_catalog_fields(harness: str) -> tuple[str, ...]:
    """The catalog fields a harness's provider binds a launch option to, so one
    listing attempt covers all of them and a later field needs no code edit."""
    listed = listing_row(harness)
    if listed is None:
        return ()
    return tuple(
        field
        for _, field in MODEL_PROVIDERS[listed.provider_id].catalog_option_bindings
    )


def _catalog_fields_pending(
    row: ModelProvider, held: UserCliModels, kind: str, version: str
) -> bool:
    """Whether `held`'s good `version` list lacks a bound catalog field its models
    never carried or tried: the one-time backfill trigger."""
    bound = {field for _, field in row.catalog_option_bindings}
    if not bound:
        return False
    for listed, entry in group_entries(held.versions, kind).items():
        if listed != version:
            continue
        models = entry.get("models", ())
        if not models:
            return False
        tried = set(entry.get("tried_catalog_fields", ()))
        return any(
            field not in tried and all(field not in model for model in models)
            for field in bound
        )
    return False


def _tried(
    versions: Mapping[str, Any], kind: str, version: str, live: set[str]
) -> bool:
    """A listing at `version` counts as a try, including a failed relist.
    A refusal counts only if it covers every live sign-in."""
    # Review (PR 2594): a missing CLI counts as tried; Refresh queues another
    # attempt if its binary is later installed at the same unversioned slot.
    newest = max(
        (
            entry
            for listed, entry in group_entries(versions, kind).items()
            if listed == version or entry.get("checked_version") == version
        ),
        key=lambda entry: (
            last_attempt(entry)
            if entry.get("checked_version") == version
            else datetime.fromisoformat(entry["listed_at"])
        ),
        default=None,
    )
    if newest is None:
        return False
    reason = newest["reason"]
    if newest.get("checked_version") == version:
        reason = newest.get("checked_reason") or reason
    return not retryable_catalog_failure(reason) and (
        reason != CatalogUnavailableReason.CREDENTIAL_UNUSABLE
        or live.issubset(newest["unusable"])
    )


def group_entries(versions: Mapping[str, Any], kind: str) -> dict[str, dict[str, Any]]:
    """The group's entry at each version that holds one; a key an older release
    wrote under a credential id belongs to no group and is skipped."""
    return {
        listed: groups[kind] for listed, groups in versions.items() if kind in groups
    }


def unusable_sign_ins(versions: Mapping[str, Any], kind: str) -> frozenset[str]:
    """The sign-ins refused at the group's most recently tried entry; each reads
    `credential_unusable` while the others read the group's list."""
    entries = group_entries(versions, kind).values()
    newest = max(entries, key=last_attempt, default=None)
    return frozenset(() if newest is None else newest["unusable"])


def last_listed_with(versions: Mapping[str, Any], kind: str) -> str | None:
    """The sign-in whose run listed the group's newest good list."""
    good = [
        entry for entry in group_entries(versions, kind).values() if entry["models"]
    ]
    newest = max(good, key=lambda entry: entry["listed_at"], default=None)
    return None if newest is None else newest["listed_with"]


def _kept_list(
    versions: dict[str, Any], version: str, kind: str
) -> tuple[str, dict[str, Any]] | None:
    """The list a failure at `version` keeps: the group's own there, else its newest
    good list at another release, since a relist may be asked under a new release."""
    entries = group_entries(versions, kind)
    own = entries.get(version)
    if own is not None and own["models"]:
        return version, own
    good = [(listed, entry) for listed, entry in entries.items() if entry["models"]]
    return max(good, key=lambda item: item[1]["listed_at"], default=None)


def asks_for(request: Mapping[str, Any], group: ListingGroup) -> bool:
    """True when `request` asks for `group`: its kind and, per key, its key."""
    own = None if group.sign_in is None else str(group.sign_in)
    return request.get("kind") == group.kind.value and request.get("sign_in") == own


def request_covers(request: Mapping[str, Any], group: ListingGroup) -> bool:
    """A current or old pending request covers this key's listing."""
    if asks_for(request, group):
        return True
    if group.sign_in is None:
        return False
    own = str(group.sign_in)
    if request.get("credential_id") == own and "kind" not in request:
        return True
    return request.get("kind") == group.kind.value and (
        own in request["asked"]
        or (request.get("sign_in") is None and not request["asked"])
    )


def _after_key_removed(
    request: dict[str, Any], group: ListingGroup
) -> dict[str, Any] | None:
    """Keep any other keys an older writer added to this key's request."""
    if group.sign_in is None:
        return None
    remaining = [key for key in request["asked"] if key != str(group.sign_in)]
    if not remaining:
        return None
    return {
        **request,
        "sign_in": remaining[0],
        "asked": remaining,
        "claimed_until": None,
        "attempts": 0,
    }


def _after_listing(
    request: dict[str, Any], group: ListingGroup, version: str, live: Sequence[str]
) -> dict[str, Any] | None:
    """Remove this successful listing from a matching old or current request."""
    # Review (PR 2579): an outgoing old claim can consume a peer's ask during
    # rollout; PR 1 can list live, and Refresh or the next worker start repairs it.
    if request["version"] != version:
        return request
    if asks_for(request, group):
        return _after_key_removed(request, group)
    own = None if group.sign_in is None else str(group.sign_in)
    if request.get("kind") != group.kind.value or request.get("sign_in") is not None:
        return request
    asked = request["asked"] or live
    if own is None or own not in asked:
        return request
    remaining = [sign_in for sign_in in asked if sign_in != own]
    return {**request, "asked": remaining} if remaining else None


def _holds(request: dict[str, Any], claim: ListingClaim) -> bool:
    """True when `request` is the one `claim` leased. A re-claim raises its attempts and
    an ask made meanwhile is a new request, so an earlier claim matches neither."""
    return (
        asks_for(request, claim)
        and request["requested_at"] == claim.requested_at
        and request["attempts"] == claim.attempts
    )


def _legacy_sign_in(request: Mapping[str, Any]) -> str | None:
    """Return the sign-in id for a pre-upgrade per-sign-in request, else `None`."""
    if "kind" not in request and "credential_id" in request:
        return str(request["credential_id"])
    return None


def legacy_request_sign_ins(requested: Sequence[Mapping[str, Any]]) -> list[UUID]:
    """Sign-in ids queued per sign-in (`credential_id` without `kind`)."""
    return [
        UUID(sign_in)
        for request in requested
        if (sign_in := _legacy_sign_in(request)) is not None
    ]


# Review (PR 2579): request normalization shares this module's row and lease logic;
# the repository does not impose a module line limit.
# During the one-release overlap, old and new writers may queue one extra listing
# for the same key; the resulting write replaces that key's existing result.
def _grouped(
    requested: Sequence[dict[str, Any]],
    user_id: str,
    kinds: Mapping[tuple[str, str], str],
    now: datetime,
    *,
    per_credential: bool,
    live_by_kind: Mapping[str, Sequence[str]],
) -> list[dict[str, Any]]:
    """Join older per-sign-in asks into kind requests, then split per-key rows;
    missing sign-ins are dropped and a live lease keeps its own request."""
    grouped = [request for request in requested if "kind" in request]
    for request in requested:
        sign_in = _legacy_sign_in(request)
        if sign_in is None:
            continue
        kind = kinds.get((user_id, sign_in))
        if kind is None:
            continue
        waiting = next(
            (
                index
                for index, held in enumerate(grouped)
                if held["kind"] == kind
                and held["claimed_until"] is None
                and (not per_credential or held.get("sign_in") in (None, sign_in))
            ),
            None,
        )
        leased = request["claimed_until"]
        if waiting is not None and (
            leased is None or datetime.fromisoformat(leased) <= now
        ):
            held = grouped[waiting]
            if sign_in not in held["asked"] and not (
                per_credential and held.get("sign_in") is None and not held["asked"]
            ):
                grouped[waiting] = {**held, "asked": [*held["asked"], sign_in]}
            continue
        grouped.append(
            {
                "kind": kind,
                **({"sign_in": sign_in} if per_credential else {}),
                "asked": [sign_in],
                "version": request["version"],
                "requested_at": request["requested_at"],
                "claimed_until": request["claimed_until"],
                "attempts": request["attempts"],
            }
        )
    if per_credential:
        return [one for request in grouped for one in _per_key(request, live_by_kind)]
    return grouped


def _per_key(
    request: dict[str, Any], live_by_kind: Mapping[str, Sequence[str]]
) -> list[dict[str, Any]]:
    """Expand an old group request to its asked keys or all live keys of the kind."""
    if "sign_in" in request:
        own = request["sign_in"]
        extra = dict.fromkeys(key for key in request["asked"] if key != own)
        return [
            {**request, "asked": [own]},
            *(
                {
                    **request,
                    "sign_in": key,
                    "asked": [key],
                    "claimed_until": None,
                    "attempts": 0,
                }
                for key in extra
            ),
        ]
    keys = request["asked"] or live_by_kind.get(request["kind"], ())
    return [{**request, "sign_in": key, "asked": [key]} for key in keys]


def last_attempt(entry: dict[str, Any]) -> datetime:
    """When this entry was last listed or, for a kept list, last tried."""
    return datetime.fromisoformat(entry.get("checked_at") or entry["listed_at"])


def _legacy_group_newer(
    versions: Mapping[str, Any], kind: str, key: str, version: str
) -> bool:
    """An outgoing worker wrote the shared entry after this key's last try."""
    legacy = group_entries(versions, kind).get(version)
    own = group_entries(versions, key).get(version)
    return legacy is not None and (
        own is None or last_attempt(legacy) > last_attempt(own)
    )


def _without_group(
    row: UserCliModels, group: ListingGroup
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """The row's versions and requests with `group`'s removed."""
    versions = {
        listed: {name: entry for name, entry in groups.items() if name != group.key}
        for listed, groups in row.versions.items()
    }
    return (
        {listed: groups for listed, groups in versions.items() if groups},
        [
            kept
            for request in row.requested
            if (
                kept := _after_key_removed(request, group)
                if asks_for(request, group)
                else request
            )
            is not None
        ],
    )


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
    kind: CredentialKind,
    version: str,
    asked: UUID | None = None,
    sign_in: UUID | None = None,
) -> bool:
    """Queue a kind or key listing with `asked` first; False if one already waits.
    Lock the row."""
    row = await _locked_row(session, user_id=user_id, harness=harness, create=True)
    assert row is not None
    mine = [] if asked is None else [str(asked)]
    group = ListingGroup(user_id=user_id, harness=harness, kind=kind, sign_in=sign_in)
    if sign_in is not None and any(
        request_covers(request, group) and request["claimed_until"] is None
        for request in row.requested
    ):
        return False
    waiting = next(
        (
            request
            for request in row.requested
            if asks_for(request, group) and request["claimed_until"] is None
        ),
        None,
    )
    if waiting is not None and all(sign_in in waiting["asked"] for sign_in in mine):
        return False
    now = await database_now(session)
    if waiting is not None:
        row.requested = [
            {**request, "asked": [*request["asked"], *mine]}
            if request is waiting
            else request
            for request in row.requested
        ]
    else:
        # Review (2026-11-18), shown invalid: only this release writes this shape, so
        # the outgoing release reads it only while both run during a deploy; its read
        # or claim then fails and rolls back, and nothing is lost.
        row.requested = [
            *row.requested,
            {
                "kind": kind.value,
                **({} if sign_in is None else {"sign_in": str(sign_in)}),
                "asked": mine,
                "version": version,
                "requested_at": now.isoformat(),
                "claimed_until": None,
                "attempts": 0,
            },
        ]
    row.updated_at = now
    await session.flush()
    return waiting is None


async def request_sign_in_listings(
    session: AsyncSession,
    *,
    user_id: str,
    credential_id: UUID,
    provider: CredentialProvider,
    kind: CredentialKind,
) -> list[tuple[str, str]]:
    """Queue each group this sign-in belongs to, trying it first, at its newest listed
    release, else the newest cataloged one; returns the (harness, version) pairs."""
    asked: list[tuple[str, str]] = []
    for row in listing_groups(provider, kind):
        harness = listing_provider_id(row)
        own = listing_sign_in(harness, credential_id)
        held = await read_listing(session, user_id=user_id, harness=harness)
        entries = group_entries(
            {} if held is None else held.versions, group_key(kind, own)
        )
        # The launcher waits on the release its card's list came from, as before.
        version = (
            max(entries, key=lambda listed: entries[listed]["listed_at"])
            if entries
            else await listing_key(session, row, None)
        )
        if version is None:
            continue  # no release is cataloged, so no read could use a list yet
        await request_listing(
            session,
            user_id=user_id,
            harness=harness,
            kind=kind,
            version=version,
            asked=credential_id,
            sign_in=own,
        )
        asked.append((harness, version))
    return asked


async def request_unlisted_groups(
    session: AsyncSession, *, baked: Mapping[str, str], started_at: datetime
) -> int:
    """Queue live groups lacking a try or bound field, and public providers' keys,
    at startup unless already requested; return the count."""
    queued = 0
    for harness, version in sorted(baked.items()):
        listed = listing_row(harness)
        assert listed is not None, f"{harness} has no listing row"
        row = MODEL_PROVIDERS[listed.provider_id]
        for kind in row.catalog_credential_kinds:
            owners: dict[str, set[str]] = {}
            for owner, sign_in in await session.execute(
                sa.select(UserCredential.user_id, UserCredential.credential_id)
                .where(
                    UserCredential.provider == row.credential_provider,
                    UserCredential.kind == kind,
                    UserCredential.revoked_at.is_(None),
                )
                .order_by(UserCredential.user_id)
            ):
                owners.setdefault(owner, set()).add(str(sign_in))
            # Review (2026-11-18), shown invalid: 5 statements per user, all in the one
            # transaction the start pass commits; 3,000 users with a live key took 3.6
            # to 5.6 s on local Postgres over three runs. `claim_listings` skips rows it
            # holds, and an API write to one waits for that commit (ADR-0012).
            for user_id, live in owners.items():
                held = await read_listing(session, user_id=user_id, harness=harness)
                # A per-credential row is one group per key, a CLI row one per kind.
                keys: list[tuple[UUID | None, set[str]]] = (
                    [(UUID(sign_in), {sign_in}) for sign_in in sorted(live)]
                    if listed.per_credential
                    else [(None, live)]
                )
                for own, members in keys:
                    group = ListingGroup(
                        user_id=user_id, harness=harness, kind=kind, sign_in=own
                    )
                    # A migrated refusal can cover only some live sign-ins. The claim
                    # folds legacy per-sign-in requests into the group's request.
                    if held is not None and any(
                        request_covers(r, group) for r in held.requested
                    ):
                        continue
                    if (
                        row.catalog_public
                        and held is not None
                        and any(
                            last_attempt(entry) >= started_at
                            for entry in group_entries(
                                held.versions, group.key
                            ).values()
                        )
                    ):
                        continue  # a retry of this start pass must not ask twice
                    if (
                        held is not None
                        and not row.catalog_public
                        and _tried(held.versions, group.key, version, members)
                        and not _catalog_fields_pending(row, held, group.key, version)
                        and not (
                            listed.per_credential
                            and _legacy_group_newer(
                                held.versions, kind.value, group.key, version
                            )
                        )
                    ):
                        continue
                    # Review (2026-11-18), shown invalid: the read above takes no lock,
                    # so a refresh that finishes before `request_listing` locks the row
                    # leaves one more listing queued for the group; locking each row
                    # read would keep it locked until the start pass's one commit.
                    await request_listing(
                        session,
                        user_id=user_id,
                        harness=harness,
                        kind=kind,
                        version=version,
                        asked=own,
                        sign_in=own,
                    )
                    queued += 1
    return queued


async def record_listing(
    session: AsyncSession,
    *,
    group: ListingGroup,
    version: str,
    models: Sequence[dict[str, Any]],
    reason: str | None,
    reported_version: str | None,
    cause: ListingCause | None = None,
    listed_with: UUID | None = None,
    refused: Iterable[UUID] = (),
) -> None:
    """Store the result, retaining retryable claims and clearing completed ones;
    `refused` joins `unusable` and `listed_with` leaves it."""
    row = await _locked_row(
        session, user_id=group.user_id, harness=group.harness, create=True
    )
    assert row is not None
    claim = group if isinstance(group, ListingClaim) else None
    if claim is not None and not any(_holds(r, claim) for r in row.requested):
        # A run past its lease stores nothing once its request was claimed again or
        # dropped, so it cannot change what a newer claim stored.
        return
    now = await database_now(session)
    key = group.key
    lister = None if listed_with is None else str(listed_with)
    # Review (2026-11-18), shown invalid: a refused sign-in leaves `unusable` only by
    # listing, replacement or revocation (2026-11-17 ruling); a later failure for
    # another reason is no verdict on its key, and dropping it would admit launches
    # with a key its provider last refused.
    previous_unusable = unusable_sign_ins(row.versions, key)
    unusable = {sign_in for sign_in in previous_unusable if sign_in != lister}
    unusable.update(map(str, refused))
    kept = _kept_list(row.versions, version, key)
    tried = bound_catalog_fields(group.harness)
    replacement_done = (
        group.sign_in is not None
        and kept is not None
        and kept[1].get("replacement_pending", False)
        and (reason is None or not CatalogUnavailableReason(reason).transient)
    )
    if reason is not None and kept is not None and not replacement_done:
        entry = _checked(kept[1], now, version, unusable, tried, reason)
        row.versions = _with_entry(row.versions, kept[0], key, entry)
    else:
        entry = _entry(
            models=models,
            reason=reason,
            reported_version=reported_version,
            listed_at=now,
            cause=cause,
            listed_with=lister,
            unusable=unusable,
            tried_catalog_fields=tried,
        )
        row.versions = _with_entry(row.versions, version, key, entry)
    if claim is not None:
        if retryable_catalog_failure(reason):
            row.requested = [
                {**r, "last_failure": reason} if _holds(r, claim) else r
                for r in row.requested
            ]
        else:
            row.requested = [r for r in row.requested if not _holds(r, claim)]
    elif reason is None:
        live: list[str] = []
        if group.sign_in is not None and any(
            request["version"] == version
            and request.get("kind") == group.kind.value
            and request.get("sign_in") is None
            and not request["asked"]
            for request in row.requested
        ):
            listed = listing_row(group.harness)
            assert listed is not None
            provider = MODEL_PROVIDERS[listed.provider_id].credential_provider
            live = [
                str(sign_in)
                for sign_in in await session.scalars(
                    sa.select(UserCredential.credential_id).where(
                        UserCredential.user_id == group.user_id,
                        UserCredential.provider == provider,
                        UserCredential.kind == group.kind,
                        UserCredential.revoked_at.is_(None),
                    )
                )
            ]
        row.requested = [
            kept_request
            for r in row.requested
            if (kept_request := _after_listing(r, group, version, live)) is not None
        ]
    row.updated_at = now
    await session.flush()
    if unusable - previous_unusable:
        # New refusals withdraw cards. Recovery changes versions, so the existing
        # listing trigger sets cards_version and the worker rebuilds the cards.
        await session.execute(sa.select(sa.func.agent_verdict_mark(group.user_id)))


def _claimable(candidate: type[UserCliModels], now: datetime) -> sa.ColumnElement[bool]:
    """A `candidate` row holding an unleased request, for a principal with no active
    listing lease at *now*: what one claim can lease."""
    stamp = sa.bindparam("listing_now", now, type_=sa.DateTime(timezone=True))
    return sa.and_(
        candidate.requested != sa.text("'[]'::jsonb"),
        sa.text("""EXISTS (
            SELECT 1 FROM jsonb_array_elements(candidate.requested) request
            WHERE (request->>'claimed_until')::timestamptz IS NULL
            OR (request->>'claimed_until')::timestamptz <= :listing_now
        )""").bindparams(stamp),
        sa.text("""NOT EXISTS (
            SELECT 1 FROM user_cli_models held,
            LATERAL jsonb_array_elements(held.requested) active
            WHERE held.user_id = candidate.user_id
            AND (active->>'claimed_until')::timestamptz > :listing_now
        )""").bindparams(stamp),
    )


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
        .where(_claimable(candidate, now))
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
    # During a deploy the old API queues per sign-in; the sign-in's row gives the kind.
    legacy = {
        sign_in for row in rows for sign_in in legacy_request_sign_ins(row.requested)
    }
    kinds: dict[tuple[str, str], str] = {}
    if legacy:
        found = await session.execute(
            sa.select(
                UserCredential.user_id,
                UserCredential.credential_id,
                UserCredential.kind,
            ).where(UserCredential.credential_id.in_(legacy))
        )
        kinds = {(owner, str(sign_in)): kind.value for owner, sign_in, kind in found}
    # An old start pass can queue a kind with no specific key after ours ran.
    legacy_groups = {
        (row.user_id, MODEL_PROVIDERS[listed.provider_id].credential_provider)
        for row in rows
        if (listed := listing_row(row.harness)) is not None
        and listed.per_credential
        and any(
            "kind" in request and "sign_in" not in request and not request["asked"]
            for request in row.requested
        )
    }
    live_keys: dict[tuple[str, CredentialProvider, str], list[str]] = {}
    if legacy_groups:
        found = await session.execute(
            sa.select(
                UserCredential.user_id,
                UserCredential.provider,
                UserCredential.kind,
                UserCredential.credential_id,
            ).where(
                UserCredential.user_id.in_({owner for owner, _ in legacy_groups}),
                UserCredential.provider.in_(
                    {provider for _, provider in legacy_groups}
                ),
                UserCredential.revoked_at.is_(None),
            )
        )
        for owner, provider, kind, sign_in in found:
            live_keys.setdefault((owner, provider, kind.value), []).append(str(sign_in))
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
        listed = listing_row(row.harness)
        provider = (
            MODEL_PROVIDERS[listed.provider_id].credential_provider
            if listed is not None
            else None
        )
        live_by_kind = {
            kind: keys
            for (owner, key_provider, kind), keys in live_keys.items()
            if owner == row.user_id and key_provider == provider
        }
        for request in _grouped(
            row.requested,
            row.user_id,
            kinds,
            now,
            per_credential=listed is not None and listed.per_credential,
            live_by_kind=live_by_kind,
        ):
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
                        **{
                            key: value
                            for key, value in request.items()
                            if key != "last_failure"
                        },
                        "claimed_until": (now + lease).isoformat(),
                        "attempts": attempts,
                    }
                )
                claims.append(
                    ListingClaim(
                        user_id=row.user_id,
                        harness=row.harness,
                        kind=CredentialKind(request["kind"]),
                        sign_in=(
                            UUID(request["sign_in"]) if "sign_in" in request else None
                        ),
                        version=request["version"],
                        attempts=attempts,
                        requested_at=request["requested_at"],
                        asked=tuple(UUID(sign_in) for sign_in in request["asked"]),
                    )
                )
                claimed_row = True
        versions = dict(row.versions)
        tried = bound_catalog_fields(row.harness)
        for request in failed:
            if retryable_catalog_failure(request.get("last_failure")):
                continue
            group = request.get("sign_in") or request["kind"]
            last = _kept_list(versions, request["version"], group)
            if last is not None:
                refused = unusable_sign_ins(versions, group)
                checked = _checked(last[1], now, request["version"], refused, tried)
                versions = _with_entry(versions, last[0], group, checked)
                continue
            timed_out = _entry(
                models=(),
                reason=LISTING_TIMED_OUT,
                reported_version=None,
                listed_at=now,
                unusable=unusable_sign_ins(versions, group),
            )
            versions = _with_entry(versions, request["version"], group, timed_out)
        if kept != row.requested or failed:
            row.requested = kept
            row.versions = versions
            row.updated_at = now
    await session.flush()
    return claims


async def renew_listing_lease(
    session: AsyncSession, *, claim: ListingClaim, lease: timedelta
) -> None:
    """Set the request `claim` holds to expire `lease` from now: before each try after
    the first, or at once when a run records nothing; a request it lost stays as is."""
    row = await _locked_row(
        session, user_id=claim.user_id, harness=claim.harness, create=False
    )
    if row is None:
        return
    until = (await database_now(session) + lease).isoformat()
    renewed = [
        {**request, "claimed_until": until} if _holds(request, claim) else request
        for request in row.requested
    ]
    if renewed != row.requested:
        row.requested = renewed
    await session.flush()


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


async def _has_live_sign_in(
    session: AsyncSession,
    *,
    user_id: str,
    provider: CredentialProvider,
    kind: CredentialKind,
    credential_id: UUID | None = None,
) -> bool:
    """Whether the user holds a live sign-in of `provider`'s `kind` group, or, given
    `credential_id`, that one is live."""
    live = [
        UserCredential.user_id == user_id,
        UserCredential.provider == provider,
        UserCredential.kind == kind,
        UserCredential.revoked_at.is_(None),
    ]
    if credential_id is not None:
        live.append(UserCredential.credential_id == credential_id)
    return bool(await session.scalar(sa.select(sa.exists().where(*live))))


async def drop_listing_group(
    session: AsyncSession,
    *,
    user_id: str,
    harness: str,
    kind: CredentialKind,
    sign_in: UUID | None = None,
) -> None:
    """Drop a group's lists and requests unless a live sign-in is found under its row's
    `FOR UPDATE` lock, so one added after the sweep's check keeps its request."""
    row = await _locked_row(session, user_id=user_id, harness=harness, create=False)
    if row is None:
        return
    listed = listing_row(harness)
    assert listed is not None, f"{harness} has no listing row"
    provider = MODEL_PROVIDERS[listed.provider_id].credential_provider
    if await _has_live_sign_in(
        session, user_id=user_id, provider=provider, kind=kind, credential_id=sign_in
    ):
        return
    group = ListingGroup(user_id=user_id, harness=harness, kind=kind, sign_in=sign_in)
    versions, requested = _without_group(row, group)
    if versions != row.versions or requested != row.requested:
        row.versions = versions
        row.requested = requested
        row.updated_at = await database_now(session)
    await session.flush()


async def forget_sign_in(
    session: AsyncSession,
    *,
    user_id: str,
    credential_id: UUID,
    provider: CredentialProvider,
    kind: CredentialKind,
) -> None:
    """Remove a sign-in from its groups, locking by harness; drop lists and requests
    when its group has no live key or the per-key sign-in is revoked."""
    key = str(credential_id)
    # Register, replace and revoke each hold the secret registry lock until commit,
    # so no sign-in joins the group between this read and the row locks below.
    live = await _has_live_sign_in(
        session, user_id=user_id, provider=provider, kind=kind
    )
    key_live = await _has_live_sign_in(
        session,
        user_id=user_id,
        provider=provider,
        kind=kind,
        credential_id=credential_id,
    )
    rows = await session.scalars(
        sa.select(UserCliModels)
        .where(
            UserCliModels.user_id == user_id,
            UserCliModels.harness.in_(
                [listing_provider_id(row) for row in listing_groups(provider, kind)]
            ),
        )
        .order_by(UserCliModels.harness)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    for row in rows:
        own = listing_sign_in(row.harness, credential_id)
        group = ListingGroup(
            user_id=user_id, harness=row.harness, kind=kind, sign_in=own
        )
        if not (live if own is None else key_live):
            versions, requested = _without_group(row, group)
        else:
            versions = {
                listed: {
                    name: {
                        **entry,
                        "unusable": [s for s in entry["unusable"] if s != key],
                        **({"replacement_pending": True} if own is not None else {}),
                    }
                    if name == group.key
                    else entry
                    for name, entry in groups.items()
                }
                for listed, groups in row.versions.items()
            }
            requested = [
                {**request, "asked": [s for s in request["asked"] if s != key]}
                if asks_for(request, group)
                else request
                for request in row.requested
            ]
        if versions != row.versions or requested != row.requested:
            row.versions = versions
            row.requested = requested
            row.updated_at = await database_now(session)
    await session.flush()
