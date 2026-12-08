"""Saving a key: the live check a provider's key must pass, the duplicate a user may
not hold twice, and the model list a validated gateway key stores at once."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from credential_vault_support import Vault, stored_key
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.services import credentials
from ge_api.services.credentials import (
    CredentialConflict,
    CredentialUnusable,
    CredentialValidationUnavailable,
    fingerprint,
    reject_duplicate_credential,
    validate_credential_material,
)
from ge_api.services.user_cli_models import ListingGroup
from ge_core.adapters.local_secrets import LocalFileSecretStore
from ge_core.models.credential import CredentialKind, CredentialProvider

NOW = datetime(2026, 12, 8, 12, tzinfo=UTC)
SALT = "made-up-salt"
HF = CredentialProvider.HUGGINGFACE
DEEPSEEK = CredentialProvider.DEEPSEEK
API_KEY = CredentialKind.API_KEY
OAUTH = CredentialKind.OAUTH_SUBSCRIPTION
SECRET = "made-up-key-0123456789abcdef"
#: One model DeepSeek's row prices, so its catalog lists it.
PRICED = {"data": [{"id": "deepseek-v4-pro"}]}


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
    [(HF, OAUTH), (DEEPSEEK, OAUTH), (CredentialProvider.OPENAI, API_KEY)],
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
        (200, {"data": []}, CredentialValidationUnavailable, "temporarily unavailable"),
        (500, None, CredentialValidationUnavailable, "temporarily unavailable"),
        (429, None, CredentialValidationUnavailable, "temporarily unavailable"),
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
    asked = {"user_id": "owner", "provider": DEEPSEEK, "secret": SECRET, "salt": SALT}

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
