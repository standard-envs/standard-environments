"""Git argv options for trees a caller immediately walks, snapshots, or removes."""

from __future__ import annotations

#: Disable detached auto-maintenance and auto-gc so background git processes do not
#: create or unlink lockfiles under `.git/` while the caller walks or removes the tree.
GIT_NO_AUTO_MAINTENANCE: tuple[str, ...] = (
    "-c",
    "maintenance.auto=false",
    "-c",
    "gc.auto=0",
)
