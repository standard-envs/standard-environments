"""Harness upload schema, private downloads, and paginated library contracts."""

from datetime import UTC, datetime
from urllib.parse import unquote
from uuid import UUID

import pytest
from fastapi import FastAPI

from ge_api.db.tables import HarnessVersion
from ge_api.routers import harnesses
from ge_api.testing import as_user
from ge_core.harness_package import pack


def test_upload_declares_binary_gzip_body():
    """Generated clients see the raw archive body rather than a bodyless POST."""
    app = FastAPI()
    app.include_router(harnesses.router)
    operation = app.openapi()["paths"]["/harnesses/versions"]["post"]
    assert operation["requestBody"] == {
        "required": True,
        "content": {
            "application/gzip": {"schema": {"type": "string", "format": "binary"}}
        },
    }




