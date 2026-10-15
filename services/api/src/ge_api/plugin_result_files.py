"""Framework-free named plugin-run storage contracts and bounded result decoding."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from typing import IO, Protocol
from uuid import UUID

from ge_core.gcp_batch.objects import NamedObjectMissing
from ge_core.plugin_exec import PluginResult, result_name


class ResultFiles(Protocol):
    """The bounded read shared by API and worker named-object stores."""

    async def read_prefix(self, name: str, max_bytes: int) -> bytes:
        """Read at most max_bytes from a named result."""
        ...


class RunFiles(ResultFiles, Protocol):
    """The part of a named store that lists, streams and deletes plugin run files."""

    def names(self, prefix: str) -> AsyncIterator[str]:
        """Object names under *prefix*, in name order."""
        ...

    def open_read(self, name: str) -> IO[bytes]:
        """A reader over the object *name*; `NamedObjectMissing` when there is none."""
        ...

    async def delete_prefix(self, prefix: str) -> int:
        """Delete every object under *prefix*; how many went."""
        ...


async def read_plugin_result(
    store: ResultFiles, analysis_id: UUID
) -> PluginResult | None:
    """Read a validated result within 64 KiB; None when absent or invalid."""
    limit = 64 * 1024

    try:
        body = await store.read_prefix(result_name(analysis_id), limit + 1)
    except (NamedObjectMissing, FileNotFoundError):
        return None
    if len(body) <= limit:
        with contextlib.suppress(ValueError):
            return PluginResult.model_validate_json(body)
    return None
