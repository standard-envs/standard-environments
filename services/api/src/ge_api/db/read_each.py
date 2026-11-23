"""Sessions whose statements each commit alone, so a rebuild computing between its reads
holds no table lock for a migration's `ALTER TABLE` to wait on."""

from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker


def reading(sessions: async_sessionmaker[Any]) -> async_sessionmaker[Any]:
    """*sessions*' engine with each statement its own transaction, for reads only; a
    factory bound to one connection (a test's) is returned as it is."""
    bind = sessions.kw.get("bind")
    if not isinstance(bind, AsyncEngine):
        return sessions
    each = bind.execution_options(isolation_level="AUTOCOMMIT")
    return async_sessionmaker(class_=sessions.class_, **{**sessions.kw, "bind": each})
