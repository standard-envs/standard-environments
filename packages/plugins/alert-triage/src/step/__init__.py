"""The trusted step: what runs in the job around the sandboxed roles, holding the write credentials."""

from .closing import after
from .opening import before

__all__ = ["after", "before"]
