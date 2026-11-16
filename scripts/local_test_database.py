"""Which database URLs a script that creates a throwaway database may open."""

from __future__ import annotations

import re
from collections.abc import Collection
from urllib.parse import urlsplit

LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def is_local_test_database(dsn: str, schemes: Collection[str]) -> bool:
    """Whether *dsn* names a local `ge_test*` database through one of *schemes*, with no
    query or fragment."""
    parsed = urlsplit(dsn)
    return (
        parsed.scheme in schemes
        and parsed.hostname in LOCAL_HOSTS
        and not parsed.query
        and not parsed.fragment
        and re.fullmatch(r"/ge_test[a-z0-9_]*", parsed.path) is not None
    )
