"""Trace APIs remain registered in the application's public schema."""

from fastapi.openapi.utils import get_openapi

from ge_api.main import create_app
from ge_api.routers import traces


def test_trace_routes_are_registered_in_openapi() -> None:
    """Generated OpenAPI retains the exact trace route method and path pairs."""
    app = create_app()
    trace_routes = [
        route
        for route in app.routes
        if getattr(route, "original_router", None) is traces.router
    ]
    document = get_openapi(title=app.title, version=app.version, routes=trace_routes)
    http_methods = {
        "get",
        "put",
        "post",
        "delete",
        "options",
        "head",
        "patch",
        "trace",
        "connect",
    }
    operations = {
        (method, path)
        for path, path_item in document["paths"].items()
        for method in path_item.keys() & http_methods
    }

    assert operations == {
        ("get", "/trace-folders"),
        ("get", "/trace-folders/{folder_id}"),
        ("get", "/trace-folders/{folder_id}/shares"),
        ("get", "/trace-groups/{group_id}"),
        ("get", "/trace-lanes/{lane_id}/display"),
        ("post", "/trace-folders"),
        ("patch", "/trace-folders/{folder_id}"),
        ("delete", "/trace-folders/{folder_id}"),
        ("post", "/trace-folders/{folder_id}/shares"),
        ("delete", "/trace-folders/{folder_id}/shares/{user_id}"),
        ("put", "/trace-folders/{folder_id}/refinement-sessions"),
        ("delete", "/trace-groups/{group_id}"),
    }
