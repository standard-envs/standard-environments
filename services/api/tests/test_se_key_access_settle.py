"""SE key and saved-key gateway sync rules, run against a mocked session and gateway."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    GatewayKeyCredential,
    GatewaySyncAsk,
    SeKeyAccess,
    UserCredential,
)
from ge_api.routers import internal_gateway
from ge_api.services import se_key_access
from ge_api.services.worker_wakes import QUEUE_CHANNEL, WorkerWakes
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.models.saved_key_routes import (
    saved_key_credential_name,
    saved_key_providers,
    se_key_bearer,
)

GATEWAY = "https://gateway.test"
A_OLD_GATEWAY = "https://a-old-gateway.test"
USER = "owner"
PREFIX = "abc123"
KEY = "ge-sk-abc123.secret"
NOW = datetime(2026, 12, 4, tzinfo=UTC)

type Events = list[tuple[Any, ...]]


class _Lifecycle:
    """A gateway that logs each call into a shared event list and fails on request."""

    gateway_id = GATEWAY

    def saved_key_write_timeout(self, gateway_id: str) -> float:
        """Give the live gateway a ten-second hold budget."""
        assert gateway_id == GATEWAY
        return 10.0

    def __init__(self, events: Events, ids: frozenset[str] | None = None) -> None:
        """Share *events* with the session fake; no call fails and no hook runs."""
        self.events = events
        self.gateway_ids = frozenset({GATEWAY}) if ids is None else ids
        self.failing: set[str] = set()
        self.failing_calls: set[tuple[str, str]] = set()
        self.after: Callable[[], None] | None = None

    async def _say(self, *call: Any) -> None:
        """Log one call, run the hook, then fail the call if its name is failing."""
        self.events.append(call)
        if self.after is not None:
            self.after()
        if call[0] in self.failing or (call[0], call[1]) in self.failing_calls:
            raise RuntimeError(f"{call[0]} failed")

    async def hold_saved_key(
        self, name: str, route: Any, api_key: Any, *, gateway_id: str | None = None
    ) -> None:
        """Log the value now held under *name*."""
        await self._say("hold", name, api_key.get_secret_value())

    async def retire_saved_key(
        self, name: str, *, gateway_id: str | None = None
    ) -> None:
        """Log that *name* was blanked."""
        await self._say("retire", name)

    async def set_record_switch(
        self, user_id: str, *, on: bool, gateway_id: str
    ) -> None:
        """Log the call-record switch as written on *gateway_id*."""
        await self._say("switch", gateway_id, user_id, on)

    async def mint_se_key(
        self, *, prefix: str, bearer: str, user_id: str, days: int | None
    ) -> None:
        """Log the mint."""
        await self._say("mint", prefix, bearer, user_id, days)

    async def unblock_se_key(self, *, bearer: str) -> None:
        """Log the unblock of the key minted with *bearer*."""
        await self._say("unblock", bearer)

    async def revoke_se_key(self, prefix: str, *, gateway_id: str) -> None:
        """Log the revoke by alias and the gateway it went to."""
        await self._say("revoke", prefix, gateway_id)


def _lifecycle(events: Events, ids: frozenset[str] | None = None) -> Any:
    """A `_Lifecycle` typed `Any`, since it stands in for the gateway protocol."""
    return _Lifecycle(events, ids)


def _session(events: Events, *scalars: Any, row: Any = None) -> Any:
    """A mocked session: scripted `scalar` answers, one `get` row, writes logged."""
    session = AsyncMock(spec=AsyncSession)
    session.scalar.side_effect = list(scalars)
    session.get.return_value = row
    for name in ("commit", "rollback", "flush"):
        getattr(session, name).side_effect = lambda name=name: events.append((name,))
    return session


def _sessions(session: Any) -> Any:
    """A session factory over the one mocked session, as the worker's would be."""

    @asynccontextmanager
    async def factory() -> AsyncIterator[Any]:
        """Yield the one session."""
        yield session

    return factory


def _added(session: Any) -> list[Any]:
    """The objects the code under test added to the session, in order."""
    return [each.args[0] for each in session.add.call_args_list]


def _names(events: Events) -> list[Any]:
    """The first word of each logged event."""
    return [event[0] for event in events]


async def _grant(session: Any, lifecycle: Any, *, byok: bool = True) -> bool:
    """Run `grant_se_key` for the test's key, with a 7-day expiry."""
    return await se_key_access.grant_se_key(
        session,
        lifecycle,
        prefix=PREFIX,
        user_id=USER,
        key=KEY,
        expires_in_days=7,
        byok_enabled=byok,
    )


def _access(**fields: Any) -> SeKeyAccess:
    """The `se_key_access` row a grant commits before its mint."""
    return SeKeyAccess(prefix=PREFIX, user_id=USER, gateway_id=GATEWAY, **fields)


def _credential(**fields: Any) -> UserCredential:
    """A transient saved API key as Settings stores it."""
    return UserCredential(
        **{
            "credential_id": uuid4(),
            "user_id": USER,
            "provider": CredentialProvider.ANTHROPIC,
            "kind": CredentialKind.API_KEY,
            "label": "anthro",
            "secret_ref": "ref-1",
            "fingerprint": "fp-1",
            "revoked_at": None,
            **fields,
        }
    )


def _held(credential: UserCredential, **fields: Any) -> GatewayKeyCredential:
    """The row a first use writes: this gateway, no name recorded yet."""
    return GatewayKeyCredential(
        **{
            "credential_id": credential.credential_id,
            "gateway_id": GATEWAY,
            "synced_fingerprint": credential.fingerprint,
            "synced_name": None,
            "registered_at": None,
            "retired_at": None,
            **fields,
        }
    )


def _vault(events: Events, credential: Any, held: Any) -> Any:
    """A session whose `get` answers by model: the credential, then its gateway row."""
    session = _session(events)
    session.scalar.side_effect = None
    session.scalar.return_value = 10.0

    async def flush() -> None:
        """Give each flushed ask its own database identity."""
        for index, ask in enumerate(_added(session), 41):
            ask.ask_id = index
        events.append(("flush",))

    session.flush.side_effect = flush
    session.get.side_effect = lambda model, *_a, **_k: {
        UserCredential: credential,
        GatewayKeyCredential: held,
    }[model]

    async def execute(statement: Any) -> None:
        """Apply the initial name and the per-write settlement to their rows."""
        if (
            isinstance(statement, sa.Update)
            and statement.table.name == "gateway_sync_asks"
        ):
            params = statement.compile().params
            for ask in _added(session):
                if ask.ask_id in params.values():
                    ask.write_settled_at = params["write_settled_at"]
        elif (
            isinstance(statement, sa.Update)
            and held is not None
            and held.synced_name is None
        ):
            held.synced_name = credential.label

    session.execute.side_effect = execute
    return session


def _store() -> Any:
    """A secret store holding one value."""
    store = AsyncMock()
    store.get.return_value = "s3cret"
    return store


def _sql(statement: Any, *, literal: bool = False) -> str:
    """A statement as PostgreSQL text on one line."""
    kwargs = {"literal_binds": True} if literal else {}
    compiled = statement.compile(dialect=postgresql.dialect(), compile_kwargs=kwargs)
    return " ".join(str(compiled).split())


def test_a_pending_note_is_scrubbed_and_cut_at_300_characters(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A key-shaped string is scrubbed from the log and the cause is cut at 300."""
    caplog.set_level(logging.WARNING, logger=se_key_access.logger.name)
    secret = "sk-ant-api03-one-se-key-A9x_Kd3Qw8Ex2m"

    se_key_access._log_pending("abc", RuntimeError(f"{secret} " + "x" * 500))

    message = caplog.records[0].getMessage()
    prefix = "gateway sync for abc still pending: "
    assert message.startswith(prefix + "RuntimeError: ")
    assert "sk-ant-api03" not in message
    assert len(message) == len(prefix) + 300


def test_a_working_key_needs_it_unrevoked_unexpired_and_its_owner_active() -> None:
    """`se_key_works_expr` names each of the four conditions."""
    sql = _sql(se_key_access.se_key_works_expr(NOW))

    assert "api_keys.revoked_at IS NULL" in sql
    assert "api_keys.expires_at IS NULL OR api_keys.expires_at >" in sql
    assert "users.is_active IS true" in sql


def test_a_key_reaches_models_only_once_minted_and_not_released() -> None:
    """`se_key_reaches_models_expr` adds the mint and release columns, false on NULL."""
    sql = _sql(se_key_access.se_key_reaches_models_expr(NOW))

    assert "coalesce(" in sql
    assert "se_key_access.minted_at IS NOT NULL" in sql
    assert "se_key_access.released_at IS NULL" in sql
    assert "api_keys.revoked_at IS NULL" in sql
    assert sql.endswith(", false)")


@pytest.mark.parametrize(("answer", "reaches"), [(True, True), (None, False)])
async def test_se_key_reaches_models_reads_one_prefix(
    answer: bool | None, reaches: bool
) -> None:
    """The answer is the predicate for exactly this prefix, with NULL read as false."""
    session = _session([], answer)

    assert await se_key_access.se_key_reaches_models(session, PREFIX) is reaches

    assert "api_keys.prefix = 'abc123'" in _sql(
        session.scalar.await_args.args[0], literal=True
    )


async def test_a_working_unreleased_key_is_kept() -> None:
    """A stop that finds the key unreleased and still working changes nothing."""
    events: Events = []
    access = _access()
    session = _session(events, True, row=access)

    await se_key_access.stop_se_key(session, _lifecycle(events), PREFIX, GATEWAY)

    assert events == []
    assert access.released_at is None


async def test_a_key_that_stopped_working_is_released_then_revoked_on_its_row() -> None:
    """The release commits first; the revoke goes where the row says, not the ask."""
    events: Events = []
    access = SeKeyAccess(prefix=PREFIX, user_id=USER, gateway_id="https://row.test")
    session = _session(events, None, row=access)
    lifecycle = _lifecycle(events, frozenset({"https://row.test"}))

    await se_key_access.stop_se_key(session, lifecycle, PREFIX, GATEWAY)

    assert access.released_at is not None
    assert events == [("commit",), ("revoke", PREFIX, "https://row.test")]


async def test_a_released_key_is_revoked_again_even_while_it_works() -> None:
    """A released key is revoked again on its ask, with no works check."""
    events: Events = []
    before = datetime(2020, 1, 1, tzinfo=UTC)
    access = _access(released_at=before)
    session = _session(events, row=access)

    await se_key_access.stop_se_key(session, _lifecycle(events), PREFIX, GATEWAY)

    session.scalar.assert_not_awaited()
    assert access.released_at is not None and access.released_at > before
    assert events == [("commit",), ("revoke", PREFIX, GATEWAY)]


async def test_a_deleted_row_is_revoked_on_its_asks_gateway() -> None:
    """With no row left, the ask's own gateway is revoked and nothing commits."""
    events: Events = []
    session = _session(events, row=None)

    await se_key_access.stop_se_key(session, _lifecycle(events), PREFIX, GATEWAY)

    assert events == [("revoke", PREFIX, GATEWAY)]


@pytest.mark.parametrize("ask_gateway", [None, "https://retired.test"])
async def test_a_gateway_with_no_client_here_is_never_revoked(
    ask_gateway: str | None,
) -> None:
    """An ask for no gateway, or one dropped from the list, calls no revoke."""
    events: Events = []
    session = _session(events, row=None)

    await se_key_access.stop_se_key(session, _lifecycle(events), PREFIX, ask_gateway)

    assert events == []


async def test_a_released_row_on_a_retired_gateway_is_committed_but_not_revoked() -> (
    None
):
    """The row is still marked released when its gateway has no client here."""
    events: Events = []
    access = SeKeyAccess(prefix=PREFIX, user_id=USER, gateway_id="https://retired.test")
    session = _session(events, None, row=access)

    await se_key_access.stop_se_key(session, _lifecycle(events), PREFIX, GATEWAY)

    assert events == [("commit",)]
    assert access.released_at is not None


@pytest.mark.parametrize("case", ["no gateway", "own keys off"])
async def test_a_grant_that_cannot_mint_does_nothing(case: str) -> None:
    """With no gateway or own-key routing off, no row is added and no call made."""
    events: Events = []
    session = _session(events)
    lifecycle = None if case == "no gateway" else _lifecycle(events)

    assert await _grant(session, lifecycle, byok=case != "own keys off") is False

    session.add.assert_not_called()
    assert events == []


@pytest.mark.parametrize(("final", "reaches"), [(True, True), (None, False)])
async def test_a_confirmed_key_is_unblocked_only_after_its_read_commits(
    final: bool | None, reaches: bool
) -> None:
    """Commits come row, mint, read, unblock; the grant answers the last read."""
    events: Events = []
    access = _access()
    session = _session(events, True, final, row=access)

    assert await _grant(session, _lifecycle(events)) is reaches

    bearer = se_key_bearer(KEY)
    assert events == [
        ("commit",),
        ("mint", PREFIX, bearer, USER, 7),
        ("commit",),
        ("unblock", bearer),
        ("flush",),
        ("commit",),
    ]
    assert access.minted_at is not None
    assert [type(each) for each in _added(session)] == [SeKeyAccess]


async def test_a_failed_first_commit_mints_nothing() -> None:
    """If the row cannot be written, nothing is minted and the key reaches no models."""
    events: Events = []
    session = _session(events)
    session.commit.side_effect = RuntimeError("db down")

    assert await _grant(session, _lifecycle(events)) is False

    assert events == [("rollback",)]


async def test_a_failed_mint_asks_a_stop_and_skips_the_unblock() -> None:
    """A mint that may have landed asks one stop, and the key stays unconfirmed."""
    events: Events = []
    access = _access()
    lifecycle = _lifecycle(events)
    lifecycle.failing = {"mint"}
    session = _session(events, True, None, row=access)

    assert await _grant(session, lifecycle) is False

    ask = _added(session)[-1]
    assert (ask.kind, ask.subject, ask.gateway_id) == ("se_key", PREFIX, GATEWAY)
    assert "unblock" not in _names(events)
    assert access.minted_at is None


@pytest.mark.parametrize("case", ["released", "deleted", "stopped working"])
async def test_a_stop_during_the_mint_asks_another_and_leaves_the_key_unconfirmed(
    case: str,
) -> None:
    """A release, deletion or lapse seen at the re-check asks a stop, not an unblock."""
    events: Events = []
    access = _access(released_at=NOW) if case == "released" else _access()
    row = None if case == "deleted" else access
    works = None if case == "stopped working" else True
    session = _session(events, works, None, row=row)

    assert await _grant(session, _lifecycle(events)) is False

    ask = _added(session)[-1]
    assert isinstance(ask, GatewaySyncAsk)
    assert (ask.kind, ask.subject) == ("se_key", PREFIX)
    assert "unblock" not in _names(events)
    assert row is None or row.minted_at is None


async def test_a_failed_unblock_revokes_the_key_and_stamps_nothing() -> None:
    """A key whose unblock failed is revoked after the rollback and never confirmed."""
    events: Events = []
    access = _access()
    lifecycle = _lifecycle(events)
    lifecycle.failing = {"unblock"}
    session = _session(events, True, row=access)

    assert await _grant(session, lifecycle) is False

    assert access.minted_at is None
    assert events[-2:] == [("rollback",), ("revoke", PREFIX, GATEWAY)]


async def test_a_failing_revoke_after_a_failed_unblock_is_swallowed() -> None:
    """The grant still answers False when the fail-closed revoke fails as well."""
    events: Events = []
    lifecycle = _lifecycle(events)
    lifecycle.failing = {"unblock", "revoke"}
    session = _session(events, True, row=_access())

    assert await _grant(session, lifecycle) is False

    assert _names(events)[-1] == "revoke"


async def test_a_live_key_commits_its_name_before_its_value_lands() -> None:
    """The first hold commits the name, then reads the vault and holds the key."""
    events: Events = []
    credential = _credential()
    held = _held(
        credential,
        synced_fingerprint="old",
        gateway_id="https://other.test",
        retired_at=NOW,
    )
    store = _store()

    await se_key_access._apply(
        _session(events), _lifecycle(events), store, credential, held, None
    )

    name = saved_key_credential_name(USER, "anthro")
    assert events == [("commit",), ("hold", name, "s3cret")]
    store.get.assert_awaited_once_with("ref-1")
    assert held.synced_name == "anthro"
    assert held.synced_fingerprint == "fp-1"
    assert held.gateway_id == GATEWAY
    assert held.registered_at is not None
    assert held.retired_at is None


async def test_the_first_registration_time_survives_later_writes() -> None:
    """A later hold keeps `registered_at` and commits nothing if the name is synced."""
    events: Events = []
    credential = _credential()
    registered = NOW - timedelta(days=3)
    held = _held(credential, synced_name="anthro", registered_at=registered)

    await se_key_access._apply(
        _session(events), _lifecycle(events), _store(), credential, held, None
    )

    assert held.registered_at == registered
    assert _names(events) == ["hold"]


async def test_a_rename_blanks_the_names_it_may_sit_under_before_the_new_one() -> None:
    """Old and last-round names are blanked in order, then the new name commits."""
    events: Events = []
    credential = _credential(label="new_name")
    held = _held(credential, synced_name="old_name")

    await se_key_access._apply(
        _session(events), _lifecycle(events), _store(), credential, held, "mid_name"
    )

    def name(label: str) -> str:
        """The credential name a label sits under."""
        return saved_key_credential_name(USER, label)

    assert events == [
        ("retire", name("mid_name")),
        ("retire", name("old_name")),
        ("commit",),
        ("hold", name("new_name"), "s3cret"),
    ]
    assert held.synced_name == "new_name"


async def test_a_name_written_last_round_that_is_still_current_is_not_blanked() -> None:
    """Blanking the name that is current would delete the value about to be held."""
    events: Events = []
    credential = _credential()
    held = _held(credential, synced_name="anthro")

    await se_key_access._apply(
        _session(events), _lifecycle(events), _store(), credential, held, "anthro"
    )

    assert _names(events) == ["hold"]


async def test_a_revoked_key_blanks_every_name_it_may_sit_under() -> None:
    """A revoke blanks the current name too, since a later-saved key is held again."""
    events: Events = []
    credential = _credential(label="new_name", revoked_at=NOW)
    held = _held(credential, synced_name="old_name")
    store = _store()

    await se_key_access._apply(
        _session(events), _lifecycle(events), store, credential, held, "mid_name"
    )

    assert events == [
        ("retire", saved_key_credential_name(USER, label))
        for label in ("mid_name", "new_name", "old_name")
    ]
    store.get.assert_not_awaited()
    assert held.retired_at is not None
    assert held.synced_name == "old_name"


async def test_a_key_with_no_gateway_route_is_blanked_like_a_revoked_one() -> None:
    """A provider with no API-key row is never held, and its name is blanked."""
    events: Events = []
    unroutable = next(
        each for each in CredentialProvider if each not in saved_key_providers()
    )
    credential = _credential(provider=unroutable)
    held = _held(credential, synced_name="anthro")
    store = _store()

    await se_key_access._apply(
        _session(events), _lifecycle(events), store, credential, held, None
    )

    assert events == [("retire", saved_key_credential_name(USER, "anthro"))]
    store.get.assert_not_awaited()
    assert held.retired_at is not None


@pytest.mark.parametrize("retire_fails", [False, True])
async def test_a_failed_hold_blanks_its_name_and_raises_the_hold_error(
    retire_fails: bool,
) -> None:
    """A failed hold may still land, so its name is blanked whatever the blank does."""
    events: Events = []
    credential = _credential()
    held = _held(credential, synced_name="anthro")
    lifecycle = _lifecycle(events)
    lifecycle.failing = {"hold", "retire"} if retire_fails else {"hold"}

    with pytest.raises(RuntimeError, match="hold failed"):
        await se_key_access._apply(
            _session(events), lifecycle, _store(), credential, held, None
        )

    name = saved_key_credential_name(USER, "anthro")
    assert events == [("hold", name, "s3cret"), ("retire", name)]
    assert held.registered_at is None


@pytest.mark.parametrize("case", ["no credential", "no row", "other gateway"])
async def test_a_key_never_held_on_this_gateway_needs_nothing(case: str) -> None:
    """With no row on this gateway the key never left the vault: nothing is written."""
    events: Events = []
    base = _credential()
    credential = None if case == "no credential" else base
    held = {"no row": None, "other gateway": _held(base, gateway_id="https://x.test")}
    store = _store()

    settled = await se_key_access.settle_saved_key(
        _vault(events, credential, held.get(case, _held(base))),
        _lifecycle(events),
        store,
        base.credential_id,
        byok_enabled=True,
    )

    assert settled is True
    assert events == []
    store.get.assert_not_awaited()


@pytest.mark.parametrize("revoked", [False, True])
async def test_with_own_keys_off_only_a_revoke_reaches_the_gateway(
    revoked: bool,
) -> None:
    """Own-key routing off holds back edits to a live key; a revoke still blanks it."""
    events: Events = []
    credential = _credential(revoked_at=NOW if revoked else None)
    held = _held(credential, synced_name="anthro")

    settled = await se_key_access.settle_saved_key(
        _vault(events, credential, held),
        _lifecycle(events),
        _store(),
        credential.credential_id,
        byok_enabled=False,
    )

    assert settled is True
    name = saved_key_credential_name(USER, "anthro")
    assert events == ([("retire", name), ("commit",)] if revoked else [])


async def test_an_unchanged_key_is_written_once_and_settles() -> None:
    """The re-read finds the state it wrote, so the settle ends after one write."""
    events: Events = []
    credential = _credential()
    held = _held(credential, synced_name="anthro")

    settled = await se_key_access.settle_saved_key(
        _vault(events, credential, held),
        _lifecycle(events),
        _store(),
        credential.credential_id,
        byok_enabled=True,
    )

    assert settled is True
    assert _names(events) == ["hold", "commit"]


async def test_a_key_that_keeps_moving_is_written_three_times_then_blanked() -> None:
    """Edits landing on every round stop the settle after three writes, ending blank."""
    events: Events = []
    credential = _credential()
    held = _held(credential, synced_name="anthro")
    lifecycle = _lifecycle(events)
    lifecycle.after = lambda: setattr(credential, "fingerprint", f"moved-{len(events)}")

    settled = await se_key_access.settle_saved_key(
        _vault(events, credential, held),
        lifecycle,
        _store(),
        credential.credential_id,
        byok_enabled=True,
    )

    assert settled is False
    assert _names(events).count("hold") == 3
    assert events[-1] == ("retire", saved_key_credential_name(USER, "anthro"))


async def test_no_live_saved_key_ends_the_read_and_holds_nothing() -> None:
    """With no key to hold, the read's transaction ends and the answer is False."""
    events: Events = []
    session = _session(events, None)

    held = await se_key_access.hold_on_first_use(
        session, _lifecycle(events), _store(), user_id=USER, name="anthro"
    )

    assert held is False
    assert events == [("commit",)]
    session.execute.assert_not_awaited()


async def test_an_expired_saved_key_is_not_held() -> None:
    """A key a run could not use is refused even when its row is live and unrevoked."""
    events: Events = []
    expired = _credential(expires_at=NOW - timedelta(days=1))
    session = _session(events, expired)

    held = await se_key_access.hold_on_first_use(
        session, _lifecycle(events), _store(), user_id=USER, name="anthro"
    )

    assert held is False
    session.execute.assert_not_awaited()


async def test_the_saved_key_lookup_filters_owner_name_kind_and_revocation() -> None:
    """The lookup names owner, label, API keys, unrevoked and a signed-in owner."""
    session = _session([], None)

    await se_key_access.hold_on_first_use(
        session, _lifecycle([]), _store(), user_id=USER, name="anthro"
    )

    sql = _sql(session.scalar.await_args.args[0], literal=True)
    assert "user_credentials.user_id = 'owner'" in sql
    assert "user_credentials.label = 'anthro'" in sql
    assert "user_credentials.revoked_at IS NULL" in sql
    assert "user_credentials.kind = 'api_key'" in sql
    assert "user_credentials.provider IN (" in sql
    assert "users.is_active IS true" in sql


async def test_a_live_saved_key_is_recorded_then_settled_with_own_keys_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The row upserts and commits first, so a later edit asks the worker too."""
    events: Events = []
    credential = _credential()
    session = _session(events, credential)
    session.execute.side_effect = lambda *_a, **_k: events.append(("execute",))

    async def record_settle(*_a: Any, **_k: Any) -> bool:
        """Record a successful settle as the real function returns it."""
        events.append(("settle",))
        return True

    settle = AsyncMock(side_effect=record_settle)
    monkeypatch.setattr(se_key_access, "settle_saved_key", settle)
    lifecycle, store = _lifecycle(events), _store()

    held = await se_key_access.hold_on_first_use(
        session, lifecycle, store, user_id=USER, name="anthro"
    )

    assert held is True
    assert events == [("execute",), ("execute",), ("commit",), ("settle",)]
    settle.assert_awaited_once_with(
        session,
        lifecycle,
        store,
        credential.credential_id,
        byok_enabled=True,
        first_use=True,
    )
    insert = session.execute.await_args_list[0].args[0]
    assert "ON CONFLICT (credential_id) DO UPDATE SET gateway_id" in _sql(insert)
    assert {GATEWAY, "fp-1"} <= set(
        insert.compile(dialect=postgresql.dialect()).params.values()
    )
    update = session.execute.await_args_list[1].args[0]
    assert "gateway_key_credentials.synced_name IS NULL" in _sql(update)
    assert "anthro" in update.compile(dialect=postgresql.dialect()).params.values()


@pytest.mark.parametrize(("stored", "on"), [(True, True), (None, False)])
async def test_a_steady_record_switch_is_written_once(
    stored: bool | None, on: bool
) -> None:
    """One write settles a steady switch, and a missing row reads as off."""
    events: Events = []

    await se_key_access.settle_record_switch(
        _session(events, stored, stored), _lifecycle(events), USER
    )

    assert events == [("switch", GATEWAY, USER, on), ("commit",)]


async def test_a_record_switch_that_keeps_flipping_raises_after_three_writes() -> None:
    """A switch that moves on every round raises, so its asks stay for the retry."""
    events: Events = []

    with pytest.raises(RuntimeError, match="kept changing"):
        await se_key_access.settle_record_switch(
            _session(events, True, False, True), _lifecycle(events), USER
        )

    assert _names(events).count("switch") == 3


async def test_the_worker_switch_writes_live_then_every_retired_gateway() -> None:
    """The live gateway is written first even when a retired URL sorts earlier."""
    events: Events = []
    lifecycle = _lifecycle(events, frozenset({GATEWAY, A_OLD_GATEWAY}))

    await se_key_access.settle_record_switch(
        _session(events, True, True), lifecycle, USER
    )

    assert events == [
        ("switch", GATEWAY, USER, True),
        ("switch", A_OLD_GATEWAY, USER, True),
        ("commit",),
    ]


async def test_the_callback_switch_writes_only_the_live_gateway() -> None:
    """The record-switch callback path stays live-only with retired gateways set."""
    events: Events = []
    lifecycle = _lifecycle(events, frozenset({GATEWAY, A_OLD_GATEWAY}))

    await se_key_access.settle_record_switch(
        _session(events, True, True), lifecycle, USER, all_gateways=False
    )

    assert events == [("switch", GATEWAY, USER, True), ("commit",)]


async def test_a_failed_retired_switch_keeps_the_ask_and_reruns_idempotently() -> None:
    """A retired write failure leaves the ask unsettled after the live write."""
    events: Events = []
    lifecycle = _lifecycle(events, frozenset({GATEWAY, A_OLD_GATEWAY}))
    lifecycle.failing_calls = {("switch", A_OLD_GATEWAY)}
    rows = [("record_switch", USER, GATEWAY, [3])]
    session = _drain_session(rows, 0)
    session.scalar.return_value = True

    failed = await se_key_access.drain_sync_asks(
        _sessions(session), lifecycle, _store(), byok_enabled=True
    )

    assert failed == (True, True)
    assert _deleted_ids(session) == []
    session.commit.assert_not_awaited()
    assert events == [
        ("switch", GATEWAY, USER, True),
        ("switch", A_OLD_GATEWAY, USER, True),
    ]

    events.clear()
    lifecycle.failing_calls.clear()
    retry = _drain_session(rows, 1)
    retry.scalar.return_value = True
    failed = await se_key_access.drain_sync_asks(
        _sessions(retry), lifecycle, _store(), byok_enabled=True
    )

    assert failed == (True, False)
    assert _deleted_ids(retry) == [[3]]
    assert retry.commit.await_count == 2
    assert events == [
        ("switch", GATEWAY, USER, True),
        ("switch", A_OLD_GATEWAY, USER, True),
    ]


def _drain_session(rows: list[tuple[Any, ...]], _deletes: int) -> Any:
    """A session listing grouped asks, then empty individual asks and deletes."""
    session = AsyncMock(spec=AsyncSession)
    listing = MagicMock()
    listing.all.return_value = rows
    empty = MagicMock()
    empty.all.return_value = []
    reads = 0

    async def execute(statement: Any) -> Any:
        """Return the corresponding listing without confusing it with a delete."""
        nonlocal reads
        if isinstance(statement, sa.Delete):
            return MagicMock()
        reads += 1
        return listing if reads == 1 else empty

    session.execute.side_effect = execute
    return session


def _deleted_ids(session: Any) -> list[list[int]]:
    """The ask ids each delete statement removed, in order."""
    deleted = []
    for each in session.execute.await_args_list:
        if not isinstance(each.args[0], sa.Delete):
            continue
        compiled = each.args[0].compile(dialect=postgresql.dialect())
        assert str(compiled).startswith("DELETE FROM gateway_sync_asks")
        deleted.append(next(v for v in compiled.params.values() if isinstance(v, list)))
    return deleted


async def test_nothing_asked_settles_nothing() -> None:
    """An empty queue answers (False, False) after grouped and individual reads."""
    session = _drain_session([], 0)

    result = await se_key_access.drain_sync_asks(
        _sessions(session), _lifecycle([]), _store(), byok_enabled=True
    )

    assert result == (False, False)
    assert session.execute.await_count == 2


async def test_saved_key_ask_updates_live_and_retained_gateways() -> None:
    """A key held on an older gateway follows its edit on both gateways."""
    events: Events = []
    credential = _credential()
    held = _held(credential, gateway_id=A_OLD_GATEWAY, synced_name="anthro")
    session = _drain_session(
        [("saved_key", str(credential.credential_id), None, [1])], 1
    )
    session.get.side_effect = lambda model, *_a, **_k: {
        UserCredential: credential,
        GatewayKeyCredential: held,
    }[model]
    lifecycle = _lifecycle(events, frozenset({GATEWAY, A_OLD_GATEWAY}))

    async def hold(name: str, route: Any, api_key: Any, *, gateway_id: str) -> None:
        """Record which gateway receives the credential."""
        events.append(("hold", gateway_id, name, api_key.get_secret_value()))

    lifecycle.hold_saved_key = hold
    result = await se_key_access.drain_sync_asks(
        _sessions(session), lifecycle, _store(), byok_enabled=True
    )

    name = saved_key_credential_name(USER, "anthro")
    assert result == (True, False)
    assert events == [
        ("hold", GATEWAY, name, "s3cret"),
        ("hold", A_OLD_GATEWAY, name, "s3cret"),
    ]
    assert _deleted_ids(session) == [[1]]


async def test_live_first_use_does_not_lose_the_retained_gateways_old_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An earlier first use must not hide an old name from the later worker ask."""
    credential = _credential(label="new_name")
    held = _held(credential, synced_name="old_name")
    lifecycle = _lifecycle([], frozenset({GATEWAY, A_OLD_GATEWAY}))
    calls: list[tuple[str, str, str]] = []

    async def retire(name: str, *, gateway_id: str) -> None:
        """Record the name blanked on a gateway."""
        calls.append(("retire", gateway_id, name))

    async def hold(name: str, route: Any, api_key: Any, *, gateway_id: str) -> None:
        """Record the name written on a gateway."""
        calls.append(("hold", gateway_id, name))

    lifecycle.retire_saved_key, lifecycle.hold_saved_key = retire, hold
    session = _vault([], credential, held)
    monkeypatch.setattr(
        se_key_access, "_live_saved_key", AsyncMock(return_value=credential)
    )
    await se_key_access.hold_on_first_use(
        session, lifecycle, _store(), user_id=USER, name="new_name"
    )
    await se_key_access.settle_saved_key(
        session,
        lifecycle,
        _store(),
        credential.credential_id,
        byok_enabled=True,
        all_gateways=True,
    )

    old = saved_key_credential_name(USER, "old_name")
    assert ("retire", A_OLD_GATEWAY, old) in calls


async def test_first_use_with_a_pending_rename_asks_the_worker_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rename drained before registration must still reach the worker."""
    credential = _credential(label="new_name")
    held = _held(credential, synced_name="old_name")
    session = _vault([], credential, held)
    monkeypatch.setattr(
        se_key_access, "_live_saved_key", AsyncMock(return_value=credential)
    )

    assert (
        await se_key_access.hold_on_first_use(
            session, _lifecycle([]), _store(), user_id=USER, name="old_name"
        )
        is None
    )

    asks = _added(session)
    assert len(asks) == 1
    assert isinstance(asks[0], GatewaySyncAsk)
    assert (asks[0].kind, asks[0].subject) == (
        "saved_key",
        str(credential.credential_id),
    )
    assert session.commit.await_count == 2


async def test_pending_saved_key_ask_returns_retryable_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A queued rename reports 503 until the worker can publish the new name."""
    credential = _credential(label="new_name")
    held = _held(credential, synced_name="old_name")
    session = _vault([], credential, held)
    events: Events = []
    services = MagicMock()
    services.settings.meter.gateway_hook_token = "local-token"
    services.settings.cheaperinference_byok_enabled = True
    services.gateway_route_lifecycle = _lifecycle(events)
    services.secrets = _store()
    monkeypatch.setattr(
        se_key_access, "_live_saved_key", AsyncMock(return_value=credential)
    )

    with pytest.raises(HTTPException) as caught:
        await internal_gateway.hold_saved_key(
            internal_gateway.SavedKeyAsk(user_id=USER, name="new_name"),
            session,
            services,
            token="local-token",
        )

    assert caught.value.status_code == 503
    asks = _added(session)
    assert len(asks) == 1
    assert (asks[0].kind, asks[0].subject) == (
        "saved_key",
        str(credential.credential_id),
    )
    assert session.commit.await_count == 2
    assert events == []


@pytest.mark.parametrize("worker_first", [False, True])
async def test_first_use_and_worker_preserve_the_old_name_until_all_retirements(
    monkeypatch: pytest.MonkeyPatch, worker_first: bool
) -> None:
    """Either ordering retires the old name once per gateway and leaves the new name."""
    credential = _credential(label="new_name")
    held = _held(credential, synced_name="old_name")
    lifecycle = _lifecycle([], frozenset({GATEWAY, A_OLD_GATEWAY}))
    calls: list[tuple[str, str, str]] = []

    async def retire(name: str, *, gateway_id: str) -> None:
        """Record the name blanked on a gateway."""
        calls.append(("retire", gateway_id, name))

    async def hold(name: str, route: Any, api_key: Any, *, gateway_id: str) -> None:
        """Record the name written on a gateway."""
        calls.append(("hold", gateway_id, name))

    lifecycle.retire_saved_key, lifecycle.hold_saved_key = retire, hold
    session = _vault([], credential, held)
    monkeypatch.setattr(
        se_key_access, "_live_saved_key", AsyncMock(return_value=credential)
    )

    async def first_use() -> None:
        """Perform the live-only callback."""
        result = await se_key_access.hold_on_first_use(
            session, lifecycle, _store(), user_id=USER, name="new_name"
        )
        assert result is (True if worker_first else None)

    async def worker() -> None:
        """Settle the already queued edit."""
        await se_key_access.settle_saved_key(
            session,
            lifecycle,
            _store(),
            credential.credential_id,
            byok_enabled=True,
            all_gateways=True,
        )

    if worker_first:
        await worker()
        await first_use()
    else:
        await first_use()
        assert held.synced_name == "old_name"
        assert calls == []
        await worker()

    old = saved_key_credential_name(USER, "old_name")
    assert [call for call in calls if call[0] == "retire"] == [
        ("retire", GATEWAY, old),
        ("retire", A_OLD_GATEWAY, old),
    ]
    assert held.synced_name == "new_name"


async def test_first_use_followed_by_a_rename_retires_its_original_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A first-use name stays discoverable when the key is renamed before its ask."""
    credential = _credential(label="first_name")
    held = _held(credential, synced_name=None)
    lifecycle = _lifecycle([], frozenset({GATEWAY, A_OLD_GATEWAY}))
    calls: list[tuple[str, str, str]] = []

    async def retire(name: str, *, gateway_id: str) -> None:
        """Record the name blanked on a gateway."""
        calls.append(("retire", gateway_id, name))

    async def hold(name: str, route: Any, api_key: Any, *, gateway_id: str) -> None:
        """Record the name written on a gateway."""
        calls.append(("hold", gateway_id, name))

    lifecycle.retire_saved_key, lifecycle.hold_saved_key = retire, hold
    session = _vault([], credential, held)
    monkeypatch.setattr(
        se_key_access, "_live_saved_key", AsyncMock(return_value=credential)
    )
    assert await se_key_access.hold_on_first_use(
        session, lifecycle, _store(), user_id=USER, name="first_name"
    )
    credential.label = "second_name"
    await se_key_access.settle_saved_key(
        session,
        lifecycle,
        _store(),
        credential.credential_id,
        byok_enabled=True,
        all_gateways=True,
    )

    first = saved_key_credential_name(USER, "first_name")
    assert ("retire", GATEWAY, first) in calls


async def test_renames_around_first_use_and_revocation_leave_no_live_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pending rename does not create an untracked credential before revocation."""
    credential = _credential(label="second_name")
    held = _held(credential, synced_name="first_name")
    lifecycle = _lifecycle([], frozenset({GATEWAY, A_OLD_GATEWAY}))
    first = saved_key_credential_name(USER, "first_name")
    second = saved_key_credential_name(USER, "second_name")
    third = saved_key_credential_name(USER, "third_name")
    live = {(GATEWAY, first), (A_OLD_GATEWAY, first)}

    async def retire(name: str, *, gateway_id: str) -> None:
        """Blank a name on one gateway."""
        live.discard((gateway_id, name))

    async def hold(name: str, route: Any, api_key: Any, *, gateway_id: str) -> None:
        """Hold a name on one gateway."""
        live.add((gateway_id, name))

    lifecycle.retire_saved_key, lifecycle.hold_saved_key = retire, hold
    session = _vault([], credential, held)
    monkeypatch.setattr(
        se_key_access, "_live_saved_key", AsyncMock(return_value=credential)
    )
    await se_key_access.hold_on_first_use(
        session, lifecycle, _store(), user_id=USER, name="second_name"
    )
    assert (GATEWAY, second) not in live
    credential.label = "third_name"
    await se_key_access.settle_saved_key(
        session,
        lifecycle,
        _store(),
        credential.credential_id,
        byok_enabled=True,
        all_gateways=True,
    )
    credential.revoked_at = NOW
    await se_key_access.settle_saved_key(
        session,
        lifecycle,
        _store(),
        credential.credential_id,
        byok_enabled=True,
        all_gateways=True,
    )
    assert not {name for _, name in live} & {first, second, third}


async def test_first_use_write_overtaken_by_a_rename_does_not_leave_old_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A first-use write landing after a rename worker cannot revive its old name."""
    credential = _credential(label="first_name")
    held = _held(credential, synced_name="first_name")
    lifecycle = _lifecycle([], frozenset({GATEWAY, A_OLD_GATEWAY}))
    first = saved_key_credential_name(USER, "first_name")
    live: set[tuple[str, str]] = set()

    async def retire(name: str, *, gateway_id: str) -> None:
        """Blank a name on one gateway."""
        live.discard((gateway_id, name))

    async def hold(name: str, route: Any, api_key: Any, *, gateway_id: str) -> None:
        """The worker finishes the rename before the first live write lands."""
        if name == first:
            credential.label = "second_name"
            held.synced_name = "second_name"
        live.add((gateway_id, name))

    lifecycle.retire_saved_key, lifecycle.hold_saved_key = retire, hold
    session = _vault([], credential, held)
    monkeypatch.setattr(
        se_key_access, "_live_saved_key", AsyncMock(return_value=credential)
    )
    await se_key_access.hold_on_first_use(
        session, lifecycle, _store(), user_id=USER, name="first_name"
    )
    assert (GATEWAY, first) not in live


@pytest.mark.parametrize("worker_removed", [False, True])
async def test_first_use_reports_failure_to_blank_its_superseded_write(
    monkeypatch: pytest.MonkeyPatch,
    worker_removed: bool,
) -> None:
    """A failed blank leaves one committed retry for the original name and gateway."""
    credential = _credential(label="first_name")
    held = _held(credential, synced_name="first_name")
    lifecycle = _lifecycle([], frozenset({GATEWAY, A_OLD_GATEWAY}))
    session = _vault([], credential, held)
    session.scalar.side_effect = [10.0, None if worker_removed else 41]
    committed: list[GatewaySyncAsk] = []

    async def commit() -> None:
        """Make added asks visible to a concurrent reader."""
        committed[:] = _added(session)

    async def hold(name: str, route: Any, api_key: Any, *, gateway_id: str) -> None:
        """A worker finishes a rename before this write returns."""
        assert len(committed) == 1
        ask = committed[0]
        assert ask.kind == "saved_key_write"
        assert ask.subject == str(credential.credential_id)
        assert ask.gateway_id == gateway_id == GATEWAY
        assert ask.saved_key_name == "first_name"
        assert ask.hold_deadline_at is not None
        assert ask.write_settled_at is None
        credential.label = "second_name"
        held.synced_name = "second_name"

    session.commit.side_effect = commit
    lifecycle.hold_saved_key = hold
    lifecycle.retire_saved_key = AsyncMock(
        side_effect=RuntimeError("cleanup unavailable")
    )
    monkeypatch.setattr(
        se_key_access, "_live_saved_key", AsyncMock(return_value=credential)
    )
    assert (
        await se_key_access.hold_on_first_use(
            session, lifecycle, _store(), user_id=USER, name="first_name"
        )
        is None
    )
    lifecycle.retire_saved_key.assert_awaited_once_with(
        saved_key_credential_name(USER, "first_name"), gateway_id=GATEWAY
    )
    assert len(committed) == (2 if worker_removed else 1)
    retry = committed[-1]
    assert retry.kind == "saved_key_write"
    assert retry.subject == str(credential.credential_id)
    assert retry.saved_key_name == "first_name"
    assert retry.gateway_id == GATEWAY
    assert retry.write_settled_at is not None
    assert retry.hold_deadline_at is not None
    assert not any(call.args[0].is_delete for call in session.execute.await_args_list)


@pytest.mark.parametrize("remaining", [None, 0.0, -1.0])
async def test_first_use_skips_expired_or_removed_write(
    monkeypatch: pytest.MonkeyPatch,
    remaining: float | None,
) -> None:
    """A delayed commit cannot start a hold past its database deadline."""
    credential = _credential()
    session = _vault([], credential, _held(credential, synced_name="anthro"))
    session.scalar.return_value = remaining
    lifecycle = _lifecycle([])
    lifecycle.hold_saved_key = AsyncMock()
    monkeypatch.setattr(
        se_key_access, "_live_saved_key", AsyncMock(return_value=credential)
    )
    assert (
        await se_key_access.hold_on_first_use(
            session, lifecycle, _store(), user_id=USER, name="anthro"
        )
        is None
    )
    lifecycle.hold_saved_key.assert_not_awaited()


async def test_first_use_counts_the_remaining_time_read_against_the_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A delayed database reply cannot extend the hold window."""
    credential = _credential()
    session = _vault([], credential, _held(credential, synced_name="anthro"))
    lifecycle = _lifecycle([])
    lifecycle.hold_saved_key = AsyncMock()
    monkeypatch.setattr(
        se_key_access, "_live_saved_key", AsyncMock(return_value=credential)
    )
    loop = MagicMock()
    loop.time.side_effect = [100.0, 111.0]
    monkeypatch.setattr(
        se_key_access,
        "asyncio",
        SimpleNamespace(get_running_loop=lambda: loop, timeout_at=asyncio.timeout_at),
    )
    assert (
        await se_key_access.hold_on_first_use(
            session, lifecycle, _store(), user_id=USER, name="anthro"
        )
        is None
    )
    lifecycle.hold_saved_key.assert_not_awaited()


@pytest.mark.parametrize("blank_fails", [False, True])
@pytest.mark.parametrize("hold_fails", [False, True])
async def test_first_use_blanks_a_reused_name_before_committing_its_replacement(
    monkeypatch: pytest.MonkeyPatch,
    blank_fails: bool,
    hold_fails: bool,
) -> None:
    """A reused name must be blank before the caller retries."""
    credential = _credential()
    held = _held(credential, synced_name="anthro")
    replacement = _credential(fingerprint="fp-2", secret_ref="ref-2")
    replacement_held = _held(replacement, synced_name="anthro", registered_at=NOW)
    session = _vault([], credential, held)
    session.get.side_effect = lambda model, key, **_kw: (
        credential
        if model is UserCredential
        else replacement_held
        if key == replacement.credential_id
        else held
    )
    events: list[str] = []

    async def commit() -> None:
        """Record the commit that publishes a replacement sync."""
        if any(
            ask.subject == str(replacement.credential_id) for ask in _added(session)
        ):
            events.append("commit")

    async def blank(name: str, *, gateway_id: str) -> None:
        """Record the immediate blank before the API returns."""
        events.append("blank")
        if blank_fails:
            raise RuntimeError("cleanup unavailable")

    session.commit.side_effect = commit
    session.scalar.side_effect = [10.0, 41]
    lifecycle = _lifecycle([])
    if hold_fails:
        lifecycle.failing.add("hold")
    lifecycle.retire_saved_key = AsyncMock(side_effect=blank)
    lifecycle.after = lambda: setattr(credential, "revoked_at", NOW)
    monkeypatch.setattr(
        se_key_access,
        "_live_saved_key",
        AsyncMock(side_effect=[credential, replacement]),
    )
    assert (
        await se_key_access.hold_on_first_use(
            session, lifecycle, _store(), user_id=USER, name="anthro"
        )
        is None
    )
    lifecycle.retire_saved_key.assert_awaited_once_with(
        saved_key_credential_name(USER, "anthro"), gateway_id=GATEWAY
    )
    assert events == ["blank", "commit"]
    expected = [("saved_key_write", str(credential.credential_id))]
    if hold_fails:
        expected.append(("saved_key", str(credential.credential_id)))
    expected.append(("saved_key", str(replacement.credential_id)))
    assert [(ask.kind, ask.subject) for ask in _added(session)] == expected
    deletes = [
        c.args[0] for c in session.execute.await_args_list if c.args[0].is_delete
    ]
    if blank_fails:
        assert not deletes
    else:
        assert len(deletes) == 1
        assert list(deletes[0].compile().params.values()) == [41]


async def test_failed_hold_commits_current_key_sync_before_a_failed_blank(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A hold overtaken by a same-name rotation must leave work to restore its value."""
    credential = _credential()
    held = _held(credential, synced_name="anthro")
    session = _vault([], credential, held)
    lifecycle = _lifecycle([])
    monkeypatch.setattr(
        se_key_access, "_live_saved_key", AsyncMock(return_value=credential)
    )
    settlements: list[list[tuple[str, str]]] = []

    async def commit() -> None:
        """Record the visible asks at each commit after the hold settles."""
        asks = _added(session)
        if asks and asks[0].write_settled_at is not None:
            settlements.append([(ask.kind, ask.subject) for ask in asks])

    async def rotate(*_args: Any, **_kwargs: Any) -> None:
        """The worker installed the new value before the old hold lost its reply."""
        credential.fingerprint = held.synced_fingerprint = "fp-2"
        credential.secret_ref = "ref-2"
        raise TimeoutError

    async def blank(*_args: Any, **_kwargs: Any) -> None:
        """Lose the cleanup after recording the obligations visible to the worker."""
        visible.extend(settlements)
        raise RuntimeError("cleanup unavailable")

    visible: list[list[tuple[str, str]]] = []
    session.commit.side_effect = commit
    lifecycle.hold_saved_key = rotate
    lifecycle.retire_saved_key = blank
    assert (
        await se_key_access.hold_on_first_use(
            session, lifecycle, _store(), user_id=USER, name="anthro"
        )
        is None
    )
    subject = str(credential.credential_id)
    assert visible == [[("saved_key_write", subject), ("saved_key", subject)]]


@pytest.mark.parametrize("failure", [None, TimeoutError, asyncio.CancelledError])
async def test_first_use_removes_only_a_confirmed_write(
    monkeypatch: pytest.MonkeyPatch,
    failure: type[BaseException] | None,
) -> None:
    """An interrupted hold stays unsettled and a lost response leaves a settled ask."""
    credential = _credential()
    session = _vault([], credential, _held(credential, synced_name="anthro"))
    lifecycle = _lifecycle([])
    lifecycle.hold_saved_key = AsyncMock(side_effect=failure)
    monkeypatch.setattr(
        se_key_access, "_live_saved_key", AsyncMock(return_value=credential)
    )
    call = se_key_access.hold_on_first_use(
        session, lifecycle, _store(), user_id=USER, name="anthro"
    )
    if failure is None:
        assert await call is True
    else:
        with pytest.raises(failure):
            await call
    ask, *syncs = _added(session)
    assert ask.kind == "saved_key_write"
    assert [(item.kind, item.subject) for item in syncs] == (
        [("saved_key", str(credential.credential_id))]
        if failure is TimeoutError
        else []
    )
    assert (ask.write_settled_at is None) == (failure is asyncio.CancelledError)
    deletes = [
        c.args[0] for c in session.execute.await_args_list if c.args[0].is_delete
    ]
    if failure is None:
        assert len(deletes) == 1
        assert list(deletes[0].compile().params.values()) == [41]
    else:
        assert not deletes


async def test_first_use_write_overtaken_by_revocation_does_not_revive_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A first-use write landing after revocation is blanked on live."""
    credential = _credential(label="first_name")
    held = _held(credential, synced_name="first_name")
    lifecycle = _lifecycle([], frozenset({GATEWAY, A_OLD_GATEWAY}))
    first = saved_key_credential_name(USER, "first_name")
    live: set[tuple[str, str]] = set()

    async def retire(name: str, *, gateway_id: str) -> None:
        """Blank a name on one gateway."""
        live.discard((gateway_id, name))

    async def hold(name: str, route: Any, api_key: Any, *, gateway_id: str) -> None:
        """The worker finishes revocation before this live write returns."""
        credential.revoked_at = NOW
        live.add((gateway_id, name))

    lifecycle.retire_saved_key, lifecycle.hold_saved_key = retire, hold
    session = _vault([], credential, held)
    monkeypatch.setattr(
        se_key_access, "_live_saved_key", AsyncMock(return_value=credential)
    )
    await se_key_access.hold_on_first_use(
        session, lifecycle, _store(), user_id=USER, name="first_name"
    )
    assert (GATEWAY, first) not in live


async def test_partial_rename_keeps_old_name_until_every_gateway_is_blank() -> None:
    """A failed old-name blank keeps the ask and the name needed for retry."""
    credential = _credential(label="new_name")
    held = _held(credential, gateway_id=A_OLD_GATEWAY, synced_name="old_name")
    lifecycle = _lifecycle([], frozenset({GATEWAY, A_OLD_GATEWAY}))
    calls: list[tuple[str, str, str]] = []
    failing = {A_OLD_GATEWAY}

    async def retire(name: str, *, gateway_id: str) -> None:
        """Record a blank and fail the chosen gateway."""
        calls.append(("retire", gateway_id, name))
        if gateway_id in failing:
            raise RuntimeError("gateway unavailable")

    async def hold(name: str, route: Any, api_key: Any, *, gateway_id: str) -> None:
        """Record a successful write."""
        calls.append(("hold", gateway_id, name))

    lifecycle.retire_saved_key, lifecycle.hold_saved_key = retire, hold
    rows = [("saved_key", str(credential.credential_id), None, [1])]

    def session_for_ask() -> Any:
        """Return a drain session with the saved credential and held row."""
        session = _drain_session(rows, 1)
        session.get.side_effect = lambda model, *_a, **_k: {
            UserCredential: credential,
            GatewayKeyCredential: held,
        }[model]
        return session

    first = session_for_ask()
    result = await se_key_access.drain_sync_asks(
        _sessions(first), lifecycle, _store(), byok_enabled=True
    )
    old = saved_key_credential_name(USER, "old_name")
    assert result == (True, True)
    assert calls == [("retire", GATEWAY, old), ("retire", A_OLD_GATEWAY, old)]
    assert held.synced_name == "old_name"
    assert first.execute.await_count == 2

    calls.clear()
    failing.clear()
    retry = session_for_ask()
    result = await se_key_access.drain_sync_asks(
        _sessions(retry), lifecycle, _store(), byok_enabled=True
    )
    new = saved_key_credential_name(USER, "new_name")
    assert result == (True, False)
    assert calls == [
        ("retire", GATEWAY, old),
        ("retire", A_OLD_GATEWAY, old),
        ("hold", GATEWAY, new),
        ("hold", A_OLD_GATEWAY, new),
    ]
    assert held.synced_name == "new_name"
    assert _deleted_ids(retry) == [[1]]


@pytest.mark.parametrize("revoked", [False, True])
async def test_a_failed_gateway_write_attempts_and_blanks_all_targets(
    revoked: bool,
) -> None:
    """A failure on one gateway does not stop the worker trying the others."""
    credential = _credential(revoked_at=NOW if revoked else None)
    held = _held(credential, synced_name="anthro")
    lifecycle = _lifecycle([], frozenset({GATEWAY, A_OLD_GATEWAY}))
    calls: list[tuple[str, str]] = []

    async def retire(name: str, *, gateway_id: str) -> None:
        """Record a blank and fail the live gateway for a revoke."""
        calls.append(("retire", gateway_id))
        if revoked and gateway_id == GATEWAY:
            raise RuntimeError("gateway unavailable")

    async def hold(name: str, route: Any, api_key: Any, *, gateway_id: str) -> None:
        """Fail the live write after recording it."""
        calls.append(("hold", gateway_id))
        if gateway_id == GATEWAY:
            raise RuntimeError("gateway unavailable")

    lifecycle.retire_saved_key, lifecycle.hold_saved_key = retire, hold
    with pytest.raises(RuntimeError, match="gateway unavailable"):
        await se_key_access._apply(
            _vault([], credential, held),
            lifecycle,
            _store(),
            credential,
            held,
            None,
            all_gateways=True,
        )

    if revoked:
        assert calls == [("retire", GATEWAY), ("retire", A_OLD_GATEWAY)]
    else:
        assert calls == [
            ("hold", GATEWAY),
            ("hold", A_OLD_GATEWAY),
            ("retire", GATEWAY),
            ("retire", A_OLD_GATEWAY),
        ]


async def test_each_ask_goes_to_its_settler_and_its_rows_are_deleted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each kind reaches its own settler with its subject, then its asks are deleted."""
    credential_id = uuid4()
    rows = [
        ("saved_key", str(credential_id), GATEWAY, [1, 2]),
        ("record_switch", USER, GATEWAY, [3]),
        ("se_key", PREFIX, "https://se.test", [4]),
    ]
    saved, switch, stop = AsyncMock(), AsyncMock(), AsyncMock()
    monkeypatch.setattr(se_key_access, "settle_saved_key", saved)
    monkeypatch.setattr(se_key_access, "settle_record_switch", switch)
    monkeypatch.setattr(se_key_access, "stop_se_key", stop)
    session, lifecycle, store = _drain_session(rows, 3), _lifecycle([]), _store()

    result = await se_key_access.drain_sync_asks(
        _sessions(session), lifecycle, store, byok_enabled=False
    )

    assert result == (True, False)
    saved.assert_awaited_once_with(
        session, lifecycle, store, credential_id, byok_enabled=False, all_gateways=True
    )
    switch.assert_awaited_once_with(session, lifecycle, USER)
    stop.assert_awaited_once_with(session, lifecycle, PREFIX, "https://se.test")
    assert _deleted_ids(session) == [[1, 2], [3], [4]]
    assert session.commit.await_count == 3


async def test_a_failing_subject_keeps_its_asks_and_the_rest_still_settle(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """One subject failing is logged and flagged, and its asks stay for the retry."""
    caplog.set_level(logging.WARNING, logger=se_key_access.logger.name)
    subject = str(uuid4())
    rows = [
        ("saved_key", subject, GATEWAY, [1]),
        ("record_switch", USER, GATEWAY, [2]),
    ]
    switch = AsyncMock()
    monkeypatch.setattr(
        se_key_access, "settle_saved_key", AsyncMock(side_effect=RuntimeError("down"))
    )
    monkeypatch.setattr(se_key_access, "settle_record_switch", switch)
    session = _drain_session(rows, 1)

    result = await se_key_access.drain_sync_asks(
        _sessions(session), _lifecycle([]), _store(), byok_enabled=True
    )

    assert result == (True, True)
    switch.assert_awaited_once()
    assert _deleted_ids(session) == [[2]]
    assert f"gateway sync for saved_key {subject} still pending" in caplog.text


@pytest.mark.parametrize("waiting", [False, True])
async def test_the_reconcile_notice_is_sent_only_while_an_ask_waits(
    waiting: bool,
) -> None:
    """Either queue table with a row sends the reconcile notice; none sends nothing."""
    session = AsyncMock(spec=AsyncSession)
    session.scalar.return_value = waiting

    sent = await se_key_access.wake_for_waiting_syncs(_sessions(session))

    assert sent is waiting
    checked = _sql(session.scalar.await_args.args[0])
    assert "gateway_sync_asks" in checked and "gateway_call_work" in checked
    if not waiting:
        session.execute.assert_not_awaited()
        return
    notice = _sql(session.execute.await_args.args[0], literal=True)
    assert f"pg_notify('{QUEUE_CHANNEL}', 'queue:gateway-sync-reconcile')" in notice


def _wakes(monkeypatch: pytest.MonkeyPatch, *, listening: bool) -> None:
    """Install a wake registry that reports its listener up or down."""
    wakes = WorkerWakes()
    if listening:
        wakes.resync()
    monkeypatch.setattr(se_key_access, "worker_wakes", wakes)


async def _run_loop(
    monkeypatch: pytest.MonkeyPatch, drain: Any, *, stop_after: int
) -> tuple[list[Any], list[int]]:
    """Run the loop to its *stop_after*th wait; return each wait and pass count."""
    stop = asyncio.Event()
    waits: list[Any] = []
    passes: list[int] = []

    async def counted(*args: Any, **kwargs: Any) -> Any:
        """Count the pass, then answer as the scripted drain does."""
        passes.append(1)
        return await drain(*args, **kwargs)

    async def wait(_changed: Any, _stop: Any, delay: float | None) -> None:
        """Record the delay and the passes so far instead of sleeping."""
        waits.append((delay, len(passes)))
        if len(waits) == stop_after:
            stop.set()

    monkeypatch.setattr(se_key_access, "drain_sync_asks", counted)
    monkeypatch.setattr(se_key_access, "wait_for_change", wait)
    unused: Any = object()
    await asyncio.wait_for(
        se_key_access.run_gateway_sync(unused, unused, unused, stop, byok_enabled=True),
        2,
    )
    return [w[0] for w in waits], [w[1] for w in waits]


async def test_a_pass_that_worked_starts_the_next_without_waiting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Work and no failure run the next pass at once; the first wait is after two."""
    _wakes(monkeypatch, listening=True)
    drain = AsyncMock(side_effect=[(True, False), (False, False)])

    delays, passes = await _run_loop(monkeypatch, drain, stop_after=1)

    assert (delays, passes) == ([None], [2])


# Review note (STA-274-C), finding shown invalid: the sibling test in
# test_se_key_access.py returns a failed outcome and never raises, so it never reaches
# the `except Exception` branch (the log line and the doubled delay) pinned here.
async def test_a_pass_that_raises_is_logged_and_backs_off_by_doubling(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A database error in the pass is logged and waited out with the doubled delay."""
    caplog.set_level(logging.WARNING, logger=se_key_access.logger.name)
    _wakes(monkeypatch, listening=True)
    drain = AsyncMock(side_effect=RuntimeError("db down"))

    delays, _ = await _run_loop(monkeypatch, drain, stop_after=3)

    assert delays == [1.0, 2.0, 4.0]
    assert "gateway sync for the queue still pending" in caplog.text


async def test_a_clean_pass_resets_the_failure_backoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After a pass that succeeds, the next failure waits the first delay again."""
    _wakes(monkeypatch, listening=True)
    drain = AsyncMock(side_effect=[(False, True), (False, False), (False, True)])

    delays, _ = await _run_loop(monkeypatch, drain, stop_after=3)

    assert delays == [1.0, None, 1.0]


async def test_without_a_listener_the_loop_runs_no_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With the wake listener down the loop waits for a notice and drains nothing."""
    _wakes(monkeypatch, listening=False)
    drain = AsyncMock()

    delays, passes = await _run_loop(monkeypatch, drain, stop_after=1)

    assert (delays, passes) == ([None], [0])
    drain.assert_not_awaited()


@pytest.mark.parametrize("revoked", [False, True])
async def test_write_ask_retires_superseded_name_on_its_recorded_gateway(
    monkeypatch: pytest.MonkeyPatch, revoked: bool
) -> None:
    """A renamed or revoked write asks the worker to blank that name and gateway."""
    credential = _credential(label="second_name", revoked_at=NOW if revoked else None)
    session = _vault([], credential, _held(credential, synced_name="second_name"))
    lifecycle = _lifecycle([])
    lifecycle.retire_saved_key = AsyncMock()
    monkeypatch.setattr(se_key_access, "_live_saved_key", AsyncMock(return_value=None))
    ask = SimpleNamespace(
        subject=str(credential.credential_id),
        gateway_id=A_OLD_GATEWAY,
        saved_key_name="first_name",
        ask_id=1,
        write_settled_at=NOW,
    )
    await se_key_access._settle_saved_key_write(session, lifecycle, ask)
    lifecycle.retire_saved_key.assert_awaited_once_with(
        saved_key_credential_name(USER, "first_name"), gateway_id=A_OLD_GATEWAY
    )


async def test_write_ask_for_name_renamed_back_does_not_blank_it() -> None:
    """An old obligation does not blank the key's current live name."""
    credential = _credential(label="first_name")
    session = _vault([], credential, _held(credential, synced_name="first_name"))
    lifecycle = _lifecycle([])
    lifecycle.retire_saved_key = AsyncMock()
    ask = SimpleNamespace(
        subject=str(credential.credential_id),
        gateway_id=GATEWAY,
        saved_key_name="first_name",
        ask_id=1,
        write_settled_at=NOW,
    )
    await se_key_access._settle_saved_key_write(session, lifecycle, ask)
    lifecycle.retire_saved_key.assert_not_awaited()


async def test_write_ask_does_not_blank_name_held_by_another_live_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A replacement held on the gateway keeps its name during stale cleanup."""
    credential = _credential(label="new_name")
    replacement = _credential(label="first_name")
    session = _vault([], credential, _held(credential, synced_name="new_name"))
    replacement_held = _held(
        replacement, gateway_id=GATEWAY, synced_name="first_name", registered_at=NOW
    )
    session.get.side_effect = lambda model, key, **_kw: (
        credential if model is UserCredential else replacement_held
    )
    monkeypatch.setattr(
        se_key_access, "_live_saved_key", AsyncMock(return_value=replacement)
    )
    lifecycle = _lifecycle([])
    lifecycle.retire_saved_key = AsyncMock()
    ask = SimpleNamespace(
        subject=str(credential.credential_id),
        gateway_id=GATEWAY,
        saved_key_name="first_name",
        ask_id=1,
        write_settled_at=NOW,
    )
    await se_key_access._settle_saved_key_write(session, lifecycle, ask)
    lifecycle.retire_saved_key.assert_not_awaited()


async def test_write_ask_drain_keeps_failed_row_and_processes_other_gateway(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each named ask is attempted separately; only a successful one is deleted."""
    first = SimpleNamespace(ask_id=1, gateway_id=GATEWAY, saved_key_name="one")
    second = SimpleNamespace(ask_id=2, gateway_id=A_OLD_GATEWAY, saved_key_name="two")
    session = _session([])
    rows = MagicMock()
    rows.all.return_value = [first, second]
    session.execute.return_value = rows
    settle = AsyncMock(side_effect=[RuntimeError("unreachable"), True])
    monkeypatch.setattr(se_key_access, "_settle_saved_key_write", settle, raising=False)
    worked, failed = await se_key_access._drain_saved_key_writes(
        _sessions(session), _lifecycle([])
    )
    assert (worked, failed) == (True, True)
    assert [call.args[2].ask_id for call in settle.await_args_list] == [1, 2]
    deletes = [
        call.args[0]
        for call in session.execute.await_args_list
        if call.args[0].is_delete
    ]
    assert len(deletes) == 1
    assert 2 in deletes[0].compile().params.values()
    assert 1 not in deletes[0].compile().params.values()


async def test_inflight_first_use_survives_worker_blank_until_hold_window_passes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rename drain retains an in-flight write through a crash before settlement."""
    credential = _credential(label="second_name")
    session = _vault([], credential, _held(credential, synced_name="second_name"))
    lifecycle = _lifecycle([])
    lifecycle.retire_saved_key = AsyncMock()
    monkeypatch.setattr(se_key_access, "_live_saved_key", AsyncMock(return_value=None))
    ask = SimpleNamespace(
        subject=str(credential.credential_id),
        gateway_id=GATEWAY,
        saved_key_name="first_name",
        ask_id=1,
        write_settled_at=None,
        deadline_elapsed=False,
    )
    assert not await se_key_access._settle_saved_key_write(session, lifecycle, ask)
    ask.deadline_elapsed = True
    assert await se_key_access._settle_saved_key_write(session, lifecycle, ask)
    assert lifecycle.retire_saved_key.await_count == 2


async def test_unknown_gateway_ask_is_not_dispatched_or_deleted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unfamiliar ask remains for a later worker that understands it."""
    session = AsyncMock(spec=AsyncSession)
    seen: list[Any] = []
    unknown = ("future_kind", "some-subject", GATEWAY, [99])

    async def execute(statement: Any) -> Any:
        """Model database selection using the query's allowed kind parameters."""
        seen.append(statement)
        result = MagicMock()
        if isinstance(statement, sa.Delete):
            return result
        params = statement.compile(dialect=postgresql.dialect()).params.values()
        allowed = next((value for value in params if isinstance(value, list)), None)
        result.all.return_value = (
            [unknown]
            if len(seen) == 1 and (allowed is None or unknown[0] in allowed)
            else []
        )
        return result

    session.execute.side_effect = execute
    stop = AsyncMock()
    monkeypatch.setattr(se_key_access, "stop_se_key", stop)
    assert await se_key_access.drain_sync_asks(
        _sessions(session), _lifecycle([]), _store(), byok_enabled=True
    ) == (False, False)
    stop.assert_not_awaited()
    assert not any(isinstance(statement, sa.Delete) for statement in seen)


async def test_write_ask_for_deleted_credential_is_removed_without_backoff() -> None:
    """A deleted credential cannot leave its durable write ask retrying forever."""
    session = AsyncMock(spec=AsyncSession)
    session.get.return_value = None
    listing = MagicMock()
    listing.all.return_value = [
        SimpleNamespace(
            ask_id=41,
            subject=str(uuid4()),
            gateway_id=GATEWAY,
            saved_key_name="old_name",
            write_settled_at=None,
            deadline_elapsed=False,
        )
    ]
    session.execute.return_value = listing
    worked, failed = await se_key_access._drain_saved_key_writes(
        _sessions(session), _lifecycle([])
    )
    assert (worked, failed) == (True, False)
    deletes = [
        call.args[0]
        for call in session.execute.await_args_list
        if isinstance(call.args[0], sa.Delete)
    ]
    assert len(deletes) == 1
    assert 41 in deletes[0].compile().params.values()


@pytest.mark.parametrize(
    ("settled_at", "expired", "should_delete"),
    [(NOW, False, True), (None, True, True), (None, False, False)],
)
async def test_live_write_ask_is_removed_only_when_settled_or_expired(
    settled_at: datetime | None, expired: bool, should_delete: bool
) -> None:
    """A live name keeps its value while its completed write ask is removed."""
    credential = _credential(label="first_name")
    session = _vault([], credential, _held(credential, synced_name="first_name"))
    listing = MagicMock()
    listing.all.return_value = [
        SimpleNamespace(
            ask_id=54,
            subject=str(credential.credential_id),
            gateway_id=GATEWAY,
            saved_key_name="first_name",
            write_settled_at=settled_at,
            deadline_elapsed=expired,
        )
    ]
    session.execute.side_effect = None
    session.execute.return_value = listing
    lifecycle = _lifecycle([])
    lifecycle.retire_saved_key = AsyncMock()
    assert await se_key_access._drain_saved_key_writes(
        _sessions(session), lifecycle
    ) == (should_delete, False)
    deletes = [
        call.args[0]
        for call in session.execute.await_args_list
        if isinstance(call.args[0], sa.Delete)
    ]
    assert len(deletes) == int(should_delete)
    if should_delete:
        assert 54 in deletes[0].compile().params.values()
    lifecycle.retire_saved_key.assert_not_awaited()
