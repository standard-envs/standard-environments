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

from ge_api.db.tables import HarnessReleaseRow, User, UserCredential
from ge_api.services.credentials import register_credential, revoke_credential
from ge_api.services.user_cli_models import (
    claim_listings,
    read_listing,
    request_listing,
)
from ge_core.adapters.local_secrets import LocalFileSecretStore
from ge_core.cli_listing import ListingResult
from ge_core.credentials.oauth_refresh import jwt_expiry
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.models.user import Role
from ge_worker.cli_model_listing import (
    ListingDeps,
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
        await revoke_credential(session, credential_id=credential_id, user_id="lister")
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


def _revoke_after_listing(
    monkeypatch, sessions, store, credential_id: UUID
) -> list[ListingResult]:
    """Revoke `credential_id` once its listing returns and before the sweep writes;
    the list collects what each listing returned."""
    from ge_worker import cli_model_listing

    listed = cli_model_listing._list
    results: list[ListingResult] = []

    async def revoking(*args) -> ListingResult:
        """Run the listing, then revoke its sign-in before the sweep writes it."""
        results.append(await listed(*args))
        async with sessions() as session, session.begin():
            await revoke_credential(
                session, credential_id=credential_id, user_id="lister"
            )
        return results[-1]

    monkeypatch.setattr(cli_model_listing, "_list", revoking)
    return results


async def test_a_sign_in_revoked_while_its_listing_runs_gets_no_entry(
    isolated_engine, sessions, store, tmp_path, http, monkeypatch
) -> None:
    """A sign in revoked while its listing runs gets no entry."""
    credential_id = await _agy(sessions, store)
    cli = FakeCli(tmp_path, _agy_listing(), "1.2.14")
    listed = _revoke_after_listing(monkeypatch, sessions, store, credential_id)

    await run_listing_sweep(_deps(isolated_engine, store, tmp_path, cli, http), limit=2)

    assert [result.reason for result in listed] == [None], "the listing ran and listed"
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


# Review (PR 2579): direct-key sweeps share these worker fixtures and assertions;
# the repository does not impose a test-file line limit.
async def test_google_sweep_keeps_each_keys_result_separate(
    isolated_engine, sessions, store, tmp_path
) -> None:
    """A refused key does not replace or borrow a different key's models."""
    keys = ("google-test-key-one", "google-test-key-two")
    ids = []
    for index, secret in enumerate(keys):
        ids.append(
            await _seed(
                sessions,
                store,
                harness="google",
                version="*",
                provider=CredentialProvider.GOOGLE,
                kind=CredentialKind.API_KEY,
                secret=secret,
                label=f"google key {index}",
                request=False,
            )
        )
    asked = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Refuse the first key and return a model only to the second."""
        secret = request.headers["x-goog-api-key"]
        asked.append(secret)
        if secret == keys[0]:
            return httpx.Response(401)
        assert secret == keys[1]
        return httpx.Response(
            200,
            json={
                "models": [
                    {
                        "name": "models/gemini-3.1-pro",
                        "supportedGenerationMethods": ["generateContent"],
                    }
                ]
            },
        )

    cli = FakeCli(tmp_path, "exit 99", "never")
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as api:
        deps = _deps(isolated_engine, store, tmp_path, cli, api)
        assert await run_listing_sweep(deps, limit=2) == 1
        assert await run_listing_sweep(deps, limit=2) == 1
    async with sessions() as session:
        row = await read_listing(session, user_id="lister", harness="google")
    entries = row.versions["*"]
    assert sorted(asked) == sorted(keys)
    assert entries[str(ids[0])]["models"] == []
    assert entries[str(ids[0])]["reason"] == "credential_unusable"
    assert entries[str(ids[0])]["unusable"] == [str(ids[0])]
    assert [model["id"] for model in entries[str(ids[1])]["models"]] == [
        "gemini-3.1-pro"
    ]
    assert entries[str(ids[1])]["reason"] is None
    assert row.requested == []
    from ge_api.services.user_cli_models import request_unlisted_groups

    async with sessions() as session, session.begin():
        assert await request_unlisted_groups(session, baked={"google": "*"}) == 0


async def test_google_reflected_key_never_reaches_stored_models(
    isolated_engine, sessions, store, tmp_path, monkeypatch
) -> None:
    """The shared listing boundary rejects a model carrying its credential."""
    import ge_core.adapters.provider_http_catalogs as catalogs

    secret = "goog-test-sensitive-key-123456789"
    credential_id = await _seed(
        sessions,
        store,
        harness="google",
        version="*",
        provider=CredentialProvider.GOOGLE,
        kind=CredentialKind.API_KEY,
        secret=secret,
    )
    # Simulate a future adapter without its own response-level secret check.
    monkeypatch.setattr(
        catalogs, "_parse_catalog", lambda body, key: catalogs._parse_json(body)
    )
    body = {
        "error": {"message": "provider-rejected-response-marker"},
        "models": [
            {
                "name": "models/gemini-3.1-pro",
                "displayName": secret,
                "supportedGenerationMethods": ["generateContent"],
            }
        ],
    }
    cli = FakeCli(tmp_path, "exit 99", "never")
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=body))
    ) as api:
        await run_listing_sweep(
            _deps(isolated_engine, store, tmp_path, cli, api), limit=2
        )

    async with sessions() as session:
        row = await read_listing(session, user_id="lister", harness="google")
    stored = json.dumps(row.versions)
    assert secret not in stored
    assert "gemini-3.1-pro" not in stored
    assert "provider-rejected-response-marker" not in stored
    assert row.versions["*"][str(credential_id)]["models"] == []
    assert row.versions["*"][str(credential_id)]["reason"] == "invalid_response"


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
    from contextlib import nullcontext

    from ge_worker.cli_model_listing import ListingProviderUnavailable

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
        expected = (
            pytest.raises(ListingProviderUnavailable)
            if status == 503
            else nullcontext()
        )
        with expected:
            await run_listing_sweep(
                _deps(isolated_engine, store, tmp_path, cli, token_endpoint), limit=2
            )

    assert not ran.exists()
    async with sessions() as session:
        row = await read_listing(session, user_id="lister", harness="codex")
    entry = row.versions["0.159.3"]["oauth_subscription"]
    assert (entry["reason"], entry["cause"]) == (reason, cause)
    if status == 503:
        assert len(row.requested) == 1
        assert row.requested[0]["last_failure"] == "provider_unavailable"
    else:
        assert row.requested == []
    [line] = _failure_lines(caplog, credential_id)
    assert f"reason={reason} cause={cause} exit=None" in line
    # The refresh error's message gives the endpoint's HTTP status, never a token.
    assert f"HTTP {status}" in line and "rt-seeded" not in line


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


# Review (PR 2594): retry cases share the listing worker's fixtures;
# the repository has no test-file line limit.
@pytest.mark.parametrize(
    ("responses", "expected_calls", "expected_reason", "expected_delays"),
    [
        ([503, 200], 2, None, [1.0]),
        ([503, 503], 2, "provider_unavailable", [1.0, 2.0]),
        ([429, 200], 2, None, [1.0]),
        ([429, 429], 2, "provider_rate_limited", [1.0, 2.0]),
        (["timeout", 200], 2, None, [1.0]),
        (["timeout", "timeout"], 2, "provider_timeout", [1.0, 2.0]),
        ([401], 1, "credential_unusable", []),
    ],
)
async def test_provider_failure_retries_without_a_refresh_click(
    isolated_engine,
    sessions,
    store,
    tmp_path,
    monkeypatch,
    responses,
    expected_calls,
    expected_reason,
    expected_delays,
) -> None:
    """A transient failure retries twice at most; refusal finishes immediately."""
    from test_cli_listing_events import HANG_GUARD

    from ge_api.services.model_catalogs import user_listed_catalog
    from ge_api.services.worker_wakes import WorkerWakes
    from ge_core.models.model_providers import MODEL_PROVIDERS
    from ge_worker import cli_model_listing as listing

    credential_id = await _seed(
        sessions,
        store,
        harness="google",
        version="*",
        provider=CredentialProvider.GOOGLE,
        kind=CredentialKind.API_KEY,
        secret="google-test-key-for-retry",
        request=False,
    )
    calls = []

    def respond(_request: httpx.Request) -> httpx.Response:
        """Answer the first attempt with a failure and optionally recover."""
        status = responses[len(calls)]
        calls.append(status)
        if status == "timeout":
            raise httpx.ReadTimeout("simulated timeout")
        return httpx.Response(
            status,
            json={
                "models": [
                    {
                        "name": "models/gemini-3.1-pro",
                        "supportedGenerationMethods": ["generateContent"],
                    }
                ]
            },
        )

    wakes = WorkerWakes()
    wakes.resync()
    monkeypatch.setattr(listing, "worker_wakes", wakes)
    stop = asyncio.Event()
    delays = []
    lease_lengths = []
    original_wait = listing._wait_for_listing_change
    original_renew = listing.renew_listing_lease

    async def observe_renew(*args, **kwargs):
        """Record the requested retry lease before the database sets its deadline."""
        lease_lengths.append(kwargs["lease"].total_seconds())
        return await original_renew(*args, **kwargs)

    monkeypatch.setattr(listing, "renew_listing_lease", observe_renew)

    async def observe_wait(_changed, _stop, delay):
        """Inspect the persisted status before each retry; stop when idle."""
        if delay is None:
            stop.set()
            return
        delays.append(delay)
        async with sessions() as other, other.begin():
            assert (
                await claim_listings(other, lease=timedelta(minutes=10), limit=2) == []
            )
        async with sessions() as session:
            credential = await session.get(UserCredential, credential_id)
            catalog = await user_listed_catalog(
                session, MODEL_PROVIDERS["google"], credential, version=None
            )
            assert (
                catalog.reason
                == {
                    503: "provider_unavailable",
                    429: "provider_rate_limited",
                    "timeout": "provider_timeout",
                }[responses[0]]
            )
        await original_wait(_changed, _stop, delay)

    monkeypatch.setattr(listing, "_wait_for_listing_change", observe_wait)
    cli = FakeCli(tmp_path, "exit 99", "never")
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as api:
        deps = _deps(isolated_engine, store, tmp_path, cli, api)

        async def drain():
            """Run the same durable sweep used by the worker's lane."""
            return await run_listing_sweep(deps, limit=2)

        await asyncio.wait_for(
            listing.run_listing_consumer(sessions, drain, stop), HANG_GUARD
        )
    async with sessions() as session:
        row = await read_listing(session, user_id="lister", harness="google")
    entry = row.versions["*"][str(credential_id)]
    assert len(calls) == expected_calls
    assert lease_lengths == expected_delays
    assert len(delays) == len(expected_delays)
    assert all(
        0 < actual <= requested
        for actual, requested in zip(delays, expected_delays, strict=True)
    )
    assert entry["reason"] == expected_reason
    assert row.requested == []
    if expected_reason is None:
        assert [model["id"] for model in entry["models"]] == ["gemini-3.1-pro"]
    else:
        assert entry["models"] == []


async def test_provider_retry_success_reaches_the_listing_stream(
    isolated_engine, sessions, store, tmp_path, monkeypatch
) -> None:
    """A retry commits models and sends its viewer a PostgreSQL-to-SSE wake."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from fastapi import Request
    from test_cli_listing_events import HANG_GUARD

    from ge_api.routers import live as live_router
    from ge_api.services.identity import DatabasePrincipalRepository
    from ge_api.services.live_changes import LIVE_CHANNEL, LiveWakes
    from ge_api.services.model_catalogs import user_listed_catalog
    from ge_api.services.task_share_invalidation import TaskShareAuthorizationListener
    from ge_api.services.worker_wakes import WorkerWakes
    from ge_core.models.model_providers import MODEL_PROVIDERS
    from ge_worker import cli_model_listing as listing

    credential_id = await _seed(
        sessions,
        store,
        harness="google",
        version="*",
        provider=CredentialProvider.GOOGLE,
        kind=CredentialKind.API_KEY,
        secret="google-test-key-for-live-retry",
        request=False,
    )
    retry_started, release = asyncio.Event(), asyncio.Event()
    stop = asyncio.Event()
    calls = 0

    async def respond(_request: httpx.Request) -> httpx.Response:
        """Hold the claimed retry so only its result write remains ahead."""
        nonlocal calls
        calls += 1
        if calls == 1:
            raise httpx.ReadTimeout("simulated timeout")
        assert calls == 2
        retry_started.set()
        await release.wait()
        return httpx.Response(
            200,
            json={
                "models": [
                    {
                        "name": "models/gemini-3.1-pro",
                        "supportedGenerationMethods": ["generateContent"],
                    }
                ]
            },
        )

    wakes = WorkerWakes()
    wakes.resync()
    monkeypatch.setattr(listing, "worker_wakes", wakes)
    original_wait = listing._wait_for_listing_change

    async def wait_until_idle(changed, stop_event, delay):
        """Use real retry deadlines and stop once the successful request drains."""
        if delay is None:
            stop.set()
            return
        await original_wait(changed, stop_event, delay)

    monkeypatch.setattr(listing, "_wait_for_listing_change", wait_until_idle)
    live = LiveWakes()
    monkeypatch.setattr(live_router, "live_wakes", live)
    listener = TaskShareAuthorizationListener(
        isolated_engine.url.render_as_string(hide_password=False),
        channels={LIVE_CHANNEL: live.receive},
    )
    frames = None
    cli = FakeCli(tmp_path, "exit 99", "never")
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as api:
        deps = _deps(isolated_engine, store, tmp_path, cli, api)

        async def drain():
            """Run the durable production sweep, including its failure-only retry."""
            return await run_listing_sweep(deps, limit=1)

        consumer = asyncio.create_task(
            listing.run_listing_consumer(sessions, drain, stop)
        )
        try:
            await asyncio.wait_for(retry_started.wait(), HANG_GUARD)
            async with sessions() as session:
                credential = await session.get(UserCredential, credential_id)
                failed = await user_listed_catalog(
                    session, MODEL_PROVIDERS["google"], credential, version=None
                )
                viewer = await DatabasePrincipalRepository.read_principal(
                    session, "lister"
                )
            assert failed.freshness == "unavailable"
            assert failed.reason == "provider_timeout"
            assert failed.observed_at is None
            assert viewer is not None
            # LISTEN starts after the retry claim: earlier queue or failure writes
            # cannot satisfy the success assertion.
            await listener.start()
            assert listener.connected
            request = Request(
                {
                    "type": "http",
                    "method": "GET",
                    "path": "/live/stream",
                    "headers": [],
                    "app": SimpleNamespace(
                        state=SimpleNamespace(sessionmaker=sessions)
                    ),
                },
                receive=AsyncMock(return_value={"type": "http.request", "body": b""}),
            )
            response = await live_router.stream_changes(
                request, viewer, s=["listings:lister", "listings:other"]
            )
            frames = aiter(response.body_iterator)
            assert await asyncio.wait_for(anext(frames), HANG_GUARD) == (
                'event: ready\ndata: ["listings:lister"]\n\n'
            )
            release.set()
            frame = await asyncio.wait_for(anext(frames), HANG_GUARD)
            assert frame == 'data: ["listings:lister"]\n\n'
            await asyncio.wait_for(consumer, HANG_GUARD)
            async with sessions() as session:
                credential = await session.get(UserCredential, credential_id)
                recovered = await user_listed_catalog(
                    session, MODEL_PROVIDERS["google"], credential, version=None
                )
                row = await read_listing(session, user_id="lister", harness="google")
            assert calls == 2
            assert recovered.freshness == "fresh" and recovered.reason is None
            assert [model.provider_model_id for model in recovered.models] == [
                "gemini-3.1-pro"
            ]
            assert row.requested == []
            print("RETRY_SUCCESS_SSE=" + json.dumps({"calls": calls, "frame": frame}))
        finally:
            release.set()
            stop.set()
            try:
                await asyncio.wait_for(consumer, HANG_GUARD)
            finally:
                if frames is not None:
                    await frames.aclose()
                await listener.close()


async def test_a_crashed_retry_is_not_mistaken_for_a_returned_provider_failure(
    isolated_engine, sessions, store, tmp_path
) -> None:
    """A failed first try followed by an expired lease ends as a timeout."""
    from ge_api.services.user_cli_models import renew_listing_lease
    from ge_worker.cli_model_listing import ListingProviderUnavailable

    credential_id = await _seed(
        sessions,
        store,
        harness="google",
        version="*",
        provider=CredentialProvider.GOOGLE,
        kind=CredentialKind.API_KEY,
        secret="google-test-key-for-expired-retry",
        request=False,
    )
    cli = FakeCli(tmp_path, "exit 99", "never")
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _request: httpx.Response(503))
    ) as api:
        deps = _deps(isolated_engine, store, tmp_path, cli, api)
        with pytest.raises(ListingProviderUnavailable) as failed:
            await run_listing_sweep(deps, limit=1)
        [first] = failed.value.claims
        async with sessions() as session, session.begin():
            await renew_listing_lease(session, claim=first, lease=timedelta(seconds=-1))
        async with sessions() as session, session.begin():
            [second] = await claim_listings(
                session, lease=timedelta(seconds=-1), limit=1
            )
        assert second.attempts == 2
        await run_listing_sweep(deps, limit=1)
    async with sessions() as session:
        row = await read_listing(session, user_id="lister", harness="google")
    assert row.requested == []
    assert row.versions["*"][str(credential_id)]["reason"] == "listing_timed_out"


async def test_retry_backoff_survives_the_workers_own_queue_notifications(
    isolated_engine, sessions, store, tmp_path, monkeypatch
) -> None:
    """Committed lease changes must not reset the next provider-failure delay."""
    from test_cli_listing_events import HANG_GUARD

    from ge_api.services.task_share_invalidation import TaskShareAuthorizationListener
    from ge_api.services.worker_wakes import QUEUE_CHANNEL, WorkerWakes
    from ge_worker import cli_model_listing as listing

    await _seed(
        sessions,
        store,
        harness="google",
        version="*",
        provider=CredentialProvider.GOOGLE,
        kind=CredentialKind.API_KEY,
        secret="google-test-key-for-notices",
        request=False,
    )
    wakes = WorkerWakes()
    monkeypatch.setattr(listing, "worker_wakes", wakes)
    listener = TaskShareAuthorizationListener(
        isolated_engine.url.render_as_string(hide_password=False),
        channels={QUEUE_CHANNEL: wakes.receive},
        on_reconnect=(wakes.resync,),
        on_disconnect=(wakes.disconnect,),
    )
    stop = asyncio.Event()
    delays = []
    leases = []
    original_wait = listing._wait_for_listing_change
    original_renew = listing.renew_listing_lease

    async def observe_renew(*args, **kwargs):
        """Capture the requested lease before it becomes a running deadline."""
        leases.append(kwargs["lease"].total_seconds())
        return await original_renew(*args, **kwargs)

    monkeypatch.setattr(listing, "renew_listing_lease", observe_renew)

    async def observe_wait(changed, stop_event, delay):
        """Record actual waits and stop when the completed queue goes idle."""
        delays.append(delay)
        if delay is None:
            stop.set()
            return
        await original_wait(changed, stop_event, delay)

    monkeypatch.setattr(listing, "_wait_for_listing_change", observe_wait)
    cli = FakeCli(tmp_path, "exit 99", "never")
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _request: httpx.Response(503))
    ) as api:
        deps = _deps(isolated_engine, store, tmp_path, cli, api)

        async def drain():
            """Run the real queue sweep."""
            return await run_listing_sweep(deps, limit=2)

        await listener.start()
        assert listener.connected
        wakes.resync()
        try:
            await asyncio.wait_for(
                listing.run_listing_consumer(sessions, drain, stop), HANG_GUARD
            )
        finally:
            await listener.close()
    assert leases == [1.0, 2.0]
    assert any(delay is not None and 0 < delay <= 1 for delay in delays)
    assert any(delay is not None and 1 < delay <= 2 for delay in delays)


async def test_refresh_during_retry_lease_is_not_lost(
    isolated_engine, sessions, store, tmp_path
) -> None:
    """A user Refresh queues a separate request even while a retry holds a lease."""
    from ge_api.services.user_cli_models import renew_listing_lease
    from ge_worker.cli_model_listing import ListingProviderUnavailable

    credential_id = await _seed(
        sessions,
        store,
        harness="google",
        version="*",
        provider=CredentialProvider.GOOGLE,
        kind=CredentialKind.API_KEY,
        secret="google-test-key-for-refresh-during-retry",
        request=False,
    )
    calls = []

    def respond(_request: httpx.Request) -> httpx.Response:
        """Fail once then return a real provider-shaped list."""
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(503)
        return httpx.Response(
            200,
            json={
                "models": [
                    {
                        "name": "models/gemini-3.1-pro",
                        "supportedGenerationMethods": ["generateContent"],
                    }
                ]
            },
        )

    cli = FakeCli(tmp_path, "exit 99", "never")
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as api:
        deps = _deps(isolated_engine, store, tmp_path, cli, api)
        with pytest.raises(ListingProviderUnavailable) as failed:
            await run_listing_sweep(deps, limit=1)
        [claim] = failed.value.claims
        async with sessions() as session, session.begin():
            assert await request_listing(
                session,
                user_id="lister",
                harness="google",
                kind=CredentialKind.API_KEY,
                version="*",
                asked=credential_id,
                sign_in=credential_id,
            )
        async with sessions() as session:
            row = await read_listing(session, user_id="lister", harness="google")
            assert len(row.requested) == 2
        async with sessions() as session, session.begin():
            await renew_listing_lease(session, claim=claim, lease=timedelta(seconds=-1))
        assert await run_listing_sweep(deps, limit=1) == 1
        async with sessions() as session:
            row = await read_listing(session, user_id="lister", harness="google")
            assert len(row.requested) == 1
        assert await run_listing_sweep(deps, limit=1) == 1
    async with sessions() as session:
        row = await read_listing(session, user_id="lister", harness="google")
    assert row.requested == []
    assert len(calls) == 3


async def test_start_pass_recovers_a_worker_that_died_holding_a_retry_lease(
    isolated_engine, sessions, store, tmp_path
) -> None:
    """A restarted worker keeps the old request and claims it after its lease ends."""
    from ge_api.services.user_cli_models import (
        renew_listing_lease,
        request_unlisted_groups,
    )
    from ge_worker.cli_model_listing import ListingProviderUnavailable

    await _seed(
        sessions,
        store,
        harness="google",
        version="*",
        provider=CredentialProvider.GOOGLE,
        kind=CredentialKind.API_KEY,
        secret="google-test-key-for-worker-restart",
        request=False,
    )
    calls = []

    def respond(_request: httpx.Request) -> httpx.Response:
        """The provider becomes available after the worker restart."""
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(503)
        return httpx.Response(
            200,
            json={
                "models": [
                    {
                        "name": "models/gemini-3.1-pro",
                        "supportedGenerationMethods": ["generateContent"],
                    }
                ]
            },
        )

    cli = FakeCli(tmp_path, "exit 99", "never")
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as api:
        deps = _deps(isolated_engine, store, tmp_path, cli, api)
        with pytest.raises(ListingProviderUnavailable) as failed:
            await run_listing_sweep(deps, limit=1)
        [claim] = failed.value.claims
        async with sessions() as session, session.begin():
            assert await request_unlisted_groups(session, baked={"google": "*"}) == 0
        assert await run_listing_sweep(deps, limit=1) == 0
        async with sessions() as session, session.begin():
            await renew_listing_lease(session, claim=claim, lease=timedelta(seconds=-1))
        assert await run_listing_sweep(deps, limit=1) == 1
    async with sessions() as session:
        row = await read_listing(session, user_id="lister", harness="google")
    assert row.requested == []
    assert len(calls) == 2


@pytest.mark.parametrize(
    ("outcome", "expected_reason", "expected_models"),
    [
        ("empty", "invalid_response", []),
        ("refused", "credential_unusable", []),
        ("unavailable", "provider_unavailable", ["gemini-old"]),
        ("success", None, ["gemini-new"]),
    ],
)
async def test_a_replaced_direct_key_keeps_old_models_only_until_a_definite_result(
    isolated_engine,
    sessions,
    store,
    tmp_path,
    outcome,
    expected_reason,
    expected_models,
):
    """A replacement preserves the old list until its own result is definite."""
    from ge_api.services.credentials import replace_credential_secret
    from ge_api.services.model_catalogs import user_listed_catalog
    from ge_core.models.model_providers import MODEL_PROVIDERS

    key = await _seed(
        sessions,
        store,
        harness="google",
        version="*",
        provider=CredentialProvider.GOOGLE,
        kind=CredentialKind.API_KEY,
        secret="AIza" + "Old8mYw" * 5,
        request=False,
    )
    calls = []

    def respond(_request: httpx.Request) -> httpx.Response:
        """The initial key lists old models; the replacement has the chosen result."""
        calls.append(1)
        if len(calls) == 1:
            model = "gemini-old"
        elif outcome == "refused":
            return httpx.Response(401)
        elif outcome == "unavailable":
            return httpx.Response(503)
        else:
            model = "embedding-only" if outcome == "empty" else "gemini-new"
        methods = ["embedContent"] if model == "embedding-only" else ["generateContent"]
        return httpx.Response(
            200,
            json={
                "models": [
                    {
                        "name": f"models/{model}",
                        "supportedGenerationMethods": methods,
                    }
                ]
            },
        )

    cli = FakeCli(tmp_path, "exit 99", "never")
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as api:
        deps = _deps(isolated_engine, store, tmp_path, cli, api)
        assert await run_listing_sweep(deps, limit=1) == 1
        async with sessions() as session, session.begin():
            await replace_credential_secret(
                session,
                store,
                credential_id=key,
                user_id="lister",
                secret="AIza" + "New8mYw" * 5,
                salt=SALT,
            )
        async with sessions() as session:
            row = await read_listing(session, user_id="lister", harness="google")
            assert [m["id"] for m in row.versions["*"][str(key)]["models"]] == [
                "gemini-old"
            ]
        if outcome == "unavailable":
            from ge_worker.cli_model_listing import ListingProviderUnavailable

            with pytest.raises(ListingProviderUnavailable):
                await run_listing_sweep(deps, limit=1)
        else:
            assert await run_listing_sweep(deps, limit=1) == 1
    async with sessions() as session:
        credential = await session.get(UserCredential, key)
        catalog = await user_listed_catalog(
            session, MODEL_PROVIDERS["google"], credential, version=None
        )
        row = await read_listing(session, user_id="lister", harness="google")
        assert [
            model["id"] for model in row.versions["*"][str(key)]["models"]
        ] == expected_models
    assert catalog.reason == expected_reason
    assert [model.provider_model_id for model in catalog.models] == expected_models
    assert len(calls) == 2


@pytest.mark.parametrize("stale_result", ["empty", "success"])
async def test_an_old_keys_failed_listing_cannot_decide_its_replacement(
    isolated_engine, sessions, store, tmp_path, stale_result
):
    """An old in-flight outcome cannot decide the replacement's listing."""
    from ge_api.services.credentials import replace_credential_secret
    from ge_api.services.user_cli_models import request_sign_in_listings

    key = await _seed(
        sessions,
        store,
        harness="google",
        version="*",
        provider=CredentialProvider.GOOGLE,
        kind=CredentialKind.API_KEY,
        secret="AIza" + "Old8mYw" * 5,
        request=False,
    )
    started, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def respond(_request: httpx.Request) -> httpx.Response:
        """Pause the old key's second listing until its replacement commits."""
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(
                200,
                json={
                    "models": [
                        {
                            "name": "models/gemini-old",
                            "supportedGenerationMethods": ["generateContent"],
                        }
                    ]
                },
            )
        started.set()
        await release.wait()
        if stale_result == "success":
            return httpx.Response(
                200,
                json={
                    "models": [
                        {
                            "name": "models/gemini-stale",
                            "supportedGenerationMethods": ["generateContent"],
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "models": [
                    {
                        "name": "models/embedding-only",
                        "supportedGenerationMethods": ["embedContent"],
                    }
                ]
            },
        )

    cli = FakeCli(tmp_path, "exit 99", "never")
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as api:
        deps = _deps(isolated_engine, store, tmp_path, cli, api)
        assert await run_listing_sweep(deps, limit=1) == 1
        async with sessions() as session, session.begin():
            await request_sign_in_listings(
                session,
                user_id="lister",
                credential_id=key,
                provider=CredentialProvider.GOOGLE,
                kind=CredentialKind.API_KEY,
            )
        running = asyncio.create_task(run_listing_sweep(deps, limit=1))
        await started.wait()
        try:
            async with sessions() as session, session.begin():
                await replace_credential_secret(
                    session,
                    store,
                    credential_id=key,
                    user_id="lister",
                    secret="AIza" + "New8mYw" * 5,
                    salt=SALT,
                )
        finally:
            release.set()
        await running
    async with sessions() as session:
        row = await read_listing(session, user_id="lister", harness="google")
    assert [model["id"] for model in row.versions["*"][str(key)]["models"]] == [
        "gemini-old"
    ]
    assert row.requested


async def test_refresh_of_a_waiting_old_request_lists_each_key_once(
    isolated_engine, sessions, store, tmp_path
):
    """A Refresh covered by an old request does not duplicate provider calls."""
    secrets = ("google-old-ask-key-a", "google-old-ask-key-b")
    ids = [
        await _seed(
            sessions,
            store,
            harness="google",
            version="*",
            provider=CredentialProvider.GOOGLE,
            kind=CredentialKind.API_KEY,
            secret=secret,
            label=f"old ask {index}",
            request=False,
        )
        for index, secret in enumerate(secrets)
    ]
    async with sessions() as session, session.begin():
        row = await read_listing(session, user_id="lister", harness="google")
        old = {
            key: value for key, value in row.requested[0].items() if key != "sign_in"
        }
        old["asked"] = [str(key) for key in ids]
        row.requested = [old]
        await session.flush()
        assert (
            await request_listing(
                session,
                user_id="lister",
                harness="google",
                kind=CredentialKind.API_KEY,
                version="*",
                asked=ids[0],
                sign_in=ids[0],
            )
            is False
        )
    calls = []

    def respond(request):
        """Count the exact key used by each real provider listing."""
        calls.append(request.headers["x-goog-api-key"])
        return httpx.Response(
            200,
            json={
                "models": [
                    {
                        "name": "models/gemini-3.1-pro",
                        "supportedGenerationMethods": ["generateContent"],
                    }
                ]
            },
        )

    cli = FakeCli(tmp_path, "exit 99", "never")
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as api:
        deps = _deps(isolated_engine, store, tmp_path, cli, api)
        assert await run_listing_sweep(deps, limit=1) == 1
        assert await run_listing_sweep(deps, limit=1) == 1
        assert await run_listing_sweep(deps, limit=1) == 0
    assert sorted(calls) == sorted(secrets)


@pytest.mark.parametrize("failure", [429, "timeout"])
async def test_rate_limit_and_timeout_signal_a_retry(
    isolated_engine, sessions, store, tmp_path, failure
):
    """The real HTTP adapter sends transient failures to the worker retry."""
    from ge_worker.cli_model_listing import ListingProviderUnavailable

    await _seed(
        sessions,
        store,
        harness="google",
        version="*",
        provider=CredentialProvider.GOOGLE,
        kind=CredentialKind.API_KEY,
        secret="google-retry-check",
        request=False,
    )

    def respond(_request):
        """Simulate the provider rate limit or network timeout."""
        if failure == "timeout":
            raise httpx.ReadTimeout("simulated timeout")
        return httpx.Response(failure)

    cli = FakeCli(tmp_path, "exit 99", "never")
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as api:
        deps = _deps(isolated_engine, store, tmp_path, cli, api)
        with pytest.raises(ListingProviderUnavailable):
            await run_listing_sweep(deps, limit=1)


async def test_rate_limited_refresh_keeps_stored_model_selectable(
    isolated_engine, sessions, store, tmp_path
):
    """A failed refresh shows its 429 while retaining the saved key's model."""
    from ge_api.services.agents import _own_key_route
    from ge_api.services.model_catalogs import user_listed_catalog
    from ge_api.services.user_cli_models import request_listing
    from ge_core.models.model_providers import MODEL_PROVIDERS
    from ge_worker.cli_model_listing import ListingProviderUnavailable

    key = await _seed(
        sessions,
        store,
        harness="google",
        version="*",
        provider=CredentialProvider.GOOGLE,
        kind=CredentialKind.API_KEY,
        secret="google-refresh-retry",
        request=False,
    )
    calls = []

    def respond(_request):
        """Return a model once, then a provider rate limit."""
        calls.append(1)
        if len(calls) > 1:
            return httpx.Response(429)
        return httpx.Response(
            200,
            json={
                "models": [
                    {
                        "name": "models/gemini-old",
                        "supportedGenerationMethods": ["generateContent"],
                    }
                ]
            },
        )

    cli = FakeCli(tmp_path, "exit 99", "never")
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as api:
        deps = _deps(isolated_engine, store, tmp_path, cli, api)
        assert await run_listing_sweep(deps, limit=1) == 1
        async with sessions() as session, session.begin():
            await request_listing(
                session,
                user_id="lister",
                harness="google",
                kind=CredentialKind.API_KEY,
                version="*",
                asked=key,
                sign_in=key,
            )
        with pytest.raises(ListingProviderUnavailable):
            await run_listing_sweep(deps, limit=1)
    async with sessions() as session:
        credential = await session.get(UserCredential, key)
        catalog = await user_listed_catalog(
            session, MODEL_PROVIDERS["google"], credential, version=None
        )
        route = _own_key_route(credential, catalog)
        row = await read_listing(session, user_id="lister", harness="google")
    assert [model.provider_model_id for model in catalog.models] == ["gemini-old"]
    assert catalog.reason == "provider_rate_limited"
    assert route.catalog.choices == ["google/gemini-old"]
    assert route.catalog.reason == "provider_rate_limited"
    assert row.requested[0]["last_failure"] == "provider_rate_limited"


async def test_one_users_outage_does_not_delay_other_users(
    isolated_engine, sessions, store, tmp_path, monkeypatch
):
    """Fresh requests are drained while failures wait on their own retry leases."""
    from test_cli_listing_events import HANG_GUARD

    from ge_api.services.worker_wakes import WorkerWakes
    from ge_worker import cli_model_listing as listing

    secrets = ("google-user-a", "google-user-b", "google-user-c")
    for index, secret in enumerate(secrets):
        await _seed(
            sessions,
            store,
            harness="google",
            version="*",
            provider=CredentialProvider.GOOGLE,
            kind=CredentialKind.API_KEY,
            user_id=f"retry-user-{index}",
            secret=secret,
            request=False,
        )
    calls = []
    attempts = {secret: 0 for secret in secrets}

    def respond(request):
        """Fail the first try for two users; the third always succeeds."""
        secret = request.headers["x-goog-api-key"]
        calls.append(secret)
        attempts[secret] += 1
        if secret != secrets[2] and attempts[secret] == 1:
            return httpx.Response(503)
        return httpx.Response(
            200,
            json={
                "models": [
                    {
                        "name": "models/gemini-pro",
                        "supportedGenerationMethods": ["generateContent"],
                    }
                ]
            },
        )

    wakes = WorkerWakes()
    wakes.resync()
    monkeypatch.setattr(listing, "worker_wakes", wakes)
    stop = asyncio.Event()
    original_wait = listing._wait_for_listing_change
    original_renew = listing.renew_listing_lease
    retry_leases = {}

    async def observe_renew(*args, **kwargs):
        """Record the actual lease requested for each user's failed claim."""
        retry_leases[kwargs["claim"].user_id] = kwargs["lease"].total_seconds()
        return await original_renew(*args, **kwargs)

    monkeypatch.setattr(listing, "renew_listing_lease", observe_renew)

    async def observe_wait(changed, stop_event, delay):
        """All three users must have had their first try before any sleep."""
        if delay is None:
            stop.set()
            return
        assert set(calls) == set(secrets)
        await original_wait(changed, stop_event, delay)

    monkeypatch.setattr(listing, "_wait_for_listing_change", observe_wait)
    cli = FakeCli(tmp_path, "exit 99", "never")
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as api:
        deps = _deps(isolated_engine, store, tmp_path, cli, api)

        async def drain():
            """Use the real durable single-claim sweep."""
            return await run_listing_sweep(deps, limit=1)

        await asyncio.wait_for(
            listing.run_listing_consumer(sessions, drain, stop), HANG_GUARD
        )
    assert attempts == {secrets[0]: 2, secrets[1]: 2, secrets[2]: 1}
    assert set(calls[:3]) == set(secrets)
    assert retry_leases == {"retry-user-0": 1.0, "retry-user-1": 1.0}
