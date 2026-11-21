"""ge-core -- the shared contracts every other component imports.

Three layers, and the dependency direction between them is the whole point:

    ports/      protocols application code depends on
    models/     the domain entities (SPEC 7.1 categories A, B, C)
    adapters/   concrete implementations -- imported only by `adapters.factory`

Nothing in `ports` or `models` imports from `adapters`. That is what makes the
local-to-cloud move a wiring change rather than a rewrite, and it is worth
enforcing in review: the moment a service imports `LocalFileStorage`, the
backend has been chosen at the wrong altitude.
"""

from typing import TYPE_CHECKING

if TYPE_CHECKING:  # a reader sees the names; the import waits for first use
    from ge_core.config import Settings, get_settings

__all__ = ["Settings", "get_settings"]


def __getattr__(name: str) -> object:
    """Resolve `Settings` and `get_settings` on first use, so a module that needs only
    the standard library (`ge_core.process_identity`) imports without settings."""
    if name in __all__:
        from ge_core import config

        return getattr(config, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
