"""The operator CLI's user surface: promote a role, issue and revoke API keys.

Ticket 402's own story: a friend signs in through WorkOS (provisioned
automatically as a contributor), and the operator runs these commands to make
them an admin and, optionally, hand them a CLI key.
"""

from __future__ import annotations

from contextlib import asynccontextmanager

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

import ge_api.cli as api_cli
from ge_api.db.tables.identity import ApiKey, User
from ge_core.ports.identity import Role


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


async def test_api_key_issue_for_unknown_user_fails(
    isolated_engine, monkeypatch, capsys
):
    _wire_real_db(monkeypatch, isolated_engine)

    args = api_cli.build_parser().parse_args(["users", "api-key", "issue", "ghost"])
    rc = await api_cli._run_users_api_key_issue(args)

    assert rc == 2
    assert "no user" in capsys.readouterr().err


async def test_api_key_revoke_disables_the_key(isolated_engine, monkeypatch, capsys):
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


async def test_api_key_revoke_unknown_prefix_fails(
    isolated_engine, monkeypatch, capsys
):
    _wire_real_db(monkeypatch, isolated_engine)

    args = api_cli.build_parser().parse_args(
        ["users", "api-key", "revoke", "nonexistent"]
    )
    rc = await api_cli._run_users_api_key_revoke(args)

    assert rc == 2
    assert "no active key" in capsys.readouterr().err
