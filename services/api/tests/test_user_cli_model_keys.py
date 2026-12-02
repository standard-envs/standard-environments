"""`user_cli_models` for a direct API-key row: each key of one user keeps its own list,
request and refusal on the one row (T14b), where a CLI row keeps one per kind."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import User, UserCredential
from ge_api.services.model_catalogs import user_listed_catalog
from ge_api.services.user_cli_models import (
    ListingGroup,
    claim_listings,
    drop_listing_group,
    forget_sign_in,
    listing_sign_in,
    read_listing,
    record_listing,
    request_listing,
    request_sign_in_listings,
    request_unlisted_groups,
)
from ge_core.cli_listing import listing_provider_id
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.models.model_providers import MODEL_PROVIDERS
from ge_core.models.user import Role

A = UUID("51d63db1-0000-4000-8000-00000000000a")
B = UUID("692658b7-0000-4000-8000-00000000000b")
KEY = CredentialKind.API_KEY
OPENAI = "openai"
MODELS = [
    {
        "id": "gpt-6.1-sol",
        "harbor_model_name": "openai/gpt-6.1-sol",
        "display_name": "GPT-6.1-Sol",
        "efforts": ["low"],
        "default_effort": "low",
    },
    {
        "id": "gpt-6-astra",
        "harbor_model_name": "openai/gpt-6-astra",
        "display_name": "GPT-6-Astra",
        "efforts": ["low"],
        "default_effort": "low",
    },
]


def _own(user_id: str, key: UUID) -> ListingGroup:
    """The group of the one OpenAI key `key`, which the direct row lists on its own."""
    return ListingGroup(user_id=user_id, harness=OPENAI, kind=KEY, sign_in=key)


async def _user(session: AsyncSession) -> str:
    """Insert a contributor and return its id."""
    session.add(User(user_id="lister", role=Role.CONTRIBUTOR))
    await session.flush()
    return "lister"


async def _key(session: AsyncSession, user_id: str, key: UUID) -> None:
    """Insert `key` as a live OpenAI API key of the user."""
    session.add(
        UserCredential(
            credential_id=key,
            user_id=user_id,
            provider=CredentialProvider.OPENAI,
            kind=KEY,
            label=str(key),
            secret_ref=f"file:{key}",
            fingerprint=str(key),
            hint="sk-…",
            is_default=False,
            created_at=datetime.now(UTC),
        )
    )
    await session.flush()


async def _list(
    session: AsyncSession,
    user_id: str,
    key: UUID,
    models: list[dict] | None = None,
    *,
    refused: bool = False,
) -> None:
    """Store `key`'s listing as the sweep does: a good list names its lister, and a
    refusal marks the key unusable."""
    await record_listing(
        session,
        group=_own(user_id, key),
        version="*",
        models=[] if refused else MODELS if models is None else models,
        reason="credential_unusable" if refused else None,
        reported_version=None,
        listed_with=None if refused else key,
        refused=[key] if refused else [],
    )


async def _ask(session: AsyncSession, user_id: str, key: UUID) -> bool:
    """Ask for a listing of the one key `key`."""
    return await request_listing(
        session,
        user_id=user_id,
        harness=OPENAI,
        kind=KEY,
        version="*",
        asked=key,
        sign_in=key,
    )














































def test_every_catalog_unavailability_reason_declares_transience():
    """Adding a status requires choosing whether it is a transient failure."""
    from ge_core.ports.model_gateway import CatalogUnavailableReason

    assert all(
        type(vars(reason).get("_transient")) is bool
        and type(vars(reason).get("_retryable")) is bool
        for reason in CatalogUnavailableReason
    )














