"""Worker test configuration.

The worker writes into the API's schema, so it is tested against the API's
fixtures. A second, subtly different setup here would prove nothing about the
rows the worker actually produces.
"""

from collections.abc import Callable

import pytest

from ge_api.testing import (  # noqa: F401 -- re-exported as fixtures
    _reset_settings_cache,
    anyio_backend,
    api_app,
    bundle_dir,
    bundle_storage,
    client,
    database_url,
    engine,
    isolated_engine,
    migrated_database,
    pass_gate,
    published_corpus_images,
    session,
    users,
)


class _Wakes(list[str]):
    """The addresses a test's launches asked to wake, beside the real starter."""

    real: Callable[[str], None]


@pytest.fixture(autouse=True)
def gateway_wakes(monkeypatch: pytest.MonkeyPatch) -> _Wakes:
    """Keep launches off the network: record each gateway wake-up, send none."""
    from ge_worker import service

    woken = _Wakes()
    woken.real = service.wake_gateway_at_launch
    monkeypatch.setattr(service, "wake_gateway_at_launch", woken.append)
    return woken
