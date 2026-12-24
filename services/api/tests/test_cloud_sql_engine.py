"""The engine opens Cloud SQL inside the process when `.env` names an instance."""

from __future__ import annotations

import asyncio
import gc
import logging
import re
import threading
import time
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, NamedTuple

import pytest
from aiohttp import web
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from google.auth import compute_engine
from google.auth import credentials as auth_credentials
from google.auth.compute_engine import _metadata
from google.auth.exceptions import RefreshError
from sqlalchemy import event
from sqlalchemy.util.concurrency import await_only, greenlet_spawn

from ge_api.db import cloud_sql, session
from ge_api.settings import ApiSettings, get_api_settings

#: What the root `.env` carries on a shared-mode checkout (`.env.local.example`).
RUNTIME_URL = "postgresql+asyncpg://ge-dev-runtime%40general-envs-poc-20260824.iam@/ge"
INSTANCE = "general-envs-poc-20260824:us-east1:ge-dev-pg"
RUNTIME_SA = "ge-dev-runtime@general-envs-poc-20260824.iam.gserviceaccount.com"
#: The scope the connector down-scopes to for an IAM database login.
_LOGIN = "https://www.googleapis.com/auth/sqlservice.login"


class _TokenService:
    """A fake Google token endpoint; each call blocks its caller for `delay` seconds, as
    impersonation's synchronous POST does."""

    def __init__(self, delay: float = 0.0, lifetime: timedelta = timedelta(hours=1)):
        """Issue tokens that last `lifetime`, after `delay` seconds each."""
        self.delay = delay
        self.lifetime = lifetime
        self.failure: Exception | None = None
        self.attempts = 0
        self.issued: list[tuple[tuple[str, ...], str]] = []
        self.holders: list[_GoogleCredentials] = []
        #: Each call's thread, and whether `release` let it go before its deadline.
        self.threads: list[int] = []
        self.released: list[bool] = []
        self.started = threading.Event()
        self.release = threading.Event()
        self.release.set()

    def issue(self, holder: _GoogleCredentials) -> None:
        """Block like the real call, then give *holder* a new token for its scopes."""
        self.attempts += 1
        self.threads.append(threading.get_ident())
        self.started.set()
        self.released.append(self.release.wait(timeout=10))
        time.sleep(self.delay)
        if self.failure is not None:
            raise self.failure
        holder.token = f"token-{len(self.issued)}"
        holder.expiry = datetime.now(UTC).replace(tzinfo=None) + self.lifetime
        self.issued.append((tuple(holder.scopes), holder.token))
        self.holders.append(holder)

    def token_for(self, *scopes: str) -> str:
        """The one token issued for exactly *scopes*."""
        (token,) = [token for held, token in self.issued if held == scopes]
        return token

    def age(self, by: timedelta) -> None:
        """Move every issued token's expiry back by *by*, as time passing would."""
        for holder in self.holders:
            assert holder.expiry is not None
            holder.expiry -= by


class _GoogleCredentials(auth_credentials.Scoped, auth_credentials.Credentials):
    """Scoped credentials whose refresh blocks, as `impersonated_credentials` does."""

    def __init__(
        self, service: _TokenService, scopes: Sequence[str] = cloud_sql._SCOPES
    ):
        """Credentials for *scopes* whose refresh asks *service*."""
        super().__init__()
        self._service = service
        self._scopes = list(scopes)

    @property
    def requires_scopes(self) -> bool:
        """False, as impersonated credentials are scoped when built."""
        return False

    def with_scopes(
        self, scopes: Sequence[str], default_scopes: Sequence[str] | None = None
    ) -> _GoogleCredentials:
        """A copy for other scopes, which the connector's down-scope asks for."""
        return _GoogleCredentials(self._service, scopes)

    def refresh(self, request: Any) -> None:
        """Fetch a token from the service, blocking the caller."""
        self._service.issue(self)


def _certificate(subject: str, public_key: Any, signer: Any) -> x509.Certificate:
    """A certificate for *public_key*, valid for an hour, signed by *signer*."""
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, subject)])
    now = datetime.now(UTC)
    return (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "ge-ca")]))
        .public_key(public_key)
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(hours=1))
        .sign(signer, hashes.SHA256())
    )


def _pem(certificate: x509.Certificate) -> str:
    """*certificate* as the Admin API returns it."""
    return certificate.public_bytes(serialization.Encoding.PEM).decode()


@pytest.fixture
async def admin_api() -> AsyncIterator[SimpleNamespace]:
    """A local Cloud SQL Admin API that returns the instance settings and signs the
    connector's public key, so the real refresh path runs up to the dial."""
    authority = ec.generate_private_key(ec.SECP256R1())
    ca = _pem(_certificate("ge-ca", authority.public_key(), authority))
    seen: list[tuple[str, str | None, dict[str, Any] | None]] = []

    async def handle(request: web.Request) -> web.Response:
        """Answer the two calls a connector refresh makes."""
        body = await request.json() if request.method == "POST" else None
        call = request.path.rsplit(":" if body else "/", 1)[-1]
        seen.append((call, request.headers.get("Authorization"), body))
        if call == "connectSettings":
            return web.json_response(
                {
                    "region": "us-east1",
                    "databaseVersion": "POSTGRES_16",
                    "ipAddresses": [{"type": "PRIMARY", "ipAddress": "127.0.0.1"}],
                    "serverCaCert": {"cert": ca},
                }
            )
        assert body is not None
        client = serialization.load_pem_public_key(body["public_key"].encode())
        return web.json_response(
            {"ephemeralCert": {"cert": _pem(_certificate("ge", client, authority))}}
        )

    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", handle)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    host, port = runner.addresses[0][:2]
    try:
        yield SimpleNamespace(endpoint=f"http://{host}:{port}", seen=seen)
    finally:
        await runner.cleanup()


@pytest.fixture
def real_connector(monkeypatch: pytest.MonkeyPatch, admin_api: SimpleNamespace) -> None:
    """Open through the installed connector, pointed at the local Admin API."""
    create = cloud_sql.create_async_connector

    async def pointed(**kwargs: Any) -> Any:
        """The real factory with only the Admin API's address changed."""
        return await create(sqladmin_api_endpoint=admin_api.endpoint, **kwargs)

    monkeypatch.setattr(cloud_sql, "create_async_connector", pointed)


@pytest.fixture
async def metadata_server(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> AsyncIterator[SimpleNamespace]:
    """A local GCE metadata server that `google.auth.default()` finds, as on the VM,
    issuing the attached account's tokens and recording each token request."""
    issued: list[tuple[str | None, str]] = []
    flavors: list[str | None] = []
    google = {"Metadata-Flavor": "Google"}

    async def handle(request: web.Request) -> web.Response:
        """Answer the ping, the project id, the account info and token requests."""
        flavors.append(request.headers.get("Metadata-Flavor"))
        if request.path == "/":
            return web.Response(headers=google)
        if request.path == "/computeMetadata/v1/project/project-id":
            return web.Response(text="general-envs-poc-20260824", headers=google)
        if request.path.endswith("/token"):
            token = f"metadata-token-{len(issued)}"
            issued.append((request.query.get("scopes"), token))
            reply = {"access_token": token, "expires_in": 3599, "token_type": "Bearer"}
            return web.json_response(reply, headers=google)
        if request.path.startswith("/computeMetadata/v1/instance/service-accounts/"):
            account = {"email": RUNTIME_SA, "scopes": [cloud_sql._SCOPES[1]]}
            return web.json_response(account, headers=google)
        return web.Response(status=404, headers=google)

    app = web.Application()
    app.router.add_route("GET", "/{tail:.*}", handle)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    host, port = runner.addresses[0][:2]
    # The host is read when google-auth is imported, the ping address on each call.
    monkeypatch.setattr(_metadata, "_GCE_METADATA_HOST", f"{host}:{port}")
    monkeypatch.setenv("GCE_METADATA_IP", f"{host}:{port}")
    # No key file and no gcloud login, so ADC falls through to the metadata server.
    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)
    monkeypatch.setenv("CLOUDSDK_CONFIG", str(tmp_path))
    try:
        yield SimpleNamespace(issued=issued, flavors=flavors)
    finally:
        await runner.cleanup()


def _creator(
    monkeypatch: pytest.MonkeyPatch, service: _TokenService
) -> cloud_sql.CloudSqlCreator:
    """The production creator, signing in with credentials that ask *service*."""
    monkeypatch.setattr(
        cloud_sql.CloudSqlCreator,
        "_credentials",
        lambda self: _GoogleCredentials(service),
    )
    return cloud_sql.CloudSqlCreator(INSTANCE, RUNTIME_URL, RUNTIME_SA, "public")


# Review (CI, PR 2196): the incident date and PR labels in these docstrings stay; they
# record why each test exists, as the repo's other tests do.
async def test_opening_a_connection_runs_no_token_call_on_the_event_loop(
    monkeypatch: pytest.MonkeyPatch, admin_api: SimpleNamespace, real_connector: None
) -> None:
    """Every token call runs off the event loop's thread, and the loop runs while Google
    holds a refresh (production stalled 8.5 s on 2026-11-17)."""
    loop_thread = threading.get_ident()
    service = _TokenService()
    creator = _creator(monkeypatch, service)
    try:
        with pytest.raises(ConnectionRefusedError):
            await creator()
        service.age(timedelta(hours=2))
        service.started.clear()
        service.release.clear()
        refresh = asyncio.create_task(creator())
        # Only the loop lets the held call go, so a loop stuck waiting on it times out.
        assert await asyncio.to_thread(service.started.wait, 10)
        service.release.set()
        with pytest.raises(ConnectionRefusedError):
            await refresh
    finally:
        service.release.set()
        await creator.close()
    assert len(service.issued) == 4
    assert loop_thread not in service.threads
    assert service.released == [True] * 4


async def test_the_installed_connector_signs_in_with_the_tokens_fetched_off_the_loop(
    monkeypatch: pytest.MonkeyPatch, admin_api: SimpleNamespace, real_connector: None
) -> None:
    """The installed connector refreshes against a local Admin API, so a mismatch with
    the credentials it is given fails here, not at deploy."""
    service = _TokenService()
    creator = _creator(monkeypatch, service)
    try:
        # Nothing listens on Cloud SQL's port locally, so the open ends at the dial.
        with pytest.raises(ConnectionRefusedError):
            await creator()
    finally:
        await creator.close()
    admin = f"Bearer {service.token_for(*cloud_sql._SCOPES)}"
    login = service.token_for("https://www.googleapis.com/auth/sqlservice.login")
    assert sorted((call, auth) for call, auth, _ in admin_api.seen) == [
        ("connectSettings", admin),
        ("generateEphemeralCert", admin),
    ]
    (body,) = [body for _, _, body in admin_api.seen if body]
    assert body["access_token"] == login


async def test_the_vms_metadata_credentials_sign_in_through_the_installed_connector(
    metadata_server: SimpleNamespace, admin_api: SimpleNamespace, real_connector: None
) -> None:
    """With no impersonation, as on the VM, ADC is Compute Engine credentials; their
    tokens, fetched in a thread, sign the real connector in, once for two opens."""
    creator = cloud_sql.CloudSqlCreator(INSTANCE, RUNTIME_URL, "", "public")
    try:
        for _ in range(2):
            with pytest.raises(ConnectionRefusedError):
                await creator()
        assert isinstance(creator._admin, compute_engine.Credentials)
    finally:
        await creator.close()
    (admin_scopes, admin), (login_scopes, login) = metadata_server.issued
    assert admin_scopes == ",".join(cloud_sql._SCOPES) and login_scopes == _LOGIN
    assert set(metadata_server.flavors) == {"Google"}
    # The connector refreshes again after each failed dial, with the same tokens.
    assert sorted((call, auth) for call, auth, _ in admin_api.seen) == [
        ("connectSettings", f"Bearer {admin}"),
        ("connectSettings", f"Bearer {admin}"),
        ("generateEphemeralCert", f"Bearer {admin}"),
        ("generateEphemeralCert", f"Bearer {admin}"),
    ]
    bodies = [body for _, _, body in admin_api.seen if body]
    assert [body["access_token"] for body in bodies] == [login, login]


async def test_a_burst_of_new_connections_fetches_the_tokens_once(
    monkeypatch: pytest.MonkeyPatch, admin_api: SimpleNamespace, real_connector: None
) -> None:
    """Twelve opens at once, as when a burst outgrows the pool, share one fetch."""
    service = _TokenService(delay=0.2)
    creator = _creator(monkeypatch, service)
    try:
        opened = await asyncio.gather(
            *(creator() for _ in range(12)), return_exceptions=True
        )
    finally:
        await creator.close()
    assert all(isinstance(result, ConnectionRefusedError) for result in opened)
    assert len(service.issued) == 2


async def test_a_failed_token_fetch_fails_the_open_with_googles_error(
    monkeypatch: pytest.MonkeyPatch, admin_api: SimpleNamespace, real_connector: None
) -> None:
    """The open raises Google's `RefreshError`, as before, and the Admin API is never
    called."""
    service = _TokenService()
    service.failure = RefreshError("iam credentials unavailable")
    creator = _creator(monkeypatch, service)
    try:
        with pytest.raises(RefreshError, match="iam credentials unavailable"):
            await creator()
    finally:
        await creator.close()
    assert admin_api.seen == []


async def test_opens_waiting_on_a_failed_fetch_share_its_error_and_its_one_call(
    monkeypatch: pytest.MonkeyPatch, admin_api: SimpleNamespace, real_connector: None
) -> None:
    """Opens that queue behind a failing fetch get its error instead of each asking
    Google again in turn, so an outage costs one call per burst."""
    service = _TokenService(delay=0.2)
    service.failure = RefreshError("iam credentials unavailable")
    creator = _creator(monkeypatch, service)
    try:
        opened = await asyncio.gather(
            *(creator() for _ in range(5)), return_exceptions=True
        )
    finally:
        await creator.close()
    assert all(isinstance(result, RefreshError) for result in opened)
    assert service.attempts == 1


async def test_a_fetch_that_fails_after_every_open_left_logs_no_lost_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fetch that fails once every open waiting on it was cancelled has its error
    taken, so asyncio logs no 'Task exception was never retrieved' (PR 2196 review)."""
    loop = asyncio.get_running_loop()
    reported: list[str] = []
    loop.set_exception_handler(
        lambda _loop, context: reported.append(context["message"])
    )
    service = _TokenService(delay=0.2)
    service.failure = RefreshError("iam credentials unavailable")
    creator = _creator(monkeypatch, service)
    try:
        opens = [asyncio.create_task(creator()) for _ in range(3)]
        await asyncio.sleep(0.05)
        for task in opens:
            task.cancel()
        await asyncio.gather(*opens, return_exceptions=True)
        # The shared fetch fails here, after every open has gone.
        await asyncio.sleep(0.4)
        gc.collect()
        await asyncio.sleep(0)
    finally:
        loop.set_exception_handler(None)
        await creator.close()
    assert service.attempts == 1
    assert reported == []


async def test_a_cancelled_open_leaves_its_fetch_to_the_next_open(
    monkeypatch: pytest.MonkeyPatch, admin_api: SimpleNamespace, real_connector: None
) -> None:
    """An open cancelled during its fetch (its client went away) does not throw the
    fetch away, so the next open waits for it instead of asking Google again."""
    service = _TokenService()
    service.release.clear()
    creator = _creator(monkeypatch, service)
    try:
        first = asyncio.create_task(creator())
        assert await asyncio.to_thread(service.started.wait, 10)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        second = asyncio.create_task(creator())
        service.release.set()
        with pytest.raises(ConnectionRefusedError):
            await second
    finally:
        service.release.set()
        await creator.close()
    # A second fetch would have asked Google before the second open could finish.
    assert (service.attempts, len(service.issued)) == (2, 2)


async def test_each_fetch_refreshes_the_credentials_built_for_the_first(
    monkeypatch: pytest.MonkeyPatch, admin_api: SimpleNamespace, real_connector: None
) -> None:
    """The gcloud login is read and the impersonation built once per creator, as the
    connector kept them, not again on every hourly fetch."""
    service = _TokenService()
    built: list[_GoogleCredentials] = []

    def credentials(self: cloud_sql.CloudSqlCreator) -> _GoogleCredentials:
        """Count each time the creator builds its credentials."""
        built.append(_GoogleCredentials(service))
        return built[-1]

    monkeypatch.setattr(cloud_sql.CloudSqlCreator, "_credentials", credentials)
    creator = cloud_sql.CloudSqlCreator(INSTANCE, RUNTIME_URL, RUNTIME_SA, "public")
    try:
        for _ in range(2):
            with pytest.raises(ConnectionRefusedError):
                await creator()
            service.age(timedelta(hours=2))
    finally:
        await creator.close()
    assert len(built) == 1
    assert len(service.issued) == 4


async def test_an_expired_token_is_never_handed_to_the_connector(
    monkeypatch: pytest.MonkeyPatch, admin_api: SimpleNamespace, real_connector: None
) -> None:
    """A token that comes back already expired fails the open before Cloud SQL sees
    it."""
    service = _TokenService(lifetime=-timedelta(minutes=1))
    creator = _creator(monkeypatch, service)
    try:
        with pytest.raises(RefreshError):
            await creator()
    finally:
        await creator.close()
    assert admin_api.seen == []


async def test_a_token_inside_the_connectors_refresh_window_is_replaced_first(
    monkeypatch: pytest.MonkeyPatch, admin_api: SimpleNamespace, real_connector: None
) -> None:
    """Inside the connector's refresh window (240 s before expiry), the tokens are
    fetched again first, so its new certificate carries the new login."""
    service = _TokenService()
    creator = _creator(monkeypatch, service)
    try:
        with pytest.raises(ConnectionRefusedError):
            await creator()
        service.age(timedelta(hours=1, seconds=10 - cloud_sql._refresh_buffer))
        # The failed dial makes the connector refresh on this open too.
        with pytest.raises(ConnectionRefusedError):
            await creator()
    finally:
        await creator.close()
    logins = [token for scopes, token in service.issued if scopes == (_LOGIN,)]
    assert [body["access_token"] for _, _, body in admin_api.seen if body] == logins
    assert len(set(logins)) == 2


async def test_a_valid_token_with_minutes_left_opens_as_it_does_today(
    monkeypatch: pytest.MonkeyPatch, admin_api: SimpleNamespace, real_connector: None
) -> None:
    """Google's answer is used while it is unexpired, however soon it expires, as the
    connector alone would use it; only an expired token fails the open."""
    service = _TokenService(lifetime=timedelta(seconds=100))
    creator = _creator(monkeypatch, service)
    try:
        with pytest.raises(ConnectionRefusedError):
            await creator()
    finally:
        await creator.close()
    (body,) = [body for _, _, body in admin_api.seen if body]
    assert body["access_token"] == service.token_for(_LOGIN)


def test_the_connectors_credentials_refuse_a_token_that_has_since_expired() -> None:
    """A fetched token that expires before the connector reads it is refused, not
    copied."""
    service = _TokenService()
    admin, login = _GoogleCredentials(service), _GoogleCredentials(service)
    admin.refresh(None)
    login.refresh(None)
    given = cloud_sql._FetchedCredentials(lambda: (admin, login))
    given.with_scopes(["https://www.googleapis.com/auth/sqlservice.login"]).refresh(
        None
    )
    service.age(timedelta(hours=2))
    with pytest.raises(RefreshError):
        given.refresh(None)
    assert given.token is None


class _ConnectLine(NamedTuple):
    """One `cloud_sql_connect` line's fields, as the creator logs them."""

    connect_ms: float
    token_fetch_ms: float
    outcome: str


def _connect_lines(caplog: pytest.LogCaptureFixture) -> list[_ConnectLine]:
    """The fields of each `cloud_sql_connect` line, in order; a line in any other
    shape fails the test."""
    lines = [
        re.fullmatch(
            r"cloud_sql_connect connect_ms=([\d.]+) token_fetch_ms=([\d.]+) "
            r"outcome=(\w+)",
            record.getMessage(),
        )
        for record in caplog.records
        if record.name == "ge_api.db.cloud_sql"
    ]
    assert all(lines)
    return [
        _ConnectLine(float(line[1]), float(line[2]), line[3]) for line in lines if line
    ]


async def test_each_open_logs_its_time_and_the_token_fetch_in_it(
    monkeypatch: pytest.MonkeyPatch,
    admin_api: SimpleNamespace,
    real_connector: None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """One line per opened connection; only an open that fetched shows a fetch time."""
    caplog.set_level(logging.INFO, logger="ge_api.db.cloud_sql")
    service = _TokenService(delay=0.05)
    creator = _creator(monkeypatch, service)
    try:
        for _ in range(2):
            with pytest.raises(ConnectionRefusedError):
                await creator()
    finally:
        await creator.close()
    lines = _connect_lines(caplog)
    assert len(lines) == 2
    first, second = lines
    # The logged wait covers every token call the fetch made, each `delay` seconds.
    assert first.token_fetch_ms >= service.attempts * service.delay * 1000
    assert second.token_fetch_ms == 0
    assert first.connect_ms >= first.token_fetch_ms
    assert first.outcome == second.outcome == "ConnectionRefusedError"


async def test_an_open_whose_fetch_failed_or_was_cancelled_logs_its_wait(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A failed or cancelled open still logs how long it waited for tokens, so a slow
    Google error shows where the open spent its time (PR 2196 review)."""
    caplog.set_level(logging.INFO, logger="ge_api.db.cloud_sql")
    service = _TokenService(delay=0.2)
    service.failure = RefreshError("iam credentials unavailable")
    creator = _creator(monkeypatch, service)
    try:
        with pytest.raises(RefreshError):
            await creator()
        cancelled = asyncio.create_task(creator())
        await asyncio.sleep(0.1)
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        # The cancelled open's fetch thread finishes before the creator closes.
        await asyncio.sleep(0.3)
    finally:
        await creator.close()
    lines = _connect_lines(caplog)
    assert len(lines) == 2
    failed, gone = lines
    assert failed.outcome == "RefreshError" and failed.token_fetch_ms >= 200
    assert gone.outcome == "CancelledError" and gone.token_fetch_ms >= 50


class _FakeConnector:
    """A Cloud SQL connector that records every open and lets each one succeed."""

    def __init__(self) -> None:
        """Start with no opens recorded and `closed` False."""
        self.calls: list[tuple[Any, ...]] = []
        self.closed = False

    async def connect_async(self, instance: str, driver: str, **kwargs: Any) -> str:
        """Record the open's instance, driver and arguments, and succeed."""
        self.calls.append((instance, driver, kwargs))
        return "connection"

    async def close_async(self) -> None:
        """Record that the creator closed the connector."""
        self.closed = True


async def test_a_successful_open_logs_ok_with_its_token_wait(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A successful open logs one `outcome=ok` line, so the lines count every open, and
    its `token_fetch_ms` is part of its `connect_ms` (PR 2196 review)."""
    caplog.set_level(logging.INFO, logger="ge_api.db.cloud_sql")
    fake = _FakeConnector()

    async def create(**kwargs: Any) -> _FakeConnector:
        """Hand the creator the fake connector."""
        return fake

    monkeypatch.setattr(cloud_sql, "create_async_connector", create)
    service = _TokenService(delay=0.05)
    creator = _creator(monkeypatch, service)
    try:
        assert await creator() == "connection"
    finally:
        await creator.close()
    lines = _connect_lines(caplog)
    assert len(lines) == 1
    (line,) = lines
    assert line.outcome == "ok"
    assert line.token_fetch_ms >= service.attempts * service.delay * 1000
    assert line.connect_ms >= line.token_fetch_ms


async def test_an_instance_in_env_connects_in_process_as_the_urls_iam_user(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeConnector()
    made: dict[str, Any] = {}
    service = _TokenService()

    async def create(**kwargs: Any) -> _FakeConnector:
        made.update(kwargs)
        return fake

    monkeypatch.setattr(cloud_sql, "create_async_connector", create)
    monkeypatch.setattr(
        cloud_sql.CloudSqlCreator,
        "_credentials",
        lambda self: _GoogleCredentials(service),
    )
    await session.dispose_engine()
    settings = ApiSettings(
        database_url=RUNTIME_URL,
        cloud_sql_instance=INSTANCE,
        cloud_sql_impersonate=RUNTIME_SA,
    )
    engine = session.get_engine(settings)
    try:
        creator = session._cloud_sql
        assert creator is not None
        assert await creator() == "connection"
        assert fake.calls == [
            (
                INSTANCE,
                "asyncpg",
                {
                    "user": "ge-dev-runtime@general-envs-poc-20260824.iam",
                    "db": "ge",
                    "enable_iam_auth": True,
                },
            )
        ]
        credentials = made.pop("credentials")
        assert made == {"refresh_strategy": "lazy", "ip_type": "public"}
        credentials.refresh(None)
        assert credentials.token == service.token_for(*cloud_sql._SCOPES)
        assert engine.url.database == "ge"
    finally:
        await session.dispose_engine()
    assert fake.closed


async def test_every_connection_dials_the_address_type_env_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On the instance's own network `private` keeps the traffic off the internet;
    the engine, a lease and LISTEN all build this one creator."""
    made: dict[str, Any] = {}

    async def create(**kwargs: Any) -> _FakeConnector:
        made.update(kwargs)
        return _FakeConnector()

    monkeypatch.setattr(cloud_sql, "create_async_connector", create)
    monkeypatch.setattr(
        cloud_sql.CloudSqlCreator,
        "_credentials",
        lambda self: _GoogleCredentials(_TokenService()),
    )
    monkeypatch.setenv("GE_API_CLOUD_SQL_IP_TYPE", "private")
    get_api_settings.cache_clear()
    try:
        await cloud_sql.connect_one(RUNTIME_URL, instance=INSTANCE)
    finally:
        monkeypatch.delenv("GE_API_CLOUD_SQL_IP_TYPE")
        get_api_settings.cache_clear()
    assert made["ip_type"] == "private"


async def test_the_engine_dials_the_address_type_of_the_settings_it_was_given(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review: an engine built from explicit settings read the process's instead."""
    made: dict[str, Any] = {}

    async def create(**kwargs: Any) -> _FakeConnector:
        """Record what the connector was built with."""
        made.update(kwargs)
        return _FakeConnector()

    monkeypatch.setattr(cloud_sql, "create_async_connector", create)
    monkeypatch.setattr(
        cloud_sql.CloudSqlCreator,
        "_credentials",
        lambda self: _GoogleCredentials(_TokenService()),
    )
    await session.dispose_engine()
    session.get_engine(
        ApiSettings(
            database_url=RUNTIME_URL,
            cloud_sql_instance=INSTANCE,
            cloud_sql_ip_type="private",
        )
    )
    try:
        assert session._cloud_sql is not None
        await session._cloud_sql()
    finally:
        await session.dispose_engine()
    assert made["ip_type"] == "private"


def test_an_unknown_address_type_is_refused() -> None:
    """Only the two address types the instance has are accepted."""
    with pytest.raises(ValueError, match="cloud_sql_ip_type"):
        ApiSettings(cloud_sql_ip_type="psc")  # type: ignore[arg-type]


async def test_without_an_instance_the_url_is_used_as_is() -> None:
    await session.dispose_engine()
    try:
        session.get_engine(
            ApiSettings(
                database_url="postgresql+asyncpg://ge:ge@localhost:5432/ge_x",
                cloud_sql_instance="",
            )
        )
        assert session._cloud_sql is None
    finally:
        await session.dispose_engine()


class _FakeBackend:
    """The server side of one new connection: keeps each statement it is sent."""

    def __init__(self) -> None:
        """Start with no statement seen."""
        self.sent: list[str] = []

    async def fetchrow(self, statement: str) -> dict[str, Any]:
        """Answer as `pg_stat_activity` does for this connection's own row."""
        self.sent.append(statement)
        return {"pid": 41, "backend_start": datetime(2026, 12, 24, tzinfo=UTC)}


async def test_a_new_pooled_connection_turns_jit_off_for_its_whole_session() -> None:
    """A connection's one opening statement sets it, and still names the backend."""
    await session.dispose_engine()
    engine = session.get_engine(
        ApiSettings(database_url="postgresql+asyncpg://ge:ge@localhost:5432/ge_x")
    )
    try:
        assert event.contains(engine.sync_engine, "connect", session._note_backend)
    finally:
        await session.dispose_engine()
    backend = _FakeBackend()
    connection = SimpleNamespace(run_async=lambda call: await_only(call(backend)))
    record = SimpleNamespace(info={})
    await greenlet_spawn(session._note_backend, connection, record)
    (statement,) = backend.sent
    assert "set_config('jit', 'off', false)" in statement
    assert record.info[session._BACKEND_KEY] == (
        41,
        datetime(2026, 12, 24, tzinfo=UTC),
    )


def test_an_instance_with_a_url_missing_the_iam_user_is_refused() -> None:
    with pytest.raises(ValueError, match="IAM user and database"):
        cloud_sql.CloudSqlCreator(INSTANCE, "postgresql+asyncpg://@/ge", RUNTIME_SA)


async def test_connect_one_opens_the_instance_in_process_and_stops_its_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeConnector()

    async def create(**kwargs: Any) -> _FakeConnector:
        return fake

    monkeypatch.setattr(cloud_sql, "create_async_connector", create)
    monkeypatch.setattr(
        cloud_sql.CloudSqlCreator,
        "_credentials",
        lambda self: _GoogleCredentials(_TokenService()),
    )

    connection = await cloud_sql.connect_one(
        RUNTIME_URL,
        instance=INSTANCE,
        impersonate=RUNTIME_SA,
        server_settings={"application_name": "ge-control:host"},
    )

    assert connection == "connection"
    assert fake.calls[0][2]["server_settings"] == {
        "application_name": "ge-control:host",
    }
    assert fake.closed


async def test_the_share_listener_connects_in_process_when_env_names_an_instance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review (in-process Cloud SQL): LISTEN dialled the host-less URL."""
    from ge_api.services import task_share_invalidation

    seen: dict[str, Any] = {}

    async def fake_connect_one(url: str, **kwargs: Any) -> Any:
        seen.update(kwargs, url=url)
        raise ConnectionRefusedError("stop after recording")

    monkeypatch.setattr(task_share_invalidation, "connect_one", fake_connect_one)
    listener = task_share_invalidation.TaskShareAuthorizationListener(
        RUNTIME_URL,
        cloud_sql_instance=INSTANCE,
        cloud_sql_impersonate=RUNTIME_SA,
    )
    assert await listener._connect() is False
    assert (seen["url"], seen["instance"], seen["impersonate"]) == (
        RUNTIME_URL,
        INSTANCE,
        RUNTIME_SA,
    )
