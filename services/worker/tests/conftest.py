"""Worker test configuration.

The worker writes into the API's schema, so it is tested against the API's
fixtures. A second, subtly different setup here would prove nothing about the
rows the worker actually produces.
"""

from ge_api.testing import (  # noqa: F401 -- re-exported as fixtures
    _reset_settings_cache,
    anyio_backend,
    api_app,
    bundle_dir,
    bundle_storage,
    client,
    database_url,
    engine,
    isolated_engine,
    migrated_database,
    pass_gate,
    published_corpus_images,
    session,
    users,
)
