"""ge-core runs under its own pytest config, so the root conftest never loads here."""

from ge_core.pytest_isolation import isolated_data_dir  # noqa: F401
