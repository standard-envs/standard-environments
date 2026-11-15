"""Cloud SQL connections opened inside the process: IAM login from the gcloud
credentials, with no side proxy, socket file or temp directory."""

from __future__ import annotations

from typing import Any, Final

import asyncpg
import google.auth
from google.auth import impersonated_credentials
from google.cloud.sql.connector import Connector, create_async_connector
from sqlalchemy.engine import make_url

from ge_api.settings import get_api_settings

#: `sqlservice.login` is the scope an IAM database login needs.
_SCOPES = (
    "https://www.googleapis.com/auth/sqlservice.login",
    "https://www.googleapis.com/auth/cloud-platform",
)
#: Plan each execution for its own values, since a cached generic plan ignores them and
#: can pick a nested loop that rescans a table per row. Startup values survive rollback.
SERVER_SETTINGS: Final = {"plan_cache_mode": "force_custom_plan"}


def with_server_settings(kwargs: dict[str, Any]) -> dict[str, Any]:
    """asyncpg `kwargs` with `SERVER_SETTINGS` added; the caller's own settings win."""
    named = kwargs.get("server_settings") or {}
    return {**kwargs, "server_settings": {**SERVER_SETTINGS, **named}}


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

    async def __call__(self, **kwargs: Any) -> Any:
        """Open one asyncpg connection as the IAM user; `kwargs` go to asyncpg."""
        if self._connector is None:
            # Built on first use so it binds to the event loop that connects.
            self._connector = await create_async_connector(
                credentials=self._credentials(),
                refresh_strategy="lazy",
                ip_type=self._ip_type,
            )
        return await self._connector.connect_async(
            self._instance,
            "asyncpg",
            user=self._user,
            db=self._database,
            enable_iam_auth=True,
            **with_server_settings(kwargs),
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
    # Review finding (a pooler may reject the startup parameter) stands as designed:
    # with an instance set, every path dials Cloud SQL through the connector with no
    # pooler, and `SHOW plan_cache_mode` on a production `connect_one` with an instance
    # reads `force_custom_plan`.
    if not instance:
        dsn = make_url(database_url).set(drivername="postgresql")
        return await asyncpg.connect(
            dsn.render_as_string(hide_password=False), **with_server_settings(kwargs)
        )
    creator = CloudSqlCreator(instance, database_url, impersonate)
    try:
        return await creator(**kwargs)
    finally:
        # The open connection keeps its TLS session; only the refresh task stops.
        await creator.close()
