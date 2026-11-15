"""The engine opens Cloud SQL inside the process when `.env` names an instance."""

from __future__ import annotations

from typing import Any

import pytest

from ge_api.db import cloud_sql, session
from ge_api.settings import ApiSettings, get_api_settings

#: What the root `.env` carries on a shared-mode checkout (`.env.local.example`).
RUNTIME_URL = "postgresql+asyncpg://ge-dev-runtime%40general-envs-poc-20260824.iam@/ge"
INSTANCE = "general-envs-poc-20260824:us-east1:ge-dev-pg"
RUNTIME_SA = "ge-dev-runtime@general-envs-poc-20260824.iam.gserviceaccount.com"


class _FakeConnector:
    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []
        self.closed = False

    async def connect_async(self, instance: str, driver: str, **kwargs: Any) -> str:
        self.calls.append((instance, driver, kwargs))
        return "connection"

    async def close_async(self) -> None:
        self.closed = True


async def test_an_instance_in_env_connects_in_process_as_the_urls_iam_user(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeConnector()
    made: dict[str, Any] = {}

    async def create(**kwargs: Any) -> _FakeConnector:
        made.update(kwargs)
        return fake

    monkeypatch.setattr(cloud_sql, "create_async_connector", create)
    monkeypatch.setattr(cloud_sql.CloudSqlCreator, "_credentials", lambda self: "creds")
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
                    "server_settings": {"plan_cache_mode": "force_custom_plan"},
                },
            )
        ]
        assert made == {
            "credentials": "creds",
            "refresh_strategy": "lazy",
            "ip_type": "public",
        }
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
    monkeypatch.setattr(cloud_sql.CloudSqlCreator, "_credentials", lambda self: "creds")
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
    monkeypatch.setattr(cloud_sql.CloudSqlCreator, "_credentials", lambda self: "creds")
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
    monkeypatch.setattr(cloud_sql.CloudSqlCreator, "_credentials", lambda self: "creds")

    connection = await cloud_sql.connect_one(
        RUNTIME_URL,
        instance=INSTANCE,
        impersonate=RUNTIME_SA,
        server_settings={"application_name": "ge-control:host"},
    )

    assert connection == "connection"
    assert fake.calls[0][2]["server_settings"] == {
        "plan_cache_mode": "force_custom_plan",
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
