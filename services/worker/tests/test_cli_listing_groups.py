"""Group listings: the sweep tries a group's sign-ins in turn until one lists, keeps a
refusal only for the login it refused, and logs each failed try."""

from __future__ import annotations

import logging
import shlex
from datetime import datetime
from pathlib import Path
from uuid import UUID

import httpx
import pytest
import test_cli_model_listing as listing_doubles
from test_cli_model_listing import (
    AGY_TOKEN,
    FIXTURES,
    SALT,
    FakeCli,
    _agy,
    _agy_listing,
    _agy_token,
    _catalog,
    _codex_auth,
    _codex_expiring,
    _deps,
    _failing_agy,
    _failure_lines,
    _revoke_after_listing,
    _seed,
)

from ge_api.db.tables import UserCredential
from ge_api.services.credentials import revoke_credential
from ge_api.services.model_catalogs import user_listed_catalog
from ge_api.services.user_cli_models import (
    read_listing,
    request_listing,
    request_sign_in_listings,
    request_unlisted_groups,
)
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.models.model_providers import MODEL_PROVIDERS
from ge_core.ports.model_gateway import CatalogFreshness, CatalogUnavailableReason
from ge_worker.cli_model_listing import (
    ListingDeps,
    ListingProviderUnavailable,
    run_listing_sweep,
)

http = listing_doubles.http
sessions = listing_doubles.sessions
store = listing_doubles.store


async def test_a_sign_in_registered_as_its_empty_group_drops_keeps_its_request(
    isolated_engine, sessions, store, tmp_path, http, monkeypatch
) -> None:
    """Review (2026-11-18): a sign-in registered after the sweep found its group with
    none live keeps its queued listing, as the drop reads live sign-ins under lock."""
    from ge_worker import cli_model_listing

    gone = await _agy(sessions, store, request=False)
    async with sessions() as session, session.begin():
        await revoke_credential(session, credential_id=gone, user_id="lister")
        # A refresh that enqueued just before the revoke committed.
        await request_listing(
            session,
            user_id="lister",
            harness="antigravity-cli",
            kind=CredentialKind.OAUTH_SUBSCRIPTION,
            version="1.2.14",
            asked=gone,
        )
    drop = cli_model_listing.drop_listing_group
    joined: list[UUID] = []

    async def drop_after_a_registration(session, **group) -> None:
        """Register a sign-in of the group, then run the real `drop_listing_group`."""
        joined.append(
            await _agy(sessions, store, secret=_agy_token("new"), label="new")
        )
        await drop(session, **group)

    monkeypatch.setattr(
        cli_model_listing, "drop_listing_group", drop_after_a_registration
    )
    cli = FakeCli(tmp_path, _agy_listing(), "1.2.14")

    await run_listing_sweep(_deps(isolated_engine, store, tmp_path, cli, http), limit=2)

    assert cli.calls == []
    async with sessions() as session:
        row = await read_listing(session, user_id="lister", harness="antigravity-cli")
    waiting = [r["asked"] for r in row.requested if r["claimed_until"] is None]
    assert waiting == [[str(joined[0])]]


async def test_a_sign_in_revoked_while_its_listing_fails_gets_no_entry(
    isolated_engine, sessions, store, tmp_path, http, monkeypatch
) -> None:
    """Review (2026-11-18): the sweep stores nothing for a failed listing once its
    group's last sign-in was revoked while it ran, as main did for a revoked sign-in."""
    credential_id = await _agy(sessions, store)
    cli = FakeCli(tmp_path, "echo 'agy: failed' >&2\nexit 1", "1.2.14")
    listed = _revoke_after_listing(monkeypatch, sessions, store, credential_id)

    await run_listing_sweep(_deps(isolated_engine, store, tmp_path, cli, http), limit=2)

    assert [result.reason is None for result in listed] == [False], "the listing failed"
    async with sessions() as session:
        row = await read_listing(session, user_id="lister", harness="antigravity-cli")
    assert row.versions == {}


async def test_a_group_listing_moves_past_a_failed_sign_in_and_serves_the_group(
    isolated_engine, sessions, store, tmp_path, http
) -> None:
    """2026-11-17 (Dave): one list per user, CLI and kind, from one listing; a sign-in
    that cannot list hands it to the next and keeps reading its own failure."""
    first = await _seed(
        sessions,
        store,
        harness="codex",
        version="0.169.1",
        provider=CredentialProvider.OPENAI,
        secret=_codex_auth("rt-first"),
    )
    second = await _seed(
        sessions,
        store,
        harness="codex",
        version="0.169.1",
        provider=CredentialProvider.OPENAI,
        secret=_codex_auth("rt-second"),
        request=False,
        label="second codex sign-in",
    )
    bundled = FIXTURES / "codex-0.159.3-debug-models-bundled.json"
    account = FIXTURES / "codex-0.159.3-debug-models-account.json"
    # The first sign-in's account list fails, so codex prints its built-in list.
    cli = FakeCli(
        tmp_path,
        'if grep -q rt-first "$HOME/.codex/auth.json"; then\n'
        f"  cat {shlex.quote(str(bundled))}; exit 0\n"
        "fi\n"
        'echo {} > "$HOME/.codex/models_cache.json"\n'
        f"cat {shlex.quote(str(account))}",
        "codex-cli 0.169.1",
    )

    await run_listing_sweep(_deps(isolated_engine, store, tmp_path, cli, http), limit=2)

    async with sessions() as session, session.begin():
        await _catalog(session, "codex", "0.169.1")
        reads = {
            credential_id: await user_listed_catalog(
                session,
                MODEL_PROVIDERS["codex"],
                await session.get(UserCredential, credential_id),
                version=None,
            )
            for credential_id in (first, second)
        }
        row = await read_listing(session, user_id="lister", harness="codex")
    assert reads[second].freshness is CatalogFreshness.FRESH and reads[second].models
    assert reads[first].reason is CatalogUnavailableReason.CREDENTIAL_UNUSABLE
    assert row.requested == []
    [group] = row.versions["0.169.1"].values()
    assert group["listed_with"] == str(second)


def _logging_agy(tmp_path: Path, runs: Path) -> FakeCli:
    """agy that writes the word of each sign-in it runs with to `runs`, and refuses
    the `dead` sign-in as signed out."""
    token = '"$HOME/.gemini/antigravity-cli/antigravity-oauth-token"'
    stderr = shlex.quote(str(FIXTURES / "agy-1.2.14-models-signed-out.stderr"))
    log = shlex.quote(str(runs))
    return FakeCli(
        tmp_path,
        "for word in good dead other; do\n"
        f'  grep -q "$word-a-real" {token} && echo "$word" >> {log}\n'
        "done\n"
        f"grep -q dead-a-real {token} && {{ cat {stderr} >&2; exit 1; }}\n"
        f"{_agy_listing()}",
        "1.2.14",
    )


async def _refresh(deps: ListingDeps, credential_id: UUID) -> None:
    """Refresh one card as Settings and the launcher do, then run one sweep."""
    async with deps.sessions() as session, session.begin():
        await request_sign_in_listings(
            session,
            user_id="lister",
            credential_id=credential_id,
            provider=CredentialProvider.ANTIGRAVITY,
            kind=CredentialKind.OAUTH_SUBSCRIPTION,
        )
    await run_listing_sweep(deps, limit=2)


async def test_a_refresh_on_a_refused_card_checks_it_first_and_keeps_the_list(
    isolated_engine, sessions, store, tmp_path, http
) -> None:
    """2026-11-17 (orchestrator): a refresh tries its own card's sign-in first, so a
    refused one is checked again each time while the group keeps its good list."""
    async with sessions() as session, session.begin():
        await _catalog(session, "antigravity-cli", "1.2.14")
    good = await _agy(sessions, store, secret=_agy_token("good"), label="good")
    dead = await _agy(sessions, store, secret=_agy_token("dead"), label="dead")
    runs = tmp_path / "runs"
    deps = _deps(isolated_engine, store, tmp_path, _logging_agy(tmp_path, runs), http)
    await run_listing_sweep(deps, limit=2)

    await _refresh(deps, dead)
    await _refresh(deps, dead)

    assert runs.read_text().split() == ["good", "dead", "good", "dead", "good"]
    async with sessions() as session:
        row = await read_listing(session, user_id="lister", harness="antigravity-cli")
        reads = {
            credential_id: await user_listed_catalog(
                session,
                MODEL_PROVIDERS["agy"],
                await session.get(UserCredential, credential_id),
                version=None,
            )
            for credential_id in (good, dead)
        }
    entry = row.versions["1.2.14"]["oauth_subscription"]
    assert (entry["listed_with"], entry["unusable"]) == (str(good), [str(dead)])
    assert reads[good].freshness is CatalogFreshness.FRESH and reads[good].models
    assert reads[dead].reason is CatalogUnavailableReason.CREDENTIAL_UNUSABLE


async def test_a_refresh_on_a_card_that_lists_runs_no_other_sign_in(
    isolated_engine, sessions, store, tmp_path, http
) -> None:
    """2026-11-17 (orchestrator): a refresh whose own sign-in lists stops there, even
    when another sign-in listed the group before it."""
    async with sessions() as session, session.begin():
        await _catalog(session, "antigravity-cli", "1.2.14")
    await _agy(sessions, store, secret=_agy_token("good"), label="good")
    other = await _agy(sessions, store, secret=_agy_token("other"), label="other")
    runs = tmp_path / "runs"
    deps = _deps(isolated_engine, store, tmp_path, _logging_agy(tmp_path, runs), http)
    await run_listing_sweep(deps, limit=2)

    await _refresh(deps, other)

    assert runs.read_text().split() == ["good", "other"]
    async with sessions() as session:
        row = await read_listing(session, user_id="lister", harness="antigravity-cli")
    entry = row.versions["1.2.14"]["oauth_subscription"]
    assert (entry["listed_with"], entry["unusable"]) == (str(other), [])


async def test_a_group_whose_tries_all_fail_stores_the_failure_that_is_no_refusal(
    isolated_engine, sessions, store, tmp_path, http
) -> None:
    """Review (2026-11-18): with every try failed and the refused sign-in tried last,
    the sweep stores the asked sign-in's failure, so that sign-in reads no refusal."""
    async with sessions() as session, session.begin():
        await _catalog(session, "antigravity-cli", "1.2.14")
    other = await _agy(sessions, store, secret=_agy_token("other"), label="other")
    dead = await _agy(sessions, store, secret=_agy_token("dead"), label="dead")
    cli = _failing_agy(tmp_path, listing="exit 1")

    await run_listing_sweep(_deps(isolated_engine, store, tmp_path, cli, http), limit=2)

    async with sessions() as session:
        reads = {
            credential_id: await user_listed_catalog(
                session,
                MODEL_PROVIDERS["agy"],
                await session.get(UserCredential, credential_id),
                version=None,
            )
            for credential_id in (other, dead)
        }
    assert reads[other].reason is CatalogUnavailableReason.INVALID_RESPONSE
    assert reads[dead].reason is CatalogUnavailableReason.CREDENTIAL_UNUSABLE


async def test_each_try_after_the_first_renews_the_groups_lease(
    isolated_engine, sessions, store, tmp_path, http, monkeypatch
) -> None:
    """Review (2026-11-18): the sweep renews the request's lease before each try after
    the first, so no other sweep leases the group while it runs."""
    from ge_worker import cli_model_listing

    await _agy(sessions, store, secret=_agy_token("other"), label="other")
    await _agy(sessions, store, secret=_agy_token("good"), label="good")
    leases: list[datetime] = []
    tried = cli_model_listing._attempt

    async def watched(deps, claim, *args):
        """Note the group's lease as a try starts, then try."""
        async with sessions() as session:
            row = await read_listing(
                session, user_id="lister", harness="antigravity-cli"
            )
        leases.extend(datetime.fromisoformat(r["claimed_until"]) for r in row.requested)
        return await tried(deps, claim, *args)

    monkeypatch.setattr(cli_model_listing, "_attempt", watched)
    cli = _failing_agy(tmp_path, listing=_agy_listing())

    await run_listing_sweep(_deps(isolated_engine, store, tmp_path, cli, http), limit=2)

    assert len(leases) == 2
    assert leases[1] > leases[0]


async def test_a_refresh_that_finds_no_secret_logs_the_missing_sign_in(
    isolated_engine, sessions, store, tmp_path, http, caplog
) -> None:
    """Review (2026-11-17): a due token whose secret the vault no longer holds was
    logged `refresh_refused` though nothing refused it; it is `signin_missing`."""
    caplog.set_level(logging.WARNING, logger="ge_worker.cli_model_listing")
    credential_id = await _seed(
        sessions,
        store,
        harness="codex",
        version="0.159.3",
        provider=CredentialProvider.OPENAI,
        secret=_codex_expiring(),
    )
    async with sessions() as session:
        await store.delete(
            (await session.get(UserCredential, credential_id)).secret_ref
        )
    ran = tmp_path / "cli-ran"
    cli = FakeCli(tmp_path, f"touch {shlex.quote(str(ran))}", "codex-cli 0.159.3")

    await run_listing_sweep(_deps(isolated_engine, store, tmp_path, cli, http), limit=2)

    assert not ran.exists()
    async with sessions() as session:
        row = await read_listing(session, user_id="lister", harness="codex")
    entry = row.versions["0.159.3"]["oauth_subscription"]
    assert (entry["reason"], entry["cause"]) == (
        "credential_unusable",
        "signin_missing",
    )
    [line] = _failure_lines(caplog, credential_id)
    assert "reason=credential_unusable cause=signin_missing exit=None" in line


async def test_a_request_for_a_cli_with_no_listing_row_is_recorded_unrun(
    isolated_engine, sessions, store, tmp_path, http, caplog
) -> None:
    """A CLI with no listing row never runs, and its group records why."""
    caplog.set_level(logging.WARNING, logger="ge_worker.cli_model_listing")
    await _seed(
        sessions,
        store,
        harness="goose",
        version="1.0.0",
        provider=CredentialProvider.ANTIGRAVITY,
        secret=AGY_TOKEN,
    )
    cli = FakeCli(tmp_path, "exit 99", "never")

    await run_listing_sweep(_deps(isolated_engine, store, tmp_path, cli, http), limit=2)

    assert cli.calls == []
    async with sessions() as session:
        row = await read_listing(session, user_id="lister", harness="goose")
    entry = row.versions["1.0.0"]["oauth_subscription"]
    assert (entry["reason"], entry["cause"]) == ("listing_unsupported", None)
    [line] = [r.getMessage() for r in caplog.records if "harness=goose" in r.message]
    # No sign-in ran, so the line names none.
    assert (
        "harness=goose version=1.0.0 credential=None "
        "reason=listing_unsupported cause=None exit=None"
    ) in line


async def test_a_group_whose_user_has_no_sign_in_of_its_provider_is_dropped_unrun(
    isolated_engine, sessions, store, tmp_path, http
) -> None:
    """An agy sign-in never lists codex: a codex group asked through one, with no
    OpenAI sign-in to try, is dropped before any CLI is looked up."""
    await _seed(
        sessions,
        store,
        harness="codex",
        version="1.0.0",
        provider=CredentialProvider.ANTIGRAVITY,
        secret=AGY_TOKEN,
    )
    cli = FakeCli(tmp_path, "exit 99", "never")

    listed = await run_listing_sweep(
        _deps(isolated_engine, store, tmp_path, cli, http), limit=2
    )

    assert listed == 0 and cli.calls == []
    async with sessions() as session:
        row = await read_listing(session, user_id="lister", harness="codex")
    assert row.requested == [] and row.versions == {}


async def test_the_two_silent_unusable_verdicts_each_log_the_check_that_made_them(
    isolated_engine, sessions, store, tmp_path, http, caplog
) -> None:
    """2026-11-17: a live codex sign-in stored `credential_unusable` with no log line,
    so a cache-less run and a missing secret could not be told apart."""
    caplog.set_level(logging.WARNING, logger="ge_worker.cli_model_listing")
    codex = await _seed(
        sessions,
        store,
        harness="codex",
        version="0.169.1",
        provider=CredentialProvider.OPENAI,
        secret=_codex_auth(),
        user_id="codex-user",
    )
    agy = await _agy(sessions, store, user_id="agy-user")
    async with sessions() as session:
        gone = (await session.get(UserCredential, agy)).secret_ref
        refs = {gone, (await session.get(UserCredential, codex)).secret_ref}
    await store.delete(gone)
    # codex prints its built-in list when it cannot fetch the account's list.
    bundled = FIXTURES / "codex-0.159.3-debug-models-bundled.json"
    cli = FakeCli(tmp_path, f"cat {shlex.quote(str(bundled))}", "codex-cli 0.169.1")

    await run_listing_sweep(_deps(isolated_engine, store, tmp_path, cli, http), limit=2)

    async with sessions() as session:
        listed = await read_listing(session, user_id="codex-user", harness="codex")
        unread = await read_listing(
            session, user_id="agy-user", harness="antigravity-cli"
        )
    assert (
        listed.versions["0.169.1"]["oauth_subscription"]["cause"]
        == "account_list_failed"
    )
    assert unread.versions["1.2.14"]["oauth_subscription"]["cause"] == "signin_missing"
    [cacheless] = _failure_lines(caplog, codex)
    [vaultless] = _failure_lines(caplog, agy)
    assert "harness=codex version=0.169.1" in cacheless
    assert "reason=credential_unusable cause=account_list_failed exit=0" in cacheless
    assert "harness=antigravity-cli version=1.2.14" in vaultless
    assert "reason=credential_unusable cause=signin_missing exit=None" in vaultless
    for line in (cacheless, vaultless):
        assert "rt-seeded" not in line
        assert not any(ref in line for ref in refs)


async def test_a_sign_in_its_models_api_refuses_logs_that_check(
    isolated_engine, sessions, store, tmp_path, caplog
) -> None:
    """claude-code and grok-build list through a models API, so a 401 is a refusal."""
    caplog.set_level(logging.WARNING, logger="ge_worker.cli_model_listing")
    secret = "sk-ant-oat01-" + "A9x_Kd3" * 8
    credential_id = await _seed(
        sessions,
        store,
        harness="claude-code",
        version="*",
        provider=CredentialProvider.ANTHROPIC,
        secret=secret,
    )
    cli = FakeCli(tmp_path, "exit 99", "never")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(401))
    ) as api:
        await run_listing_sweep(
            _deps(isolated_engine, store, tmp_path, cli, api), limit=2
        )

    async with sessions() as session:
        row = await read_listing(session, user_id="lister", harness="claude-code")
    entry = row.versions["*"]["oauth_subscription"]
    assert entry["cause"] == "provider_refused"
    [line] = _failure_lines(caplog, credential_id)
    assert "harness=claude-code version=*" in line
    assert "reason=credential_unusable cause=provider_refused exit=None" in line
    assert secret not in line


async def test_a_refusal_whose_key_is_replaced_before_the_write_is_not_kept(
    isolated_engine, sessions, store, tmp_path, http, monkeypatch
) -> None:
    """Review (2026-11-18): a sign-in whose secret is replaced after its try was refused
    joins no `unusable`, so its new key reads the group's list."""
    from ge_api.services.credentials import replace_credential_secret
    from ge_worker import cli_model_listing

    async with sessions() as session, session.begin():
        await _catalog(session, "antigravity-cli", "1.2.14")
    dead = await _agy(sessions, store, secret=_agy_token("dead"), label="dead")
    good = await _agy(sessions, store, secret=_agy_token("good"), label="good")
    write = cli_model_listing._write

    async def write_after_a_replace(*args, **kwargs) -> None:
        """Replace the refused sign-in's secret, then write as the sweep does."""
        async with sessions() as session, session.begin():
            await replace_credential_secret(
                session,
                store,
                credential_id=dead,
                user_id="lister",
                secret=_agy_token("fresh"),
                salt=SALT,
            )
        await write(*args, **kwargs)

    monkeypatch.setattr(cli_model_listing, "_write", write_after_a_replace)
    cli = _failing_agy(tmp_path, listing=_agy_listing())

    await run_listing_sweep(_deps(isolated_engine, store, tmp_path, cli, http), limit=2)

    async with sessions() as session:
        row = await read_listing(session, user_id="lister", harness="antigravity-cli")
        read = await user_listed_catalog(
            session,
            MODEL_PROVIDERS["agy"],
            await session.get(UserCredential, dead),
            version=None,
        )
    entry = row.versions["1.2.14"]["oauth_subscription"]
    assert (entry["listed_with"], entry["unusable"]) == (str(good), [])
    assert read.freshness is CatalogFreshness.FRESH and read.models


def _before_the_first_write(monkeypatch, sessions, change) -> None:
    """Run `change` in its own transaction before the sweep's first write only, as a
    replace or revoke that lands between a listing and its write."""
    from ge_worker import cli_model_listing

    write = cli_model_listing._write
    pending = [change]

    async def changed_then_written(*args, **kwargs) -> None:
        """Apply the pending change once, then write as the sweep does."""
        while pending:
            async with sessions() as session, session.begin():
                await pending.pop()(session)
        await write(*args, **kwargs)

    monkeypatch.setattr(cli_model_listing, "_write", changed_then_written)


async def test_a_listing_taken_with_a_replaced_key_is_not_stored_and_frees_its_group(
    isolated_engine, sessions, store, tmp_path, http, monkeypatch
) -> None:
    """Review findings (2026-11-18): a list taken with a replaced secret is not stored,
    and the run ends its lease so the replace's own listing runs without waiting."""
    from ge_api.services.credentials import replace_credential_secret

    async with sessions() as session, session.begin():
        await _catalog(session, "antigravity-cli", "1.2.14")
    good = await _agy(sessions, store, secret=_agy_token("good"))

    async def replace(session) -> None:
        """Replace the lister's secret, as its owner does while the listing runs."""
        await replace_credential_secret(
            session,
            store,
            credential_id=good,
            user_id="lister",
            secret=_agy_token("fresh"),
            salt=SALT,
        )

    _before_the_first_write(monkeypatch, sessions, replace)
    cli = FakeCli(tmp_path, _agy_listing(), "1.2.14")
    deps = _deps(isolated_engine, store, tmp_path, cli, http)

    assert await run_listing_sweep(deps, limit=2) == 1
    async with sessions() as session:
        held = await read_listing(session, user_id="lister", harness="antigravity-cli")
    # The old secret's list is not stored, and the replace's own request still waits.
    assert held.versions == {}
    waiting = [r["kind"] for r in held.requested if r["claimed_until"] is None]
    assert waiting == ["oauth_subscription"]

    # The discarded run's retry, then the listing the replace queued.
    ran = [await run_listing_sweep(deps, limit=2) for _ in range(3)]

    async with sessions() as session:
        row = await read_listing(session, user_id="lister", harness="antigravity-cli")
    assert ran == [1, 1, 0]
    assert row.versions["1.2.14"]["oauth_subscription"]["listed_with"] == str(good)
    assert row.requested == []


@pytest.mark.parametrize(
    ("refused", "ran"),
    [(False, [1, 0, 0]), (True, [1, 1, 0])],
    ids=["no-sign-in-left", "a-refused-sign-in-left"],
)
async def test_an_ended_lease_cannot_spin_once_its_lister_is_revoked(
    isolated_engine, sessions, store, tmp_path, http, monkeypatch, refused, ran
) -> None:
    """Review condition (2026-11-18): a revoke drops a group left with no live sign-in,
    and one left with a refused sign-in records that refusal on its one retry."""
    good = await _agy(sessions, store, secret=_agy_token("good"), label="good")
    dead = None
    if refused:
        dead = await _agy(
            sessions, store, secret=_agy_token("dead"), label="dead", request=False
        )

    async def revoke(session) -> None:
        """Revoke the lister, as its owner does while the listing runs."""
        await revoke_credential(session, credential_id=good, user_id="lister")

    _before_the_first_write(monkeypatch, sessions, revoke)
    cli = _failing_agy(tmp_path, listing=_agy_listing())
    deps = _deps(isolated_engine, store, tmp_path, cli, http)

    assert [await run_listing_sweep(deps, limit=2) for _ in range(3)] == ran
    async with sessions() as session:
        row = await read_listing(session, user_id="lister", harness="antigravity-cli")
    groups = row.versions.get("1.2.14", {})
    refusals = {} if dead is None else {"oauth_subscription": [str(dead)]}
    assert {name: entry["unusable"] for name, entry in groups.items()} == refusals
    assert row.requested == []


async def test_a_host_without_the_cli_stores_nothing_for_a_sign_in_revoked_meanwhile(
    isolated_engine, sessions, store, tmp_path, http, monkeypatch
) -> None:
    """Review (2026-11-18): a host without the CLI stores no `listing_unsupported` once
    the group's only sign-in is revoked after the sweep found it, as on main."""
    only = await _agy(sessions, store)

    async def revoke(session) -> None:
        """Revoke the only sign-in, as its owner does while the sweep runs."""
        await revoke_credential(session, credential_id=only, user_id="lister")

    _before_the_first_write(monkeypatch, sessions, revoke)
    deps = _deps(isolated_engine, store, tmp_path, lambda row: None, http)

    assert await run_listing_sweep(deps, limit=2) == 0
    async with sessions() as session:
        row = await read_listing(session, user_id="lister", harness="antigravity-cli")
    assert (row.versions, row.requested) == ({}, [])


async def test_a_failure_with_no_release_of_its_own_is_stored_at_one_a_try_reported(
    isolated_engine, sessions, store, tmp_path
) -> None:
    """A refresh failure, which runs no CLI, stays at the request's release even
    when the next try reports the release the worker runs."""
    for secret, label, queue in (
        (_codex_expiring("rt-first"), "first", True),
        (_codex_auth("rt-second"), "second", False),
    ):
        await _seed(
            sessions,
            store,
            harness="codex",
            version="0.159.3",
            provider=CredentialProvider.OPENAI,
            secret=secret,
            label=label,
            request=queue,
        )
    cli = FakeCli(tmp_path, "echo 'codex: failed' >&2; exit 1", "codex-cli 0.160.0")
    reply = httpx.MockTransport(lambda request: httpx.Response(503, json={}))

    async with httpx.AsyncClient(transport=reply) as token_endpoint:
        with pytest.raises(ListingProviderUnavailable) as failed:
            await run_listing_sweep(
                _deps(isolated_engine, store, tmp_path, cli, token_endpoint), limit=2
            )
    async with sessions() as session, session.begin():
        row = await read_listing(session, user_id="lister", harness="codex")
        stored = {
            version: groups["oauth_subscription"]["reason"]
            for version, groups in row.versions.items()
        }
        assert len(failed.value.claims) == 1
        assert len(row.requested) == 1
        assert row.requested[0]["version"] == "0.159.3"
        assert row.requested[0]["last_failure"] == "provider_unavailable"
        queued = await request_unlisted_groups(session, baked={"codex": "0.160.0"})

    assert stored == {"0.160.0": "provider_unavailable"}
    assert queued == 0


async def test_a_selected_refresh_failure_uses_an_earlier_refused_clis_release(
    isolated_engine, sessions, store, tmp_path, caplog
) -> None:
    """A final refresh failure uses the earlier refused CLI try's release rather
    than the requested release, even though the selected failure ran no CLI."""
    caplog.set_level(logging.WARNING, logger="ge_worker.cli_model_listing")
    sign_ins = []
    for secret, label, queue in (
        (_codex_auth("rt-first"), "first", True),
        (_codex_expiring("rt-second"), "second", False),
    ):
        sign_ins.append(
            await _seed(
                sessions,
                store,
                harness="codex",
                version="0.159.3",
                provider=CredentialProvider.OPENAI,
                secret=secret,
                label=label,
                request=queue,
            )
        )
    first, second = sign_ins
    ran = tmp_path / "cli-ran"
    bundled = FIXTURES / "codex-0.159.3-debug-models-bundled.json"
    cli = FakeCli(
        tmp_path,
        'grep -q rt-first "$HOME/.codex/auth.json" || exit 99\n'
        f"echo first >> {shlex.quote(str(ran))}\n"
        f"cat {shlex.quote(str(bundled))}",
        "codex-cli 0.160.0",
    )
    refreshed = []

    def refuse_refresh(request: httpx.Request) -> httpx.Response:
        """Fail the due sign-in's refresh after the first sign-in's CLI ran."""
        assert ran.read_text().split() == ["first"]
        assert "rt-second" in request.content.decode()
        refreshed.append(request)
        return httpx.Response(503, json={})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(refuse_refresh)
    ) as token_endpoint:
        with pytest.raises(ListingProviderUnavailable) as failed:
            await run_listing_sweep(
                _deps(isolated_engine, store, tmp_path, cli, token_endpoint), limit=2
            )
    assert ran.read_text().split() == ["first"]
    assert len(refreshed) == 1
    async with sessions() as session, session.begin():
        row = await read_listing(session, user_id="lister", harness="codex")
        assert list(row.versions) == ["0.160.0"]
        entry = row.versions["0.160.0"]["oauth_subscription"]
        assert (entry["reason"], entry["reported_version"], entry["unusable"]) == (
            "provider_unavailable",
            None,
            [str(first)],
        )
        assert len(failed.value.claims) == 1
        assert failed.value.claims[0].version == "0.159.3"
        assert len(row.requested) == 1
        assert row.requested[0]["version"] == "0.159.3"
        assert row.requested[0]["last_failure"] == "provider_unavailable"
        queued = await request_unlisted_groups(session, baked={"codex": "0.160.0"})

    [refusal] = _failure_lines(caplog, first)
    [unavailable] = _failure_lines(caplog, second)
    assert "reason=credential_unusable cause=account_list_failed exit=0" in refusal
    assert "reason=provider_unavailable cause=None exit=None" in unavailable
    assert queued == 0
