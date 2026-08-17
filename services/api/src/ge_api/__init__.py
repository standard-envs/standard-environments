"""ge-api -- the platform's FastAPI backend.

db/         SQLAlchemy tables, grouped by SPEC 7.1 storage category
services/   business logic (bundle ingest, review pipeline)
routers/    HTTP surface
schemas.py  wire models
deps.py     the identity seam and everything hanging off it
"""

from ge_api.settings import ApiSettings, get_api_settings

__all__ = ["ApiSettings", "get_api_settings"]
