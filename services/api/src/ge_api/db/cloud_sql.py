"""Cloud SQL connections opened inside the process: IAM login from the gcloud
credentials, with no side proxy, socket file or temp directory."""

from __future__ import annotations

import asyncio
import copy
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from time import perf_counter
from typing import Any

import asyncpg
import google.auth
from google.auth import credentials as auth_credentials
from google.auth import impersonated_credentials
from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.cloud.sql.connector import Connector, create_async_connector

# Review (pre-push 2026-11-17): private names, but the connector is pinned (==) and the
# tests drive the installed one, so a rename or a changed down-scope fails there, and
# the buffer is read from the package, so it follows an upgrade. The dated label stays
# (CI review, PR 2196): it marks an answered finding, as CLAUDE.md Git rule 8 asks.
from google.cloud.sql.connector.refresh_utils import (
    _downscope_credentials,
    _refresh_buffer,
)
from sqlalchemy.engine import make_url

from ge_api.settings import get_api_settings
from ge_core.process_logging import info_line

#: The scope an IAM database login needs.
_LOGIN_SCOPE = "https://www.googleapis.com/auth/sqlservice.login"
_SCOPES = (_LOGIN_SCOPE, "https://www.googleapis.com/auth/cloud-platform")

#: One line per connection the creator opens, read when a request's connect is slow.
_connect_line = info_line(__name__)

#: The Admin API's token and the IAM login's, fetched together.
_Tokens = tuple[auth_credentials.Credentials, auth_credentials.Credentials]


def _expired(token: auth_credentials.Credentials) -> bool:
    """Whether *token* is missing or past its expiry, so it must never be used."""
    return token.token_state == auth_credentials.TokenState.INVALID


def _due(tokens: _Tokens | None) -> bool:
    """Whether a token is missing or expires within the connector's refresh buffer, so
    the refresh the connector makes next must copy a new one."""
    if tokens is None:
        return True
    # Review (pre-push 2026-11-17): a token with no expiry is never due, as google-auth
    # has it; the connector needs the login's expiry anyway (client.py:284), and
    # impersonated, metadata and user credentials all set one on refresh.
    # google-auth keeps `expiry` as naive UTC.
    soon = datetime.now(UTC).replace(tzinfo=None) + timedelta(seconds=_refresh_buffer)
    return any(
        _expired(t) or (t.expiry is not None and t.expiry <= soon) for t in tokens
    )


class _FetchedCredentials(auth_credentials.Scoped, auth_credentials.Credentials):
    """Credentials for the connector whose `refresh` copies a token the creator fetched
    in a thread, so the connector's blocking refresh never runs on the event loop."""

    def __init__(self, tokens: Callable[[], _Tokens | None], login: bool = False):
        """Read the creator's login token when *login*, else its Admin API token."""
        super().__init__()
        self._tokens = tokens
        self._login = login

    @property
    def requires_scopes(self) -> bool:
        """False, since each fetched token already carries the scopes it is used for."""
        return False

    def with_scopes(
        self, scopes: Sequence[str], default_scopes: Sequence[str] | None = None
    ) -> _FetchedCredentials:
        """The login token, for the connector's down-scope to `sqlservice.login`."""
        if list(scopes) != [_LOGIN_SCOPE]:
            raise RefreshError(f"no Cloud SQL token was fetched for scopes {scopes}")
        return _FetchedCredentials(self._tokens, login=True)

    def refresh(self, request: Any) -> None:
        """Copy the fetched token, or raise when it is missing or expired."""
        tokens = self._tokens()
        fetched = None if tokens is None else tokens[1 if self._login else 0]
        if fetched is None or _expired(fetched):
            raise RefreshError(
                "no current Cloud SQL token was fetched before connecting"
            )
        self.token, self.expiry = fetched.token, fetched.expiry


class CloudSqlCreator:
    """An `async_creator` for SQLAlchemy: each call opens one asyncpg connection
    to `instance` as the URL's IAM user and database."""

    def __init__(
        self,
        instance: str,
        database_url: str,
        impersonate: str,
        ip_type: str | None = None,
    ) -> None:
        """Read the IAM user and database from *database_url*, which must name both;
        the first call fetches the tokens and builds the connector."""
        url = make_url(database_url)
        if not url.username or not url.database:
            raise ValueError(
                "GE_API_DATABASE_URL must name the IAM user and database when "
                "GE_API_CLOUD_SQL_INSTANCE is set"
            )
        self._instance = instance
        self._user = url.username
        self._database = url.database
        self._impersonate = impersonate
        # The engine passes its settings' type; a lease or LISTEN reads the process's.
        self._ip_type = ip_type or get_api_settings().cloud_sql_ip_type
        self._connector: Connector | None = None
        self._admin: Any = None
        self._tokens: _Tokens | None = None
        self._fetching: asyncio.Task[None] | None = None

    def _credentials(self) -> Any:
        """The gcloud login, acting as `impersonate` when one is configured."""
        source, _ = google.auth.default(scopes=list(_SCOPES))
        if not self._impersonate:
            return source
        return impersonated_credentials.Credentials(
            source_credentials=source,
            target_principal=self._impersonate,
            target_scopes=list(_SCOPES),
        )

    def _fetch(self) -> _Tokens:
        """Both tokens by the connector's own blocking calls, in a thread; the Admin
        one is a copy, so the next refresh of the kept credentials cannot change it."""
        if self._admin is None:
            self._admin = self._credentials()
        self._admin.refresh(Request())
        return copy.copy(self._admin), _downscope_credentials(self._admin)

    async def _fetch_tokens(self) -> None:
        """Run one fetch in a thread and keep its tokens; an expired one fails it."""
        try:
            tokens = await asyncio.to_thread(self._fetch)
            if any(_expired(token) for token in tokens):
                raise RefreshError("Google returned an expired Cloud SQL token")
            self._tokens = tokens
        finally:
            self._fetching = None

    async def _await_fetch(self) -> None:
        """Wait for new tokens; every open in a burst waits on the same fetch."""
        if self._fetching is None:
            self._fetching = asyncio.ensure_future(self._fetch_tokens())
            # Taken here too: a shield whose open was cancelled drops its own callback.
            self._fetching.add_done_callback(lambda t: t.cancelled() or t.exception())
        # Review (CI, PR 2196): close() leaves a running fetch alone. Cancelling it
        # would not stop its thread, and each token call ends when Google answers or
        # at google-auth's 120 s request timeout, as it did on the loop thread before.
        # Shielded, so an open cancelled meanwhile leaves the fetch to the next open.
        await asyncio.shield(self._fetching)

    async def __call__(self, **kwargs: Any) -> Any:
        """Open one asyncpg connection as the IAM user; `kwargs` go to asyncpg."""
        started = perf_counter()
        fetch_ms = 0.0
        outcome = "ok"
        try:
            if _due(self._tokens):
                try:
                    await self._await_fetch()
                finally:
                    # Set on failure and cancellation too, so the line shows how long
                    # a failing Google call kept the open waiting.
                    fetch_ms = (perf_counter() - started) * 1000
            if self._connector is None:
                # Built on first use so it binds to the event loop that connects.
                self._connector = await create_async_connector(
                    credentials=_FetchedCredentials(lambda: self._tokens),
                    refresh_strategy="lazy",
                    ip_type=self._ip_type,
                )
            return await self._connector.connect_async(
                self._instance,
                "asyncpg",
                user=self._user,
                db=self._database,
                enable_iam_auth=True,
                **kwargs,
            )
        except BaseException as exc:
            outcome = type(exc).__name__
            raise
        finally:
            # Review (pre-push 2026-11-17): one line per open is the plan's measurement;
            # keeping only slow opens would lose the count they are read against.
            _connect_line.info(
                "cloud_sql_connect connect_ms=%.1f token_fetch_ms=%.1f outcome=%s",
                (perf_counter() - started) * 1000,
                fetch_ms,
                outcome,
            )

    async def close(self) -> None:
        """Stop the connector's certificate refresh; the next call rebuilds it."""
        if self._connector is not None:
            await self._connector.close_async()
            self._connector = None


async def connect_one(
    database_url: str, *, instance: str = "", impersonate: str = "", **kwargs: Any
) -> asyncpg.Connection:
    """One unpooled asyncpg connection (a lease or LISTEN): in-process to Cloud SQL
    when `instance` is set, else to the URL's own host."""
    if not instance:
        dsn = make_url(database_url).set(drivername="postgresql")
        return await asyncpg.connect(
            dsn.render_as_string(hide_password=False), **kwargs
        )
    creator = CloudSqlCreator(instance, database_url, impersonate)
    try:
        return await creator(**kwargs)
    finally:
        # The open connection keeps its TLS session; only the refresh task stops.
        await creator.close()
