"""Mount the installed Trace to Skill dashboard with synthetic local state."""

from __future__ import annotations

from types import SimpleNamespace

from fastapi import FastAPI, Request
from fastapi.responses import Response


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
    from trace_to_skill.dashboard import create_app

    app: FastAPI = create_app(FixtureStore())
    write_count = 0

    @app.post("/api/spike-write")
    async def fixture_write(request: Request) -> dict[str, int]:
        """Exercise the actual dashboard's write middleware without saving a record."""
        nonlocal write_count
        body = await request.json()
        value = body.get("value")
        if not isinstance(value, str):
            raise ValueError("the fixture value must be a string")
        write_count += 1
        return {"write_count": write_count}

    rewrites = {
        "/": (
            (b'href="/style.css"', b'href="style.css"'),
            (b'src="/app.js"', b'src="app.js"'),
        ),
        "/app.js": ((b'fetch("/api/"', b'fetch("api/"'),),
    }

    @app.middleware("http")
    async def scope_asset_urls(request: Request, call_next) -> Response:
        """Keep the installed UI's known asset and API URLs under the session path."""
        response = await call_next(request)
        pairs = rewrites.get(request.url.path)
        if pairs is None or response.status_code != 200:
            return response
        content = b"".join([part async for part in response.body_iterator])
        for old, new in pairs:
            if old not in content:
                raise RuntimeError(
                    "Installed dashboard asset differs from the spike fixture."
                )
            content = content.replace(old, new)
        headers = {
            name: value
            for name, value in response.headers.items()
            if name not in {"content-length", "etag", "last-modified"}
        }
        return Response(content, headers=headers, status_code=response.status_code)

    return app
