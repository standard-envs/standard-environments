"""Fixtures shared by the ge-core tests."""

from __future__ import annotations

import os
from collections.abc import Iterator

import pytest


@pytest.fixture
def private_umask() -> Iterator[None]:
    """Build fixture trees the way production does: no group-write bit."""
    previous = os.umask(0o022)
    yield
    os.umask(previous)
