"""Generate a contract from the app's registered routers for selected paths."""

from typing import Any

from fastapi import FastAPI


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
