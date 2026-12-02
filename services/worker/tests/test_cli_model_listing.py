"""The main VM's listing sweep (plan U6): claim requested listings, run the real
CLI's recorded behavior in a fake binary, and write each sign-in's entry."""

from __future__ import annotations

import base64
import json
import shlex
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import httpx
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.db.tables import HarnessReleaseRow, User
from ge_api.services.credentials import register_credential
from ge_api.services.user_cli_models import (
    request_listing,
)
from ge_core.adapters.local_secrets import LocalFileSecretStore
from ge_core.credentials.oauth_refresh import jwt_expiry
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.models.user import Role
from ge_worker.cli_model_listing import (
    ListingDeps,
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


def test_listing_requests_have_no_periodic_housekeeping_schedule() -> None:
    """Committed requests wake the consumer rather than a thirty-second Schedule."""
    from ge_worker.schedules import housekeeping
    from ge_worker.settings import WorkerSettings

    rows = {row.schedule_id: row for row in housekeeping(WorkerSettings())}
    assert "cli-model-listing" not in rows
    assert all(row.method != "list_cli_models" for row in rows.values())
