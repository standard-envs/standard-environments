"""PR 15 viewer keys: each writer of an access fact leaves the account's `viewer_keys`
rows equal to `viewer_run_keys` in its own commit."""

from unittest.mock import AsyncMock

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_custom_benchmarks_api import OWNER, STRANGER, _benchmark_with_forks
from test_identity_lifecycle import PROVIDER, event

from ge_api.db.tables import User, ViewerKey
from ge_api.services.benchmark_publishing import set_published
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.identity_lifecycle import DeletionEvent, IdentityLifecycle
from ge_api.services.run_visibility import viewer_run_keys
from ge_api.services.user_roles import set_role
from ge_api.testing import as_user
from ge_core.ports.identity import Principal, Role


async def _rows(session, viewer: str) -> set[str]:
    """The keys stored for *viewer*."""
    return set(
        await session.scalars(
            sa.select(ViewerKey.key).where(ViewerKey.viewer == viewer)
        )
    )


async def _rule(session, viewer: str) -> set[str]:
    """The keys `viewer_run_keys` gives *viewer* now; none for a disabled account."""
    principal = await DatabasePrincipalRepository.read_principal(session, viewer)
    return set(await viewer_run_keys(session, principal)) if principal else set()


async def test_a_share_and_its_revoke_add_and_remove_the_grantees_bench_row(
    client, session, users
) -> None:
    """The owner holds the benchmark from its creation; a grantee gets its `bench:` row
    with the share and loses it with the revoke, each matching the rule."""
    benchmark_id, _tasks = await _benchmark_with_forks(session, client, 1)
    assert f"bench_owner:{benchmark_id}" in await _rows(session, OWNER)
    await session.execute(
        sa.update(User).where(User.user_id == STRANGER).values(email="f@example.com")
    )
    path = f"/custom-benchmarks/{benchmark_id}/shares"
    grant = await client.put(
        path, headers=as_user(OWNER), json={"email": "f@example.com", "can_edit": False}
    )
    assert grant.status_code == 204, grant.text
    assert f"bench:{benchmark_id}" in await _rows(session, STRANGER)
    assert await _rows(session, STRANGER) == await _rule(session, STRANGER)

    revoke = await client.delete(f"{path}/{STRANGER}", headers=as_user(OWNER))
    assert revoke.status_code == 204, revoke.text
    assert f"bench:{benchmark_id}" not in await _rows(session, STRANGER)
    assert await _rows(session, STRANGER) == await _rule(session, STRANGER)


async def test_publishing_gives_every_account_the_benchmark_and_unpublishing_takes_it(
    client, session, users
) -> None:
    """A publication is every account's fact, so each one's rows follow it."""
    benchmark_id, _tasks = await _benchmark_with_forks(session, client, 1)
    admin = Principal(user_id="dev-admin", role=Role.ADMIN)
    viewers = list(await session.scalars(sa.select(User.user_id)))

    await set_published(session, admin, benchmark_id, published=True)
    assert f"bench:{benchmark_id}" in await _rows(session, STRANGER)
    for viewer in viewers:
        assert await _rows(session, viewer) == await _rule(session, viewer), viewer

    await set_published(session, admin, benchmark_id, published=False)
    assert f"bench:{benchmark_id}" not in await _rows(session, STRANGER)
    for viewer in viewers:
        assert await _rows(session, viewer) == await _rule(session, viewer), viewer


async def test_a_role_change_rewrites_the_operator_audience_row(session, users) -> None:
    """Made an operator, an account holds `audience:evidence`; made a contributor
    again, it holds it no longer."""
    await set_role(session, STRANGER, Role.ADMIN)
    assert "audience:evidence" in await _rows(session, STRANGER)
    await set_role(session, STRANGER, Role.CONTRIBUTOR)
    assert "audience:evidence" not in await _rows(session, STRANGER)
    assert await _rows(session, STRANGER) == await _rule(session, STRANGER)


async def test_a_new_account_gets_its_rows_and_a_tombstone_takes_them_all(
    isolated_engine,
) -> None:
    """Signing in creates the account with its rows; the provider's deletion event
    leaves it none, in the feed's own transaction."""
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    alice = await DatabasePrincipalRepository(sessions).resolve(PROVIDER, "user_alice")
    assert alice is not None
    async with sessions() as session:
        assert f"user:{alice.user_id}" in await _rows(session, alice.user_id)

    await IdentityLifecycle(sessions, PROVIDER).reconcile(
        AsyncMock(return_value=[DeletionEvent.model_validate(event())])
    )

    async with sessions() as session:
        assert await _rows(session, alice.user_id) == set()
