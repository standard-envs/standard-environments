"""The main VM's listing sweep (plan U6): claim requested listings, run the real
CLI's recorded behavior in a fake binary, and write each sign-in's entry."""

from __future__ import annotations

import asyncio
import base64
import json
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
from ge_core.credentials.oauth_refresh import jwt_expiry
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.models.user import Role
from ge_worker.cli_model_listing import ListingDeps, run_listing_sweep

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
AGY_ARTIFACT = {
    "url": "https://github.com/google-antigravity/antigravity-cli/releases/download/"
    "1.2.14/agy_cli_linux_x64.tar.gz",
    "digest": "sha256:68cf4d221cb62e0289245439d3d37f599bdc8e0c4e1e3dae03f326463a0c26dc",
    "member": "antigravity",
}
CODEX_ARTIFACT = {
    "url": "https://registry.npmjs.org/@openai/codex/-/codex-0.159.3-linux-x64.tgz",
    "digest": "sha512:" + "c" * 128,
    "member": "package/vendor/x86_64-unknown-linux-musl/bin/codex",
}


def _jwt(exp: int) -> str:
    def part(obj: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")

    return f"{part({'alg': 'none'})}.{part({'exp': exp})}.sig"


def _codex_auth(refresh_token: str = "rt-seeded") -> str:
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
    """Stands in for `install_release`: records each install and hands back a
    script that replays `listing` for any argv but `--version`."""

    def __init__(self, tmp_path: Path, listing: str, version: str) -> None:
        self.calls: list[tuple[str, str, dict]] = []
        self.path = tmp_path / "bin" / "cli"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(
            "#!/bin/sh\n"
            f'if [ "$1" = "--version" ]; then echo {shlex.quote(version)}; exit 0; fi\n'
            f"{listing}\n"
        )
        self.path.chmod(0o755)

    def __call__(self, row, *, version, artifact, data_dir, fetch=None) -> Path:
        self.calls.append((row.harness, version, dict(artifact)))
        return self.path


def _agy_listing(*, delay: float = 0) -> str:
    tsv = FIXTURES / "agy-1.2.14-models.tsv"
    sleep = f"sleep {delay}\n" if delay else ""
    return (
        f"{sleep}"
        'test -s "$HOME/.gemini/antigravity-cli/antigravity-oauth-token" || exit 9\n'
        f"cat {shlex.quote(str(tsv))}"
    )


@pytest.fixture
def sessions(isolated_engine):
    return async_sessionmaker(isolated_engine, expire_on_commit=False)


@pytest.fixture
def store(tmp_path) -> LocalFileSecretStore:
    return LocalFileSecretStore(tmp_path / "vault")


@pytest.fixture
async def http():
    def refuse(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected request to {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(refuse)) as client:
        yield client


def _deps(isolated_engine, store, tmp_path, install, http) -> ListingDeps:
    return ListingDeps(
        engine=isolated_engine,
        store=store,
        data_dir=tmp_path / "data",
        home_root=tmp_path / "homes",
        http=http,
        install=install,
    )


async def _seed(
    sessions,
    store,
    *,
    harness: str,
    version: str,
    artifact: dict | None,
    provider: CredentialProvider,
    secret: str,
    user_id: str = "lister",
    request: bool = True,
) -> UUID:
    async with sessions() as session, session.begin():
        if await session.get(User, user_id) is None:
            session.add(User(user_id=user_id, role=Role.CONTRIBUTOR))
            await session.flush()
        credential = await register_credential(
            session,
            store,
            user_id=user_id,
            provider=provider,
            kind=CredentialKind.OAUTH_SUBSCRIPTION,
            secret=secret,
            salt=SALT,
            label=f"{harness} sign-in",
            # As registration records it: the access token's own expiry.
            expires_at=_access_expiry(secret),
        )
        if artifact is not None:
            now = datetime.now(UTC)
            session.add(
                HarnessReleaseRow(
                    harness=harness,
                    version=version,
                    published_at=now,
                    source="test",
                    first_seen_at=now,
                    last_seen_at=now,
                    artifact=artifact,
                )
            )
        if request:
            await request_listing(
                session,
                user_id=user_id,
                harness=harness,
                credential_id=credential.credential_id,
                version=version,
            )
        return credential.credential_id


async def _agy(sessions, store, **kwargs) -> UUID:
    return await _seed(
        sessions,
        store,
        harness="antigravity-cli",
        version="1.2.14",
        artifact=AGY_ARTIFACT,
        provider=CredentialProvider.ANTIGRAVITY,
        secret=AGY_TOKEN,
        **kwargs,
    )


async def test_one_sweep_lists_a_requested_agy_pair_and_clears_it(
    isolated_engine, sessions, store, tmp_path, http
) -> None:
    credential_id = await _agy(sessions, store)
    cli = FakeCli(tmp_path, _agy_listing(), "1.2.14")

    listed = await run_listing_sweep(
        _deps(isolated_engine, store, tmp_path, cli, http), limit=2, enabled=True
    )

    assert listed == 1
    assert cli.calls == [("antigravity-cli", "1.2.14", AGY_ARTIFACT)]
    async with sessions() as session:
        row = await read_listing(session, user_id="lister", harness="antigravity-cli")
    entry = row.versions["1.2.14"][str(credential_id)]
    assert entry["reason"] is None
    assert entry["reported_version"] == "1.2.14"
    assert entry["models"][0]["id"] == "gemini-3.8-flash-high"
    assert row.requested == []


async def test_with_the_switch_off_a_request_stays_requested(
    isolated_engine, sessions, store, tmp_path, http
) -> None:
    await _agy(sessions, store)
    cli = FakeCli(tmp_path, _agy_listing(), "1.2.14")

    listed = await run_listing_sweep(
        _deps(isolated_engine, store, tmp_path, cli, http), limit=2, enabled=False
    )

    assert listed == 0 and cli.calls == []
    async with sessions() as session:
        row = await read_listing(session, user_id="lister", harness="antigravity-cli")
    assert len(row.requested) == 1


async def test_an_unexpired_lease_is_not_run_again(
    isolated_engine, sessions, store, tmp_path, http
) -> None:
    await _agy(sessions, store)
    async with sessions() as session, session.begin():
        await claim_listings(session, lease=timedelta(minutes=10), limit=5)
    cli = FakeCli(tmp_path, _agy_listing(), "1.2.14")

    listed = await run_listing_sweep(
        _deps(isolated_engine, store, tmp_path, cli, http), limit=2, enabled=True
    )

    assert listed == 0 and cli.calls == []


async def test_a_lease_that_expired_twice_is_recorded_failed(
    isolated_engine, sessions, store, tmp_path, http
) -> None:
    credential_id = await _agy(sessions, store)
    for _ in range(2):
        async with sessions() as session, session.begin():
            await claim_listings(session, lease=timedelta(seconds=-1), limit=5)
    cli = FakeCli(tmp_path, _agy_listing(), "1.2.14")

    await run_listing_sweep(
        _deps(isolated_engine, store, tmp_path, cli, http), limit=2, enabled=True
    )

    assert cli.calls == []
    async with sessions() as session:
        row = await read_listing(session, user_id="lister", harness="antigravity-cli")
    assert row.requested == []
    assert row.versions["1.2.14"][str(credential_id)]["reason"] == "listing_timed_out"


async def test_a_cli_failure_writes_its_reason_and_no_request_remains(
    isolated_engine, sessions, store, tmp_path, http
) -> None:
    credential_id = await _agy(sessions, store)
    stderr = FIXTURES / "agy-1.2.14-models-signed-out.stderr"
    cli = FakeCli(tmp_path, f"cat {shlex.quote(str(stderr))} >&2; exit 1", "1.2.14")

    await run_listing_sweep(
        _deps(isolated_engine, store, tmp_path, cli, http), limit=2, enabled=True
    )

    async with sessions() as session:
        row = await read_listing(session, user_id="lister", harness="antigravity-cli")
    entry = row.versions["1.2.14"][str(credential_id)]
    assert entry["reason"] == "credential_unusable"
    assert entry["models"] == []
    assert row.requested == []


async def test_a_request_for_a_revoked_sign_in_is_dropped_unrun(
    isolated_engine, sessions, store, tmp_path, http
) -> None:
    credential_id = await _agy(sessions, store, request=False)
    async with sessions() as session, session.begin():
        await revoke_credential(
            session, store, credential_id=credential_id, user_id="lister"
        )
        # A reader that enqueued just before the revoke committed.
        await request_listing(
            session,
            user_id="lister",
            harness="antigravity-cli",
            credential_id=credential_id,
            version="1.2.14",
        )
    cli = FakeCli(tmp_path, _agy_listing(), "1.2.14")

    await run_listing_sweep(
        _deps(isolated_engine, store, tmp_path, cli, http), limit=2, enabled=True
    )

    assert cli.calls == []
    async with sessions() as session:
        row = await read_listing(session, user_id="lister", harness="antigravity-cli")
    assert row.requested == [] and row.versions == {}


async def test_a_request_naming_another_users_sign_in_is_dropped_unrun(
    isolated_engine, sessions, store, tmp_path, http
) -> None:
    theirs = await _agy(sessions, store, user_id="owner", request=False)
    async with sessions() as session, session.begin():
        session.add(User(user_id="intruder", role=Role.CONTRIBUTOR))
        await session.flush()
        await request_listing(
            session,
            user_id="intruder",
            harness="antigravity-cli",
            credential_id=theirs,
            version="1.2.14",
        )
    cli = FakeCli(tmp_path, _agy_listing(), "1.2.14")

    await run_listing_sweep(
        _deps(isolated_engine, store, tmp_path, cli, http), limit=2, enabled=True
    )

    assert cli.calls == []
    async with sessions() as session:
        row = await read_listing(session, user_id="intruder", harness="antigravity-cli")
    assert row.requested == [] and row.versions == {}


async def test_a_sign_in_revoked_while_its_listing_runs_gets_no_entry(
    isolated_engine, sessions, store, tmp_path, http
) -> None:
    credential_id = await _agy(sessions, store)
    cli = FakeCli(tmp_path, _agy_listing(delay=1.5), "1.2.14")

    sweep = asyncio.create_task(
        run_listing_sweep(
            _deps(isolated_engine, store, tmp_path, cli, http), limit=2, enabled=True
        )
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
        artifact=CODEX_ARTIFACT,
        provider=CredentialProvider.OPENAI,
        secret=_codex_auth(),
    )
    async with sessions() as session:
        started = (await session.get(UserCredential, credential_id)).secret_ref
    body = FIXTURES / "codex-0.159.3-debug-models-account.json"
    rotated = _codex_auth("rt-rotated-by-cli")
    cli = FakeCli(
        tmp_path,
        'echo {} > "$HOME/.codex/models_cache.json"\n'
        f'printf %s {shlex.quote(rotated)} > "$HOME/.codex/auth.json"\n'
        f"cat {shlex.quote(str(body))}",
        "codex-cli 0.159.3",
    )

    await run_listing_sweep(
        _deps(isolated_engine, store, tmp_path, cli, http), limit=2, enabled=True
    )

    async with sessions() as session:
        credential = await session.get(UserCredential, credential_id)
        row = await read_listing(session, user_id="lister", harness="codex")
    assert credential.secret_ref != started
    stored = json.loads(await store.get(credential.secret_ref))
    assert stored["tokens"]["refresh_token"] == "rt-rotated-by-cli"
    entry = row.versions["0.159.3"][str(credential_id)]
    assert entry["reason"] is None and entry["models"]


async def test_overlapping_sweeps_never_run_one_request_twice(
    isolated_engine, sessions, store, tmp_path, http
) -> None:
    first = await _agy(sessions, store)
    async with sessions() as session, session.begin():
        second = await register_credential(
            session,
            store,
            user_id="lister",
            provider=CredentialProvider.ANTIGRAVITY,
            kind=CredentialKind.OAUTH_SUBSCRIPTION,
            secret=AGY_TOKEN.replace("placeholder-not", "another-placeholder"),
            salt=SALT,
            label="second agy",
        )
        await request_listing(
            session,
            user_id="lister",
            harness="antigravity-cli",
            credential_id=second.credential_id,
            version="1.2.14",
        )
    cli = FakeCli(tmp_path, _agy_listing(delay=0.3), "1.2.14")
    deps = _deps(isolated_engine, store, tmp_path, cli, http)

    counts = await asyncio.gather(
        run_listing_sweep(deps, limit=2, enabled=True),
        run_listing_sweep(deps, limit=2, enabled=True),
    )

    assert sum(counts) == 2
    assert len(cli.calls) == 2
    async with sessions() as session:
        row = await read_listing(session, user_id="lister", harness="antigravity-cli")
    assert set(row.versions["1.2.14"]) == {str(first), str(second.credential_id)}


async def test_claude_lists_over_anthropics_models_api(
    isolated_engine, sessions, store, tmp_path
) -> None:
    credential_id = await _seed(
        sessions,
        store,
        harness="claude-code",
        version="*",
        artifact=None,
        provider=CredentialProvider.ANTHROPIC,
        secret="sk-ant-oat01-" + "A9x_Kd3" * 8,
    )
    body = (FIXTURES / "anthropic-v1-models-oauth-2026-10-01.json").read_bytes()
    cli = FakeCli(tmp_path, "exit 99", "never")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, content=body))
    ) as api:
        await run_listing_sweep(
            _deps(isolated_engine, store, tmp_path, cli, api), limit=2, enabled=True
        )

    assert cli.calls == []
    async with sessions() as session:
        row = await read_listing(session, user_id="lister", harness="claude-code")
    entry = row.versions["*"][str(credential_id)]
    assert entry["reason"] is None
    assert "claude-sonnet-5-5" in {m["id"] for m in entry["models"]}
    assert row.requested == []


async def test_a_version_the_catalog_never_recorded_is_refused_unrun(
    isolated_engine, sessions, store, tmp_path, http
) -> None:
    credential_id = await _seed(
        sessions,
        store,
        harness="antigravity-cli",
        version="9.9.9",
        artifact=None,
        provider=CredentialProvider.ANTIGRAVITY,
        secret=AGY_TOKEN,
    )
    cli = FakeCli(tmp_path, _agy_listing(), "9.9.9")

    await run_listing_sweep(
        _deps(isolated_engine, store, tmp_path, cli, http), limit=2, enabled=True
    )

    assert cli.calls == []
    async with sessions() as session:
        row = await read_listing(session, user_id="lister", harness="antigravity-cli")
    assert row.versions["9.9.9"][str(credential_id)]["reason"] == "listing_unsupported"
    assert row.requested == []


def test_the_sweep_is_a_housekeeping_schedule_every_thirty_seconds() -> None:
    from ge_worker.schedules import housekeeping
    from ge_worker.settings import WorkerSettings

    rows = {row.schedule_id: row for row in housekeeping(WorkerSettings())}
    assert rows["cli-model-listing"].every == timedelta(seconds=30)
    assert rows["cli-model-listing"].method == "list_cli_models"


async def test_the_listing_rows_are_unchanged_by_a_sweep_with_nothing_requested(
    isolated_engine, sessions, store, tmp_path, http
) -> None:
    cli = FakeCli(tmp_path, _agy_listing(), "1.2.14")

    listed = await run_listing_sweep(
        _deps(isolated_engine, store, tmp_path, cli, http), limit=2, enabled=True
    )

    assert listed == 0
    async with sessions() as session:
        count = await session.scalar(sa.text("SELECT count(*) FROM user_cli_models"))
    assert count == 0
