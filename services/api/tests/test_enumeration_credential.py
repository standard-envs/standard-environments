"""192/PR 264: the one rule for which credential enumerates a live catalog."""

from __future__ import annotations

from uuid import uuid4

import pytest

from ge_api.db.tables import UserCredential
from ge_api.services.model_catalogs import enumeration_credential
from ge_cli_core.models.model_providers import MODEL_PROVIDERS
from ge_core.models.credential import CredentialKind, CredentialProvider

API = CredentialKind.API_KEY
OAUTH = CredentialKind.OAUTH_SUBSCRIPTION
API_KEY = CredentialKind.API_KEY


def _cred(
    kind: CredentialKind,
    *,
    default: bool = False,
    label: str = "",
    provider: CredentialProvider = CredentialProvider.ANTHROPIC,
) -> UserCredential:
    """Row shape per `ge_api.services.credentials.register_credential`, no DB."""
    return UserCredential(
        credential_id=uuid4(),
        user_id="dev-contributor",
        provider=provider,
        kind=kind,
        label=label or kind.value,
        secret_ref=f"vault/{uuid4()}",
        fingerprint=f"fp-{uuid4()}",
        hint="…",
        is_default=default,
        expires_at=None,
        revoked_at=None,
    )


@pytest.mark.parametrize(
    ("held", "selected_index", "expected"),
    [
        ([(API, False)], None, 0),
        ([(OAUTH, False)], None, 0),
        ([(API, False), (OAUTH, False)], None, 0),
        ([(API, False), (OAUTH, False)], 1, 0),
        ([(API, False), (API, False), (OAUTH, False)], None, 2),
        ([(API, False), (API, False), (OAUTH, True)], 2, 2),
        ([(OAUTH, True), (OAUTH, False)], 1, 1),
        ([(API, False), (API, False)], 1, 1),
        ([(API, False), (API, False)], None, None),
    ],
    ids=[
        "api-only",
        "oauth-only",
        "both-roster-prefers-api",
        "both-oauth-launch-still-api",
        "ambiguous-keys-fall-through-to-oauth",
        "ambiguous-keys-selected-oauth",
        "two-oauth-non-default-selected",
        "two-keys-selected-second",
        "two-keys-nothing-selected-ambiguous",
    ],
)
def test_enumeration_credential_rule(held, selected_index, expected) -> None:
    creds = [_cred(kind, default=default) for kind, default in held]
    selected = creds[selected_index] if selected_index is not None else None
    chosen = enumeration_credential(
        MODEL_PROVIDERS["claude-code"], creds, selected=selected
    )
    assert (chosen.credential_id if chosen else None) == (
        creds[expected].credential_id if expected is not None else None
    )


def test_a_row_with_no_catalog_kinds_never_enumerates_by_credential() -> None:
    creds = [_cred(OAUTH, default=True)]
    assert (
        enumeration_credential(MODEL_PROVIDERS["agy"], creds, selected=creds[0]) is None
    )


def test_a_selected_codex_sign_in_lists_itself_beside_a_key() -> None:
    """Plan U7/KTD2: each codex sign-in has its own stored list, so a selected
    subscription is never listed through the account's API key (2026-09-14 rule)."""
    openai = CredentialProvider.OPENAI
    oauth = _cred(OAUTH, default=True, provider=openai)
    key = _cred(API_KEY, default=False, provider=openai)
    chosen = enumeration_credential(
        MODEL_PROVIDERS["codex"], [oauth, key], selected=oauth
    )
    assert chosen is not None and chosen.credential_id == oauth.credential_id
    alone = enumeration_credential(MODEL_PROVIDERS["codex"], [oauth], selected=oauth)
    assert alone is not None and alone.credential_id == oauth.credential_id
