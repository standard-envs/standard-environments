"""FastAPI provider for the CAS bucket's named plugin-run files."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import Depends

from ge_api.deps import CoreServices
from ge_api.plugin_result_files import RunFiles as RunFiles
from ge_core.gcp_batch.objects import GcsNamedObjectStore


async def plugin_run_files(services: CoreServices) -> AsyncIterator[RunFiles | None]:
    """The CAS bucket's named objects, where plugin runs keep their result and traces;
    None where the app stores files locally, since plugin runs need GCS."""
    storage = services.settings.storage
    if not (storage.bucket and storage.project):
        yield None
        return
    store = GcsNamedObjectStore(
        storage.bucket, project=storage.project, http_pool_size=storage.http_pool_size
    )
    try:
        yield store
    finally:
        await store.close()


PluginRunFiles = Annotated[RunFiles | None, Depends(plugin_run_files)]
