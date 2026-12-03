"""Existing deletion APIs retain their public confirmation component identities."""

import ast
from pathlib import Path

import pytest
from fastapi.openapi.utils import get_openapi
from fastapi.routing import APIRoute

import ge_api
from ge_api.routers import (
    analyses,
    custom_benchmarks,
    draft_deletion,
    owned_run_deletion,
)

DELETION_CASES = (
    (owned_run_deletion.router, "/runs/delete", "DeletionConfirmation"),
    (draft_deletion.router, "/drafts/{draft_id}/delete", "DraftDeletionConfirm"),
    (
        custom_benchmarks.router,
        "/custom-benchmarks/{benchmark_id}/delete",
        "BenchmarkDeletionConfirm",
    ),
    (analyses.router, "/analyses/{analysis_id}/delete", "DeletionConfirm"),
)
DELETION_COMPONENT_NAMES = frozenset(name for _, _, name in DELETION_CASES)
DELETION_ROUTES = tuple(
    route
    for router, path, _name in DELETION_CASES
    for route in router.routes
    if isinstance(route, APIRoute)
    and route.path == path
    and "POST" in (route.methods or ())
)


@pytest.mark.parametrize(
    "path,name", [(path, name) for _, path, name in DELETION_CASES]
)
def test_deletion_confirmation_schema_names(path, name):
    """Generated client imports keep their established names and token constraints."""
    document = get_openapi(title="test", version="1", routes=DELETION_ROUTES)
    schema = document["paths"][path]["post"]["requestBody"]["content"][
        "application/json"
    ]["schema"]
    assert schema["$ref"] == f"#/components/schemas/{name}"
    component = document["components"]["schemas"][name]
    assert component["properties"]["preview_token"] == {
        "type": "string",
        "minLength": 1,
        "maxLength": 100,
        "title": "Preview Token",
    }


def test_deletion_component_names_are_unique_across_router_sources():
    """Route-scoped schemas keep their names unique across the API routers."""
    package = Path(ge_api.__file__).parent
    sources = [*(package / "routers").rglob("*.py"), package / "schemas.py"]
    declarations: dict[str, list[Path]] = {
        name: [] for name in DELETION_COMPONENT_NAMES
    }
    for source in sources:
        tree = ast.parse(source.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef) and node.name in declarations:
                declarations[node.name].append(source)

    assert all(len(paths) == 1 for paths in declarations.values()), declarations
