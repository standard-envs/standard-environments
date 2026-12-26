"""Serves the API on a port the next release's copy can share (ge-release.sh)."""

from __future__ import annotations

import argparse
import asyncio
import gc
import logging
import socket
import time
from collections.abc import Iterator

import uvicorn

from ge_core.process_logging import info_line

APP = "ge_api.main:app"
#: By name: production runs this file as `__main__`.
logger = logging.getLogger("ge_api.serve")
_build_line = info_line("ge_api.serve.early_build")


def _layers(loaded_app: object) -> Iterator[object]:
    """Each ASGI layer of *loaded_app* from the outside in, middleware first."""
    current: object | None = loaded_app
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = getattr(current, "app", getattr(current, "application", None))


def _stream_shutdown(loaded_app: object) -> asyncio.Event | None:
    """Unwrap ASGI middleware layers to find `app.state.stream_shutdown`."""
    for layer in _layers(loaded_app):
        event = getattr(getattr(layer, "state", None), "stream_shutdown", None)
        if isinstance(event, asyncio.Event):
            return event
    return None


def _build_routes(config: uvicorn.Config) -> int:
    """Build the included routers' routes, which FastAPI leaves to the first request
    that walks past them; returns how many there are."""
    # Imported here, so a release of FastAPI without it fails this build alone.
    from fastapi.routing import iter_route_contexts

    layers = _layers(config.loaded_app)
    routes = next(layer.routes for layer in layers if hasattr(layer, "routes"))
    return sum(1 for _ in iter_route_contexts(routes))


def _build_agents(_config: uvicorn.Config) -> int:
    """Import Harbor's agent classes, which the first Agents page would wait for."""
    from ge_api.adapters.harbor_roster import native_agent_definitions

    return len(native_agent_definitions())


def _build_early(config: uvicorn.Config) -> None:
    """Build what depends on the code alone while no one waits for this process; a
    build that fails is logged and left to the first request, never stopping a start."""
    for name, build in (("routes", _build_routes), ("agents", _build_agents)):
        began = time.perf_counter()
        try:
            built = build(config)
        except Exception:
            logger.warning("early build failed step=%s", name, exc_info=True)
            continue
        seconds = time.perf_counter() - began
        _build_line.info(
            "early build step=%s built=%d seconds=%.2f", name, built, seconds
        )


class _GracefulServer(uvicorn.Server):
    """Uvicorn server that freezes startup objects and drains SSE streams on stop."""

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        """Log uvicorn's running line once the socket listens, then freeze the heap."""
        await super().startup(sockets=sockets)
        # uvicorn logs it only for sockets it binds itself; ge-release.sh waits for it.
        if sockets is not None:
            self._log_started_message(sockets)
        gc.collect()
        gc.freeze()

    async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
        """Signal open SSE streams to end cleanly before waiting on active tasks."""
        shutdown_event = _stream_shutdown(self.config.loaded_app)
        if shutdown_event is not None:
            shutdown_event.set()
        await super().shutdown(sockets=sockets)


def bind_shared(host: str, port: int) -> socket.socket:
    """Bind *host*:*port* with SO_REUSEPORT, so a new copy can share it."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    # Review (PR 1427): sibling containers share uid 65532 and could join this port,
    # but code there already holds this env file, Cloud SQL login and metadata token
    # (compose.yaml), and no task code runs on this host (CLAUDE.md Production rule 2).
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
    sock.bind((host, port))
    return sock


def main(argv: list[str] | None = None, *, app: str = APP) -> None:
    """Load the app before binding, so this copy joins the port only once it answers."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8001)
    args = parser.parse_args(argv)
    config = uvicorn.Config(app, host=args.host, port=args.port)
    config.load()
    _build_early(config)
    # uvicorn listens on the socket only after the app's lifespan startup has finished.
    _GracefulServer(config).run(sockets=[bind_shared(args.host, args.port)])


if __name__ == "__main__":
    main()
