"""The shared blocking pool follows the configured HTTP pool size."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from ge_core import storage_stream
from ge_core.gcs_http import DEFAULT_HTTP_POOL_SIZE
from ge_core.storage_stream import bind_blocking_pool_size, blocking_pool


def _reset() -> None:
    pool = storage_stream._BLOCKING_POOL
    storage_stream._BLOCKING_POOL = None
    storage_stream._BLOCKING_POOL_SIZE = None
    if pool is not None:
        pool.shutdown(wait=False, cancel_futures=True)


@pytest.fixture
def fresh_blocking_pool() -> Iterator[None]:
    _reset()
    yield
    _reset()


def test_blocking_pool_uses_the_bound_size(fresh_blocking_pool: None) -> None:
    bind_blocking_pool_size(256)
    assert blocking_pool()._max_workers == 256


def test_unbound_blocking_pool_keeps_the_default(fresh_blocking_pool: None) -> None:
    assert blocking_pool()._max_workers == DEFAULT_HTTP_POOL_SIZE


def test_a_different_size_after_the_pool_exists_raises(
    fresh_blocking_pool: None,
) -> None:
    bind_blocking_pool_size(32)
    assert blocking_pool()._max_workers == 32
    with pytest.raises(RuntimeError):
        bind_blocking_pool_size(256)


def test_bind_before_the_pool_exists_uses_the_later_size(
    fresh_blocking_pool: None,
) -> None:
    bind_blocking_pool_size(DEFAULT_HTTP_POOL_SIZE)
    bind_blocking_pool_size(256)
    pool = blocking_pool()
    assert pool._max_workers == 256
    assert storage_stream._BLOCKING_POOL is pool
    assert storage_stream._BLOCKING_POOL_SIZE == 256
