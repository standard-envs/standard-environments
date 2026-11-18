"""Serialize process-wide environment overrides used while importing Harbor."""

from __future__ import annotations

import os
import sys
import threading
from collections.abc import Iterable, Iterator
from contextlib import contextmanager

_HARBOR_IMPORT_LOCK = threading.RLock()
_LITELLM_LOCAL_MODEL_COST_MAP = "LITELLM_LOCAL_MODEL_COST_MAP"


def _clear_exception_tracebacks(exc: BaseException) -> None:
    """Drop tracebacks across *exc* and its cause, context or group chain."""
    seen: set[int] = set()
    pending: list[BaseException | None] = [exc]
    while pending:
        current = pending.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        current.__traceback__ = None
        pending.extend((current.__cause__, current.__context__))
        if isinstance(current, BaseExceptionGroup):
            pending.extend(current.exceptions)


def _drop_stored_import_tracebacks(module_names: Iterable[str]) -> None:
    """Clear tracebacks on module-scoped exceptions so caller frames can free."""
    for name in module_names:
        module = sys.modules.get(name)
        namespace = getattr(module, "__dict__", None)
        if namespace is None:
            continue
        for value in list(namespace.values()):
            if isinstance(value, BaseException):
                _clear_exception_tracebacks(value)


@contextmanager
def serialized_harbor_imports() -> Iterator[None]:
    """Keep Harbor imports exclusive and strip tracebacks from stored import errors."""
    with _HARBOR_IMPORT_LOCK:
        before = set(sys.modules)
        try:
            yield
        finally:
            _drop_stored_import_tracebacks(set(sys.modules) - before)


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
