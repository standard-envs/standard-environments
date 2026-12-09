"""`user_cli_models` claims: leasing queued listings, folding old asks, sign-ins."""

import re
from collections.abc import Collection, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import UserCliModels, UserCredential
from ge_api.services import user_cli_models as service
from ge_api.services.user_cli_models import (
    LISTING_TIMED_OUT,
    ListingClaim,
    ListingGroup,
    _after_key_removed,
    _after_listing,
    _checked,
    _entry,
    _grouped,
    _has_live_sign_in,
    _holds,
    _kept_list,
    _per_key,
    _tried,
    _with_entry,
    claim_listings,
    next_listing_delay,
)
from ge_core.models.credential import CredentialKind, CredentialProvider

A = UUID("51d63db1-0000-4000-8000-00000000000a")
B = UUID("692658b7-0000-4000-8000-00000000000b")
C = UUID("0c5b3a21-0000-4000-8000-00000000000c")
SUB = CredentialKind.OAUTH_SUBSCRIPTION
KEY = CredentialKind.API_KEY
VERSION = "0.159.3"
ASKED_AT = "2026-12-08T11:00:00+00:00"
EARLIER = datetime(2026, 12, 8, 9, 0, tzinfo=UTC)
#: The clock before the principals' read, and the one the claim itself stamps with.
READ_AT = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
NOW = datetime(2026, 12, 8, 12, 0, 5, tzinfo=UTC)
LEASE = timedelta(minutes=10)
LAPSED = (NOW - timedelta(minutes=1)).isoformat()
ACTIVE = (NOW + timedelta(minutes=5)).isoformat()


def _sql(statement: Any) -> str:
    """The statement as PostgreSQL text with its values written in."""
    return str(
        statement.compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )


def _in_list(text: str, column: str) -> set[str]:
    """The values of the statement's `column IN (...)` test; no test fails."""
    found = re.search(rf"{re.escape(column)} IN \(([^)]*)\)", text)
    assert found, f"unfiltered read of {column}: {text}"
    return set(re.findall(r"'([^']*)'", found.group(1)))


class _LockBusy(Exception):
    """What a `NOWAIT` read raises when another transaction holds the row."""


class _Session:
    """Answers each read from its rows by the compiled statement's own tests."""

    def __init__(
        self,
        *,
        eligible: Sequence[str] = (),
        rows: Sequence[UserCliModels] = (),
        credentials: Sequence[UserCredential] = (),
        locked: Collection[str] = (),
        row_locked: Collection[str] = (),
        delay: Any = None,
    ) -> None:
        """Hold the principals a claim may lock, their rows and the user's sign-ins."""
        self.eligible = list(eligible)
        self.rows = list(rows)
        self.credentials = list(credentials)
        self.locked = set(locked)
        self.row_locked = set(row_locked)
        self.delay = delay
        self.reads: list[str] = []
        self.flushes = 0
        self.principals_locked: list[str] = []
        self.rows_locked: list[UserCliModels] = []

    @staticmethod
    def _unlocked(owners: list[str], text: str, busy: set[str]) -> list[str]:
        """The owners a read gets: a busy one is skipped, or the read would wait."""
        held = [owner for owner in owners if owner in busy]
        assert not held or "SKIP LOCKED" in text, f"would wait on a lock: {text}"
        return [owner for owner in owners if owner not in held]

    def _queued(self, owner: str) -> tuple[datetime, str, str]:
        """Where a principal queues: its oldest row's time, then user and harness."""
        updated, harness = min(
            (row.updated_at, row.harness) for row in self.rows if row.user_id == owner
        )
        return updated, owner, harness

    async def scalars(self, statement: Any) -> list[Any]:
        """The principals a claim locks, then the oldest eligible row of each."""
        text = _sql(statement)
        self.reads.append(text)
        found = re.search(r"LIMIT (\d+)", text)
        limit = int(found.group(1)) if found else None
        locks = re.search(r"FOR (NO KEY )?UPDATE", text) is not None
        if text.startswith("SELECT users.user_id"):
            # Review (STA-639), shown invalid: the eligibility and ranking SQL
            # (`_claimable`, `position == 1`) needs a real database; a test of its
            # text would only copy it, so the PR body names it as unproven.
            owners = self._unlocked(self.eligible, text, self.locked)
            if re.search(
                r"ORDER BY (\w+)\.updated_at, users\.user_id, \1\.harness", text
            ):
                owners.sort(key=self._queued)
            owners = owners[:limit]
            self.principals_locked = owners if locks else []
            return list(owners)
        assert text.startswith("SELECT user_cli_models."), text
        wanted = _in_list(text, "user_cli_models.user_id")
        rows = [row for row in self.rows if row.user_id in wanted]
        order = "ORDER BY user_cli_models.updated_at, user_cli_models.user_id, "
        if order + "user_cli_models.harness" in text:
            rows.sort(key=lambda r: (r.updated_at, r.user_id, r.harness))
        free = self._unlocked(
            [row.user_id for row in rows], text, self.locked | self.row_locked
        )
        kept = [row for row in rows if row.user_id in free][:limit]
        self.rows_locked = kept if locks else []
        return list(kept)

    async def execute(self, statement: Any) -> list[tuple[Any, ...]]:
        """The sign-in rows a legacy ask or a kind-wide ask names."""
        text = _sql(statement)
        self.reads.append(text)
        if text.startswith(
            "SELECT user_credentials.user_id, user_credentials.credential_id"
        ):
            ids = _in_list(text, "user_credentials.credential_id")
            return [
                (c.user_id, c.credential_id, c.kind)
                for c in self.credentials
                if str(c.credential_id) in ids
            ]
        assert text.startswith("SELECT user_credentials.user_id, user_credentials.pro")
        owners = _in_list(text, "user_credentials.user_id")
        providers = _in_list(text, "user_credentials.provider")
        live_only = "user_credentials.revoked_at IS NULL" in text
        return [
            (c.user_id, c.provider, c.kind, c.credential_id)
            for c in self.credentials
            if c.user_id in owners
            and c.provider.value in providers
            and (c.revoked_at is None or not live_only)
        ]

    async def scalar(self, statement: Any) -> Any:
        """The earliest deadline, or whether a sign-in the statement names is live."""
        text = _sql(statement)
        self.reads.append(text)
        if "EXTRACT(epoch" in text:
            if self.locked:
                assert "NOWAIT" in text, f"would wait on a lock: {text}"
                raise _LockBusy
            return self.delay
        assert text.startswith("SELECT EXISTS"), text
        tests: list[tuple[str, str]] = []
        live_only = False
        # Review (STA-639), shown invalid: a test this does not read must fail
        # loudly; a lenient parse once let `credential_id IS NULL` pass unseen.
        for part in text.split("WHERE ", 1)[1].split(") AS", 1)[0].split(" AND "):
            if part == "user_credentials.revoked_at IS NULL":
                live_only = True
                continue
            test = re.fullmatch(r"user_credentials\.(\w+) = '([^']*)'", part)
            assert test, f"unknown test {part!r}: {text}"
            tests.append((test.group(1), test.group(2)))
        assert tests, f"unfiltered read: {text}"
        return any(
            all(
                str(getattr(c.__dict__.get(col), "value", c.__dict__.get(col))) == v
                for col, v in tests
            )
            and (c.revoked_at is None or not live_only)
            for c in self.credentials
        )

    async def flush(self) -> None:
        """Count a flush."""
        self.flushes += 1


def _session(**held: Any) -> Any:
    """A `_Session` the service functions accept as their session."""
    return _Session(**held)


def _clock(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """Replace the database clock: one reading before the read, one for the claim."""
    clock = AsyncMock(side_effect=[READ_AT, NOW])
    monkeypatch.setattr(service, "database_now", clock)
    return clock


def _bound_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replace the catalog's bound fields with one named for the harness asked."""
    monkeypatch.setattr(
        service, "bound_catalog_fields", lambda harness: (f"{harness}-field",)
    )


def _request(
    kind: CredentialKind = SUB,
    *,
    asked: tuple[UUID, ...] = (A,),
    sign_in: UUID | None = None,
    claimed_until: str | None = None,
    attempts: int = 0,
    requested_at: str = ASKED_AT,
    **extra: Any,
) -> dict[str, Any]:
    """A queued request as `request_listing` writes it."""
    return {
        "kind": kind.value,
        **({} if sign_in is None else {"sign_in": str(sign_in)}),
        "asked": [str(key) for key in asked],
        "version": VERSION,
        "requested_at": requested_at,
        "claimed_until": claimed_until,
        "attempts": attempts,
        **extra,
    }


def _legacy(
    sign_in: UUID, *, claimed_until: str | None = None, attempts: int = 0
) -> dict[str, Any]:
    """A request an API from before groups queued: one sign-in, no kind."""
    return {
        "credential_id": str(sign_in),
        "version": VERSION,
        "requested_at": ASKED_AT,
        "claimed_until": claimed_until,
        "attempts": attempts,
    }


def _good(listed_at: datetime = EARLIER, **fields: Any) -> dict[str, Any]:
    """A group's good list as the sweep stores it."""
    return _entry(
        models=[{"id": "gpt-6.1-sol", "display_name": "GPT-6.1-Sol"}],
        reason=None,
        reported_version=VERSION,
        listed_at=listed_at,
        listed_with=str(A),
        **fields,
    )


def _failed(
    listed_at: datetime = EARLIER, unusable: tuple[UUID, ...] = ()
) -> dict[str, Any]:
    """A group's stored failure with no models, refusing the `unusable` sign-ins."""
    return _entry(
        models=(),
        reason="credential_unusable",
        reported_version=None,
        listed_at=listed_at,
        unusable=[str(key) for key in unusable],
    )


def _row(
    requested: list[dict[str, Any]],
    *,
    user_id: str = "u1",
    harness: str = "codex",
    versions: dict[str, Any] | None = None,
    updated_at: datetime = EARLIER,
) -> UserCliModels:
    """A user's row for `harness` with its queued requests and stored lists."""
    return UserCliModels(
        user_id=user_id,
        harness=harness,
        versions=versions or {},
        requested=requested,
        updated_at=updated_at,
    )


def _credential(
    credential_id: UUID,
    *,
    user_id: str = "u1",
    provider: CredentialProvider = CredentialProvider.OPENAI,
    kind: CredentialKind = KEY,
    revoked: bool = False,
) -> UserCredential:
    """A user's sign-in, live unless `revoked`."""
    return UserCredential(
        credential_id=credential_id,
        user_id=user_id,
        provider=provider,
        kind=kind,
        revoked_at=NOW if revoked else None,
    )


# --- pure helpers ------------------------------------------------------------


def test_a_group_with_no_entry_at_the_version_has_not_been_tried():
    """Entries of other releases, neither listed nor checked at it, are no try."""
    versions = {"0.1.0": {SUB.value: _good()}}
    assert _tried(versions, SUB.value, VERSION, {str(A)}) is False


@pytest.mark.parametrize(
    ("checked_reason", "tried"),
    [("invalid_response", True), ("provider_timeout", False)],
)
def test_a_failed_relist_counts_as_a_try_by_its_checked_reason(checked_reason, tried):
    """A kept list stamped at the version is judged by why the relist failed."""
    kept = _checked(_good(), NOW, VERSION, [], checked_reason=checked_reason)
    assert _tried({"0.1.0": {SUB.value: kept}}, SUB.value, VERSION, set()) is tried


@pytest.mark.parametrize(
    ("reason", "live", "unusable", "tried"),
    [
        ("invalid_response", {str(A)}, [], True),
        ("provider_timeout", {str(A)}, [], False),
        ("credential_unusable", {str(A)}, [A], True),
        ("credential_unusable", {str(A)}, [A, B], True),
        ("credential_unusable", {str(A), str(B)}, [A], False),
        ("credential_unusable", set(), [], True),
    ],
)
def test_a_refusal_counts_as_a_try_only_when_it_covers_every_live_sign_in(
    reason, live, unusable, tried
):
    """Only a refusal that cannot retry counts, and an unusable one needs every key."""
    entry = _entry(
        models=(),
        reason=reason,
        reported_version=None,
        listed_at=EARLIER,
        unusable=[str(key) for key in unusable],
    )
    assert _tried({VERSION: {SUB.value: entry}}, SUB.value, VERSION, live) is tried


def test_an_entry_is_tried_for_its_own_reason_once_checked_at_another_release():
    """A stamp for another release leaves why the listing at this one failed."""
    entry = _entry(
        models=(), reason="invalid_response", reported_version=None, listed_at=EARLIER
    )
    stamped = _checked(entry, NOW, "0.2.0", [], checked_reason="provider_timeout")
    assert _tried({VERSION: {SUB.value: stamped}}, SUB.value, VERSION, set()) is True


def test_a_stamp_with_no_reason_of_its_own_keeps_the_entrys_reason():
    """A list stamped checked with no reason still reads as the entry failed."""
    entry = _entry(
        models=(), reason="provider_timeout", reported_version=None, listed_at=EARLIER
    )
    stamped = _checked(entry, NOW, VERSION, [])
    assert _tried({VERSION: {SUB.value: stamped}}, SUB.value, VERSION, set()) is False


def test_the_newest_try_at_the_version_is_the_one_that_counts():
    """Entries order by when each was tried at this release, not by a later stamp."""
    elsewhere = _entry(
        models=(), reason="provider_timeout", reported_version=None, listed_at=EARLIER
    )
    elsewhere = _checked(elsewhere, NOW + LEASE, "0.2.0", [])
    here = _checked(
        _good(EARLIER - timedelta(hours=1)),
        NOW,
        VERSION,
        [],
        checked_reason="invalid_response",
    )
    versions = {VERSION: {SUB.value: elsewhere}, "0.1.0": {SUB.value: here}}
    assert _tried(versions, SUB.value, VERSION, set()) is True


def test_a_failure_keeps_the_groups_own_good_list_at_the_version():
    """The list at the failed release stays, not a newer one at another release."""
    own = _good()
    versions = {"0.2.0": {SUB.value: _good(NOW)}, VERSION: {SUB.value: own}}
    assert _kept_list(versions, VERSION, SUB.value) == (VERSION, own)


def test_a_failure_with_no_good_list_there_keeps_the_newest_one_elsewhere():
    """A relist asked under a new release hides nothing: the newest good list stays."""
    newest = _good(EARLIER + timedelta(hours=2))
    versions = {
        "0.2.0": {SUB.value: _good()},
        "0.1.0": {SUB.value: newest},
        VERSION: {SUB.value: _failed()},
    }
    assert _kept_list(versions, VERSION, SUB.value) == ("0.1.0", newest)


@pytest.mark.parametrize("versions", [{}, {VERSION: {SUB.value: _failed()}}])
def test_a_group_with_no_good_list_keeps_nothing(versions):
    """With no list to keep, a failure has nothing to stamp."""
    assert _kept_list(versions, VERSION, SUB.value) is None


def test_setting_an_entry_keeps_the_other_kinds_and_releases():
    """The new entry lands at its release and kind; the rest and the input stay."""
    versions = {VERSION: {KEY.value: _good()}, "0.1.0": {SUB.value: _good()}}
    entry = _good(NOW)
    assert _with_entry(versions, VERSION, SUB.value, entry) == {
        VERSION: {KEY.value: versions[VERSION][KEY.value], SUB.value: entry},
        "0.1.0": versions["0.1.0"],
    }
    assert SUB.value not in versions[VERSION]


def test_removing_a_shared_group_leaves_no_request():
    """A shared group has no key to remove, even when its request names several."""
    shared = ListingGroup("u1", "codex", SUB)
    assert _after_key_removed(_request(asked=(A, B)), shared) is None


def test_removing_a_key_whose_request_names_no_other_key_leaves_no_request():
    """With no other key asked, nothing remains for the key's group to list."""
    group = ListingGroup("u1", "openai", KEY, sign_in=A)
    assert _after_key_removed(_request(KEY, sign_in=A, asked=(A,)), group) is None


def test_removing_a_key_keeps_the_other_keys_an_older_writer_added():
    """The first remaining key becomes the request's own, unleased and not yet tried."""
    request = _request(
        KEY, sign_in=A, asked=(A, B, C), claimed_until=ACTIVE, attempts=2
    )
    group = ListingGroup("u1", "openai", KEY, sign_in=A)
    assert _after_key_removed(request, group) == {
        **request,
        "sign_in": str(B),
        "asked": [str(B), str(C)],
        "claimed_until": None,
        "attempts": 0,
    }


def test_a_listing_leaves_a_request_queued_for_another_release():
    """A listing answers only a request at its own release, where it is then done."""
    group = ListingGroup("u1", "codex", SUB)
    request = _request()
    assert _after_listing(request, group, "0.2.0", []) == request
    assert _after_listing(request, group, VERSION, []) is None


@pytest.mark.parametrize(("asked", "live"), [((B,), []), ((), [str(B)])])
def test_a_key_listing_keeps_a_kind_wide_request_that_does_not_ask_its_key(asked, live):
    """A request for other keys, named or live, stays whole when this key lists."""
    group = ListingGroup("u1", "openai", KEY, sign_in=A)
    request = _request(KEY, asked=asked)
    assert _after_listing(request, group, VERSION, live) == request


@pytest.mark.parametrize(("asked", "live"), [((A, B), []), ((), [str(A), str(B)])])
def test_a_key_listing_drops_itself_from_a_kind_wide_request_that_asks_it(asked, live):
    """The key leaves the keys the request asks, named or live, and the others stay."""
    group = ListingGroup("u1", "openai", KEY, sign_in=A)
    request = _request(KEY, asked=asked)
    assert _after_listing(request, group, VERSION, live) == {
        **request,
        "asked": [str(B)],
    }


CLAIM = ListingClaim(
    user_id="u1",
    harness="codex",
    kind=SUB,
    version=VERSION,
    attempts=1,
    requested_at=ASKED_AT,
)


@pytest.mark.parametrize(
    ("request_", "holds"),
    [
        (_request(attempts=1), True),
        (_request(attempts=2), False),
        (_request(attempts=1, requested_at="2026-12-08T11:30:00+00:00"), False),
        (_request(KEY, attempts=1), False),
        (_request(sign_in=B, attempts=1), False),
        (_request(attempts=0), False),
    ],
)
def test_a_claim_holds_only_the_request_it_leased(request_, holds):
    """A re-claim or a later ask is another request: attempts and time must match."""
    assert _holds(request_, CLAIM) is holds


# --- folding old asks --------------------------------------------------------


def _fold(
    requested: list[dict[str, Any]],
    *,
    per_credential: bool = False,
    live: dict[str, list[str]] | None = None,
    kind: CredentialKind | None = SUB,
) -> list[dict[str, Any]]:
    """`_grouped` for user u1 whose sign-in A is of `kind`, or of no row at all."""
    kinds = {} if kind is None else {("u1", str(A)): kind.value}
    return _grouped(
        requested,
        "u1",
        kinds,
        NOW,
        per_credential=per_credential,
        live_by_kind=live or {},
    )


def test_an_old_ask_joins_the_waiting_request_of_its_kind():
    """The sign-in is appended to the asked keys, after those already there."""
    waiting = _request(asked=(B,))
    assert _fold([waiting, _legacy(A)]) == [{**waiting, "asked": [str(B), str(A)]}]


def test_an_old_ask_already_named_is_not_listed_twice():
    """A sign-in the waiting request already asks through is not appended again."""
    waiting = _request(asked=(A,))
    assert _fold([waiting, _legacy(A)]) == [waiting]


def test_an_old_ask_whose_sign_in_row_is_gone_is_dropped():
    """With no credential row there is no kind to join, so the ask disappears."""
    waiting = _request(asked=(B,))
    assert _fold([waiting, _legacy(A)], kind=None) == [waiting]


def test_an_old_ask_does_not_join_a_leased_request_or_another_kind():
    """A leased request keeps its asks, and another kind's request is not its group."""
    leased = _request(asked=(B,), claimed_until=ACTIVE, attempts=1)
    other = _request(KEY, asked=(C,))
    folded = _fold([leased, other, _legacy(A)])
    assert folded == [leased, other, _request(asked=(A,))]


def test_an_old_ask_with_a_live_lease_keeps_its_own_request():
    """It is not folded into the waiting request, and its lease and attempts stay."""
    waiting = _request(asked=(B,))
    own = _legacy(A, claimed_until=ACTIVE, attempts=1)
    assert _fold([waiting, own]) == [
        waiting,
        _request(asked=(A,), claimed_until=ACTIVE, attempts=1),
    ]


def test_an_old_ask_with_a_lapsed_lease_joins_the_waiting_request():
    """A lease that ran out no longer keeps the ask apart."""
    waiting = _request(asked=(B,))
    folded = _fold([waiting, _legacy(A, claimed_until=LAPSED, attempts=1)])
    assert folded == [{**waiting, "asked": [str(B), str(A)]}]


def test_an_old_ask_whose_lease_ends_exactly_now_joins_the_waiting_request():
    """A lease that ends at this instant has lapsed, as the claim reads it."""
    waiting = _request(asked=(B,))
    folded = _fold([waiting, _legacy(A, claimed_until=NOW.isoformat(), attempts=1)])
    assert folded == [{**waiting, "asked": [str(B), str(A)]}]


def test_a_per_key_row_adds_an_old_ask_to_a_kind_request_naming_other_keys():
    """The request keeps the key it was asked through and gains the old ask's key."""
    named = _request(KEY, asked=(B,))
    folded = _fold([named, _legacy(A)], per_credential=True, kind=KEY)
    assert folded == [
        _request(KEY, sign_in=B, asked=(B,)),
        _request(KEY, sign_in=A, asked=(A,)),
    ]


def test_a_per_key_row_keeps_an_old_ask_for_another_key_with_its_attempts():
    """The ask is not joined to the other key's request, so its lapsed lease stays."""
    held = _request(KEY, sign_in=B, asked=(B,))
    old = _legacy(A, claimed_until=LAPSED, attempts=1)
    folded = _fold([held, old], per_credential=True, kind=KEY)
    assert folded == [
        held,
        _request(KEY, sign_in=A, asked=(A,), claimed_until=LAPSED, attempts=1),
    ]


def test_a_per_key_row_adds_nothing_for_an_old_ask_its_key_already_asks():
    """A request already asking through the key takes the old ask as its own."""
    held = _request(KEY, sign_in=A, asked=(A,))
    assert _fold([held, _legacy(A)], per_credential=True, kind=KEY) == [held]


def test_a_per_key_row_does_not_fold_an_old_ask_into_another_keys_request():
    """The ask becomes its own key's request beside the other key's."""
    held = _request(KEY, sign_in=B, asked=(B,))
    folded = _fold([held, _legacy(A)], per_credential=True, kind=KEY)
    assert folded == [held, _request(KEY, sign_in=A, asked=(A,))]


def test_a_per_key_row_with_a_kind_wide_request_adds_no_ask_to_it():
    """A request for every live key of the kind already covers the old ask."""
    wide = _request(KEY, asked=())
    live = {KEY.value: [str(A), str(B)]}
    folded = _fold([wide, _legacy(A)], per_credential=True, live=live, kind=KEY)
    assert folded == [
        _request(KEY, sign_in=A, asked=(A,)),
        _request(KEY, sign_in=B, asked=(B,)),
    ]


def test_a_key_request_expands_to_its_own_ask_and_each_extra_key_added():
    """An extra key becomes a request of its own, unleased and not yet tried."""
    request = _request(
        KEY, sign_in=A, asked=(A, B, C, B), claimed_until=ACTIVE, attempts=1
    )
    assert _per_key(request, {}) == [
        {**request, "asked": [str(A)]},
        {
            **request,
            "sign_in": str(B),
            "asked": [str(B)],
            "claimed_until": None,
            "attempts": 0,
        },
        {
            **request,
            "sign_in": str(C),
            "asked": [str(C)],
            "claimed_until": None,
            "attempts": 0,
        },
    ]


def test_a_kind_wide_request_expands_to_its_asked_keys():
    """Only the keys it was asked through, each keeping the request's lease."""
    request = _request(KEY, asked=(B,), claimed_until=LAPSED, attempts=1)
    live = {KEY.value: [str(A), str(B), str(C)]}
    assert _per_key(request, live) == [
        {**request, "sign_in": str(B), "asked": [str(B)]}
    ]


def test_a_kind_wide_request_naming_no_key_expands_to_the_live_keys_of_its_kind():
    """With no named key it covers every live key of that kind, and none if none."""
    request = _request(KEY, asked=())
    live = {KEY.value: [str(A), str(B)], SUB.value: [str(C)]}
    assert _per_key(request, live) == [
        {**request, "sign_in": str(A), "asked": [str(A)]},
        {**request, "sign_in": str(B), "asked": [str(B)]},
    ]
    assert _per_key(request, {SUB.value: [str(C)]}) == []


# --- claim_listings ----------------------------------------------------------


def _leased(request: dict[str, Any]) -> dict[str, Any]:
    """`request` as a claim stores it: leased from now and one attempt more."""
    return {
        **request,
        "claimed_until": (NOW + LEASE).isoformat(),
        "attempts": request["attempts"] + 1,
    }


async def test_a_claim_leases_the_group_it_names_and_counts_the_attempt(monkeypatch):
    """The row stores the lease and the attempt; the claim names the group and asks."""
    clock = _clock(monkeypatch)
    request = _request(asked=(A, B))
    row = _row([request])
    session = _session(eligible=["u1"], rows=[row])
    claims = await claim_listings(session, lease=LEASE, limit=3)
    assert claims == [
        ListingClaim(
            user_id="u1",
            harness="codex",
            kind=SUB,
            sign_in=None,
            version=VERSION,
            attempts=1,
            requested_at=ASKED_AT,
            asked=(A, B),
        )
    ]
    assert row.requested == [_leased(request)]
    assert row.updated_at == NOW
    assert session.flushes == 1
    assert clock.await_count == 2
    assert session.principals_locked == ["u1"]
    assert session.rows_locked == [row]


async def test_the_claim_reads_with_the_clock_it_locks_under(monkeypatch):
    """Principals are chosen at the first reading and rows re-read at the second."""
    _clock(monkeypatch)
    session = _session(eligible=["u1"], rows=[_row([_request()])])
    await claim_listings(session, lease=LEASE, limit=3)
    principals, rows = session.reads
    assert "2026-12-08 12:00:00+00:00" in principals
    assert "2026-12-08 12:00:05+00:00" not in principals
    assert "2026-12-08 12:00:05+00:00" in rows
    assert "user_cli_models.user_id IN ('u1')" in rows


async def test_no_eligible_principal_ends_the_claim_with_one_read(monkeypatch):
    """With no principal to lock there is no row read, no write and one clock read."""
    clock = AsyncMock(side_effect=[READ_AT])
    monkeypatch.setattr(service, "database_now", clock)
    session = _session(eligible=[], rows=[_row([_request()])])
    assert await claim_listings(session, lease=LEASE, limit=3) == []
    assert len(session.reads) == 1
    assert session.flushes == 0


async def test_a_claim_takes_one_request_per_principal_up_to_the_limit(monkeypatch):
    """Two of three principals are claimed, each from its own oldest row."""
    _clock(monkeypatch)
    rows = [_row([_request()], user_id=f"u{i}") for i in (1, 2, 3)]
    session = _session(eligible=["u1", "u2", "u3"], rows=rows)
    claims = await claim_listings(session, lease=LEASE, limit=2)
    assert [claim.user_id for claim in claims] == ["u1", "u2"]
    assert [row.requested[0]["attempts"] for row in rows] == [1, 1, 0]
    assert session.principals_locked == ["u1", "u2"]


async def test_rows_are_claimed_oldest_first(monkeypatch):
    """The row read orders by update time, then user, then harness."""
    _clock(monkeypatch)
    late = _row([_request()], user_id="u1", updated_at=EARLIER + timedelta(hours=1))
    early = _row([_request()], user_id="u2")
    session = _session(eligible=["u2", "u1"], rows=[late, early])
    claims = await claim_listings(session, lease=LEASE, limit=2)
    assert [claim.user_id for claim in claims] == ["u2", "u1"]


async def test_a_tight_limit_claims_the_principals_waiting_longest(monkeypatch):
    """The principal read orders by each one's oldest row before its limit cuts."""
    _clock(monkeypatch)
    hours = {"u1": 3, "u2": 1, "u3": 2}
    rows = [
        _row([_request()], user_id=user, updated_at=EARLIER + timedelta(hours=late))
        for user, late in hours.items()
    ]
    session = _session(eligible=["u1", "u2", "u3"], rows=rows)
    claims = await claim_listings(session, lease=LEASE, limit=2)
    assert [claim.user_id for claim in claims] == ["u2", "u3"]
    assert session.principals_locked == ["u2", "u3"]


async def test_a_principal_another_claim_holds_is_skipped(monkeypatch):
    """Both reads skip locked rows, so a busy principal waits for the next sweep."""
    _clock(monkeypatch)
    rows = [_row([_request()], user_id=user) for user in ("u1", "u2")]
    session = _session(eligible=["u1", "u2"], rows=rows, locked={"u1"})
    claims = await claim_listings(session, lease=LEASE, limit=3)
    assert [claim.user_id for claim in claims] == ["u2"]
    assert rows[0].requested[0]["attempts"] == 0


async def test_a_row_another_writer_holds_is_skipped(monkeypatch):
    """A row locked since the principals' read waits for the next sweep."""
    _clock(monkeypatch)
    rows = [_row([_request()], user_id=user) for user in ("u1", "u2")]
    session = _session(eligible=["u1", "u2"], rows=rows, row_locked={"u1"})
    claims = await claim_listings(session, lease=LEASE, limit=3)
    assert [claim.user_id for claim in claims] == ["u2"]
    assert rows[0].requested == [_request()]


async def test_a_row_a_concurrent_writer_leased_since_the_read_is_left_alone(
    monkeypatch,
):
    """A lease committed after the snapshot keeps the whole row, not its request."""
    _clock(monkeypatch)
    leased = _request(KEY, asked=(B,), claimed_until=ACTIVE, attempts=1)
    held = _row([leased, _request()], user_id="u1")
    free = _row([_request()], user_id="u2")
    session = _session(eligible=["u1", "u2"], rows=[held, free])
    claims = await claim_listings(session, lease=LEASE, limit=3)
    assert [claim.user_id for claim in claims] == ["u2"]
    assert held.requested == [leased, _request()]
    assert held.updated_at == EARLIER


async def test_a_row_whose_requests_were_cleared_since_the_read_is_not_rewritten(
    monkeypatch,
):
    """A writer that emptied the queue first leaves nothing to claim or store."""
    _clock(monkeypatch)
    row = _row([])
    session = _session(eligible=["u1"], rows=[row])
    assert await claim_listings(session, lease=LEASE, limit=3) == []
    assert row.updated_at == EARLIER
    assert row.versions == {}


async def test_one_request_is_claimed_per_row_and_the_others_wait(monkeypatch):
    """The first request is leased; a later one, even an exhausted one, is kept."""
    _clock(monkeypatch)
    first = _request(SUB)
    second = _request(KEY, asked=(B,))
    exhausted = _request(KEY, asked=(C,), sign_in=C, attempts=2)
    row = _row([first, second, exhausted])
    session = _session(eligible=["u1"], rows=[row])
    claims = await claim_listings(session, lease=LEASE, limit=3)
    assert [claim.kind for claim in claims] == [SUB]
    assert row.requested == [_leased(first), second, exhausted]
    assert row.versions == {}


async def test_a_lapsed_lease_is_claimed_again_with_one_more_attempt(monkeypatch):
    """The lease ran out, so the request is leased again and its failure cleared."""
    _clock(monkeypatch)
    request = _request(
        claimed_until=LAPSED, attempts=1, last_failure="provider_timeout"
    )
    row = _row([request])
    session = _session(eligible=["u1"], rows=[row])
    (claim,) = await claim_listings(session, lease=LEASE, limit=3)
    assert claim.attempts == 2
    plain = _request(claimed_until=LAPSED, attempts=1)
    assert row.requested == [_leased(plain)]


async def test_a_per_key_request_claims_its_own_key(monkeypatch):
    """The claim names the key it leases and the group it belongs to."""
    _clock(monkeypatch)
    row = _row([_request(KEY, sign_in=A, asked=(A,))], harness="openai")
    session = _session(eligible=["u1"], rows=[row])
    (claim,) = await claim_listings(session, lease=LEASE, limit=3)
    assert (claim.harness, claim.kind, claim.sign_in, claim.asked) == (
        "openai",
        KEY,
        A,
        (A,),
    )
    assert claim.key == str(A)


async def test_an_old_ask_names_its_kind_from_the_sign_in_row(monkeypatch):
    """The sign-in's row gives the kind; one with no row is dropped from the queue."""
    _clock(monkeypatch)
    row = _row([_legacy(A), _legacy(B)])
    credentials = [_credential(A, kind=SUB)]
    session = _session(eligible=["u1"], rows=[row], credentials=credentials)
    (claim,) = await claim_listings(session, lease=LEASE, limit=3)
    assert (claim.kind, claim.sign_in, claim.asked) == (SUB, None, (A,))
    assert row.requested == [_leased(_request(SUB, asked=(A,)))]
    assert sum("FROM user_credentials" in read for read in session.reads) == 1


async def test_a_kind_wide_ask_on_a_per_key_row_expands_to_the_users_live_keys(
    monkeypatch,
):
    """Each live key of that provider and kind gets a request; the first is claimed."""
    _clock(monkeypatch)
    wide = _request(KEY, asked=())
    row = _row([wide], harness="openai")
    credentials = [
        _credential(A),
        _credential(B),
        _credential(C, revoked=True),
        _credential(UUID(int=4), kind=SUB),
        _credential(UUID(int=5), user_id="u2"),
        _credential(UUID(int=6), provider=CredentialProvider.ANTHROPIC),
    ]
    session = _session(eligible=["u1"], rows=[row], credentials=credentials)
    (claim,) = await claim_listings(session, lease=LEASE, limit=3)
    assert (claim.sign_in, claim.asked) == (A, (A,))
    assert row.requested == [
        _leased(_request(KEY, sign_in=A, asked=(A,))),
        _request(KEY, sign_in=B, asked=(B,)),
    ]


async def test_old_asks_of_every_row_look_up_their_kinds(monkeypatch):
    """One read names the sign-ins of all the rows, so each row's ask is kept."""
    _clock(monkeypatch)
    first = _row([_legacy(A)], user_id="u1")
    second = _row([_legacy(B)], user_id="u2")
    credentials = [_credential(A, kind=SUB), _credential(B, user_id="u2", kind=SUB)]
    session = _session(
        eligible=["u1", "u2"], rows=[first, second], credentials=credentials
    )
    claims = await claim_listings(session, lease=LEASE, limit=3)
    assert [(c.user_id, c.kind, c.asked) for c in claims] == [
        ("u1", SUB, (A,)),
        ("u2", SUB, (B,)),
    ]
    assert sum("FROM user_credentials" in read for read in session.reads) == 1


async def test_an_old_ask_on_a_per_key_row_becomes_its_keys_request(monkeypatch):
    """The sign-in's row gives the kind, and the per-key row keeps the key."""
    _clock(monkeypatch)
    row = _row([_legacy(A)], harness="openai")
    session = _session(eligible=["u1"], rows=[row], credentials=[_credential(A)])
    (claim,) = await claim_listings(session, lease=LEASE, limit=3)
    assert (claim.kind, claim.sign_in, claim.asked) == (KEY, A, (A,))
    assert row.requested == [_leased(_request(KEY, sign_in=A, asked=(A,)))]
    assert sum("FROM user_credentials" in read for read in session.reads) == 1


async def test_an_old_ask_whose_lease_lapsed_joins_the_waiting_request_in_a_claim(
    monkeypatch,
):
    """The claim's own time decides the lease has lapsed, so the ask is folded."""
    _clock(monkeypatch)
    waiting = _request(asked=(B,))
    row = _row([waiting, _legacy(A, claimed_until=LAPSED, attempts=1)])
    session = _session(
        eligible=["u1"], rows=[row], credentials=[_credential(A, kind=SUB)]
    )
    (claim,) = await claim_listings(session, lease=LEASE, limit=3)
    assert (claim.attempts, claim.asked) == (1, (B, A))
    assert row.requested == [_leased({**waiting, "asked": [str(B), str(A)]})]


async def test_a_shared_cli_row_reads_no_live_keys(monkeypatch):
    """Only a per-key row expands a kind-wide ask, so no sign-in read is made."""
    _clock(monkeypatch)
    row = _row([_request(asked=())])
    session = _session(eligible=["u1"], rows=[row], credentials=[_credential(A)])
    (claim,) = await claim_listings(session, lease=LEASE, limit=3)
    assert claim.asked == ()
    assert not any("FROM user_credentials" in read for read in session.reads)


async def test_a_kind_request_naming_its_keys_reads_no_live_keys(monkeypatch):
    """Only a request naming no key needs the live ones; this one has its key."""
    _clock(monkeypatch)
    row = _row([_request(KEY, asked=(B,))], harness="openai")
    session = _session(eligible=["u1"], rows=[row], credentials=[_credential(A)])
    (claim,) = await claim_listings(session, lease=LEASE, limit=3)
    assert (claim.sign_in, claim.asked) == (B, (B,))
    assert not any("FROM user_credentials" in read for read in session.reads)


async def test_each_principals_kind_wide_ask_expands_to_its_own_providers_keys(
    monkeypatch,
):
    """Two users on two providers share one read; each row takes only its own keys."""
    _clock(monkeypatch)
    wide = _request(KEY, asked=())
    openai = _row([wide], user_id="u1", harness="openai")
    anthropic = _row([wide], user_id="u2", harness="anthropic")
    credentials = [
        _credential(A, user_id="u1"),
        _credential(B, user_id="u1", provider=CredentialProvider.ANTHROPIC),
        _credential(C, user_id="u2"),
        _credential(UUID(int=4), user_id="u2", provider=CredentialProvider.ANTHROPIC),
    ]
    session = _session(
        eligible=["u1", "u2"], rows=[openai, anthropic], credentials=credentials
    )
    claims = await claim_listings(session, lease=LEASE, limit=3)
    assert [(c.user_id, c.sign_in) for c in claims] == [("u1", A), ("u2", UUID(int=4))]
    assert openai.requested == [_leased(_request(KEY, sign_in=A, asked=(A,)))]
    assert anthropic.requested == [
        _leased(_request(KEY, sign_in=UUID(int=4), asked=(UUID(int=4),)))
    ]
    assert sum("FROM user_credentials" in read for read in session.reads) == 1


async def test_a_request_whose_lease_ends_exactly_now_is_claimed(monkeypatch):
    """A lease ending at this instant has lapsed, so the request is leased again."""
    _clock(monkeypatch)
    request = _request(claimed_until=NOW.isoformat(), attempts=1)
    row = _row([request])
    session = _session(eligible=["u1"], rows=[row])
    (claim,) = await claim_listings(session, lease=LEASE, limit=3)
    assert claim.attempts == 2
    assert row.requested == [_leased(request)]


async def test_a_row_of_a_cli_with_no_listing_claims_as_a_shared_group(monkeypatch):
    """A harness the listing table no longer holds has no provider and no keys."""
    _clock(monkeypatch)
    row = _row([_request(asked=())], harness="retired-cli")
    session = _session(eligible=["u1"], rows=[row], credentials=[_credential(A)])
    (claim,) = await claim_listings(session, lease=LEASE, limit=3)
    assert (claim.harness, claim.kind, claim.sign_in) == ("retired-cli", SUB, None)
    assert not any("FROM user_credentials" in read for read in session.reads)


def _exhausted(**extra: Any) -> dict[str, Any]:
    """A request whose lease lapsed after its second attempt, so it fails this claim."""
    return _request(claimed_until=LAPSED, attempts=2, **extra)


async def test_an_exhausted_request_that_may_retry_stores_nothing(monkeypatch):
    """A retryable failure leaves the stored lists as they are; the request goes."""
    _clock(monkeypatch)
    versions = {VERSION: {SUB.value: _good()}}
    row = _row([_exhausted(last_failure="provider_timeout")], versions=versions)
    session = _session(eligible=["u1"], rows=[row])
    assert await claim_listings(session, lease=LEASE, limit=3) == []
    assert row.requested == []
    assert row.versions == {VERSION: {SUB.value: _good()}}
    assert row.updated_at == NOW


async def test_an_exhausted_request_stamps_the_groups_kept_list_as_tried(monkeypatch):
    """A refusal that cannot retry marks the good list checked, with fields tried."""
    _clock(monkeypatch)
    _bound_fields(monkeypatch)
    good = _good()
    versions = {VERSION: {SUB.value: good}}
    row = _row([_exhausted(last_failure="invalid_response")], versions=versions)
    session = _session(eligible=["u1"], rows=[row])
    assert await claim_listings(session, lease=LEASE, limit=3) == []
    assert row.requested == []
    assert row.versions == {
        VERSION: {
            SUB.value: {
                **good,
                "checked_at": NOW.isoformat(),
                "checked_version": VERSION,
                "checked_reason": None,
                "unusable": [],
                "tried_catalog_fields": ["codex-field"],
            }
        }
    }
    assert row.updated_at == NOW


async def test_an_exhausted_request_stamps_the_release_its_list_was_kept_at(
    monkeypatch,
):
    """The stamp lands on the kept list's release and carries the refusals in force."""
    _clock(monkeypatch)
    _bound_fields(monkeypatch)
    kept = _good()
    refusing = _failed(EARLIER + timedelta(hours=1), unusable=(B,))
    row = _row(
        [_exhausted()],
        versions={"0.1.0": {SUB.value: kept}, VERSION: {SUB.value: refusing}},
    )
    session = _session(eligible=["u1"], rows=[row])
    await claim_listings(session, lease=LEASE, limit=3)
    assert row.versions == {
        "0.1.0": {
            SUB.value: {
                **kept,
                "checked_at": NOW.isoformat(),
                "checked_version": VERSION,
                "checked_reason": None,
                "unusable": [str(B)],
                "tried_catalog_fields": ["codex-field"],
            }
        },
        VERSION: {SUB.value: refusing},
    }


async def test_an_exhausted_request_with_no_good_list_stores_a_timed_out_entry(
    monkeypatch,
):
    """A crashed attempt with no list reads `listing_timed_out`, keeping refusals."""
    _clock(monkeypatch)
    versions = {"0.1.0": {SUB.value: _failed(unusable=(B,))}}
    row = _row([_exhausted()], versions=versions)
    session = _session(eligible=["u1"], rows=[row])
    await claim_listings(session, lease=LEASE, limit=3)
    assert row.versions == {
        "0.1.0": {SUB.value: _failed(unusable=(B,))},
        VERSION: {
            SUB.value: {
                "models": [],
                "listed_at": NOW.isoformat(),
                "reason": LISTING_TIMED_OUT,
                "cause": None,
                "reported_version": None,
                "listed_with": None,
                "unusable": [str(B)],
                "tried_catalog_fields": [],
            }
        },
    }
    assert row.requested == []


async def test_an_exhausted_key_request_is_stored_under_its_own_key(monkeypatch):
    """A per-key group's failure is keyed by its sign-in, not by its kind."""
    _clock(monkeypatch)
    request = _request(KEY, sign_in=A, asked=(A,), claimed_until=LAPSED, attempts=2)
    row = _row([request], harness="openai")
    session = _session(eligible=["u1"], rows=[row])
    await claim_listings(session, lease=LEASE, limit=3)
    assert list(row.versions[VERSION]) == [str(A)]
    assert row.versions[VERSION][str(A)]["reason"] == LISTING_TIMED_OUT


async def test_an_exhausted_key_request_stamps_that_keys_own_list(monkeypatch):
    """The key's list at the request's release is stamped, under that key."""
    _clock(monkeypatch)
    _bound_fields(monkeypatch)
    own = _good()
    refusing = _good(EARLIER + timedelta(hours=1), unusable=[str(B)])
    request = _request(KEY, sign_in=A, asked=(A,), claimed_until=LAPSED, attempts=2)
    row = _row(
        [request],
        harness="openai",
        versions={VERSION: {str(A): own}, "0.2.0": {str(A): refusing}},
    )
    session = _session(eligible=["u1"], rows=[row])
    await claim_listings(session, lease=LEASE, limit=3)
    assert row.versions == {
        VERSION: {
            str(A): {
                **own,
                "checked_at": NOW.isoformat(),
                "checked_version": VERSION,
                "checked_reason": None,
                "unusable": [str(B)],
                "tried_catalog_fields": ["openai-field"],
            }
        },
        "0.2.0": {str(A): refusing},
    }


async def test_an_exhausted_key_request_with_no_list_keeps_that_keys_refusals(
    monkeypatch,
):
    """The timed-out entry carries the refusals of the key's own group."""
    _clock(monkeypatch)
    request = _request(KEY, sign_in=A, asked=(A,), claimed_until=LAPSED, attempts=2)
    row = _row(
        [request],
        harness="openai",
        versions={"0.1.0": {str(A): _failed(unusable=(B,))}},
    )
    session = _session(eligible=["u1"], rows=[row])
    await claim_listings(session, lease=LEASE, limit=3)
    assert row.versions[VERSION][str(A)]["unusable"] == [str(B)]


async def test_an_exhausted_request_is_stored_beside_the_one_that_is_claimed(
    monkeypatch,
):
    """The failure and the new lease land in one write to the row."""
    _clock(monkeypatch)
    fresh = _request(KEY, asked=(B,))
    row = _row([_exhausted(), fresh])
    session = _session(eligible=["u1"], rows=[row])
    (claim,) = await claim_listings(session, lease=LEASE, limit=3)
    assert claim.kind == KEY
    assert row.requested == [_leased(fresh)]
    assert row.versions[VERSION][SUB.value]["reason"] == LISTING_TIMED_OUT


async def test_a_max_attempts_of_three_lets_a_second_try_claim(monkeypatch):
    """A request at two attempts is claimed again when three are allowed."""
    _clock(monkeypatch)
    row = _row([_exhausted()])
    session = _session(eligible=["u1"], rows=[row])
    (claim,) = await claim_listings(session, lease=LEASE, limit=3, max_attempts=3)
    assert claim.attempts == 3
    assert row.versions == {}


# --- next_listing_delay and sign-in reads ------------------------------------


@pytest.mark.parametrize(
    ("delay", "expected"),
    [
        (None, None),
        (Decimal("-3.5"), 0.0),
        (Decimal("0"), 0.0),
        (Decimal("2.5"), 2.5),
        (7, 7.0),
    ],
)
async def test_the_delay_is_the_seconds_to_the_earliest_request_never_negative(
    delay, expected
):
    """Nothing pending is None, a lapsed deadline is 0 and the rest is a float."""
    result = await next_listing_delay(_session(delay=delay))
    assert result == expected
    assert result is None or isinstance(result, float)


async def test_a_request_on_a_locked_principal_makes_the_delay_read_fail_not_wait():
    """The read backs off with an error rather than waiting on another transaction."""
    with pytest.raises(_LockBusy):
        await next_listing_delay(_session(delay=1, locked={"u1"}))


CREDENTIALS = [
    _credential(A),
    _credential(B, revoked=True),
    _credential(C, user_id="u2"),
    _credential(UUID(int=4), provider=CredentialProvider.ANTHROPIC),
    _credential(UUID(int=5), kind=SUB),
]


@pytest.mark.parametrize(
    ("provider", "kind", "credential_id", "live"),
    [
        (CredentialProvider.OPENAI, KEY, None, True),
        (CredentialProvider.OPENAI, KEY, A, True),
        (CredentialProvider.OPENAI, KEY, B, False),
        (CredentialProvider.OPENAI, KEY, C, False),
        (CredentialProvider.OPENAI, KEY, UUID(int=4), False),
        (CredentialProvider.OPENAI, SUB, None, True),
        (CredentialProvider.OPENAI, SUB, A, False),
        (CredentialProvider.ANTHROPIC, SUB, None, False),
        (CredentialProvider.XAI, KEY, None, False),
    ],
)
async def test_a_live_sign_in_is_the_users_own_unrevoked_one_of_that_provider_and_kind(
    provider, kind, credential_id, live
):
    """A revoked, another user's, provider's or kind's sign-in does not count."""
    session = _session(credentials=CREDENTIALS)
    result = await _has_live_sign_in(
        session,
        user_id="u1",
        provider=provider,
        kind=kind,
        credential_id=credential_id,
    )
    assert result is live


async def test_a_group_with_only_revoked_sign_ins_has_none_live():
    """A user whose every key of the group was revoked holds no live sign-in."""
    session = _session(credentials=[_credential(B, revoked=True)])
    assert not await _has_live_sign_in(
        session, user_id="u1", provider=CredentialProvider.OPENAI, kind=KEY
    )
