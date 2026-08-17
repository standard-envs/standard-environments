"""Database layer: declarative base, tables, engine, session.

`ge_api.db.tables` is imported by the worker as well as the API. The schema is
shared and there is exactly one definition of it -- a second copy of these
models in `services/worker` would drift within a week, and the drift would
surface as an ingest that silently writes nothing.
"""

from ge_api.db.base import Base
from ge_api.db.session import (
    dispose_engine,
    get_engine,
    get_sessionmaker,
    session_scope,
)

__all__ = [
    "Base",
    "dispose_engine",
    "get_engine",
    "get_sessionmaker",
    "session_scope",
]
