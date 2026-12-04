"""Mount the installed Trace to Skill dashboard with synthetic local state."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import Response
from fastapi.routing import APIRoute


class FixtureStore:
    """Supply the dashboard's read model without opening a database."""

    workspace = SimpleNamespace(config={"backend": "synthetic memory"})

    def documents(self, kind: str) -> list[dict[str, object]]:
        """Start with an empty synthetic trace workspace."""
        return []

    def skills(self) -> list[dict[str, object]]:
        """Start without any uploaded skill proposals."""
        return []

    def graph(self) -> dict[str, list[object]]:
        """Return an empty evidence graph for the browser fixture."""
        return {"nodes": [], "edges": []}


def create_dashboard() -> FastAPI:
    """Use TTS's original Host, Origin and write-token checks with fixture data."""
    from trace_to_skill import dashboard

    app: FastAPI = dashboard.create_app(FixtureStore())
    write_count = 0
    directory = Path(dashboard.__file__).parent / "web"
    assets = {}
    for path, (filename, media_type, rewrites) in {
        "/": (
            "index.html",
            "text/html",
            (
                (b'href="/style.css"', b'href="style.css"'),
                (b'src="/app.js"', b'src="app.js"'),
            ),
        ),
        "/app.js": (
            "app.js",
            "text/javascript",
            ((b'fetch("/api/"', b'fetch("api/"'),),
        ),
        "/style.css": ("style.css", "text/css", ()),
    }.items():
        content = (directory / filename).read_bytes()
        for old, new in rewrites:
            if old not in content:
                raise RuntimeError(
                    "Installed dashboard asset differs from the spike fixture."
                )
            content = content.replace(old, new)
        assets[path] = (content, media_type)
    app.router.routes[:] = [
        route
        for route in app.router.routes
        if not (
            isinstance(route, APIRoute)
            and route.path in assets
            and route.methods == {"GET"}
        )
    ]

    @app.get("/")
    @app.get("/app.js")
    @app.get("/style.css")
    async def static_asset(request: Request) -> Response:
        """Serve startup snapshots under the installed authorization checks."""
        content, media_type = assets[request.url.path]
        return Response(content, media_type=media_type)

    @app.post("/api/spike-write")
    async def fixture_write(request: Request) -> dict[str, int]:
        """Exercise the actual dashboard's write middleware without saving a record."""
        nonlocal write_count
        try:
            body = await request.json()
        except ValueError as error:
            raise HTTPException(400, "the fixture body must be valid JSON") from error
        if not isinstance(body, dict) or not isinstance(body.get("value"), str):
            raise HTTPException(400, "the fixture value must be a string")
        write_count += 1
        return {"write_count": write_count}

    @app.middleware("http")
    async def security_headers(request: Request, call_next) -> Response:
        """Keep installed response restrictions and deny form submission explicitly."""
        response = await call_next(request)
        policy = response.headers.get(
            "Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'"
        )
        response.headers["Content-Security-Policy"] = f"{policy}; form-action 'none'"
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    return app
