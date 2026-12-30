"""CLI listing records and requests with input-aware transaction doubles."""

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock, call
from uuid import uuid4

from ge_api.services import user_cli_models as listings
from ge_core.models.credential import CredentialKind


async def test_stale_claim_cannot_overwrite_newer_request(monkeypatch):
    """A superseded lease reads its locked row but cannot write or flush it."""
    key = uuid4()
    claim = listings.ListingClaim(
        user_id="alice",
        harness="openrouter",
        kind=CredentialKind.API_KEY,
        sign_in=key,
        version="*",
        attempts=1,
        requested_at="2026-12-08T00:00:00+00:00",
    )
    request = {
        "kind": "api_key",
        "sign_in": str(key),
        "asked": [str(key)],
        "version": "*",
        "requested_at": claim.requested_at,
        "attempts": 2,
        "claimed_until": None,
    }
    row = SimpleNamespace(versions={}, requested=[request], updated_at=None)
    session = SimpleNamespace(flush=AsyncMock())

    async def locked(received_session, *, user_id, harness, create):
        """Return only the requested user's locked listing row."""
        assert (received_session, user_id, harness, create) == (
            session,
            "alice",
            "openrouter",
            True,
        )
        return row

    lock = AsyncMock(side_effect=locked)
    clock = AsyncMock(return_value=datetime(2026, 12, 8, tzinfo=UTC))
    tracker = Mock()
    tracker.attach_mock(lock, "lock")
    tracker.attach_mock(clock, "clock")
    tracker.attach_mock(session.flush, "flush")
    monkeypatch.setattr(listings, "_locked_row", lock)
    monkeypatch.setattr(listings, "database_now", clock)
    await listings.record_listing(
        session,
        group=claim,
        version="*",
        models=[{"id": "model"}],
        reason=None,
        reported_version="*",
    )
    assert row.versions == {} and row.requested == [request] and row.updated_at is None
    assert tracker.mock_calls == [
        call.lock(session, user_id="alice", harness="openrouter", create=True)
    ]
    clock.assert_not_awaited()
    session.flush.assert_not_awaited()


async def test_record_success_replaces_only_its_key_and_clears_its_request(monkeypatch):
    """A direct listing updates its own models and leaves a peer's state intact."""
    a, b = uuid4(), uuid4()
    group = listings.ListingGroup(
        user_id="alice", harness="openrouter", kind=CredentialKind.API_KEY, sign_in=a
    )
    now = datetime(2026, 12, 8, tzinfo=UTC)
    old = listings._entry(
        models=[{"id": "old"}],
        reason=None,
        reported_version="*",
        listed_at=now,
        listed_with=str(a),
        unusable=[str(a)],
    )
    peer = listings._entry(
        models=[{"id": "peer"}],
        reason=None,
        reported_version="*",
        listed_at=now,
        listed_with=str(b),
    )

    def request(key):
        """Build the stored per-key request shape."""
        return {
            "kind": "api_key",
            "sign_in": str(key),
            "asked": [str(key)],
            "version": "*",
            "requested_at": now.isoformat(),
            "attempts": 0,
            "claimed_until": None,
        }

    other = request(b)
    row = SimpleNamespace(
        versions={"*": {str(a): old, str(b): peer}},
        requested=[request(a), other],
        updated_at=None,
    )
    session = SimpleNamespace(flush=AsyncMock(), execute=AsyncMock())

    async def locked(received_session, *, user_id, harness, create):
        """Return the matching user's row only for a creating lock."""
        assert (received_session, user_id, harness, create) == (
            session,
            "alice",
            "openrouter",
            True,
        )
        return row

    async def clock(received_session):
        """Return this transaction's database time."""
        assert received_session is session
        return now

    lock, db_now = AsyncMock(side_effect=locked), AsyncMock(side_effect=clock)
    monkeypatch.setattr(listings, "_locked_row", lock)
    monkeypatch.setattr(listings, "database_now", db_now)
    await listings.record_listing(
        session,
        group=group,
        version="*",
        models=[{"id": "new"}],
        reason=None,
        reported_version="*",
        listed_with=a,
        refused=[b],
    )
    saved = row.versions["*"][str(a)]
    assert (
        saved["models"],
        saved["reason"],
        saved["listed_with"],
        saved["unusable"],
    ) == ([{"id": "new"}], None, str(a), [str(b)])
    assert (
        row.versions["*"][str(b)] == peer
        and row.requested == [other]
        and row.updated_at == now
    )
    lock.assert_awaited_once_with(
        session, user_id="alice", harness="openrouter", create=True
    )
    db_now.assert_awaited_once_with(session)
    session.flush.assert_awaited_once()
    session.execute.assert_awaited_once()


async def test_retryable_claim_preserves_good_models_and_keeps_request(monkeypatch):
    """A failed relist keeps the last good models and retains its leased request."""
    key = uuid4()
    earlier = datetime(2026, 12, 7, tzinfo=UTC)
    now = datetime(2026, 12, 8, tzinfo=UTC)
    claim = listings.ListingClaim(
        user_id="alice",
        harness="codex",
        kind=CredentialKind.API_KEY,
        version="new",
        attempts=1,
        requested_at=earlier.isoformat(),
    )
    request = {
        "kind": "api_key",
        "asked": [str(key)],
        "version": "new",
        "requested_at": claim.requested_at,
        "attempts": 1,
        "claimed_until": now.isoformat(),
    }
    good = listings._entry(
        models=[{"id": "good"}],
        reason=None,
        reported_version="old",
        listed_at=earlier,
        listed_with=str(key),
        tried_catalog_fields=["old-field"],
    )
    row = SimpleNamespace(
        versions={"old": {"api_key": good}}, requested=[request], updated_at=None
    )
    session = SimpleNamespace(flush=AsyncMock())

    async def locked(received_session, *, user_id, harness, create):
        """Return only this user's codex row under the creating lock."""
        assert (received_session, user_id, harness, create) == (
            session,
            "alice",
            "codex",
            True,
        )
        return row

    lock = AsyncMock(side_effect=locked)
    monkeypatch.setattr(listings, "_locked_row", lock)
    monkeypatch.setattr(listings, "database_now", AsyncMock(return_value=now))
    await listings.record_listing(
        session,
        group=claim,
        version="new",
        models=[],
        reason="provider_timeout",
        reported_version="new",
    )
    kept = row.versions["old"]["api_key"]
    assert kept["models"] == [{"id": "good"}] and kept["checked_version"] == "new"
    assert (
        kept["checked_reason"] == "provider_timeout"
        and kept["checked_at"] == now.isoformat()
    )
    assert row.requested == [{**request, "last_failure": "provider_timeout"}]
    assert "new" not in row.versions and row.updated_at == now
    lock.assert_awaited_once_with(
        session, user_id="alice", harness="codex", create=True
    )
    session.flush.assert_awaited_once()


async def test_request_listing_joins_waiting_ask_and_leaves_duplicate_unchanged(
    monkeypatch,
):
    """A shared group's waiting request gains a new sign-in only once."""
    a, b = uuid4(), uuid4()
    now = datetime(2026, 12, 8, tzinfo=UTC)
    waiting = {
        "kind": "api_key",
        "asked": [str(a)],
        "version": "v1",
        "requested_at": now.isoformat(),
        "attempts": 0,
        "claimed_until": None,
    }
    row = SimpleNamespace(requested=[waiting], updated_at=None)
    session = SimpleNamespace(flush=AsyncMock())

    async def locked(received_session, *, user_id, harness, create):
        """Return the requested shared group row."""
        assert (received_session, user_id, harness, create) == (
            session,
            "alice",
            "codex",
            True,
        )
        return row

    lock, clock = AsyncMock(side_effect=locked), AsyncMock(return_value=now)
    monkeypatch.setattr(listings, "_locked_row", lock)
    monkeypatch.setattr(listings, "database_now", clock)
    assert (
        await listings.request_listing(
            session,
            user_id="alice",
            harness="codex",
            kind=CredentialKind.API_KEY,
            version="v1",
            asked=b,
        )
        is False
    )
    assert (
        row.requested == [{**waiting, "asked": [str(a), str(b)]}]
        and row.updated_at == now
    )
    session.flush.assert_awaited_once()
    clock.assert_awaited_once_with(session)
    session.flush.reset_mock()
    clock.reset_mock()
    assert (
        await listings.request_listing(
            session,
            user_id="alice",
            harness="codex",
            kind=CredentialKind.API_KEY,
            version="v1",
            asked=b,
        )
        is False
    )
    session.flush.assert_not_awaited()
    clock.assert_not_awaited()


async def test_renew_lease_only_updates_matching_claim(monkeypatch):
    """A claim renews its own lease without extending a newer attempt."""
    from datetime import timedelta

    key = uuid4()
    now = datetime(2026, 12, 8, tzinfo=UTC)
    claim = listings.ListingClaim(
        user_id="alice",
        harness="openrouter",
        kind=CredentialKind.API_KEY,
        sign_in=key,
        version="*",
        attempts=1,
        requested_at=now.isoformat(),
    )
    own = {
        "kind": "api_key",
        "sign_in": str(key),
        "asked": [str(key)],
        "version": "*",
        "requested_at": claim.requested_at,
        "attempts": 1,
        "claimed_until": None,
    }
    newer = {**own, "attempts": 2}
    row = SimpleNamespace(requested=[own, newer])
    session = SimpleNamespace(flush=AsyncMock())

    async def locked(received_session, *, user_id, harness, create):
        """Lock only the existing row for the claim's owner and harness."""
        assert (received_session, user_id, harness, create) == (
            session,
            "alice",
            "openrouter",
            False,
        )
        return row

    lock = AsyncMock(side_effect=locked)
    monkeypatch.setattr(listings, "_locked_row", lock)
    monkeypatch.setattr(listings, "database_now", AsyncMock(return_value=now))
    await listings.renew_listing_lease(
        session, claim=claim, lease=timedelta(minutes=10)
    )
    assert row.requested == [
        {**own, "claimed_until": (now + timedelta(minutes=10)).isoformat()},
        newer,
    ]
    lock.assert_awaited_once_with(
        session, user_id="alice", harness="openrouter", create=False
    )
    session.flush.assert_awaited_once()


async def test_drop_group_rechecks_live_sign_in_before_removing_only_its_state(
    monkeypatch,
):
    """A live key prevents deletion; once absent only that key's state is removed."""
    a, b = uuid4(), uuid4()
    now = datetime(2026, 12, 8, tzinfo=UTC)
    own = {
        "kind": "api_key",
        "sign_in": str(a),
        "asked": [str(a)],
        "version": "*",
        "requested_at": now.isoformat(),
        "attempts": 0,
        "claimed_until": None,
    }
    other = {**own, "sign_in": str(b), "asked": [str(b)]}
    row = SimpleNamespace(
        versions={"*": {str(a): {"models": ["a"]}, str(b): {"models": ["b"]}}},
        requested=[own, other],
        updated_at=None,
    )
    session = SimpleNamespace(flush=AsyncMock())
    state = SimpleNamespace(live=True)

    async def locked(received_session, *, user_id, harness, create):
        """Return only this existing user's locked OpenRouter row."""
        assert (received_session, user_id, harness, create) == (
            session,
            "alice",
            "openrouter",
            False,
        )
        return row

    async def live(received_session, *, user_id, provider, kind, credential_id):
        """Recheck only this user's exact key and provider."""
        assert (received_session, user_id, provider, kind, credential_id) == (
            session,
            "alice",
            listings.CredentialProvider.OPENROUTER,
            CredentialKind.API_KEY,
            a,
        )
        return state.live

    lock, check, clock = (
        AsyncMock(side_effect=locked),
        AsyncMock(side_effect=live),
        AsyncMock(return_value=now),
    )
    tracker = Mock()
    tracker.attach_mock(lock, "lock")
    tracker.attach_mock(check, "live")
    tracker.attach_mock(clock, "clock")
    tracker.attach_mock(session.flush, "flush")
    monkeypatch.setattr(listings, "_locked_row", lock)
    monkeypatch.setattr(listings, "_has_live_sign_in", check)
    monkeypatch.setattr(listings, "database_now", clock)
    kwargs = {
        "user_id": "alice",
        "harness": "openrouter",
        "kind": CredentialKind.API_KEY,
        "sign_in": a,
    }
    await listings.drop_listing_group(session, **kwargs)
    assert set(row.versions["*"]) == {str(a), str(b)} and row.requested == [own, other]
    session.flush.assert_not_awaited()
    tracker.reset_mock()
    state.live = False
    await listings.drop_listing_group(session, **kwargs)
    assert row.versions == {"*": {str(b): {"models": ["b"]}}} and row.requested == [
        other
    ]
    assert row.updated_at == now
    assert tracker.mock_calls == [
        call.lock(session, user_id="alice", harness="openrouter", create=False),
        call.live(
            session,
            user_id="alice",
            provider=listings.CredentialProvider.OPENROUTER,
            kind=CredentialKind.API_KEY,
            credential_id=a,
        ),
        call.clock(session),
        call.flush(),
    ]


async def test_listing_key_handles_unversioned_newest_and_refused_releases(monkeypatch):
    """Unversioned providers use '*'; versioned ones require an admitted catalog row."""
    import pytest

    session = object()
    newest = AsyncMock(return_value=None)
    cataloged = AsyncMock(return_value=True)
    release = Mock(return_value=SimpleNamespace(admits=lambda value: value == "v1"))
    monkeypatch.setattr(listings, "newest_release", newest)
    monkeypatch.setattr(listings, "is_cataloged", cataloged)
    monkeypatch.setattr(listings, "harness_release", release)
    assert (
        await listings.listing_key(
            session, listings.MODEL_PROVIDERS["openrouter"], None
        )
        == "*"
    )
    newest.assert_not_awaited()
    provider = listings.MODEL_PROVIDERS["codex"]
    assert await listings.listing_key(session, provider, None) is None
    newest.assert_awaited_once_with(session, "codex")
    newest.return_value = SimpleNamespace(version="v2")
    assert await listings.listing_key(session, provider, None) == "v2"
    assert await listings.listing_key(session, provider, "v1") == "v1"
    cataloged.assert_awaited_once_with(session, "codex", "v1")
    with pytest.raises(listings.ListingVersionRefused):
        await listings.listing_key(session, provider, "invalid")
    cataloged.return_value = False
    with pytest.raises(listings.ListingVersionRefused):
        await listings.listing_key(session, provider, "v1")


def test_catalog_field_backfill_only_for_untried_missing_model_fields():
    """A missing field triggers backfill only with models and no prior field attempt."""
    row = listings.MODEL_PROVIDERS["codex"]
    entry: dict[str, Any] = {"models": [{"id": "a"}], "tried_catalog_fields": []}
    held = SimpleNamespace(versions={"v1": {"api_key": entry}})
    assert listings._catalog_fields_pending(row, held, "api_key", "v1") is True
    assert listings._catalog_fields_pending(row, held, "api_key", "other") is False
    entry["tried_catalog_fields"] = ["efforts"]
    assert listings._catalog_fields_pending(row, held, "api_key", "v1") is False
    entry["tried_catalog_fields"] = []
    entry["models"] = [{"id": "a", "efforts": ["high"]}]
    assert listings._catalog_fields_pending(row, held, "api_key", "v1") is False
    entry["models"] = []
    assert listings._catalog_fields_pending(row, held, "api_key", "v1") is False
    assert (
        listings._catalog_fields_pending(
            listings.MODEL_PROVIDERS["openrouter"], held, "api_key", "v1"
        )
        is False
    )


async def test_request_sign_in_listings_uses_newest_stored_or_cataloged_version(
    monkeypatch,
):
    """Each matching group receives the newest stored list or its current release."""
    key = uuid4()
    session = object()
    held = SimpleNamespace(
        versions={
            "v1": {"api_key": {"listed_at": "2026-12-01T00:00:00+00:00"}},
            "v2": {"api_key": {"listed_at": "2026-12-02T00:00:00+00:00"}},
        }
    )
    rows = (listings.MODEL_PROVIDERS["codex"], listings.MODEL_PROVIDERS["openai"])
    groups = Mock(return_value=rows)

    async def read(received_session, *, user_id, harness):
        """Return only the matching user's current listing row."""
        assert (
            received_session is session
            and user_id == "alice"
            and harness in {"codex", "openai"}
        )
        return held if harness == "codex" else None

    async def key_for(received_session, provider, version):
        """Supply the unversioned direct API key when it has no stored list."""
        assert received_session is session and provider is rows[1] and version is None
        return "*"

    async def request(
        received_session, *, user_id, harness, kind, version, asked, sign_in
    ):
        """Queue only the exact owner, group, selected version and key."""
        expected = {"codex": ("v2", None), "openai": ("*", key)}
        assert (
            received_session is session
            and user_id == "alice"
            and kind is CredentialKind.API_KEY
            and asked == key
        )
        assert (version, sign_in) == expected[harness]
        return True

    read_mock, key_mock, request_mock = (
        AsyncMock(side_effect=read),
        AsyncMock(side_effect=key_for),
        AsyncMock(side_effect=request),
    )
    monkeypatch.setattr(listings, "listing_groups", groups)
    monkeypatch.setattr(listings, "read_listing", read_mock)
    monkeypatch.setattr(listings, "listing_key", key_mock)
    monkeypatch.setattr(listings, "request_listing", request_mock)
    assert await listings.request_sign_in_listings(
        session,
        user_id="alice",
        credential_id=key,
        provider=listings.CredentialProvider.OPENAI,
        kind=CredentialKind.API_KEY,
    ) == [("codex", "v2"), ("openai", "*")]
    groups.assert_called_once_with(
        listings.CredentialProvider.OPENAI, CredentialKind.API_KEY
    )
    assert request_mock.await_count == 2


async def test_start_pass_queues_only_live_unrequested_keys(monkeypatch):
    """Startup keeps a pending key request and queues each other live key once."""
    import operator

    from sqlalchemy.sql import operators, visitors

    a, b, c = uuid4(), uuid4(), uuid4()
    started = datetime(2026, 12, 8, tzinfo=UTC)
    pending = {
        "kind": "api_key",
        "sign_in": str(b),
        "asked": [str(b)],
        "version": "*",
        "requested_at": started.isoformat(),
        "attempts": 0,
        "claimed_until": None,
    }
    held = SimpleNamespace(versions={}, requested=[pending])

    def has_filter(statement, column, op, value):
        """Match a query comparison and its input literal."""
        return any(
            getattr(getattr(node, "left", None), "name", None) == column
            and getattr(node, "operator", None) is op
            and getattr(getattr(node, "right", None), "value", None) == value
            for node in visitors.iterate(statement)
        )

    async def execute(statement):
        """Return live OpenRouter API keys only for the requested selection."""
        assert has_filter(
            statement, "provider", operator.eq, listings.CredentialProvider.OPENROUTER
        )
        assert has_filter(statement, "kind", operator.eq, CredentialKind.API_KEY)
        assert has_filter(statement, "revoked_at", operators.is_, None)
        assert [column.name for column in statement.selected_columns] == [
            "user_id",
            "credential_id",
        ]
        assert len(statement._order_by_clauses) == 1 and statement._order_by_clauses[
            0
        ].compare(listings.UserCredential.user_id.__clause_element__())
        return [("alice", a), ("alice", b), ("bob", c)]

    session = SimpleNamespace(execute=AsyncMock(side_effect=execute))

    async def read(received_session, *, user_id, harness):
        """Return each selected owner's own listing state."""
        assert (
            received_session is session
            and harness == "openrouter"
            and user_id in {"alice", "bob"}
        )
        return held if user_id == "alice" else None

    async def request(
        received_session, *, user_id, harness, kind, version, asked, sign_in
    ):
        """Queue only a selected, unrequested owner's exact key."""
        assert (
            received_session is session
            and harness == "openrouter"
            and kind is CredentialKind.API_KEY
            and version == "*"
        )
        assert (user_id, asked, sign_in) in {("alice", a, a), ("bob", c, c)}
        return True

    request_mock = AsyncMock(side_effect=request)
    monkeypatch.setattr(listings, "read_listing", AsyncMock(side_effect=read))
    monkeypatch.setattr(listings, "request_listing", request_mock)
    assert (
        await listings.request_unlisted_groups(
            session, baked={"openrouter": "*"}, started_at=started
        )
        == 2
    )
    assert request_mock.await_args_list == [
        call(
            session,
            user_id="alice",
            harness="openrouter",
            kind=CredentialKind.API_KEY,
            version="*",
            asked=a,
            sign_in=a,
        ),
        call(
            session,
            user_id="bob",
            harness="openrouter",
            kind=CredentialKind.API_KEY,
            version="*",
            asked=c,
            sign_in=c,
        ),
    ]


async def test_record_completed_claim_clears_only_matching_request(monkeypatch):
    """A successful worker lease clears itself and leaves another group's ask."""
    now = datetime(2026, 12, 8, tzinfo=UTC)
    claim = listings.ListingClaim(
        user_id="alice",
        harness="codex",
        kind=CredentialKind.API_KEY,
        version="v1",
        attempts=1,
        requested_at=now.isoformat(),
    )
    own = {
        "kind": "api_key",
        "asked": [],
        "version": "v1",
        "requested_at": claim.requested_at,
        "attempts": 1,
        "claimed_until": now.isoformat(),
    }
    peer = {**own, "kind": "oauth_subscription"}
    row = SimpleNamespace(versions={}, requested=[own, peer], updated_at=None)
    session = SimpleNamespace(flush=AsyncMock())

    async def locked(received_session, *, user_id, harness, create):
        """Return only this owner's matching locked row."""
        assert (received_session, user_id, harness, create) == (
            session,
            "alice",
            "codex",
            True,
        )
        return row

    lock = AsyncMock(side_effect=locked)
    monkeypatch.setattr(listings, "_locked_row", lock)
    monkeypatch.setattr(listings, "database_now", AsyncMock(return_value=now))
    await listings.record_listing(
        session,
        group=claim,
        version="v1",
        models=[{"id": "model"}],
        reason=None,
        reported_version="v1",
    )
    assert row.requested == [peer] and row.versions["v1"]["api_key"]["models"] == [
        {"id": "model"}
    ]
    lock.assert_awaited_once_with(
        session, user_id="alice", harness="codex", create=True
    )
    session.flush.assert_awaited_once()


async def test_direct_success_splits_legacy_all_keys_request_using_live_keys(
    monkeypatch,
):
    """Saving one direct key retains an old unscoped ask for the other live key."""
    import operator

    from sqlalchemy.sql import operators, visitors

    a, b = uuid4(), uuid4()
    now = datetime(2026, 12, 8, tzinfo=UTC)
    group = listings.ListingGroup(
        user_id="alice", harness="openrouter", kind=CredentialKind.API_KEY, sign_in=a
    )
    old = {
        "kind": "api_key",
        "asked": [],
        "version": "*",
        "requested_at": now.isoformat(),
        "attempts": 0,
        "claimed_until": None,
    }
    row = SimpleNamespace(versions={}, requested=[old], updated_at=None)

    def has_filter(statement, column, op, value):
        """Match a query comparison and its literal value."""
        return any(
            getattr(getattr(node, "left", None), "name", None) == column
            and getattr(node, "operator", None) is op
            and getattr(getattr(node, "right", None), "value", None) == value
            for node in visitors.iterate(statement)
        )

    async def scalars(statement):
        """Return only live keys of the requested owner, provider and kind."""
        assert has_filter(statement, "user_id", operator.eq, "alice")
        assert has_filter(
            statement, "provider", operator.eq, listings.CredentialProvider.OPENROUTER
        )
        assert has_filter(statement, "kind", operator.eq, CredentialKind.API_KEY)
        assert has_filter(statement, "revoked_at", operators.is_, None)
        assert [column.name for column in statement.selected_columns] == [
            "credential_id"
        ]
        return [a, b]

    session = SimpleNamespace(scalars=AsyncMock(side_effect=scalars), flush=AsyncMock())

    async def locked(received_session, *, user_id, harness, create):
        """Return only the requested user's locked row."""
        assert (received_session, user_id, harness, create) == (
            session,
            "alice",
            "openrouter",
            True,
        )
        return row

    monkeypatch.setattr(listings, "_locked_row", AsyncMock(side_effect=locked))
    monkeypatch.setattr(listings, "database_now", AsyncMock(return_value=now))
    await listings.record_listing(
        session,
        group=group,
        version="*",
        models=[{"id": "model"}],
        reason=None,
        reported_version="*",
        listed_with=a,
    )
    assert row.requested == [{**old, "asked": [str(b)]}]
    assert row.versions["*"][str(a)]["models"] == [{"id": "model"}]
    session.scalars.assert_awaited_once()
    session.flush.assert_awaited_once()


async def test_missing_row_skips_lease_renewal_and_group_removal(monkeypatch):
    """An absent row causes no clock, sign-in or flush work."""
    from datetime import timedelta

    now, key = datetime(2026, 12, 8, tzinfo=UTC), uuid4()
    claim = listings.ListingClaim(
        user_id="alice",
        harness="openrouter",
        kind=CredentialKind.API_KEY,
        sign_in=key,
        version="*",
        attempts=1,
        requested_at=now.isoformat(),
    )
    session = SimpleNamespace(flush=AsyncMock())

    async def locked(received_session, *, user_id, harness, create):
        """Return no row only for the requested existing-row lock."""
        assert (received_session, user_id, harness, create) == (
            session,
            "alice",
            "openrouter",
            False,
        )
        return None

    lock, clock, live = AsyncMock(side_effect=locked), AsyncMock(), AsyncMock()
    monkeypatch.setattr(listings, "_locked_row", lock)
    monkeypatch.setattr(listings, "database_now", clock)
    monkeypatch.setattr(listings, "_has_live_sign_in", live)
    await listings.renew_listing_lease(session, claim=claim, lease=timedelta(minutes=1))
    await listings.drop_listing_group(
        session,
        user_id="alice",
        harness="openrouter",
        kind=CredentialKind.API_KEY,
        sign_in=key,
    )
    assert lock.await_count == 2
    clock.assert_not_awaited()
    live.assert_not_awaited()
    session.flush.assert_not_awaited()


async def test_sign_in_listing_skips_group_without_cataloged_release(monkeypatch):
    """A sign-in cannot queue a versioned group with no available release."""
    key, session = uuid4(), object()
    row = listings.MODEL_PROVIDERS["codex"]
    monkeypatch.setattr(listings, "listing_groups", Mock(return_value=(row,)))
    read = AsyncMock(return_value=None)
    version = AsyncMock(return_value=None)
    request = AsyncMock()
    monkeypatch.setattr(listings, "read_listing", read)
    monkeypatch.setattr(listings, "listing_key", version)
    monkeypatch.setattr(listings, "request_listing", request)
    assert (
        await listings.request_sign_in_listings(
            session,
            user_id="alice",
            credential_id=key,
            provider=listings.CredentialProvider.OPENAI,
            kind=CredentialKind.API_KEY,
        )
        == []
    )
    read.assert_awaited_once_with(session, user_id="alice", harness="codex")
    version.assert_awaited_once_with(session, row, None)
    request.assert_not_awaited()
