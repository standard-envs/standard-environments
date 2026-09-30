"""ge-api -- the platform's FastAPI backend.

db/         SQLAlchemy tables, grouped by SPEC 7.1 storage category
services/   business logic (bundle ingest, review pipeline)
routers/    HTTP surface
schemas.py  wire models
deps.py     the identity seam and everything hanging off it
"""

from ge_core.grpc_logging import quiet_grpc_info_logs

# Before any submodule: temporalio and the Google clients import grpc.
quiet_grpc_info_logs()

from ge_api.settings import ApiSettings, get_api_settings  # noqa: E402

__all__ = ["ApiSettings", "get_api_settings"]
