"""The CAS bucket's named objects where plugin runs keep their result and traces, as one
contract the routes that list, stream and delete them share."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import IO, Annotated, Protocol

from fastapi import Depends

from ge_api.deps import CoreServices
from ge_core.gcp_batch.objects import GcsNamedObjectStore


class RunFiles(Protocol):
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
