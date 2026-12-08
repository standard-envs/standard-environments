"""The main VM's listing sweep (plan U6): claim requested listings, run the real
CLI's recorded behavior in a fake binary, and write each sign-in's entry."""

from __future__ import annotations

import base64
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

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
    _read_sign_in,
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


def _access_expiry(secret: str) -> datetime | None:
    """A Codex auth.json's access-token expiry; None for any other sign-in."""
    try:
        access = json.loads(secret)["tokens"]["access_token"]
    except (ValueError, KeyError, TypeError):
        return None
    return jwt_expiry(access)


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


async def test_a_listing_reads_what_replaced_the_sign_in_it_loaded(store) -> None:
    """A sign-in replaced after its row was read is listed with what replaced it, and
    the ref a rotated sign-in is published over is the one read."""
    ref = await store.put("new")
    session = MagicMock()
    session.scalar = AsyncMock(
        side_effect=[
            SimpleNamespace(
                credential_id=uuid4(), secret_ref="file:" + "0" * 32, revoked_at=None
            ),
            ref,
        ]
    )

    @asynccontextmanager
    async def sessions():  # noqa: ANN202
        """The mocked session."""
        yield session

    started = await _read_sign_in(
        sessions,  # type: ignore[arg-type]
        store,
        SimpleNamespace(user_id="lister"),  # type: ignore[arg-type]
        uuid4(),
    )

    assert started is not None
    assert (started.secret, started.secret_ref) == ("new", ref)


def test_listing_requests_have_no_periodic_housekeeping_schedule() -> None:
    """Committed requests wake the consumer rather than a thirty-second Schedule."""
    from ge_worker.schedules import housekeeping
    from ge_worker.settings import WorkerSettings

    rows = {row.schedule_id: row for row in housekeeping(WorkerSettings())}
    assert "cli-model-listing" not in rows
    assert all(row.method != "list_cli_models" for row in rows.values())
