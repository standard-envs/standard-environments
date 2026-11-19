"""The listing consumer's start pass: it queues each group with a live sign-in that the
baked CLI's release has not listed, and fails while a baked CLI reports no version."""

from __future__ import annotations

from pathlib import Path

import pytest
import sqlalchemy as sa
import test_cli_model_listing as listing_doubles
from test_cli_model_listing import FakeCli, _agy, _agy_token, _codex_auth, _seed

from ge_api.db.tables import UserCliModels
from ge_api.services.credentials import revoke_credential
from ge_core import cli_listing
from ge_core.models.credential import CredentialProvider
from ge_worker.cli_model_listing import request_stale_listings

sessions = listing_doubles.sessions
store = listing_doubles.store


async def test_the_start_pass_queues_each_group_the_baked_cli_has_not_listed(
    isolated_engine, sessions, store, tmp_path
) -> None:
    """2026-11-17: after a deploy, each group with a live sign-in and no entry, good or
    failed, at this host's CLI version is queued once unless a request waits."""
    from ge_api.testing import seed_cli_listing

    ids = {
        user_id: await _agy(
            sessions, store, secret=_agy_token(user_id), user_id=user_id, request=False
        )
        for user_id in ("fresh", "older", "current", "failed", "gone")
    }
    for user_id, word in (("fresh", "A9x_Kd3"), ("dropped", "B8y_Le4")):
        await _seed(
            sessions,
            store,
            harness="claude-code",
            version="*",
            provider=CredentialProvider.ANTHROPIC,
            secret="sk-ant-oat01-" + word * 8,
            user_id=user_id,
            request=False,
        )
    async with sessions() as session, session.begin():
        for user_id, version in (("older", "1.1.28"), ("current", "1.2.14")):
            await seed_cli_listing(
                session,
                ids[user_id],
                harness="antigravity-cli",
                version=version,
                slugs=["gemini-3.8-flash"],
            )
        # A failed group is listed again only on Refresh models, a sign-in added or
        # replaced, or a new CLI.
        await seed_cli_listing(
            session,
            ids["failed"],
            harness="antigravity-cli",
            version="1.2.14",
            slugs=[],
            reason="invalid_response",
        )
        await revoke_credential(
            session, store, credential_id=ids["gone"], user_id="gone"
        )
        # As the group migration leaves a row: its pending requests dropped.
        await session.execute(
            sa.update(UserCliModels)
            .where(UserCliModels.user_id == "dropped")
            .values(requested=[])
        )
    cli = FakeCli(tmp_path, "exit 99", "1.2.14")

    queued = await request_stale_listings(
        sessions, home_root=tmp_path / "homes", binary_for=cli
    )
    again = await request_stale_listings(
        sessions, home_root=tmp_path / "homes", binary_for=cli
    )

    async with sessions() as session:
        rows = list(await session.scalars(sa.select(UserCliModels)))
    waiting = {
        (row.user_id, row.harness): [(r["kind"], r["version"]) for r in row.requested]
        for row in rows
    }
    assert (queued, again) == (3, 0)
    assert waiting == {
        ("fresh", "antigravity-cli"): [("oauth_subscription", "1.2.14")],
        ("older", "antigravity-cli"): [("oauth_subscription", "1.2.14")],
        ("current", "antigravity-cli"): [],
        ("failed", "antigravity-cli"): [],
        # Registration's request still waits, so the pass adds none.
        ("fresh", "claude-code"): [("oauth_subscription", "*")],
        ("dropped", "claude-code"): [("oauth_subscription", "*")],
    }
    assert list((tmp_path / "homes").iterdir()) == []


async def test_a_cli_whose_version_probe_fails_fails_the_start_pass_after_the_rest(
    isolated_engine, sessions, store, tmp_path
) -> None:
    """Review (2026-11-18): an installed CLI whose `--version` probe fails makes the
    start pass fail once the other CLIs' groups are queued; the consumer retries it."""
    await _agy(sessions, store, request=False)
    await _seed(
        sessions,
        store,
        harness="codex",
        version="0.159.3",
        provider=CredentialProvider.OPENAI,
        secret=_codex_auth(),
        request=False,
    )
    agy = FakeCli(tmp_path, "exit 99", "1.2.14")

    def install(row) -> Path | None:
        """agy as baked, a codex whose probe cannot start, and no other CLI."""
        baked = {"antigravity-cli": agy.path, "codex": tmp_path / "no-codex"}
        return baked.get(row.harness)

    with pytest.raises(RuntimeError, match="codex"):
        await request_stale_listings(
            sessions, home_root=tmp_path / "homes", binary_for=install
        )

    async with sessions() as session:
        rows = list(await session.scalars(sa.select(UserCliModels)))
    assert {
        row.harness: [(r["kind"], r["version"]) for r in row.requested] for row in rows
    } == {"antigravity-cli": [("oauth_subscription", "1.2.14")]}
    assert list((tmp_path / "homes").iterdir()) == []


async def test_an_absent_versioned_cli_is_skipped_while_available_clis_queue(
    isolated_engine, sessions, store, tmp_path
) -> None:
    """PR 2208 follow-up (4624897481): `binary_for(...) is None` skips an absent
    versioned CLI so the start pass succeeds and queues only available CLIs."""
    await _agy(sessions, store, request=False)
    await _seed(
        sessions,
        store,
        harness="codex",
        version="0.159.3",
        provider=CredentialProvider.OPENAI,
        secret=_codex_auth(),
        request=False,
    )
    agy = FakeCli(tmp_path, "exit 99", "1.2.14")

    def install(row) -> Path | None:
        """Return agy's fake binary and None for codex."""
        return agy.path if row.harness == "antigravity-cli" else None

    queued = await request_stale_listings(
        sessions, home_root=tmp_path / "homes", binary_for=install
    )

    async with sessions() as session:
        rows = list(await session.scalars(sa.select(UserCliModels)))
    assert queued == 1
    assert {
        row.harness: [(r["kind"], r["version"]) for r in row.requested] for row in rows
    } == {"antigravity-cli": [("oauth_subscription", "1.2.14")]}


async def test_a_cli_whose_version_probe_times_out_fails_the_start_pass_after_the_rest(
    isolated_engine, sessions, store, tmp_path, monkeypatch
) -> None:
    """PR 2208 follow-up (4623841817): a `--version` timeout still queues other CLIs
    before raising `RuntimeError` for retry."""
    await _agy(sessions, store, request=False)
    await _seed(
        sessions,
        store,
        harness="codex",
        version="0.159.3",
        provider=CredentialProvider.OPENAI,
        secret=_codex_auth(),
        request=False,
    )
    agy = FakeCli(tmp_path, "exit 99", "1.2.14")
    codex = tmp_path / "bin" / "slow-codex"
    real_run = cli_listing._run

    async def probe_timeout(argv, **kwargs):
        """Time out only codex's version probe while running other CLIs normally."""
        if Path(argv[0]) == codex:
            raise TimeoutError
        return await real_run(argv, **kwargs)

    monkeypatch.setattr(cli_listing, "_run", probe_timeout)

    def install(row) -> Path | None:
        """agy as baked, a codex whose probe times out, and no other CLI."""
        return {"antigravity-cli": agy.path, "codex": codex}.get(row.harness)

    with pytest.raises(RuntimeError, match="codex"):
        await request_stale_listings(
            sessions, home_root=tmp_path / "homes", binary_for=install
        )

    async with sessions() as session:
        rows = list(await session.scalars(sa.select(UserCliModels)))
    assert {
        row.harness: [(r["kind"], r["version"]) for r in row.requested] for row in rows
    } == {"antigravity-cli": [("oauth_subscription", "1.2.14")]}
