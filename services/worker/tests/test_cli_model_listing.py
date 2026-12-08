"""The main VM's listing sweep (plan U6): claim requested listings, run the real
CLI's recorded behavior in a fake binary, and write each sign-in's entry."""

from __future__ import annotations

import base64
import json
from contextlib import asynccontextmanager
from dataclasses import replace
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
from ge_core.adapters.direct_openrouter_gateway import DirectOpenRouterGateway
from ge_core.adapters.local_secrets import LocalFileSecretStore
from ge_core.cli_listing import ListingCause, listing_row
from ge_core.credentials.oauth_refresh import jwt_expiry
from ge_core.models.credential import (
    CredentialHealth,
    CredentialKind,
    CredentialProvider,
)
from ge_core.models.user import Role
from ge_core.ports.model_gateway import (
    CatalogFreshness,
    CatalogModel,
    CatalogUnavailableReason,
    FreshnessRequirement,
    ModelCatalog,
)
from ge_worker.cli_model_listing import (
    ListingDeps,
    _list,
    _read_sign_in,
    _Started,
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
        gateway_for=lambda: pytest.fail("unexpected gateway listing"),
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

    async def refresh(credential):
        """The replacement's expiry is read with its current secret."""
        credential.secret_ref = ref
        credential.expires_at = datetime.now(UTC) - timedelta(days=1)

    session.refresh = AsyncMock(side_effect=refresh)
    session.scalar = AsyncMock(
        side_effect=[
            SimpleNamespace(
                credential_id=uuid4(),
                secret_ref="file:" + "0" * 32,
                revoked_at=None,
                provider=CredentialProvider.OPENROUTER,
                kind=CredentialKind.API_KEY,
                expires_at=None,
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
    assert started.health is CredentialHealth.EXPIRED


def test_listing_requests_have_no_periodic_housekeeping_schedule() -> None:
    """Committed requests wake the consumer rather than a thirty-second Schedule."""
    from ge_worker.schedules import housekeeping
    from ge_worker.settings import WorkerSettings

    rows = {row.schedule_id: row for row in housekeeping(WorkerSettings())}
    assert "cli-model-listing" not in rows
    assert all(row.method != "list_cli_models" for row in rows.values())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure", [None, "credential_unusable", "provider_timeout", "echo", "empty"]
)
async def test_public_provider_worker_lists_the_claimed_key(failure):
    """The worker uses a fresh gateway and stores only safe account results."""

    key = uuid4()
    secret = "fake-key-never-render"
    reason = (
        CatalogUnavailableReason(failure)
        if failure in {"credential_unusable", "provider_timeout"}
        else None
    )
    model = CatalogModel("vendor/model", "openrouter/vendor/model", "Model")
    if failure == "echo":
        model = replace(model, display_name=secret)
    catalog = ModelCatalog(
        provider=CredentialProvider.OPENROUTER,
        credential_id=key,
        endpoint="openrouter",
        freshness=CatalogFreshness.UNAVAILABLE if reason else CatalogFreshness.FRESH,
        models=() if reason or failure == "empty" else (model,),
        observed_at=None,
        fresh_until=None,
        stale_until=None,
        reason=reason,
    )
    gateway = SimpleNamespace(list_models=AsyncMock(return_value=catalog))
    deps = SimpleNamespace(gateway_for=MagicMock(return_value=gateway))
    row = listing_row("openrouter")
    assert row is not None
    result = await _list(
        deps,
        row,
        None,
        key,
        CredentialKind.API_KEY,
        _Started(secret, "vault:key", CredentialHealth.UNKNOWN),
        owner_id="lister",
    )
    deps.gateway_for.assert_called_once_with()
    ref, freshness = gateway.list_models.await_args.args
    assert (ref.credential_id, ref.owner_id, ref.secret_ref) == (
        key,
        "lister",
        "vault:key",
    )
    assert freshness is FreshnessRequirement.ADMISSION_FRESH
    if failure is None:
        assert result.models == (model,) and result.reason is None
    elif failure in {"echo", "empty"}:
        assert result.models == ()
        assert result.reason is CatalogUnavailableReason.INVALID_RESPONSE
    else:
        assert result.reason is reason and result.models == ()
        if reason is CatalogUnavailableReason.CREDENTIAL_UNUSABLE:
            assert result.cause is ListingCause.PROVIDER_REFUSED


async def test_expired_openrouter_listing_does_not_reach_the_provider() -> None:
    """Carry the key's health from its row into the gateway's existing refusal."""
    key = uuid4()
    credential = SimpleNamespace(
        credential_id=key,
        provider=CredentialProvider.OPENROUTER,
        kind=CredentialKind.API_KEY,
        expires_at=datetime.now(UTC) - timedelta(days=1),
        revoked_at=None,
        secret_ref="vault:key",
    )
    store = SimpleNamespace(get=AsyncMock(return_value="fake-key-never-render"))
    session = SimpleNamespace(scalar=AsyncMock(return_value=credential))

    @asynccontextmanager
    async def sessions():  # noqa: ANN202
        """The mocked session."""
        yield session

    started = await _read_sign_in(
        sessions, store, SimpleNamespace(user_id="lister"), key
    )
    assert started is not None
    transport = SimpleNamespace(
        get=AsyncMock(side_effect=AssertionError("provider fetch"))
    )
    resolver = SimpleNamespace(resolve=AsyncMock(return_value=("93.184.216.34",)))
    gateway = DirectOpenRouterGateway(
        secret_store=store,
        base_url="https://openrouter.example",
        transport=transport,
        resolver=resolver,
    )
    deps = SimpleNamespace(gateway_for=lambda: gateway)
    row = listing_row("openrouter")
    assert row is not None
    result = await _list(
        deps, row, None, key, CredentialKind.API_KEY, started, owner_id="lister"
    )
    assert result.reason is CatalogUnavailableReason.CREDENTIAL_UNUSABLE
    assert result.cause is None
    resolver.resolve.assert_not_awaited()
    transport.get.assert_not_awaited()
