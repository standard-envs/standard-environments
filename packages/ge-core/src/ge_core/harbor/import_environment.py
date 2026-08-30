"""Serialize process-wide environment overrides used while importing Harbor."""

from __future__ import annotations

import os
import threading
from collections.abc import Iterator
from contextlib import contextmanager

_HARBOR_IMPORT_LOCK = threading.RLock()
_LITELLM_LOCAL_MODEL_COST_MAP = "LITELLM_LOCAL_MODEL_COST_MAP"


@contextmanager
def serialized_harbor_imports() -> Iterator[None]:
    """Keep Harbor imports and their process environment mutually exclusive."""
    with _HARBOR_IMPORT_LOCK:
        yield


@contextmanager
def local_litellm_model_cost_map() -> Iterator[None]:
    """Select LiteLLM's bundled map for one serialized Harbor import."""
    with serialized_harbor_imports():
        previous = os.environ.get(_LITELLM_LOCAL_MODEL_COST_MAP)
        os.environ[_LITELLM_LOCAL_MODEL_COST_MAP] = "true"
        try:
            yield
        finally:
            if previous is None:
                os.environ.pop(_LITELLM_LOCAL_MODEL_COST_MAP, None)
            else:
                os.environ[_LITELLM_LOCAL_MODEL_COST_MAP] = previous


__all__ = ["local_litellm_model_cost_map", "serialized_harbor_imports"]
