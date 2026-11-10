"""Operator CLI user surface (402): a WorkOS first login provisions a contributor;
the operator promotes the role and, optionally, issues or revokes a CLI key."""

from __future__ import annotations

import asyncio
import types
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import ge_api.cli as api_cli
from ge_api.db.tables.identity import ApiKey, Contributor, IdentityDeletion, User
from ge_api.services.api_keys import ApiKeyRefused, ApiKeyRepository
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.identity_lifecycle import DeletionEvent, IdentityLifecycle
from ge_core.config import IdentityBackend
from ge_core.ports.identity import Role

PROVIDER = "oidc:https://api.workos.com/:client_test"


def _deletion_event(subject: str):
    return {
        "id": "event_a",
        "event": "user.deleted",
        "created_at": "2026-09-08T00:00:00Z",
        "data": {"id": subject},
    }


async def _seed_tombstoned_user(sessions) -> str:
    """A first-login user whose sole identity is later tombstoned (SPEC 402);
    `is_active` stays true, which is the case a plain row check misses."""
    repository = DatabasePrincipalRepository(sessions)
    principal = await repository.resolve(PROVIDER, "user_ghost")
    lifecycle = IdentityLifecycle(sessions, PROVIDER)
    await lifecycle.reconcile(
        AsyncMock(
            return_value=[DeletionEvent.model_validate(_deletion_event("user_ghost"))]
        )
    )
    return principal.user_id


def _wire_real_db(monkeypatch: pytest.MonkeyPatch, isolated_engine):
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)

    @asynccontextmanager
    async def scope(settings=None):
        async with sessions() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    monkeypatch.setattr(api_cli, "get_sessionmaker", lambda *a, **k: sessions)
    monkeypatch.setattr(api_cli, "session_scope", scope)
    return sessions


async def _seed_user(sessions, user_id: str, role: Role = Role.CONTRIBUTOR) -> None:
    async with sessions() as session, session.begin():
        session.add(User(user_id=user_id, role=role, is_active=True))


def _use_oidc_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GE_IDENTITY__BACKEND", "oidc")


async def test_set_role_updates_an_existing_user(isolated_engine, monkeypatch, capsys):
    sessions = _wire_real_db(monkeypatch, isolated_engine)
    await _seed_user(sessions, "alice", Role.CONTRIBUTOR)

    args = api_cli.build_parser().parse_args(["users", "set-role", "alice", "admin"])
    rc = await api_cli._run_users_set_role(args)

    assert rc == 0
    async with sessions() as session:
        user = await session.get(User, "alice")
        assert user.role is Role.ADMIN
    assert "contributor -> admin" in capsys.readouterr().out


async def test_set_role_on_unknown_user_fails_without_creating_one(
    isolated_engine, monkeypatch, capsys
):
    sessions = _wire_real_db(monkeypatch, isolated_engine)

    args = api_cli.build_parser().parse_args(["users", "set-role", "ghost", "admin"])
    rc = await api_cli._run_users_set_role(args)

    assert rc == 2
    async with sessions() as session:
        assert await session.get(User, "ghost") is None
    assert "no user" in capsys.readouterr().err


async def test_set_role_on_inactive_user_is_refused(
    isolated_engine, monkeypatch, capsys
):
    sessions = _wire_real_db(monkeypatch, isolated_engine)
    async with sessions() as session, session.begin():
        session.add(User(user_id="bob", role=Role.CONTRIBUTOR, is_active=False))

    args = api_cli.build_parser().parse_args(["users", "set-role", "bob", "admin"])
    rc = await api_cli._run_users_set_role(args)

    assert rc == 2
    assert "inactive" in capsys.readouterr().err
    async with sessions() as session:
        user = await session.get(User, "bob")
        assert user.role is Role.CONTRIBUTOR


async def test_api_key_issue_prints_plaintext_once_and_writes_a_hashed_row(
    isolated_engine, monkeypatch, capsys
):
    _use_oidc_backend(monkeypatch)
    sessions = _wire_real_db(monkeypatch, isolated_engine)
    await _seed_user(sessions, "alice")

    args = api_cli.build_parser().parse_args(
        ["users", "api-key", "issue", "alice", "--label", "laptop"]
    )
    rc = await api_cli._run_users_api_key_issue(args)

    assert rc == 0
    printed = capsys.readouterr().out.strip()
    assert printed.startswith("ge-sk-")
    prefix = printed[len("ge-sk-") :].split(".", 1)[0]
    async with sessions() as session:
        row = await session.get(ApiKey, prefix)
        assert row is not None
        assert row.user_id == "alice"
        assert row.label == "laptop"
        assert printed not in row.key_hash


async def test_api_key_issue_still_exits_cleanly_when_the_gateway_setup_raises(
    isolated_engine, monkeypatch, capsys
):
    """The key is printed before the gateway setup, so a failure there only warns."""
    _use_oidc_backend(monkeypatch)
    sessions = _wire_real_db(monkeypatch, isolated_engine)
    await _seed_user(sessions, "alice")

    async def raises(*_args, **_kwargs) -> bool:
        """Fail as a database hiccup during the SE key's setup would."""
        raise RuntimeError("the database went away")

    monkeypatch.setattr(api_cli, "grant_se_key", raises)
    monkeypatch.setattr(
        api_cli,
        "build_services",
        lambda _settings: types.SimpleNamespace(gateway_route_lifecycle=None),
    )
    args = api_cli.build_parser().parse_args(["users", "api-key", "issue", "alice"])
    rc = await api_cli._run_users_api_key_issue(args)

    captured = capsys.readouterr()
    assert rc == 0
    assert captured.out.strip().startswith("ge-sk-")
    assert "cannot call models" in captured.err


async def test_api_key_issue_for_unknown_user_fails(
    isolated_engine, monkeypatch, capsys
):
    _use_oidc_backend(monkeypatch)
    _wire_real_db(monkeypatch, isolated_engine)

    args = api_cli.build_parser().parse_args(["users", "api-key", "issue", "ghost"])
    rc = await api_cli._run_users_api_key_issue(args)

    assert rc == 2
    assert "no user" in capsys.readouterr().err


async def test_api_key_issue_for_inactive_user_is_refused(
    isolated_engine, monkeypatch, capsys
):
    _use_oidc_backend(monkeypatch)
    sessions = _wire_real_db(monkeypatch, isolated_engine)
    async with sessions() as session, session.begin():
        session.add(User(user_id="bob", role=Role.CONTRIBUTOR, is_active=False))

    args = api_cli.build_parser().parse_args(["users", "api-key", "issue", "bob"])
    rc = await api_cli._run_users_api_key_issue(args)

    assert rc == 2
    assert "inactive" in capsys.readouterr().err
    async with sessions() as session:
        count = await session.scalar(sa.select(sa.func.count()).select_from(ApiKey))
        assert count == 0


async def test_api_key_revoke_disables_the_key(isolated_engine, monkeypatch, capsys):
    _use_oidc_backend(monkeypatch)
    sessions = _wire_real_db(monkeypatch, isolated_engine)
    await _seed_user(sessions, "alice")
    issue_args = api_cli.build_parser().parse_args(
        ["users", "api-key", "issue", "alice"]
    )
    await api_cli._run_users_api_key_issue(issue_args)
    printed = capsys.readouterr().out.strip()
    prefix = printed[len("ge-sk-") :].split(".", 1)[0]

    revoke_args = api_cli.build_parser().parse_args(
        ["users", "api-key", "revoke", prefix]
    )
    rc = await api_cli._run_users_api_key_revoke(revoke_args)

    assert rc == 0
    assert f"revoked {prefix}" in capsys.readouterr().out
    async with sessions() as session:
        row = await session.get(ApiKey, prefix)
        assert row.revoked_at is not None


async def test_api_key_revoke_unknown_prefix_is_idempotent(
    isolated_engine, monkeypatch, capsys
):
    """402 runbook: revoke is safe to repeat -- an unknown prefix is not an error."""
    _wire_real_db(monkeypatch, isolated_engine)

    args = api_cli.build_parser().parse_args(
        ["users", "api-key", "revoke", "nonexistent"]
    )
    rc = await api_cli._run_users_api_key_revoke(args)

    assert rc == 0
    out, err = capsys.readouterr()
    assert "already revoked or unknown" in out
    assert err == ""


async def test_api_key_revoke_already_revoked_is_idempotent(
    isolated_engine, monkeypatch, capsys
):
    _use_oidc_backend(monkeypatch)
    sessions = _wire_real_db(monkeypatch, isolated_engine)
    await _seed_user(sessions, "alice")
    issue_args = api_cli.build_parser().parse_args(
        ["users", "api-key", "issue", "alice"]
    )
    await api_cli._run_users_api_key_issue(issue_args)
    printed = capsys.readouterr().out.strip()
    prefix = printed[len("ge-sk-") :].split(".", 1)[0]
    revoke_args = api_cli.build_parser().parse_args(
        ["users", "api-key", "revoke", prefix]
    )
    await api_cli._run_users_api_key_revoke(revoke_args)
    capsys.readouterr()

    rc = await api_cli._run_users_api_key_revoke(revoke_args)

    assert rc == 0
    assert "already revoked or unknown" in capsys.readouterr().out


async def test_set_role_refuses_a_tombstoned_identity_and_writes_nothing(
    isolated_engine, monkeypatch, capsys
):
    sessions = _wire_real_db(monkeypatch, isolated_engine)
    user_id = await _seed_tombstoned_user(sessions)

    args = api_cli.build_parser().parse_args(["users", "set-role", user_id, "admin"])
    rc = await api_cli._run_users_set_role(args)

    assert rc == 2
    assert "deleted identity" in capsys.readouterr().err
    async with sessions() as session:
        user = await session.get(User, user_id)
        assert user.role is Role.CONTRIBUTOR


async def test_api_key_issue_refuses_a_tombstoned_identity_and_writes_nothing(
    isolated_engine, monkeypatch, capsys
):
    _use_oidc_backend(monkeypatch)
    sessions = _wire_real_db(monkeypatch, isolated_engine)
    user_id = await _seed_tombstoned_user(sessions)

    args = api_cli.build_parser().parse_args(["users", "api-key", "issue", user_id])
    rc = await api_cli._run_users_api_key_issue(args)

    assert rc == 2
    assert "deleted identity" in capsys.readouterr().err
    async with sessions() as session:
        count = await session.scalar(sa.select(sa.func.count()).select_from(ApiKey))
        assert count == 0


async def test_api_key_issue_requires_the_oidc_backend(
    isolated_engine, monkeypatch, capsys
):
    """A dev_header-issued key would never authenticate (build_identity_provider
    only wraps OIDC in ApiKeyIdentity), so issuance must refuse it up front."""
    sessions = _wire_real_db(monkeypatch, isolated_engine)
    await _seed_user(sessions, "alice")
    args = api_cli.build_parser().parse_args(["users", "api-key", "issue", "alice"])

    monkeypatch.setenv("GE_IDENTITY__BACKEND", "dev_header")
    rc = await api_cli._run_users_api_key_issue(args)
    assert rc == 2
    assert "GE_IDENTITY__BACKEND=oidc" in capsys.readouterr().err
    async with sessions() as session:
        assert await session.scalar(sa.select(sa.func.count()).select_from(ApiKey)) == 0

    from ge_core.config import get_settings

    get_settings.cache_clear()
    monkeypatch.setenv("GE_IDENTITY__BACKEND", "oidc")
    rc = await api_cli._run_users_api_key_issue(args)
    assert rc == 0
    assert get_settings().identity.backend is IdentityBackend.OIDC


async def test_set_role_to_contributor_creates_a_missing_contributor_row(
    isolated_engine, monkeypatch, capsys
):
    sessions = _wire_real_db(monkeypatch, isolated_engine)
    await _seed_user(sessions, "lab-account", Role.LAB)

    args = api_cli.build_parser().parse_args(
        ["users", "set-role", "lab-account", "contributor"]
    )
    rc = await api_cli._run_users_set_role(args)

    assert rc == 0
    async with sessions() as session:
        contributor = await session.get(Contributor, "lab-account")
        assert contributor is not None
        assert contributor.handle == "lab-account"


async def test_set_role_to_contributor_leaves_an_existing_row_unchanged(
    isolated_engine, monkeypatch, capsys
):
    sessions = _wire_real_db(monkeypatch, isolated_engine)
    await _seed_user(sessions, "alice", Role.LAB)
    async with sessions() as session, session.begin():
        session.add(
            Contributor(user_id="alice", handle="custom-handle", accepted_task_count=3)
        )

    args = api_cli.build_parser().parse_args(
        ["users", "set-role", "alice", "contributor"]
    )
    rc = await api_cli._run_users_set_role(args)

    assert rc == 0
    async with sessions() as session:
        contributor = await session.get(Contributor, "alice")
        assert contributor.handle == "custom-handle"
        assert contributor.accepted_task_count == 3


async def test_set_role_to_dev_promotes_and_provisions_a_contributor_row(
    isolated_engine, monkeypatch, capsys
):
    sessions = _wire_real_db(monkeypatch, isolated_engine)
    await _seed_user(sessions, "friend", Role.LAB)

    args = api_cli.build_parser().parse_args(["users", "set-role", "friend", "dev"])
    rc = await api_cli._run_users_set_role(args)

    assert rc == 0
    async with sessions() as session:
        assert (await session.get(User, "friend")).role is Role.DEV
        assert await session.get(Contributor, "friend") is not None
    assert "lab -> dev" in capsys.readouterr().out


@pytest.mark.parametrize("bad_value", ["0", "-1", "999999"])
def test_expires_in_days_rejects_out_of_range_values(bad_value: str, capsys) -> None:
    with pytest.raises(SystemExit) as excinfo:
        api_cli.build_parser().parse_args(
            ["users", "api-key", "issue", "alice", "--expires-in-days", bad_value]
        )

    assert excinfo.value.code == 2
    assert "between 1 and 3650" in capsys.readouterr().err


def test_expires_in_days_rejects_non_integer(capsys) -> None:
    with pytest.raises(SystemExit) as excinfo:
        api_cli.build_parser().parse_args(
            ["users", "api-key", "issue", "alice", "--expires-in-days", "soon"]
        )

    assert excinfo.value.code == 2
    assert "not an integer" in capsys.readouterr().err


async def test_concurrent_promotions_to_contributor_all_succeed(
    isolated_engine, monkeypatch, capsys
) -> None:
    """Macroscope/Greptile (PR 276): two overlapping set-role calls must not race
    on the contributor row; ON CONFLICT DO NOTHING keeps both exits at 0."""
    sessions = _wire_real_db(monkeypatch, isolated_engine)
    await _seed_user(sessions, "labby", Role.LAB)
    args = api_cli.build_parser().parse_args(
        ["users", "set-role", "labby", "contributor"]
    )
    results = await asyncio.gather(
        *(api_cli._run_users_set_role(args) for _ in range(4))
    )
    assert results == [0, 0, 0, 0]
    async with sessions() as session:
        rows = await session.scalar(
            sa.select(sa.func.count())
            .select_from(Contributor)
            .where(Contributor.user_id == "labby")
        )
        assert rows == 1


async def test_set_role_completes_on_a_single_connection_pool(
    isolated_engine, monkeypatch, capsys
) -> None:
    """Codex (PR 276): set-role checked the tombstone through a second session
    while the outer session_scope() session was open; a pool of one starves."""
    single = create_async_engine(
        isolated_engine.url, pool_size=1, max_overflow=0, pool_timeout=3
    )
    try:
        sessions = async_sessionmaker(single, expire_on_commit=False)
        await _seed_user(sessions, "alice", Role.CONTRIBUTOR)

        @asynccontextmanager
        async def scope(settings=None):
            async with sessions() as session:
                try:
                    yield session
                    await session.commit()
                except Exception:
                    await session.rollback()
                    raise

        monkeypatch.setattr(api_cli, "get_sessionmaker", lambda *a, **k: sessions)
        monkeypatch.setattr(api_cli, "session_scope", scope)
        args = api_cli.build_parser().parse_args(
            ["users", "set-role", "alice", "admin"]
        )

        rc = await asyncio.wait_for(api_cli._run_users_set_role(args), timeout=8)

        assert rc == 0
        assert "contributor -> admin" in capsys.readouterr().out
    finally:
        await single.dispose()


async def test_set_role_waits_for_an_inflight_deletion_and_then_refuses(
    isolated_engine, monkeypatch, capsys
) -> None:
    """Macroscope (PR 276): set-role read the tombstone unlocked, so a reconcile()
    landing between the check and the commit persisted a role on a deleted user."""
    sessions = _wire_real_db(monkeypatch, isolated_engine)
    principal = await DatabasePrincipalRepository(sessions).resolve(
        PROVIDER, "user_racing"
    )
    holder = sessions()
    await holder.begin()
    await holder.execute(
        sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
        {"k": f"{PROVIDER}\nuser_racing"},
    )
    args = api_cli.build_parser().parse_args(
        ["users", "set-role", principal.user_id, "admin"]
    )
    set_role = asyncio.create_task(api_cli._run_users_set_role(args))
    await asyncio.sleep(0.3)
    assert not set_role.done(), "set-role must wait behind reconcile()'s lock"

    await holder.execute(
        sa.insert(IdentityDeletion).values(
            provider=PROVIDER,
            subject="user_racing",
            event_id="event_race",
            deleted_at=datetime.now(UTC),
        )
    )
    await holder.commit()
    await holder.close()

    assert await asyncio.wait_for(set_role, timeout=5) == 2
    assert "deleted identity" in capsys.readouterr().err
    async with sessions() as session:
        role = await session.scalar(
            sa.select(User.role).where(User.user_id == principal.user_id)
        )
    assert role is not Role.ADMIN


async def test_set_role_to_contributor_allocates_a_free_handle_on_collision(
    isolated_engine, monkeypatch, capsys
) -> None:
    """Codex (PR 276): `handle` is unique and independent of `user_id`, so a
    colliding user_id-as-handle must allocate a distinct one, not raise."""
    sessions = _wire_real_db(monkeypatch, isolated_engine)
    await _seed_user(sessions, "someone-else", Role.CONTRIBUTOR)
    async with sessions() as session, session.begin():
        session.add(Contributor(user_id="someone-else", handle="labby"))
    await _seed_user(sessions, "labby", Role.LAB)

    args = api_cli.build_parser().parse_args(
        ["users", "set-role", "labby", "contributor"]
    )
    rc = await api_cli._run_users_set_role(args)

    assert rc == 0
    async with sessions() as session:
        contributor = await session.get(Contributor, "labby")
        assert contributor is not None
        assert contributor.handle != "labby"
        assert contributor.handle.startswith("labby-")


async def test_issue_blocks_on_an_inflight_deletion_lock_then_resolves(
    isolated_engine,
) -> None:
    """Codex (PR 276): issue() takes the same advisory lock order as reconcile(),
    so an in-flight deletion's exclusive hold makes issue() wait, not race past it."""
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    principal = await DatabasePrincipalRepository(sessions).resolve(
        PROVIDER, "user_lockheld"
    )
    holder = sessions()
    await holder.begin()
    await holder.execute(
        sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
        {"k": f"{PROVIDER}\nuser_lockheld"},
    )

    repo = ApiKeyRepository(sessions, DatabasePrincipalRepository(sessions))
    issue_task = asyncio.create_task(repo.issue(principal.user_id))
    await asyncio.sleep(0.3)
    assert not issue_task.done(), "issue() must block behind the held exclusive lock"

    await holder.rollback()
    await holder.close()
    key = await asyncio.wait_for(issue_task, timeout=5)

    assert key.startswith("ge-sk-")
    principal_after = await repo.authenticate(key)
    assert principal_after is not None


async def test_issue_refuses_a_tombstoned_owner_inside_the_insert_transaction(
    isolated_engine,
) -> None:
    """Macroscope (PR 276): the repository itself re-checks the owner under a
    share lock, so the CLI's earlier check cannot be raced by a reconcile."""
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    user_id = await _seed_tombstoned_user(sessions)
    repo = ApiKeyRepository(sessions, DatabasePrincipalRepository(sessions))
    with pytest.raises(ApiKeyRefused):
        await repo.issue(user_id)
    async with sessions() as session:
        assert (
            await session.scalar(
                sa.select(sa.func.count())
                .select_from(ApiKey)
                .where(ApiKey.user_id == user_id)
            )
            == 0
        )
