"""Existing deletion APIs retain their public confirmation component identities."""

import pytest
from fastapi.openapi.utils import get_openapi
from fastapi.routing import APIRoute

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
DELETION_ROUTES = tuple(
    route
    for router, path, _name in DELETION_CASES
    for route in router.routes
    if isinstance(route, APIRoute) and route.path == path and "POST" in route.methods
)


@pytest.mark.parametrize("router,path,name", DELETION_CASES)
def test_deletion_confirmation_schema_names(router, path, name):
    """Generated client imports keep their established names and token constraints."""
    route = next(
        route
        for route in router.routes
        if isinstance(route, APIRoute)
        and route.path == path
        and "POST" in route.methods
    )
    assert route in DELETION_ROUTES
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
