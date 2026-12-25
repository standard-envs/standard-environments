"""Credential admin and rerun decisions with input-aware session doubles."""

from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call
from uuid import uuid4

import pytest
from credential_vault_support import stored_key
from selected_reads_support import passes

from ge_api.db.tables import UserCredential
from ge_api.services import credentials as service
from ge_core.credentials.usage import StatedBalance
from ge_core.models.credential import CredentialKind, CredentialProvider, CredentialRole


def test_settings_secret_refs_omit_empty_reader_results(monkeypatch):
    """Keep only non-empty refs and pass settings to every reader."""
    settings = Mock()
    readers = (
        Mock(return_value="file:kept"),
        Mock(return_value=None),
        Mock(return_value=""),
    )
    monkeypatch.setattr(service, "_SETTINGS_SECRET_REFS", readers)

    assert service.settings_secret_refs(settings) == frozenset({"file:kept"})
    for reader in readers:
        reader.assert_called_once_with(settings)


async def test_assign_admin_key_locks_registry_before_owned_row(monkeypatch):
    """Assignment validates the exact admin key after locking registry then row."""
    credential_id, admin_id = uuid4(), uuid4()
    credential = SimpleNamespace(
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.API_KEY,
        admin_credential_id=None,
    )
    session = SimpleNamespace(flush=AsyncMock())

    async def registry(received_session):
        """Lock only this transaction's registry."""
        assert received_session is session

    async def read(received_session, *, credential_id: object, user_id: str):
        """Read only the requested owner's credential."""
        assert (received_session, credential_id, user_id) == (
            session,
            wanted_id,
            "alice",
        )
        return credential

    async def admin(received_session, *, user_id, provider, kind, admin_credential_id):
        """Validate only this owner's same-provider admin key."""
        assert (received_session, user_id, provider, kind, admin_credential_id) == (
            session,
            "alice",
            CredentialProvider.OPENAI,
            CredentialKind.API_KEY,
            admin_id,
        )
        return object()

    wanted_id = credential_id
    registry_mock, read_mock, admin_mock = (
        AsyncMock(side_effect=registry),
        AsyncMock(side_effect=read),
        AsyncMock(side_effect=admin),
    )
    tracker = Mock()
    tracker.attach_mock(registry_mock, "registry")
    tracker.attach_mock(read_mock, "read")
    tracker.attach_mock(admin_mock, "admin")
    tracker.attach_mock(session.flush, "flush")
    monkeypatch.setattr(service, "lock_secret_registry", registry_mock)
    monkeypatch.setattr(service, "_read_credential_for_update", read_mock)
    monkeypatch.setattr(service, "_assignable_admin_key", admin_mock)
    assert (
        await service.assign_admin_key(
            session,
            credential_id=credential_id,
            user_id="alice",
            admin_credential_id=admin_id,
        )
        is credential
    )
    assert credential.admin_credential_id == admin_id
    assert tracker.mock_calls == [
        call.registry(session),
        call.read(session, credential_id=credential_id, user_id="alice"),
        call.admin(
            session,
            user_id="alice",
            provider=CredentialProvider.OPENAI,
            kind=CredentialKind.API_KEY,
            admin_credential_id=admin_id,
        ),
        call.flush(),
    ]


@pytest.mark.parametrize(
    ("case", "message"),
    [
        ("wrong_kind", "only an API key"),
        ("missing", "not found"),
        ("other_owner", "not found"),
        ("not_admin", "not an admin key"),
        ("other_provider", "admin key"),
        ("revoked", "was revoked"),
        ("valid", None),
    ],
)
async def test_assignable_admin_key_checks_shape_and_owner(case, message):
    """Only the owner's live admin key for the API key's provider is accepted."""
    key_id = uuid4()
    admin = SimpleNamespace(
        user_id="bob" if case == "other_owner" else "alice",
        kind=CredentialKind.API_KEY
        if case == "not_admin"
        else CredentialKind.ADMIN_KEY,
        provider=CredentialProvider.ANTHROPIC
        if case == "other_provider"
        else CredentialProvider.OPENAI,
        revoked_at=datetime(2026, 1, 1, tzinfo=UTC) if case == "revoked" else None,
        label="billing",
    )
    session = SimpleNamespace(
        get=AsyncMock(return_value=None if case == "missing" else admin)
    )
    kwargs = dict(
        user_id="alice",
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.ADMIN_KEY
        if case == "wrong_kind"
        else CredentialKind.API_KEY,
        admin_credential_id=key_id,
    )
    if message:
        with pytest.raises(service.CredentialShapeRejected, match=message):
            await service._assignable_admin_key(session, **kwargs)
    else:
        assert await service._assignable_admin_key(session, **kwargs) is admin
    if case == "wrong_kind":
        session.get.assert_not_awaited()
    else:
        session.get.assert_awaited_once_with(UserCredential, key_id)


async def test_clear_admin_key_skips_validation(monkeypatch):
    """Clearing an assignment still takes locks and flushes without an admin lookup."""
    key_id = uuid4()
    credential = SimpleNamespace(admin_credential_id=uuid4())
    session = SimpleNamespace(flush=AsyncMock())
    lock = AsyncMock()
    read = AsyncMock(return_value=credential)
    validate = AsyncMock()
    tracker = Mock()
    for name, mock in (("lock", lock), ("read", read), ("flush", session.flush)):
        tracker.attach_mock(mock, name)
    monkeypatch.setattr(service, "lock_secret_registry", lock)
    monkeypatch.setattr(service, "_read_credential_for_update", read)
    monkeypatch.setattr(service, "_assignable_admin_key", validate)
    assert (
        await service.assign_admin_key(
            session, credential_id=key_id, user_id="alice", admin_credential_id=None
        )
        is credential
    )
    assert credential.admin_credential_id is None
    validate.assert_not_awaited()
    assert tracker.mock_calls == [
        call.lock(session),
        call.read(session, credential_id=key_id, user_id="alice"),
        call.flush(),
    ]


@pytest.mark.parametrize("case", ["set", "clear", "wrong_provider", "wrong_kind"])
async def test_stated_balance_locks_then_sets_or_rejects(monkeypatch, case):
    """A balance is stored only for supported keys; clearing also works elsewhere."""
    key_id = uuid4()
    credential = SimpleNamespace(
        provider=CredentialProvider.ANTHROPIC
        if case in ("wrong_provider", "clear")
        else CredentialProvider.OPENAI,
        kind=CredentialKind.API_KEY
        if case == "wrong_kind"
        else CredentialKind.ADMIN_KEY,
        stated_balance=Decimal("7"),
        stated_balance_on=date(2026, 1, 1),
    )
    session = SimpleNamespace(flush=AsyncMock())
    lock, read = AsyncMock(), AsyncMock(return_value=credential)
    tracker = Mock()
    for name, mock in (("lock", lock), ("read", read), ("flush", session.flush)):
        tracker.attach_mock(mock, name)
    monkeypatch.setattr(service, "lock_secret_registry", lock)
    monkeypatch.setattr(service, "_read_credential_for_update", read)
    stated = (
        None if case == "clear" else StatedBalance(Decimal("42.50"), date(2026, 12, 1))
    )
    kwargs = dict(credential_id=key_id, user_id="alice", stated=stated)
    expected_calls = [
        call.lock(session),
        call.read(session, credential_id=key_id, user_id="alice"),
    ]
    if case.startswith("wrong"):
        with pytest.raises(service.CredentialShapeRejected, match="only an admin key"):
            await service.set_stated_balance(session, **kwargs)
        assert (credential.stated_balance, credential.stated_balance_on) == (
            Decimal("7"),
            date(2026, 1, 1),
        )
    else:
        assert await service.set_stated_balance(session, **kwargs) is credential
        assert (credential.stated_balance, credential.stated_balance_on) == (
            (None, None) if stated is None else (Decimal("42.50"), date(2026, 12, 1))
        )
        expected_calls.append(call.flush())
    assert tracker.mock_calls == expected_calls


@pytest.mark.parametrize("case", ["missing", "other_owner", "owned"])
async def test_read_credential_enforces_owner(case):
    """Missing and other-owner credentials get distinct refusals."""
    key_id = uuid4()
    row = SimpleNamespace(user_id="bob" if case == "other_owner" else "alice")
    session = SimpleNamespace(
        get=AsyncMock(return_value=None if case == "missing" else row)
    )
    if case == "missing":
        with pytest.raises(service.CredentialNotFound):
            await service.read_credential(
                session, credential_id=key_id, user_id="alice"
            )
    elif case == "other_owner":
        with pytest.raises(service.CredentialForbidden):
            await service.read_credential(
                session, credential_id=key_id, user_id="alice"
            )
    else:
        assert (
            await service.read_credential(
                session, credential_id=key_id, user_id="alice"
            )
            is row
        )
    session.get.assert_awaited_once_with(UserCredential, key_id)


async def test_set_default_leaves_one_mark_per_provider(monkeypatch):
    """Marking a key takes the mark from the owner's live key, sign-in and proxy of its
    provider, and from no other owner's, provider's or revoked row."""
    chosen = stored_key(secret_ref="chosen", user_id="alice")
    marked = [
        stored_key(kind=kind, secret_ref=kind.value, user_id="alice", is_default=True)
        for kind in (
            CredentialKind.API_KEY,
            CredentialKind.OAUTH_SUBSCRIPTION,
            CredentialKind.API_PROXY,
        )
    ]
    decoys = [
        stored_key(secret_ref="other-user", user_id="bob", is_default=True),
        stored_key(
            CredentialProvider.ANTHROPIC,
            secret_ref="provider",
            user_id="alice",
            is_default=True,
        ),
        stored_key(
            secret_ref="revoked",
            user_id="alice",
            is_default=True,
            revoked_at=datetime(2026, 1, 1, tzinfo=UTC),
        ),
    ]
    rows = [chosen, *marked, *decoys]
    states = []

    async def scalars(statement):
        """Answer the requested query from the transient objects."""
        assert statement._for_update_arg is not None
        assert len(statement._order_by_clauses) == 1
        assert statement._order_by_clauses[0].compare(
            UserCredential.__table__.c.credential_id
        )
        return sorted(
            (row for row in rows if passes(row, statement)),
            key=lambda row: row.credential_id,
        )

    async def flush():
        """Record the two writes in their transaction order."""
        states.append([row.is_default for row in rows])

    session = SimpleNamespace(
        scalars=AsyncMock(side_effect=scalars), flush=AsyncMock(side_effect=flush)
    )
    live = AsyncMock(return_value=chosen)
    monkeypatch.setattr(service, "_assert_live", live)
    assert (
        await service.set_default_credential(
            session, credential_id=chosen.credential_id, user_id="alice"
        )
        is chosen
    )
    live.assert_awaited_once_with(
        session, credential_id=chosen.credential_id, user_id="alice"
    )
    assert states == [
        [False, False, False, False, True, True, True],
        [True, False, False, False, True, True, True],
    ]
    assert session.scalars.await_count == 1


@pytest.mark.parametrize(
    "case",
    [
        "original",
        "only",
        "default",
        "tie",
        "excluded_judge",
        "shared_judge",
        "fallback",
        "fallback_none",
        "fallback_tie",
        "fallback_defaults",
        "no_match",
    ],
)
async def test_rerun_credential_selection(monkeypatch, case):
    """Reruns preserve runnable keys and choose or refuse replacements by path."""
    revoked = datetime(2026, 1, 1, tzinfo=UTC)
    original = stored_key(
        secret_ref="original",
        user_id="alice",
        revoked_at=None if case == "original" else revoked,
    )
    first = stored_key(
        secret_ref="first",
        user_id="alice",
        is_default=case in ("default", "fallback_defaults"),
    )
    second = stored_key(
        secret_ref="second",
        user_id="alice",
        is_default=case in ("fallback_defaults", "shared_judge"),
    )
    third = stored_key(secret_ref="third", user_id="alice")
    other = stored_key(
        CredentialProvider.ANTHROPIC, secret_ref="other", user_id="alice"
    )
    if case in ("fallback", "fallback_tie", "fallback_defaults"):
        first.provider = CredentialProvider.ANTHROPIC
        second.provider = CredentialProvider.ANTHROPIC
    candidates = {
        "original": [first],
        "only": [first, other],
        "default": [first, second],
        "tie": [first, second],
        "excluded_judge": [first, second],
        "shared_judge": [first, second, third],
        "fallback": [first],
        "fallback_none": [],
        "fallback_tie": [first, second],
        "fallback_defaults": [first, second],
        "no_match": [other],
    }[case]
    session = object()

    async def read(received_session, *, credential_id, user_id):
        """Read the named original only for its owner."""
        assert (received_session, credential_id, user_id) == (
            session,
            original.credential_id,
            "alice",
        )
        return original

    async def listing(received_session, *, user_id):
        """List only the requesting owner's keys."""
        assert (received_session, user_id) == (session, "alice")
        return candidates

    read_mock, list_mock = AsyncMock(side_effect=read), AsyncMock(side_effect=listing)
    monkeypatch.setattr(service, "read_credential", read_mock)
    monkeypatch.setattr(service, "list_credentials", list_mock)
    judge_id = (
        first.credential_id
        if case == "excluded_judge"
        else second.credential_id
        if case == "shared_judge"
        else None
    )
    kwargs = dict(
        credential_id=original.credential_id,
        user_id="alice",
        role=CredentialRole.AGENT,
        judge_id=judge_id,
        judge_replaced=case == "shared_judge",
        spendless=case.startswith("fallback"),
    )
    if case in ("tie", "fallback_tie", "fallback_defaults", "no_match"):
        message = (
            "mark one as the default"
            if case in ("tie", "fallback_tie")
            else "add one in Settings"
        )
        with pytest.raises(service.CredentialUnusable, match=message):
            await service.rerun_credential(session, **kwargs)
    else:
        expected = (
            original.credential_id
            if case == "original"
            else None
            if case == "fallback_none"
            else second.credential_id
            if case in ("excluded_judge", "shared_judge")
            else first.credential_id
        )
        assert await service.rerun_credential(session, **kwargs) == expected
    read_mock.assert_awaited_once_with(
        session, credential_id=original.credential_id, user_id="alice"
    )
    if case == "original":
        list_mock.assert_not_awaited()
    else:
        list_mock.assert_awaited_once_with(session, user_id="alice")
