"""`user_cli_models`: one owned row per user per CLI, holding each listed version's
models per credential kind and the listings still requested (plan U4, KTD1/KTD2)."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import User, UserCliModels
from ge_api.services.user_cli_models import (
    ListingClaim,
    ListingGroup,
    listing_groups,
    record_listing,
    request_listing,
)
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.models.user import Role

A = UUID("51d63db1-0000-4000-8000-00000000000a")
B = UUID("692658b7-0000-4000-8000-00000000000b")
#: A user's codex subscriptions and codex API keys are two groups, each with its own
#: list and request on the one codex row.
SUB = CredentialKind.OAUTH_SUBSCRIPTION
KEY = CredentialKind.API_KEY
_EFFORTS = ["low", "medium", "high", "xhigh", "max", "ultra"]
#: The first two rows of `codex-debug-models-0.159.2.json` as the sweep stores them
#: (`ge_core.cli_listing.model_to_json` over the codex parser's output).
MODELS = [
    {
        "id": "gpt-6.1-sol",
        "harbor_model_name": "openai/gpt-6.1-sol",
        "display_name": "GPT-6.1-Sol",
        "efforts": _EFFORTS,
        "default_effort": "low",
    },
    {
        "id": "gpt-6-astra",
        "harbor_model_name": "openai/gpt-6-astra",
        "display_name": "GPT-6-Astra",
        "efforts": _EFFORTS,
        "default_effort": "medium",
    },
]


async def _user(session: AsyncSession, user_id: str = "lister") -> str:
    """Insert a contributor and return its id."""
    session.add(User(user_id=user_id, role=Role.CONTRIBUTOR))
    await session.flush()
    return user_id


async def _record(
    session: AsyncSession,
    *,
    user_id: str,
    kind: CredentialKind = SUB,
    sign_in: UUID = A,
    version: str = "0.159.3",
    models: list[dict] | None = None,
    reason: str | None = None,
    claim: ListingClaim | None = None,
) -> None:
    """Record `sign_in`'s listing of the `kind` group as the sweep does: a good list
    names its lister, and a refusal marks the sign-in unusable."""
    await record_listing(
        session,
        group=claim or ListingGroup(user_id=user_id, harness="codex", kind=kind),
        version=version,
        models=MODELS if models is None else models,
        reason=reason,
        reported_version=version,
        listed_with=sign_in if reason is None else None,
        refused=[sign_in] if reason == "credential_unusable" else [],
    )


async def _ask(
    session: AsyncSession,
    *,
    user_id: str,
    kind: CredentialKind = SUB,
    asked: UUID = A,
    harness: str = "codex",
    version: str = "0.159.3",
) -> bool:
    """Ask for a listing of the user's `kind` group through `asked`."""
    return await request_listing(
        session,
        user_id=user_id,
        harness=harness,
        kind=kind,
        version=version,
        asked=asked,
    )


def _asks(row: UserCliModels) -> list[tuple[str, list[str]]]:
    """Each request's group and the sign-ins it was asked through, in queue order."""
    return [(request["kind"], request["asked"]) for request in row.requested]


def test_anthropic_listing_groups_follow_harness_lock_order() -> None:
    """A refresh takes the same ordered group locks as revocation and startup."""
    rows = listing_groups(CredentialProvider.ANTHROPIC, KEY)
    assert [row.harness or row.id for row in rows] == ["anthropic", "claude-code"]
