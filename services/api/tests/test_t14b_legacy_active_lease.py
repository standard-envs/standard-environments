"""The serialized control-worker handoff recovers a peer after an old claim lands."""

from __future__ import annotations

import copy
from datetime import timedelta
from pathlib import Path
from uuid import UUID

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.clock import database_now
from ge_api.db.tables import User, UserCliModels, UserCredential
from ge_api.services.credentials import (
    _store_or_request_listings,
    validate_credential_material,
)
from ge_api.services.user_cli_models import (
    claim_listings,
    read_listing,
    record_listing,
    request_unlisted_groups,
)
from ge_core.adapters.local_secrets import LocalFileSecretStore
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
                harbor_model_name=f"deepseek/{name}",
                display_name=name,
                provider="deepseek",
            )
        )
    ]


async def _record_key(
    session: AsyncSession, key: UUID, name: str, tmp_path: Path
) -> None:
    """Validate and save the catalog through the gateway-key credential path."""
    credential = await session.get(UserCredential, key)
    assert credential is not None
    body = {
        "object": "list",
        "data": [
            {"id": name, "object": "model", "owned_by": credential.provider.value}
        ],
    }
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _request: httpx.Response(200, json=body))
    ) as http:
        listed = await validate_credential_material(
            credential.provider,
            credential.kind,
            "sk-handoff-test-key",
            LocalFileSecretStore(tmp_path / "secrets"),
            http=http,
        )
    assert listed is not None, "this save path must return an immediate gateway catalog"
    assert [model.provider_model_id for model in listed.models] == [name]
    await _store_or_request_listings(session, credential=credential, listed=listed)


@pytest.mark.parametrize("peer_listed", [False, True], ids=["missing", "older"])
async def test_start_recovers_peer_after_an_active_old_claim_completes(
    session: AsyncSession, peer_listed: bool, tmp_path: Path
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
                provider=CredentialProvider.DEEPSEEK,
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
        UserCliModels(user_id=USER, harness="deepseek", versions={}, requested=[])
    )
    await session.flush()
    if peer_listed:
        await _record_key(session, B, "deepseek-flash", tmp_path)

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
        .where(UserCliModels.user_id == USER, UserCliModels.harness == "deepseek")
        .values(requested=[old_claim])
    )

    await _record_key(session, A, "deepseek-v4-pro", tmp_path)
    row = await read_listing(session, user_id=USER, harness="deepseek")
    assert row is not None
    direct = copy.deepcopy(row.versions["*"][str(A)])
    assert row.requested == [{**old_claim, "asked": [str(B)]}]
    assert await claim_listings(session, lease=timedelta(minutes=5), limit=1) == []

    # Old _holds compared only these three fields, so its completion still matches.
    identity = {key: old_claim[key] for key in ("kind", "requested_at", "attempts")}
    assert {key: row.requested[0][key] for key in identity} == identity
    completed_at = await database_now(session)
    legacy_entry = {
        "models": _models("deepseek-flash"),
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
            UserCliModels.harness == "deepseek",
            UserCliModels.requested.contains([identity]),
        )
        .values(
            versions={"*": {**row.versions["*"], KEY.value: legacy_entry}},
            requested=[],
            updated_at=completed_at,
        )
    )
    assert result.rowcount == 1
    row = await read_listing(session, user_id=USER, harness="deepseek")
    assert row is not None
    assert row.requested == []
    assert row.versions["*"][KEY.value] == legacy_entry
    assert row.versions["*"][str(A)] == direct
    assert legacy_entry["listed_at"] > direct["listed_at"]

    # Control ownership transfers after the old consumer stops, then startup runs.
    assert await request_unlisted_groups(session, baked={"deepseek": "*"}) == 2
    assert await request_unlisted_groups(session, baked={"deepseek": "*"}) == 0
    [peer] = await claim_listings(session, lease=timedelta(minutes=5), limit=1)
    assert peer.sign_in == B
    await record_listing(
        session,
        group=peer,
        version="*",
        models=_models("deepseek-v4-pro"),
        reason=None,
        reported_version=None,
        listed_with=B,
    )

    row = await read_listing(session, user_id=USER, harness="deepseek")
    assert row is not None
    assert row.versions["*"][str(B)]["models"] == _models("deepseek-v4-pro")
    assert row.versions["*"][str(A)] == direct
    assert all(request.get("sign_in") != str(B) for request in row.requested)
    assert await request_unlisted_groups(session, baked={"deepseek": "*"}) == 0
    [remaining] = await claim_listings(session, lease=timedelta(minutes=5), limit=1)
    assert remaining.sign_in == A
    assert await claim_listings(session, lease=timedelta(minutes=5), limit=1) == []
