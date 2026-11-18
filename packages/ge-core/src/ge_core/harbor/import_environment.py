"""Serialize process-wide environment overrides used while importing Harbor."""

from __future__ import annotations

import os
import sys
import threading
import traceback
from collections.abc import Iterable, Iterator
from contextlib import contextmanager

_HARBOR_IMPORT_LOCK = threading.RLock()
_LITELLM_LOCAL_MODEL_COST_MAP = "LITELLM_LOCAL_MODEL_COST_MAP"
_import_depth = 0


def _note_and_clear_traceback(exc: BaseException) -> None:
    """Record *exc*'s innermost import site as a note, then clear `__traceback__`."""
    # Review (hook-mem): `frame.f_back` is read-only in CPython, so any kept `tb_frame`
    # pins the caller's stack; a string note keeps the failing import line frame-free.
    tb = exc.__traceback__
    if tb is None:
        return
    frames = traceback.extract_tb(tb)
    if frames:
        last = frames[-1]
        detail = f": {last.line}" if last.line else ""
        exc.add_note(
            f"imported at {last.filename}:{last.lineno} in {last.name}{detail}"
        )
    exc.__traceback__ = None


def _clear_exception_tracebacks(
    exc: BaseException, protected: frozenset[int], entered_active: BaseException | None
) -> None:
    """Drop tracebacks across *exc*'s chain without touching *protected* exceptions."""
    seen = set(protected)
    pending: list[BaseException | None] = [exc]
    while pending:
        current = pending.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        _note_and_clear_traceback(current)
        if entered_active is not None and current.__context__ is entered_active:
            current.__context__ = None
        pending.extend((current.__cause__, current.__context__))
        if isinstance(current, BaseExceptionGroup):
            pending.extend(current.exceptions)


def _drop_stored_import_tracebacks(
    module_names: Iterable[str],
    protected: frozenset[int],
    entered_active: BaseException | None,
) -> None:
    """Clear tracebacks on module-scoped exceptions of newly imported modules."""
    for name in module_names:
        module = sys.modules.get(name)
        namespace = getattr(module, "__dict__", None)
        if namespace is None:
            continue
        for value in list(namespace.values()):
            if isinstance(value, BaseException):
                _clear_exception_tracebacks(value, protected, entered_active)


@contextmanager
def serialized_harbor_imports() -> Iterator[None]:
    """Keep Harbor imports exclusive and strip tracebacks from stored import errors."""
    # Review (hook-mem): scanning all 241 pinned packages found only module-scoped
    # `fabric._FABRIC_IMPORT_ERROR`; `plugin_exec` runs one CLI in a short subprocess.
    global _import_depth
    with _HARBOR_IMPORT_LOCK:
        outermost = _import_depth == 0
        before = set(sys.modules) if outermost else ()
        entered_active = sys.exception() if outermost else None
        _import_depth += 1
        try:
            yield
        finally:
            _import_depth -= 1
            if outermost:
                protected = frozenset(
                    id(exc)
                    for exc in (entered_active, sys.exception())
                    if exc is not None
                )
                _drop_stored_import_tracebacks(
                    set(sys.modules) - set(before), protected, entered_active
                )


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
