"""Generate a contract from the app's registered routers for selected paths."""

from collections.abc import Mapping
from typing import Any

from fastapi import APIRouter, FastAPI

from ge_api.openapi_ids import operation_id


def scoped_openapi(app: FastAPI, *paths: str) -> dict[str, Any]:
    """Generate real schemas for routers containing the requested paths."""
    wanted = set(paths)
    selected = []
    for route in app.routes:
        contexts = getattr(route, "effective_route_contexts", None)
        if getattr(route, "path", None) in wanted or (
            wanted
            and contexts
            and any(context.path in wanted for context in contexts())
        ):
            selected.append(route)
    app.router.routes[:] = selected
    return app.openapi()


def router_openapi(
    router: APIRouter,
    *paths: str,
    extra_schemas: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Generate OpenAPI schemas for *paths* on one router without full app startup."""
    # Covers router-local schemas only; `export_openapi.py --check` guards full
    # `create_app()` OpenAPI wiring (`_publish_streamed_body_schemas` and handlers).
    app = FastAPI(generate_unique_id_function=operation_id)
    app.include_router(router)
    schema = scoped_openapi(app, *paths)
    if extra_schemas:
        schema.setdefault("components", {}).setdefault("schemas", {}).update(
            extra_schemas
        )
    return schema
