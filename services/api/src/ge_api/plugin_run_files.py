"""The CAS bucket's named objects where plugin runs keep their result and traces, as one
contract the routes that list, stream and delete them share."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from typing import IO, Annotated, Protocol
from uuid import UUID

from fastapi import Depends

from ge_api.deps import CoreServices
from ge_core.gcp_batch.objects import GcsNamedObjectStore, NamedObjectMissing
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


async def plugin_run_files(services: CoreServices) -> AsyncIterator[RunFiles | None]:
    """The CAS bucket's named objects, where plugin runs keep their result and traces;
    None where the app stores files locally, since plugin runs need GCS."""
    storage = services.settings.storage
    if not (storage.bucket and storage.project):
        yield None
        return
    store = GcsNamedObjectStore(storage.bucket, project=storage.project)
    try:
        yield store
    finally:
        await store.close()


PluginRunFiles = Annotated[RunFiles | None, Depends(plugin_run_files)]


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
