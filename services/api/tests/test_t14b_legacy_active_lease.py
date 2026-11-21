"""The serialized control-worker handoff recovers a peer after an old claim lands."""

from __future__ import annotations

import copy
from datetime import timedelta
from uuid import UUID

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.clock import database_now
from ge_api.db.tables import User, UserCliModels, UserCredential
from ge_api.services.user_cli_models import (
    ListingGroup,
    claim_listings,
    read_listing,
    record_listing,
    request_unlisted_groups,
)
from ge_core.cli_listing import model_to_json
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.models.user import Role
from ge_core.ports.model_gateway import CatalogModel

A = UUID("692658b7-0000-4000-8000-00000000000a")
B = UUID("51d63db1-0000-4000-8000-00000000000b")
KEY = CredentialKind.API_KEY
USER = "active-legacy-handoff"


def _models(name: str) -> list[dict]:
    """Serialize the same catalog-model shape a real listing writer stores."""
    return [
        model_to_json(
            CatalogModel(
                provider_model_id=name,
                harbor_model_name=f"openai/{name}",
                display_name=name,
                provider="openai",
            )
        )
    ]


async def _record_key(session: AsyncSession, key: UUID, models: list[dict]) -> None:
    """Store the new API's direct result for one key."""
    await record_listing(
        session,
        group=ListingGroup(user_id=USER, harness="openai", kind=KEY, sign_in=key),
        version="*",
        models=models,
        reason=None,
        reported_version=None,
        listed_with=key,
    )


@pytest.mark.parametrize("peer_listed", [False, True], ids=["missing", "older"])
async def test_start_recovers_peer_after_an_active_old_claim_completes(
    session: AsyncSession, peer_listed: bool
) -> None:
    """An outgoing claim can consume the trimmed request; the next worker's start
    recovers the peer without changing the direct result already saved for A."""
    session.add(User(user_id=USER, role=Role.CONTRIBUTOR))
    await session.flush()
    now = await database_now(session)
    for key in (A, B):
        session.add(
            UserCredential(
                credential_id=key,
                user_id=USER,
                provider=CredentialProvider.OPENAI,
                kind=KEY,
                label=str(key),
                secret_ref=f"file:{key}",
                fingerprint=str(key),
                hint="sk-…",
                is_default=False,
                created_at=now,
            )
        )
    session.add(
        UserCliModels(user_id=USER, harness="openai", versions={}, requested=[])
    )
    await session.flush()
    if peer_listed:
        await _record_key(session, B, _models("older-b"))

    # fde12af300's claim_listings wrote a kind-wide lease, without a sign_in field.
    old_claim = {
        "kind": KEY.value,
        "asked": [],
        "version": "*",
        "requested_at": now.isoformat(),
        "claimed_until": (now + timedelta(minutes=5)).isoformat(),
        "attempts": 1,
    }
    await session.execute(
        sa.update(UserCliModels)
        .where(UserCliModels.user_id == USER, UserCliModels.harness == "openai")
        .values(requested=[old_claim])
    )

    await _record_key(session, A, _models("direct-a"))
    row = await read_listing(session, user_id=USER, harness="openai")
    assert row is not None
    direct = copy.deepcopy(row.versions["*"][str(A)])
    assert row.requested == [{**old_claim, "asked": [str(B)]}]
    assert await claim_listings(session, lease=timedelta(minutes=5), limit=1) == []

    # Old _holds compared only these three fields, so its completion still matches.
    identity = {key: old_claim[key] for key in ("kind", "requested_at", "attempts")}
    assert {key: row.requested[0][key] for key in identity} == identity
    completed_at = await database_now(session)
    legacy_entry = {
        "models": _models("outgoing-a"),
        "listed_at": completed_at.isoformat(),
        "reason": None,
        "cause": None,
        "reported_version": None,
        "listed_with": str(A),
        "unusable": [],
        "tried_catalog_fields": [],
    }
    # Seed the exact old record_listing outcome; recovery below uses current code.
    result = await session.execute(
        sa.update(UserCliModels)
        .where(
            UserCliModels.user_id == USER,
            UserCliModels.harness == "openai",
            UserCliModels.requested.contains([identity]),
        )
        .values(
            versions={"*": {**row.versions["*"], KEY.value: legacy_entry}},
            requested=[],
            updated_at=completed_at,
        )
    )
    assert result.rowcount == 1
    row = await read_listing(session, user_id=USER, harness="openai")
    assert row is not None
    assert row.requested == []
    assert row.versions["*"][KEY.value] == legacy_entry
    assert row.versions["*"][str(A)] == direct
    assert legacy_entry["listed_at"] > direct["listed_at"]

    # Control ownership transfers after the old consumer stops, then startup runs.
    assert await request_unlisted_groups(session, baked={"openai": "*"}) == 2
    assert await request_unlisted_groups(session, baked={"openai": "*"}) == 0
    [peer] = await claim_listings(session, lease=timedelta(minutes=5), limit=1)
    assert peer.sign_in == B
    await record_listing(
        session,
        group=peer,
        version="*",
        models=_models("peer-b"),
        reason=None,
        reported_version=None,
        listed_with=B,
    )

    row = await read_listing(session, user_id=USER, harness="openai")
    assert row is not None
    assert row.versions["*"][str(B)]["models"] == _models("peer-b")
    assert row.versions["*"][str(A)] == direct
    assert all(request.get("sign_in") != str(B) for request in row.requested)
    assert await request_unlisted_groups(session, baked={"openai": "*"}) == 0
    [remaining] = await claim_listings(session, lease=timedelta(minutes=5), limit=1)
    assert remaining.sign_in == A
    assert await claim_listings(session, lease=timedelta(minutes=5), limit=1) == []
