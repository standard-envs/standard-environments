"""The main VM's listing sweep (plan U6): claim requested listings, run the real
CLI's recorded behavior in a fake binary, and write each sign-in's entry."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import shlex
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.db.tables import HarnessReleaseRow, User, UserCliModels, UserCredential
from ge_api.services.credentials import register_credential, revoke_credential
from ge_api.services.model_catalogs import user_listed_catalog
from ge_api.services.user_cli_models import (
    claim_listings,
    read_listing,
    request_listing,
    request_sign_in_listings,
)
from ge_core.adapters.local_secrets import LocalFileSecretStore
from ge_core.credentials.oauth_refresh import jwt_expiry
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.models.model_providers import MODEL_PROVIDERS
from ge_core.models.user import Role
from ge_core.ports.model_gateway import CatalogFreshness, CatalogUnavailableReason
from ge_worker.cli_model_listing import (
    ListingDeps,
    request_stale_listings,
    run_listing_sweep,
)

FIXTURES = (
    Path(__file__).resolve().parents[3]
    / "packages"
    / "ge-core"
    / "tests"
    / "fixtures"
    / "cli_listing"
)
SALT = "listing-sweep-test"
#: The scope set agy's own sign-in requests (test_credentials.py).
AGY_TOKEN = json.dumps(
    {
        "access_token": "placeholder-not-a-real-access-token",
        "refresh_token": "placeholder-not-a-real-refresh-token",
        "scope": (
            "https://www.googleapis.com/auth/cloud-platform "
            "https://www.googleapis.com/auth/userinfo.email "
            "https://www.googleapis.com/auth/aicode openid"
        ),
        "token_type": "Bearer",
    }
)


def _jwt(exp: int) -> str:
    """An unsigned JWT with `exp` and, as Codex's do, the sign-in's `client_id`."""

    def part(obj: dict) -> str:
        """One base64url JWT segment of `obj`."""
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")

    claims = {"exp": exp, "client_id": "app_EMoamEEZ73f0CkXaXp7hrann"}
    return f"{part({'alg': 'none'})}.{part(claims)}.sig"


def _codex_auth(refresh_token: str = "rt-seeded") -> str:
    """A codex subscription auth.json whose access token lives ten days."""
    exp = int(datetime.now(UTC).timestamp()) + 10 * 86_400
    return json.dumps(
        {
            "auth_mode": "chatgpt",
            "OPENAI_API_KEY": None,
            "tokens": {
                "id_token": "id",
                "access_token": _jwt(exp),
                "refresh_token": refresh_token,
                "account_id": "acct-1",
            },
            "last_refresh": "2026-09-30T00:00:00Z",
        }
    )


def _access_expiry(secret: str) -> datetime | None:
    """A Codex auth.json's access-token expiry; None for any other sign-in."""
    try:
        access = json.loads(secret)["tokens"]["access_token"]
    except (ValueError, KeyError, TypeError):
        return None
    return jwt_expiry(access)


class FakeCli:
    """Stands in for the image's baked CLI: records each lookup and hands back a
    script that replays `listing` for any argv but `--version`."""

    def __init__(self, tmp_path: Path, listing: str, version: str) -> None:
        """Write the fake CLI script answering `--version` and the listing."""
        self.calls: list[str] = []
        self.path = tmp_path / "bin" / "cli"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(
            "#!/bin/sh\n"
            f'if [ "$1" = "--version" ]; then echo {shlex.quote(version)}; exit 0; fi\n'
            f"{listing}\n"
        )
        self.path.chmod(0o755)

    def __call__(self, row) -> Path:
        """The baked binary for `row`, as `baked_binary` finds it on `PATH`."""
        self.calls.append(row.harness)
        return self.path


def _agy_listing(*, delay: float = 0) -> str:
    """The recorded agy listing, refused when the home holds no sign-in."""
    tsv = FIXTURES / "agy-1.2.14-models.tsv"
    sleep = f"sleep {delay}\n" if delay else ""
    return (
        f"{sleep}"
        'test -s "$HOME/.gemini/antigravity-cli/antigravity-oauth-token" || exit 9\n'
        f"cat {shlex.quote(str(tsv))}"
    )


@pytest.fixture
def sessions(isolated_engine):
    """Sessions on the isolated test database."""
    return async_sessionmaker(isolated_engine, expire_on_commit=False)


@pytest.fixture
def store(tmp_path) -> LocalFileSecretStore:
    """A file secret store under the test directory."""
    return LocalFileSecretStore(tmp_path / "vault")


@pytest.fixture
async def http():
    """An HTTP client that fails the test on any request."""

    def refuse(request: httpx.Request) -> httpx.Response:
        """Fail on an unexpected outbound request."""
        raise AssertionError(f"unexpected request to {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(refuse)) as client:
        yield client


def _failure_lines(caplog, credential_id: UUID) -> list[str]:
    """The sweep's WARNING lines that name this credential."""
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == "ge_worker.cli_model_listing"
        and record.levelno == logging.WARNING
        and str(credential_id) in record.getMessage()
    ]


def _deps(isolated_engine, store, tmp_path, install, http) -> ListingDeps:
    """The sweep's dependencies over the test database, with `install` as the CLI."""
    return ListingDeps(
        sessions=async_sessionmaker(isolated_engine, expire_on_commit=False),
        store=store,
        home_root=tmp_path / "homes",
        http=http,
        binary_for=install,
    )


async def _seed(
    sessions,
    store,
    *,
    harness: str,
    version: str,
    provider: CredentialProvider,
    secret: str,
    user_id: str = "lister",
    request: bool = True,
    kind: CredentialKind = CredentialKind.OAUTH_SUBSCRIPTION,
    label: str | None = None,
) -> UUID:
    """Register a sign-in and, with `request`, queue its listing."""
    async with sessions() as session, session.begin():
        if await session.get(User, user_id) is None:
            session.add(User(user_id=user_id, role=Role.CONTRIBUTOR))
            await session.flush()
        credential = await register_credential(
            session,
            store,
            user_id=user_id,
            provider=provider,
            kind=kind,
            secret=secret,
            salt=SALT,
            label=label or f"{harness} sign-in",
            # As registration records it: the access token's own expiry.
            expires_at=_access_expiry(secret),
        )
        if request:
            await request_listing(
                session,
                user_id=user_id,
                harness=harness,
                kind=kind,
                version=version,
                asked=credential.credential_id,
            )
        return credential.credential_id


def _agy_token(word: str) -> str:
    """Another agy sign-in, whose tokens start with `word` (`<word>-a-real-...`)."""
    return AGY_TOKEN.replace("placeholder-not", word)


async def _agy(sessions, store, *, secret: str = AGY_TOKEN, **kwargs) -> UUID:
    """Seed an agy sign-in at 1.2.14 with its listing queued."""
    return await _seed(
        sessions,
        store,
        harness="antigravity-cli",
        version="1.2.14",
        provider=CredentialProvider.ANTIGRAVITY,
        secret=secret,
        **kwargs,
    )


async def test_one_sweep_lists_a_requested_agy_pair_and_clears_it(
    isolated_engine, sessions, store, tmp_path, http, caplog
) -> None:
    """One sweep lists a requested agy pair, clears it and logs no failure."""
    caplog.set_level(logging.WARNING, logger="ge_worker.cli_model_listing")
    credential_id = await _agy(sessions, store)
    cli = FakeCli(tmp_path, _agy_listing(), "1.2.14")

    listed = await run_listing_sweep(
        _deps(isolated_engine, store, tmp_path, cli, http), limit=2
    )

    assert listed == 1
    assert cli.calls == ["antigravity-cli"]
    async with sessions() as session:
        row = await read_listing(session, user_id="lister", harness="antigravity-cli")
    entry = row.versions["1.2.14"]["oauth_subscription"]
    assert entry["reason"] is None and entry["cause"] is None
    assert entry["reported_version"] == "1.2.14"
    assert (entry["listed_with"], entry["unusable"]) == (str(credential_id), [])
    # The listing folds agy's tiers into one base (2026-10-02).
    assert entry["models"][0]["id"] == "gemini-3.8-flash"
    assert entry["models"][0]["efforts"] == ["high", "medium", "low"]
    assert row.requested == []
    assert _failure_lines(caplog, credential_id) == []


async def test_a_cursor_list_is_stored_under_the_unversioned_key(
    isolated_engine, sessions, store, tmp_path, http
) -> None:
    """Cursor's binary reports a version, and the list is still stored at `*`."""
    credential_id = await _seed(
        sessions,
        store,
        harness="cursor-cli",
        version="*",
        provider=CredentialProvider.CURSOR,
        secret="crsr_" + "Q4mZ7pL" * 7,
        kind=CredentialKind.API_KEY,
    )
    listing = (
        'test -n "$CURSOR_API_KEY" || exit 9\n'
        "printf '%s\\n' 'Available models' "
        "'grok-4.7-high-fast - Grok 4.7 High Fast'\n"
    )
    cli = FakeCli(tmp_path, listing, "2026.11.13-eacade1")

    listed = await run_listing_sweep(
        _deps(isolated_engine, store, tmp_path, cli, http), limit=2
    )

    assert listed == 1
    assert cli.calls == ["cursor-cli"]
    async with sessions() as session:
        row = await read_listing(session, user_id="lister", harness="cursor-cli")
    assert list(row.versions) == ["*"]
    entry = row.versions["*"]["api_key"]
    assert entry["reason"] is None and entry["listed_with"] == str(credential_id)
    assert entry["reported_version"] == "2026.11.13-eacade1"
    assert entry["models"][0]["id"] == "grok-4.7-high-fast"


async def test_a_sweep_removes_homes_a_crashed_listing_left(
    isolated_engine, store, tmp_path, http
) -> None:
    """PR 625 review: a worker killed mid-listing left the user's seeded sign-in in
    its home, and nothing on the main VM swept it; each sweep removes stale homes."""
    import os
    import time

    from ge_core.pinned_clis import HOME_PREFIX, STALE_HOME_SECONDS

    stale = tmp_path / "homes" / f"{HOME_PREFIX}crashed"
    live = tmp_path / "homes" / f"{HOME_PREFIX}running"
    for home in (stale, live):
        (home / ".codex").mkdir(parents=True)
        (home / ".codex" / "auth.json").write_text("{}")
    old = time.time() - STALE_HOME_SECONDS - 60
    os.utime(stale, (old, old))
    cli = FakeCli(tmp_path, _agy_listing(), "1.2.14")

    await run_listing_sweep(_deps(isolated_engine, store, tmp_path, cli, http), limit=2)

    assert not stale.exists()
    assert live.exists()


async def test_an_unexpired_lease_is_not_run_again(
    isolated_engine, sessions, store, tmp_path, http
) -> None:
    """An unexpired lease is not run again."""
    await _agy(sessions, store)
    async with sessions() as session, session.begin():
        await claim_listings(session, lease=timedelta(minutes=10), limit=5)
    cli = FakeCli(tmp_path, _agy_listing(), "1.2.14")

    listed = await run_listing_sweep(
        _deps(isolated_engine, store, tmp_path, cli, http), limit=2
    )

    assert listed == 0 and cli.calls == []


async def test_a_lease_that_expired_twice_is_recorded_failed(
    isolated_engine, sessions, store, tmp_path, http
) -> None:
    """A lease that expired twice is recorded failed."""
    await _agy(sessions, store)
    for _ in range(2):
        async with sessions() as session, session.begin():
            await claim_listings(session, lease=timedelta(seconds=-1), limit=5)
    cli = FakeCli(tmp_path, _agy_listing(), "1.2.14")

    await run_listing_sweep(_deps(isolated_engine, store, tmp_path, cli, http), limit=2)

    assert cli.calls == []
    async with sessions() as session:
        row = await read_listing(session, user_id="lister", harness="antigravity-cli")
    assert row.requested == []
    assert row.versions["1.2.14"]["oauth_subscription"]["reason"] == "listing_timed_out"


async def test_a_cli_failure_writes_its_reason_and_no_request_remains(
    isolated_engine, sessions, store, tmp_path, http, caplog
) -> None:
    """A cli failure writes its reason and cause, logs once, and no request remains."""
    caplog.set_level(logging.WARNING, logger="ge_worker.cli_model_listing")
    credential_id = await _agy(sessions, store)
    stderr = FIXTURES / "agy-1.2.14-models-signed-out.stderr"
    cli = FakeCli(tmp_path, f"cat {shlex.quote(str(stderr))} >&2; exit 1", "1.2.14")

    await run_listing_sweep(_deps(isolated_engine, store, tmp_path, cli, http), limit=2)

    async with sessions() as session:
        row = await read_listing(session, user_id="lister", harness="antigravity-cli")
    entry = row.versions["1.2.14"]["oauth_subscription"]
    assert (entry["reason"], entry["cause"]) == (
        "credential_unusable",
        "signin_refused",
    )
    assert entry["models"] == []
    assert row.requested == []
    [line] = _failure_lines(caplog, credential_id)
    assert "harness=antigravity-cli version=1.2.14" in line
    assert "reason=credential_unusable cause=signin_refused exit=1" in line
    assert "Please sign in" not in line, "stderr is never logged"


async def test_a_request_for_a_revoked_sign_in_is_dropped_unrun(
    isolated_engine, sessions, store, tmp_path, http
) -> None:
    """A request for a group whose only sign-in is revoked is dropped unrun."""
    credential_id = await _agy(sessions, store, request=False)
    async with sessions() as session, session.begin():
        await revoke_credential(
            session, store, credential_id=credential_id, user_id="lister"
        )
        # A refresh that enqueued just before the revoke committed.
        await request_listing(
            session,
            user_id="lister",
            harness="antigravity-cli",
            kind=CredentialKind.OAUTH_SUBSCRIPTION,
            version="1.2.14",
            asked=credential_id,
        )
    cli = FakeCli(tmp_path, _agy_listing(), "1.2.14")

    await run_listing_sweep(_deps(isolated_engine, store, tmp_path, cli, http), limit=2)

    assert cli.calls == []
    async with sessions() as session:
        row = await read_listing(session, user_id="lister", harness="antigravity-cli")
    assert row.requested == [] and row.versions == {}


async def test_a_sign_in_registered_as_its_empty_group_drops_keeps_its_request(
    isolated_engine, sessions, store, tmp_path, http, monkeypatch
) -> None:
    """Review (2026-11-18): a sign-in registered after the sweep found its group with
    none live keeps its queued listing, as the drop reads live sign-ins under lock."""
    from ge_worker import cli_model_listing

    gone = await _agy(sessions, store, request=False)
    async with sessions() as session, session.begin():
        await revoke_credential(session, store, credential_id=gone, user_id="lister")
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


async def test_a_request_naming_another_users_sign_in_is_dropped_unrun(
    isolated_engine, sessions, store, tmp_path, http
) -> None:
    """A request asked through another user's sign-in is dropped unrun."""
    theirs = await _agy(sessions, store, user_id="owner", request=False)
    async with sessions() as session, session.begin():
        session.add(User(user_id="intruder", role=Role.CONTRIBUTOR))
        await session.flush()
        await request_listing(
            session,
            user_id="intruder",
            harness="antigravity-cli",
            kind=CredentialKind.OAUTH_SUBSCRIPTION,
            version="1.2.14",
            asked=theirs,
        )
    cli = FakeCli(tmp_path, _agy_listing(), "1.2.14")

    await run_listing_sweep(_deps(isolated_engine, store, tmp_path, cli, http), limit=2)

    assert cli.calls == []
    async with sessions() as session:
        row = await read_listing(session, user_id="intruder", harness="antigravity-cli")
    assert row.requested == [] and row.versions == {}


async def test_a_sign_in_revoked_while_its_listing_runs_gets_no_entry(
    isolated_engine, sessions, store, tmp_path, http
) -> None:
    """A sign in revoked while its listing runs gets no entry."""
    credential_id = await _agy(sessions, store)
    cli = FakeCli(tmp_path, _agy_listing(delay=1.5), "1.2.14")

    sweep = asyncio.create_task(
        run_listing_sweep(_deps(isolated_engine, store, tmp_path, cli, http), limit=2)
    )
    await asyncio.sleep(0.6)
    async with sessions() as session, session.begin():
        await revoke_credential(
            session, store, credential_id=credential_id, user_id="lister"
        )
    await sweep

    assert cli.calls, "the listing had started"
    async with sessions() as session:
        row = await read_listing(session, user_id="lister", harness="antigravity-cli")
    assert row.versions == {}


async def test_a_sign_in_revoked_while_its_listing_fails_gets_no_entry(
    isolated_engine, sessions, store, tmp_path, http
) -> None:
    """Review (2026-11-18): the sweep stores nothing for a failed listing once its
    group's last sign-in was revoked while it ran, as main did for a revoked sign-in."""
    credential_id = await _agy(sessions, store)
    cli = FakeCli(tmp_path, "sleep 1.5\necho 'agy: failed' >&2\nexit 1", "1.2.14")

    sweep = asyncio.create_task(
        run_listing_sweep(_deps(isolated_engine, store, tmp_path, cli, http), limit=2)
    )
    await asyncio.sleep(0.6)
    async with sessions() as session, session.begin():
        await revoke_credential(
            session, store, credential_id=credential_id, user_id="lister"
        )
    await sweep

    assert cli.calls, "the listing had started"
    async with sessions() as session:
        row = await read_listing(session, user_id="lister", harness="antigravity-cli")
    assert row.versions == {}


async def test_a_codex_listing_that_rotated_its_sign_in_publishes_it(
    isolated_engine, sessions, store, tmp_path, http
) -> None:
    """AE4: the vault holds the token the CLI rotated, and the entry is written."""
    credential_id = await _seed(
        sessions,
        store,
        harness="codex",
        version="0.159.3",
        provider=CredentialProvider.OPENAI,
        secret=_codex_auth(),
    )
    async with sessions() as session, session.begin():
        started = (await session.get(UserCredential, credential_id)).secret_ref
        # Cataloged, so a rotation that asked for a listing would leave one queued.
        await _catalog(session, "codex", "0.159.3")
    body = FIXTURES / "codex-0.159.3-debug-models-account.json"
    rotated = _codex_auth("rt-rotated-by-cli")
    cli = FakeCli(
        tmp_path,
        'echo {} > "$HOME/.codex/models_cache.json"\n'
        f'printf %s {shlex.quote(rotated)} > "$HOME/.codex/auth.json"\n'
        f"cat {shlex.quote(str(body))}",
        "codex-cli 0.159.3",
    )

    await run_listing_sweep(_deps(isolated_engine, store, tmp_path, cli, http), limit=2)

    async with sessions() as session:
        credential = await session.get(UserCredential, credential_id)
        row = await read_listing(session, user_id="lister", harness="codex")
    assert credential.secret_ref != started
    stored = json.loads(await store.get(credential.secret_ref))
    assert stored["tokens"]["refresh_token"] == "rt-rotated-by-cli"
    entry = row.versions["0.159.3"]["oauth_subscription"]
    assert entry["reason"] is None and entry["models"]
    # 2026-11-17 (orchestrator): a rotation is the same login, so it relists nothing.
    assert row.requested == []


async def _catalog(session, harness: str, version: str) -> None:
    """Catalog `harness` `version` as published a day ago, so reads resolve it."""
    published = datetime.now(UTC) - timedelta(days=1)
    session.add(
        HarnessReleaseRow(
            harness=harness,
            version=version,
            published_at=published,
            source="npm",
            first_seen_at=published,
            last_seen_at=published,
        )
    )
    await session.flush()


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


async def test_a_sweep_leaves_no_cli_home_behind_whether_a_listing_ran_or_failed(
    isolated_engine, sessions, store, tmp_path, http
) -> None:
    """Each listing's home holds a sign-in and is removed before the sweep returns, so
    the scratch folder is empty after a sweep in which one sign-in's CLI call fails."""
    listed = await _agy(sessions, store, request=False)
    # Asked through the refused sign-in, so it runs first and hands the listing on.
    refused = await _agy(
        sessions, store, secret=_agy_token("another"), label="second agy"
    )
    token = '"$HOME/.gemini/antigravity-cli/antigravity-oauth-token"'
    stderr = shlex.quote(str(FIXTURES / "agy-1.2.14-models-signed-out.stderr"))
    cli = FakeCli(
        tmp_path,
        f"grep -q another-a-real {token} && {{ cat {stderr} >&2; exit 1; }}\n"
        f"{_agy_listing()}",
        "1.2.14",
    )

    deps = _deps(isolated_engine, store, tmp_path, cli, http)
    assert await run_listing_sweep(deps, limit=2) == 1
    assert list((tmp_path / "homes").iterdir()) == []

    async with sessions() as session:
        row = await read_listing(session, user_id="lister", harness="antigravity-cli")
    entry = row.versions["1.2.14"]["oauth_subscription"]
    assert (entry["listed_with"], entry["unusable"]) == (str(listed), [str(refused)])


async def test_overlapping_sweeps_never_run_one_request_twice(
    isolated_engine, sessions, store, tmp_path, http
) -> None:
    """Two sign-ins' asks make one group request, and overlapping sweeps run it once."""
    first = await _agy(sessions, store)
    await _agy(sessions, store, secret=_agy_token("another"), label="second agy")
    cli = FakeCli(tmp_path, _agy_listing(delay=0.3), "1.2.14")
    deps = _deps(isolated_engine, store, tmp_path, cli, http)

    counts = await asyncio.gather(
        run_listing_sweep(deps, limit=2),
        run_listing_sweep(deps, limit=2),
    )
    counts.append(await run_listing_sweep(deps, limit=2))

    assert sum(counts) == 1
    assert cli.calls == ["antigravity-cli"]
    async with sessions() as session:
        row = await read_listing(session, user_id="lister", harness="antigravity-cli")
    assert list(row.versions["1.2.14"]) == ["oauth_subscription"]
    assert row.versions["1.2.14"]["oauth_subscription"]["listed_with"] == str(first)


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


def _failing_agy(tmp_path: Path, *, listing: str) -> FakeCli:
    """agy that refuses the `dead` sign-in as signed out, fails the `other` one with an
    error that is not a refusal, and runs `listing` for every remaining sign-in."""
    token = '"$HOME/.gemini/antigravity-cli/antigravity-oauth-token"'
    stderr = shlex.quote(str(FIXTURES / "agy-1.2.14-models-signed-out.stderr"))
    return FakeCli(
        tmp_path,
        f"grep -q dead-a-real {token} && {{ cat {stderr} >&2; exit 1; }}\n"
        f"grep -q other-a-real {token} && {{ echo 'agy: failed' >&2; exit 1; }}\n"
        f"{listing}",
        "1.2.14",
    )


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


async def test_claude_lists_over_anthropics_models_api(
    isolated_engine, sessions, store, tmp_path
) -> None:
    """Claude lists over anthropics models api."""
    credential_id = await _seed(
        sessions,
        store,
        harness="claude-code",
        version="*",
        provider=CredentialProvider.ANTHROPIC,
        secret="sk-ant-oat01-" + "A9x_Kd3" * 8,
    )
    body = (FIXTURES / "anthropic-v1-models-oauth-2026-10-01.json").read_bytes()
    cli = FakeCli(tmp_path, "exit 99", "never")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, content=body))
    ) as api:
        await run_listing_sweep(
            _deps(isolated_engine, store, tmp_path, cli, api), limit=2
        )

    assert cli.calls == []
    async with sessions() as session:
        row = await read_listing(session, user_id="lister", harness="claude-code")
    entry = row.versions["*"]["oauth_subscription"]
    assert entry["reason"] is None
    assert entry["listed_with"] == str(credential_id)
    assert "claude-sonnet-5-5" in {m["id"] for m in entry["models"]}
    assert row.requested == []


async def test_the_baked_clis_version_names_the_list_whatever_was_asked(
    isolated_engine, sessions, store, tmp_path, http
) -> None:
    """Plan revision 2026-10-02: a card on 1.1.28 asks; the VM lists with the 1.2.14
    it baked, so the list lands under 1.2.14 and the request is cleared."""
    credential_id = await _seed(
        sessions,
        store,
        harness="antigravity-cli",
        version="1.1.28",
        provider=CredentialProvider.ANTIGRAVITY,
        secret=AGY_TOKEN,
    )
    cli = FakeCli(tmp_path, _agy_listing(), "1.2.14")

    await run_listing_sweep(_deps(isolated_engine, store, tmp_path, cli, http), limit=2)

    async with sessions() as session:
        row = await read_listing(session, user_id="lister", harness="antigravity-cli")
    assert set(row.versions) == {"1.2.14"}
    assert row.versions["1.2.14"]["oauth_subscription"]["models"]
    assert row.versions["1.2.14"]["oauth_subscription"]["listed_with"] == str(
        credential_id
    )
    assert row.requested == []


async def test_a_host_whose_image_bakes_no_cli_records_it_unrun(
    isolated_engine, sessions, store, tmp_path, http
) -> None:
    """A laptop never lists; a worker without the CLI says so instead of hanging."""
    await _agy(sessions, store)

    await run_listing_sweep(
        _deps(isolated_engine, store, tmp_path, lambda row: None, http),
        limit=2,
    )

    async with sessions() as session:
        row = await read_listing(session, user_id="lister", harness="antigravity-cli")
    assert (
        row.versions["1.2.14"]["oauth_subscription"]["reason"] == "listing_unsupported"
    )
    assert row.requested == []


def test_listing_requests_have_no_periodic_housekeeping_schedule() -> None:
    """Committed requests wake the consumer rather than a thirty-second Schedule."""
    from ge_worker.schedules import housekeeping
    from ge_worker.settings import WorkerSettings

    rows = {row.schedule_id: row for row in housekeeping(WorkerSettings())}
    assert "cli-model-listing" not in rows
    assert all(row.method != "list_cli_models" for row in rows.values())


async def test_the_listing_rows_are_unchanged_by_a_sweep_with_nothing_requested(
    isolated_engine, sessions, store, tmp_path, http
) -> None:
    """The listing rows are unchanged by a sweep with nothing requested."""
    cli = FakeCli(tmp_path, _agy_listing(), "1.2.14")

    listed = await run_listing_sweep(
        _deps(isolated_engine, store, tmp_path, cli, http), limit=2
    )

    assert listed == 0
    async with sessions() as session:
        count = await session.scalar(sa.text("SELECT count(*) FROM user_cli_models"))
    assert count == 0


async def test_a_rotated_sign_in_survives_one_failed_publish(
    isolated_engine, sessions, store, tmp_path, http, monkeypatch
) -> None:
    """Review finding (2026-10-02): a store or database error while publishing lost
    the token the CLI had already rotated, leaving the vault with a spent one."""
    from ge_worker import cli_model_listing

    credential_id = await _seed(
        sessions,
        store,
        harness="codex",
        version="0.159.3",
        provider=CredentialProvider.OPENAI,
        secret=_codex_auth(),
    )
    body = FIXTURES / "codex-0.159.3-debug-models-account.json"
    rotated = _codex_auth("rt-rotated-by-cli")
    cli = FakeCli(
        tmp_path,
        'echo {} > "$HOME/.codex/models_cache.json"\n'
        f'printf %s {shlex.quote(rotated)} > "$HOME/.codex/auth.json"\n'
        f"cat {shlex.quote(str(body))}",
        "codex-cli 0.159.3",
    )
    real = cli_model_listing.publish_rotated_sign_in
    failures = [RuntimeError("vault write timed out")]

    async def flaky(*args, **kwargs):
        """Fail the first publish the way a transient store error would."""
        if failures:
            raise failures.pop()
        return await real(*args, **kwargs)

    monkeypatch.setattr(cli_model_listing, "publish_rotated_sign_in", flaky)
    monkeypatch.setattr(
        cli_model_listing, "PUBLISH_RETRY_DELAY_SECONDS", 0, raising=False
    )

    await run_listing_sweep(_deps(isolated_engine, store, tmp_path, cli, http), limit=2)

    async with sessions() as session:
        credential = await session.get(UserCredential, credential_id)
    stored = json.loads(await store.get(credential.secret_ref))
    assert stored["tokens"]["refresh_token"] == "rt-rotated-by-cli"


def _codex_expiring(refresh_token: str = "rt-seeded", *, seconds: int = 600) -> str:
    """A codex auth.json whose access token expires within the refresh lead."""
    auth = json.loads(_codex_auth(refresh_token))
    exp = int(datetime.now(UTC).timestamp()) + seconds
    auth["tokens"]["access_token"] = _jwt(exp)
    return json.dumps(auth)


@pytest.mark.parametrize(
    ("status", "reason", "cause"),
    [
        (400, "credential_unusable", "refresh_refused"),
        (503, "provider_unavailable", None),
    ],
)
async def test_a_refresh_the_provider_refuses_is_recorded_and_the_cli_never_runs(
    isolated_engine, sessions, store, tmp_path, status, reason, cause, caplog
) -> None:
    """Review finding (2026-10-02): the pre-listing refresh and its reasons had no
    test; a token due within the hour is refreshed before the CLI may use it."""
    caplog.set_level(logging.WARNING, logger="ge_worker.cli_model_listing")
    credential_id = await _seed(
        sessions,
        store,
        harness="codex",
        version="0.159.3",
        provider=CredentialProvider.OPENAI,
        secret=_codex_expiring(),
    )
    ran = tmp_path / "cli-ran"
    cli = FakeCli(tmp_path, f"touch {shlex.quote(str(ran))}", "codex-cli 0.159.3")
    reply = httpx.MockTransport(
        lambda request: httpx.Response(status, json={"error": "invalid_grant"})
    )

    async with httpx.AsyncClient(transport=reply) as token_endpoint:
        await run_listing_sweep(
            _deps(isolated_engine, store, tmp_path, cli, token_endpoint), limit=2
        )

    assert not ran.exists()
    async with sessions() as session:
        row = await read_listing(session, user_id="lister", harness="codex")
    entry = row.versions["0.159.3"]["oauth_subscription"]
    assert (entry["reason"], entry["cause"]) == (reason, cause)
    assert row.requested == []
    [line] = _failure_lines(caplog, credential_id)
    assert f"reason={reason} cause={cause} exit=None" in line
    # The refresh error's message gives the endpoint's HTTP status, never a token.
    assert f"HTTP {status}" in line and "rt-seeded" not in line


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


async def test_a_sign_in_missing_from_the_vault_is_recorded_unusable(
    isolated_engine, sessions, store, tmp_path, http
) -> None:
    """The row survives but its secret is gone: the listing never seeds a home."""
    credential_id = await _agy(sessions, store)
    async with sessions() as session:
        await store.delete(
            (await session.get(UserCredential, credential_id)).secret_ref
        )
    ran = tmp_path / "cli-ran"
    cli = FakeCli(tmp_path, f"touch {shlex.quote(str(ran))}", "1.2.14")

    await run_listing_sweep(_deps(isolated_engine, store, tmp_path, cli, http), limit=2)

    assert not ran.exists()
    async with sessions() as session:
        row = await read_listing(session, user_id="lister", harness="antigravity-cli")
    entry = row.versions["1.2.14"]["oauth_subscription"]
    assert entry["reason"] == "credential_unusable"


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


async def test_a_rotation_refused_because_the_sign_in_was_replaced_writes_nothing(
    isolated_engine, sessions, store, tmp_path, http, monkeypatch
) -> None:
    """A replace during the listing already dropped this sign-in's lists and will
    re-list; the stale run must not write its result over that."""
    from ge_api.services.credentials import CredentialUnusable
    from ge_worker import cli_model_listing

    await _seed(
        sessions,
        store,
        harness="codex",
        version="0.159.3",
        provider=CredentialProvider.OPENAI,
        secret=_codex_auth(),
    )
    body = FIXTURES / "codex-0.159.3-debug-models-account.json"
    cli = FakeCli(
        tmp_path,
        'echo {} > "$HOME/.codex/models_cache.json"\n'
        f'printf %s {shlex.quote(_codex_auth("rt-new"))} > "$HOME/.codex/auth.json"\n'
        f"cat {shlex.quote(str(body))}",
        "codex-cli 0.159.3",
    )

    async def replaced(*args, **kwargs):
        """Publish as it answers once a replace has moved the secret on."""
        raise CredentialUnusable("the sign-in was replaced during the listing")

    monkeypatch.setattr(cli_model_listing, "publish_rotated_sign_in", replaced)

    await run_listing_sweep(_deps(isolated_engine, store, tmp_path, cli, http), limit=2)

    async with sessions() as session:
        row = await read_listing(session, user_id="lister", harness="codex")
    assert row.versions == {}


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


async def test_the_listing_holds_the_lock_a_platform_refresh_takes(
    isolated_engine, sessions, store
) -> None:
    """Review finding (2026-10-02): the key is the one credentials.py refreshes
    under, so a platform refresh cannot spend the token a CLI is using."""
    from ge_api.services.credentials import refresh_lock_key
    from ge_worker.cli_model_listing import _refresh_lock

    credential_id = await _agy(sessions, store)
    probe = sa.text("SELECT pg_try_advisory_lock(hashtextextended(:k, 0))")
    release = sa.text("SELECT pg_advisory_unlock(hashtextextended(:k, 0))")
    key = {"k": refresh_lock_key(credential_id)}

    async with (
        _refresh_lock(sessions, credential_id),
        isolated_engine.connect() as other,
    ):
        held = await other.scalar(probe, key)
    async with isolated_engine.connect() as other:
        free = await other.scalar(probe, key)
        await other.scalar(release, key)

    assert (held, free) == (False, True)


@pytest.mark.parametrize("enabled", [False, True])
async def test_the_worker_lists_only_where_its_switch_is_on(
    isolated_engine, sessions, store, tmp_path, monkeypatch, enabled
) -> None:
    """Review finding (2026-10-02): the service wiring, switch included, is what the
    Schedule runs; off claims nothing, on lists with the CLI found on PATH."""
    from dataclasses import replace

    from ge_core.adapters.factory import build_services
    from ge_core.config import GcpBatchSettings, Settings
    from ge_worker.service import JobService
    from ge_worker.settings import WorkerSettings

    credential_id = await _agy(sessions, store)
    baked = FakeCli(tmp_path, _agy_listing(), "1.2.14").path
    baked.rename(baked.with_name("agy"))
    monkeypatch.setenv("PATH", f"{baked.parent}:/usr/bin:/bin")
    settings = Settings(
        gcpbatch=GcpBatchSettings(),
        data_dir=tmp_path / "data",
        cli_model_listing_enabled=enabled,
    )
    services = replace(build_services(settings), secrets=store)
    service = JobService(sessions, services, WorkerSettings())

    listed = await service.list_cli_models()

    async with sessions() as session:
        row = await read_listing(session, user_id="lister", harness="antigravity-cli")
    if enabled:
        assert listed == 1 and row.requested == []
        assert row.versions["1.2.14"]["oauth_subscription"]["models"]
        group = row.versions["1.2.14"]["oauth_subscription"]
        assert group["listed_with"] == str(credential_id)
    else:
        assert listed == 0 and len(row.requested) == 1
