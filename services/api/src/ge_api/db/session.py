"""Engine and session factory.

One engine per process, created lazily so importing `ge_api` does not open a
connection -- which is what lets `export_openapi.py` run in CI with no database
anywhere.

`expire_on_commit=False` because FastAPI serializes response models *after* the
request's session closes. With the default, every attribute access after commit
issues a refresh against a connection that is gone, and the failure looks like a
mysterious `MissingGreenlet` rather than what it is.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from ge_api.settings import ApiSettings, get_api_settings

_engine: AsyncEngine | None = None
_sessionmaker: async_sessionmaker[AsyncSession] | None = None


def get_engine(settings: ApiSettings | None = None) -> AsyncEngine:
    global _engine
    if _engine is None:
        resolved = settings or get_api_settings()
        _engine = create_async_engine(
            resolved.required_database_url(),
            echo=resolved.database_echo,
            pool_size=resolved.database_pool_size,
            max_overflow=resolved.database_max_overflow,
            # Recycle before Postgres's own idle timeout can close a pooled
            # connection under us; a stale connection surfaces as a random
            # request failure minutes after the last deploy.
            pool_pre_ping=True,
        )
    return _engine


def get_sessionmaker(
    settings: ApiSettings | None = None,
) -> async_sessionmaker[AsyncSession]:
    global _sessionmaker
    if _sessionmaker is None:
        _sessionmaker = async_sessionmaker(
            get_engine(settings), expire_on_commit=False, autoflush=False
        )
    return _sessionmaker


async def dispose_engine() -> None:
    """Close the pool. Called on shutdown and between tests."""
    global _engine, _sessionmaker
    if _engine is not None:
        await _engine.dispose()
    _engine = None
    _sessionmaker = None


@asynccontextmanager
async def session_scope(
    settings: ApiSettings | None = None,
) -> AsyncIterator[AsyncSession]:
    """A session with commit-on-success, rollback-on-error.

    For the worker and scripts. Request handlers get a session through
    `ge_api.deps.get_session`, which is the same contract with FastAPI's
    dependency lifecycle around it.
    """
    async with get_sessionmaker(settings)() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
