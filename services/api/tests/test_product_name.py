"""The product name in the OpenAPI document, and its match with the web's SITE_NAME."""

from __future__ import annotations

import json
import re
from pathlib import Path

from ge_api.main import create_app
from ge_api.settings import PRODUCT_NAME

REPO_ROOT = Path(__file__).resolve().parents[3]


def test_the_openapi_document_names_the_product() -> None:
    """The served document and the checked-in copy name the product in title and
    description."""
    checked_in = json.loads((REPO_ROOT / "services/api/openapi.json").read_text())
    for info in (create_app().openapi()["info"], checked_in["info"]):
        assert info["title"] == "Standard Environments API"
        assert info["description"].startswith(
            "Backend for the Standard Environments platform."
        )


def test_the_api_spells_the_product_as_the_web_does() -> None:
    """The API's PRODUCT_NAME matches the web's SITE_NAME."""
    site = (REPO_ROOT / "web/src/lib/site.ts").read_text()
    [web_name] = re.findall(r'export const SITE_NAME = "([^"]+)";', site)
    assert web_name == PRODUCT_NAME
