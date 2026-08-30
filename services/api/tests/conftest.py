"""API test configuration.

Fixtures are imported from `ge_api.testing` rather than declared here, so the
worker suite gets the identical database, migrations, and user rows. Imported
by name rather than via `pytest_plugins` because that directive is only honored
in a root conftest, and putting it there would load this module for every suite
in the monorepo -- including packages that have nothing to do with the API.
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
    session,
    users,
)
