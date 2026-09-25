"""People: the owner lists accounts and moves friends between contributor and dev."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa

from ge_api.db.tables.identity import (
    Contributor,
    Identity,
    IdentityDeletion,
    IdentityEventCursor,
    User,
)
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.testing import as_user
from ge_core.adapters.oidc_identity import workos_provider
from ge_core.ports.identity import Role

OWNER = "dev-admin"


async def _role(session, user_id: str) -> Role:
    return await session.scalar(sa.select(User.role).where(User.user_id == user_id))


async def test_owner_lists_every_account_with_its_role(client, users) -> None:
    response = await client.get("/admin/people", headers=as_user(OWNER))

    assert response.status_code == 200
    roles = {person["user_id"]: person["role"] for person in response.json()["people"]}
    assert roles == {
        "dev-contributor": "contributor",
        "dev-reviewer": "contributor",
        "dev-lab": "lab",
        "dev-dev": "dev",
        "dev-admin": "admin",
    }


async def test_owner_grants_dev_and_the_next_principal_read_is_dev(
    client, session, users
) -> None:
    response = await client.put(
        "/admin/people/dev-reviewer/role", json={"role": "dev"}, headers=as_user(OWNER)
    )

    assert response.status_code == 200
    assert response.json()["role"] == "dev"
    principal = await DatabasePrincipalRepository.locked_principal(
        session, "dev-reviewer"
    )
    assert principal is not None and principal.role is Role.DEV
    assert principal.is_admin and not principal.is_owner
    assert await session.get(Contributor, "dev-reviewer") is not None


async def test_owner_revokes_dev(client, session, users) -> None:
    response = await client.put(
        "/admin/people/dev-dev/role",
        json={"role": "contributor"},
        headers=as_user(OWNER),
    )

    assert response.status_code == 200
    assert await _role(session, "dev-dev") is Role.CONTRIBUTOR


@pytest.mark.parametrize("caller", ["dev-dev", "dev-contributor", "dev-lab"])
async def test_only_the_owner_reaches_people(client, session, users, caller) -> None:
    listed = await client.get("/admin/people", headers=as_user(caller))
    granted = await client.put(
        "/admin/people/dev-contributor/role",
        json={"role": "dev"},
        headers=as_user(caller),
    )

    assert (listed.status_code, granted.status_code) == (403, 403)
    assert await _role(session, "dev-contributor") is Role.CONTRIBUTOR


@pytest.mark.parametrize(
    ("user_id", "role", "kept"),
    [
        ("dev-contributor", "admin", Role.CONTRIBUTOR),
        ("dev-admin", "contributor", Role.ADMIN),
        ("dev-admin", "dev", Role.ADMIN),
        ("dev-lab", "dev", Role.LAB),
        ("dev-contributor", "lab", Role.CONTRIBUTOR),
    ],
)
async def test_people_moves_only_between_contributor_and_dev(
    client, session, users, user_id, role, kept
) -> None:
    response = await client.put(
        f"/admin/people/{user_id}/role", json={"role": role}, headers=as_user(OWNER)
    )

    assert response.status_code == 409
    assert "only between contributor and dev" in response.json()["detail"]
    assert await _role(session, user_id) is kept


async def test_a_deleted_identity_is_refused_with_the_cli_reason(
    client, session, users
) -> None:
    session.add(
        Identity(provider="workos:test", subject="user_gone", user_id="dev-reviewer")
    )
    await session.flush()
    session.add(
        IdentityDeletion(
            provider="workos:test",
            subject="user_gone",
            event_id="event_01",
            deleted_at=datetime.now(UTC),
        )
    )
    await session.flush()

    response = await client.put(
        "/admin/people/dev-reviewer/role", json={"role": "dev"}, headers=as_user(OWNER)
    )

    assert response.status_code == 409
    assert (
        "has a deleted identity and cannot be granted a role"
        in response.json()["detail"]
    )
    assert await _role(session, "dev-reviewer") is Role.CONTRIBUTOR


async def test_an_unknown_account_is_404(client, users) -> None:
    response = await client.put(
        "/admin/people/nobody/role", json={"role": "dev"}, headers=as_user(OWNER)
    )

    assert response.status_code == 404


async def test_deletion_sync_is_absent_without_a_workos_application(
    client, users
) -> None:
    response = await client.get("/admin/people", headers=as_user(OWNER))

    assert response.json()["deletion_sync"] is None


def _with_workos(api_app) -> str:
    services = api_app.state.services
    identity = services.settings.identity.model_copy(
        update={
            "workos_client_id": "client_01TEST",
            "oidc_issuer": "https://api.workos.com/",
        }
    )
    settings = services.settings.model_copy(update={"identity": identity})
    api_app.state.services = replace(services, settings=settings)
    return workos_provider(identity)


@pytest.mark.parametrize(
    ("age", "stale"),
    [(timedelta(minutes=5), False), (timedelta(minutes=16), True), (None, True)],
)
async def test_deletion_sync_is_stale_after_three_missed_intervals(
    api_app, client, session, users, age, stale
) -> None:
    provider = _with_workos(api_app)
    if age is not None:
        session.add(
            IdentityEventCursor(provider=provider, checked_at=datetime.now(UTC) - age)
        )
        await session.flush()

    sync = (await client.get("/admin/people", headers=as_user(OWNER))).json()[
        "deletion_sync"
    ]

    assert sync["interval_seconds"] == 300
    assert sync["stale"] is stale
    assert (sync["checked_at"] is None) is (age is None)
