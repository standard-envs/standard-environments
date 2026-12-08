"""Saving a key: the live check it must pass, the duplicate and name a user may not
hold twice, the material a failed save leaves, and a validated key's model list."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, call
from uuid import UUID

import httpx
import pytest
import sqlalchemy as sa
from credential_vault_support import Vault, stored_key
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import UserCredential
from ge_api.services import credentials
from ge_api.services.credentials import (
    CredentialConflict,
    CredentialShapeRejected,
    CredentialUnusable,
    CredentialValidationUnavailable,
    fingerprint,
    register_credential,
    reject_duplicate_credential,
    validate_credential_material,
)
from ge_api.services.user_cli_models import ListingGroup
from ge_core.adapters.local_secrets import LocalFileSecretStore
from ge_core.credentials.usage import StatedBalance
from ge_core.models.credential import CredentialKind, CredentialProvider

NOW = datetime(2026, 12, 8, 12, tzinfo=UTC)
SALT = "made-up-salt"
HF = CredentialProvider.HUGGINGFACE
DEEPSEEK = CredentialProvider.DEEPSEEK
API_KEY = CredentialKind.API_KEY
OAUTH = CredentialKind.OAUTH_SUBSCRIPTION
SECRET = "made-up-key-0123456789abcdef"
OPENAI = CredentialProvider.OPENAI
BALANCE = StatedBalance(Decimal("25.00"), date(2026, 12, 1))
#: One model DeepSeek's row prices, so its catalog lists it.
PRICED = {"data": [{"id": "deepseek-v4-pro"}]}
#: The whole refusal a DeepSeek key gets while its models cannot be listed.
UNLISTED = "^DeepSeek validation is temporarily unavailable$"


class Answers:
    """An HTTP client whose every request gets one status and body, keeping what it
    was asked, so the real probe and catalog code parse a provider's answer."""

    def __init__(self, status: int, body: dict[str, Any] | None = None) -> None:
        """Answer each request with *status* and *body* as JSON."""
        self.asked: list[tuple[str, str | None]] = []
        self.client = httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda request: self._answer(request, status, body or {})
            )
        )

    def _answer(
        self, request: httpx.Request, status: int, body: dict[str, Any]
    ) -> httpx.Response:
        """Record the URL and bearer of *request*, then answer it."""
        self.asked.append((str(request.url), request.headers.get("authorization")))
        return httpx.Response(status, json=body)


@pytest.fixture
def store(tmp_path: Path) -> LocalFileSecretStore:
    """A file vault in this test's own folder."""
    return LocalFileSecretStore(tmp_path / "vault")


@pytest.mark.parametrize(
    ("status", "refusal"),
    [
        (200, None),
        (401, (CredentialUnusable, "^Hugging Face rejected this token$")),
        (403, (CredentialUnusable, "^Hugging Face rejected this token$")),
        (
            500,
            (
                CredentialValidationUnavailable,
                "^Hugging Face validation is temporarily unavailable$",
            ),
        ),
    ],
    ids=["accepted", "unauthorized", "forbidden", "provider-down"],
)
async def test_a_compute_token_is_saved_only_once_its_provider_accepts_it(
    store: LocalFileSecretStore, status: int, refusal: tuple[type, str] | None
) -> None:
    """A Hugging Face token asks who it is; only a 2xx passes, a 401 or 403 means the
    token is dead, and anything else says validation is unavailable."""
    answers = Answers(status)

    if refusal is None:
        listed = await validate_credential_material(
            HF, API_KEY, SECRET, store, http=answers.client
        )
        assert listed is None
    else:
        with pytest.raises(refusal[0], match=refusal[1]):
            await validate_credential_material(
                HF, API_KEY, SECRET, store, http=answers.client
            )

    assert answers.asked == [
        ("https://huggingface.co/api/whoami-v2", f"Bearer {SECRET}")
    ]


async def test_a_compute_check_opens_and_closes_its_own_client_when_given_none(
    store: LocalFileSecretStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no client passed in, the check opens one for its probe and closes it."""
    answers = Answers(200)
    opened: list[httpx.AsyncClient] = []

    def open_client() -> httpx.AsyncClient:
        """The answering client, as `httpx.AsyncClient()` would open one."""
        opened.append(answers.client)
        return answers.client

    monkeypatch.setattr(credentials.httpx, "AsyncClient", open_client)

    assert await validate_credential_material(HF, API_KEY, SECRET, store) is None
    assert opened == [answers.client] and answers.client.is_closed
    assert len(answers.asked) == 1


@pytest.mark.parametrize(
    ("provider", "kind"),
    [(HF, OAUTH), (DEEPSEEK, OAUTH), (OPENAI, API_KEY)],
    ids=["compute-wrong-kind", "gateway-wrong-kind", "no-live-check"],
)
async def test_a_key_with_no_live_check_for_its_kind_asks_nobody(
    store: LocalFileSecretStore, provider: CredentialProvider, kind: CredentialKind
) -> None:
    """A kind outside a compute or gateway row, or a provider with neither check,
    passes untouched and leaves its shape to registration's own refusal."""
    answers = Answers(500)

    listed = await validate_credential_material(
        provider, kind, SECRET, store, http=answers.client
    )

    assert (listed, answers.asked) == (None, [])


async def test_a_gateway_key_returns_the_live_catalog_it_lists(
    store: LocalFileSecretStore,
) -> None:
    """A DeepSeek key lists its row's models with itself as the bearer, and that fresh
    catalog comes back to be stored as the key's list."""
    answers = Answers(200, PRICED)

    listed = await validate_credential_material(
        DEEPSEEK, API_KEY, SECRET, store, http=answers.client
    )

    assert listed is not None
    assert [model.provider_model_id for model in listed.models] == ["deepseek-v4-pro"]
    assert answers.asked == [("https://api.deepseek.com/models", f"Bearer {SECRET}")]


@pytest.mark.parametrize(
    ("status", "body", "refusal", "message"),
    [
        (401, None, CredentialUnusable, "^DeepSeek rejected this API key$"),
        (403, None, CredentialUnusable, "^DeepSeek rejected this API key$"),
        (200, {"data": []}, CredentialValidationUnavailable, UNLISTED),
        (500, None, CredentialValidationUnavailable, UNLISTED),
        (429, None, CredentialValidationUnavailable, UNLISTED),
    ],
    ids=["unauthorized", "forbidden", "no-models", "provider-down", "rate-limited"],
)
async def test_a_gateway_key_without_a_fresh_list_of_models_is_refused(
    store: LocalFileSecretStore,
    status: int,
    body: dict[str, Any] | None,
    refusal: type,
    message: str,
) -> None:
    """A key the provider refuses is unusable; an empty list, an outage or a rate
    limit leaves validation unavailable rather than saving an unlisted key."""
    answers = Answers(status, body)

    with pytest.raises(refusal, match=message):
        await validate_credential_material(
            DEEPSEEK, API_KEY, SECRET, store, http=answers.client
        )


async def test_a_duplicate_is_only_a_live_key_of_the_same_owner_and_provider() -> None:
    """The same material is refused while the owner holds it live for that provider;
    a revoked copy, another user's, another provider's or the edited row is not."""
    printed = fingerprint(SECRET, salt=SALT)
    held = [
        stored_key(DEEPSEEK, secret_ref="file:1", label="Gone", revoked_at=NOW),
        stored_key(DEEPSEEK, secret_ref="file:2", label="Theirs", user_id="other"),
        stored_key(HF, secret_ref="file:3", label="Hugging Face"),
    ]
    edited = stored_key(DEEPSEEK, secret_ref="file:4", label="Edited")
    for row in (*held, edited):
        row.fingerprint = printed
    vault = Vault(*held, edited)
    asked: dict[str, Any] = {
        "user_id": "owner",
        "provider": DEEPSEEK,
        "secret": SECRET,
        "salt": SALT,
    }

    with pytest.raises(CredentialConflict, match="already registered as 'Edited'"):
        await reject_duplicate_credential(vault.session, **asked)
    excluded = await reject_duplicate_credential(
        vault.session, **asked, excluding=edited.credential_id
    )

    assert excluded == printed


async def test_a_validated_gateway_key_stores_its_list_on_its_own_group(
    store: LocalFileSecretStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The catalog a DeepSeek key was validated with becomes its own group's list at
    once, with no listing requested for the sweep."""
    recorded, requested = AsyncMock(), AsyncMock()
    monkeypatch.setattr(credentials, "record_listing", recorded)
    monkeypatch.setattr(credentials, "request_sign_in_listings", requested)
    listed = await validate_credential_material(
        DEEPSEEK, API_KEY, SECRET, store, http=Answers(200, PRICED).client
    )
    key = stored_key(DEEPSEEK, secret_ref="file:1", label="DeepSeek")
    session: Any = AsyncMock(spec=AsyncSession)

    await credentials._store_or_request_listings(session, credential=key, listed=listed)

    ((args, stored),) = [(c.args, c.kwargs) for c in recorded.await_args_list]
    assert args == (session,)
    assert stored["group"] == ListingGroup(
        user_id="owner", harness="deepseek", kind=API_KEY, sign_in=key.credential_id
    )
    assert [model["id"] for model in stored["models"]] == ["deepseek-v4-pro"]
    assert (stored["version"], stored["listed_with"]) == ("*", key.credential_id)
    assert (stored["reason"], stored["reported_version"]) == (None, None)
    assert requested.await_count == 0


class Registering(Vault):
    """The vault behind a registration: the registry lock is recorded, a new row is
    added, and its flush can fail as a racing registration's unique violation does."""

    def __init__(self, *rows: UserCredential) -> None:
        """Store *rows* as the vault does, with nothing locked or added yet."""
        super().__init__(*rows)
        self.locks: list[str] = []
        self.added: list[UserCredential] = []
        self.expunged: list[UserCredential] = []
        #: What the next flush raises, and what expunging the failed row raises.
        self.flush_error: BaseException | None = None
        self.expunge_error: BaseException | None = None

    async def execute(self, statement: Any, params: Any = None) -> None:
        """Take an advisory lock; a registration sends no other statement here."""
        assert isinstance(statement, sa.TextClause), statement
        assert "pg_advisory_xact_lock(" in str(statement)
        self.locks.append(params["scope"])

    def add(self, row: UserCredential) -> None:
        """Hold *row* for the next flush."""
        self.added.append(row)

    def expunge(self, row: UserCredential) -> None:
        """Drop *row* from the session, unless it is already gone."""
        if self.expunge_error is not None:
            raise self.expunge_error
        self.added.remove(row)
        self.expunged.append(row)

    async def flush(self) -> None:
        """Raise the queued error, else send the added rows."""
        if self.flush_error is not None:
            raise self.flush_error


@pytest.fixture
def listings(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """`request_sign_in_listings`, recording the listing each saved key queues."""
    requested = AsyncMock()
    monkeypatch.setattr(credentials, "request_sign_in_listings", requested)
    return requested


async def _material(store: LocalFileSecretStore) -> dict[str, str]:
    """Every reference *store* holds, with its secret."""
    return {ref: await store.get(ref) async for ref in store.iter_refs()}


async def _register(
    vault: Registering, store: LocalFileSecretStore, **values: Any
) -> UserCredential:
    """Save the owner's made-up DeepSeek key, with *values* overriding."""
    asked: dict[str, Any] = {
        "user_id": "owner",
        "provider": DEEPSEEK,
        "kind": API_KEY,
        "secret": SECRET,
        "salt": SALT,
        **values,
    }
    return await register_credential(vault.session, store, **asked)


@pytest.mark.parametrize(
    ("default_name", "named"),
    [(None, "deepseek_3"), ("Team import", "team_import")],
    ids=["provider-name", "caller-name"],
)
async def test_an_unnamed_key_is_numbered_past_the_owners_live_names(
    store: LocalFileSecretStore,
    listings: AsyncMock,
    default_name: str | None,
    named: str,
) -> None:
    """Without a label a key takes its provider's name, or the caller's, numbered past
    the names the owner's live keys hold; a revoked or another user's name is free."""
    vault = Registering(
        stored_key(DEEPSEEK, secret_ref="file:1", label="deepseek"),
        stored_key(DEEPSEEK, secret_ref="file:2", label="deepseek_2"),
        stored_key(DEEPSEEK, secret_ref="file:3", label="deepseek_3", revoked_at=NOW),
        stored_key(DEEPSEEK, secret_ref="file:4", label="deepseek_4", user_id="o2"),
    )

    row = await _register(vault, store, default_name=default_name)

    assert row.label == named
    assert vault.added == [row]
    assert await _material(store) == {row.secret_ref: SECRET}
    assert vault.locks == ["ge:secret-reference-registry"]


@pytest.mark.parametrize(
    ("holder", "refused"),
    [({}, True), ({"revoked_at": NOW}, False), ({"user_id": "other"}, False)],
    ids=["owner-live", "owner-revoked", "another-user"],
)
async def test_a_chosen_name_only_the_owners_live_key_holds_is_refused(
    store: LocalFileSecretStore,
    listings: AsyncMock,
    holder: dict[str, Any],
    refused: bool,
) -> None:
    """A label one of the owner's live keys holds is refused before any material is
    stored; a revoked key's or another user's label is free to take."""
    vault = Registering(
        stored_key(DEEPSEEK, secret_ref="file:1", label="work", **holder)
    )

    if refused:
        with pytest.raises(CredentialConflict, match="saved key named 'work'; pick"):
            await _register(vault, store, label="work")
        assert (vault.added, await _material(store)) == ([], {})
    else:
        row = await _register(vault, store, label="work")
        assert (row.label, vault.added) == ("work", [row])
        assert await _material(store) == {row.secret_ref: SECRET}


@pytest.mark.parametrize(
    "expunge_error",
    [None, sa.exc.InvalidRequestError("not in this session")],
    ids=["expunged", "already-gone"],
)
async def test_a_save_whose_flush_fails_leaves_no_material_behind(
    store: LocalFileSecretStore, expunge_error: BaseException | None
) -> None:
    """A racing save's unique violation at the flush deletes the material just
    stored, even when the failed row has already left the session."""
    vault = Registering()
    vault.flush_error = sa.exc.IntegrityError("INSERT", {}, Exception("duplicate"))
    vault.expunge_error = expunge_error

    with pytest.raises(sa.exc.IntegrityError):
        await _register(vault, store, label="work")

    assert await _material(store) == {}
    assert len(vault.expunged) == (0 if expunge_error else 1)


async def test_an_entered_balance_needs_a_key_that_reads_spend(
    store: LocalFileSecretStore, listings: AsyncMock
) -> None:
    """Only an OpenAI admin key can carry a balance its owner entered; on an API key it
    is refused before any lock, name or material, and an admin key stores it."""
    vault = Registering()

    with pytest.raises(CredentialShapeRejected, match="only an admin key can carry"):
        await _register(vault, store, provider=OPENAI, stated=BALANCE)
    assert (vault.locks, vault.added, await _material(store)) == ([], [], {})

    row = await _register(
        vault, store, provider=OPENAI, kind=CredentialKind.ADMIN_KEY, stated=BALANCE
    )
    assert (row.stated_balance, row.stated_balance_on) == (
        Decimal("25.00"),
        date(2026, 12, 1),
    )


async def test_a_key_billed_through_an_admin_key_has_that_key_checked_first(
    store: LocalFileSecretStore, listings: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A key naming the admin key that pays for it has that admin key checked as the
    owner's own, before the registry lock, and the row keeps the link."""
    admin_id = UUID(int=9)
    vault = Registering()

    async def check(session: Any, **asked: Any) -> None:
        """Record the check, which runs before any lock is taken."""
        assert vault.locks == []

    checked = AsyncMock(side_effect=check)
    monkeypatch.setattr(credentials, "_assignable_admin_key", checked)

    row = await _register(vault, store, provider=OPENAI, admin_credential_id=admin_id)

    assert checked.await_args_list == [
        call(
            vault.session,
            user_id="owner",
            provider=OPENAI,
            kind=API_KEY,
            admin_credential_id=admin_id,
        )
    ]
    assert row.admin_credential_id == admin_id
