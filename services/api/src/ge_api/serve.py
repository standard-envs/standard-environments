"""Serves the API on a port the next release's copy can share (ge-release.sh)."""

from __future__ import annotations

import argparse
import asyncio
import gc
import socket

import uvicorn

APP = "ge_api.main:app"


def _stream_shutdown(loaded_app: object) -> asyncio.Event | None:
    """Unwrap ASGI middleware layers to find `app.state.stream_shutdown`."""
    current: object | None = loaded_app
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        state = getattr(current, "state", None)
        event = getattr(state, "stream_shutdown", None)
        if isinstance(event, asyncio.Event):
            return event
        current = getattr(current, "app", getattr(current, "application", None))
    return None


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
    # uvicorn listens on the socket only after the app's lifespan startup has finished.
    _GracefulServer(config).run(sockets=[bind_shared(args.host, args.port)])


if __name__ == "__main__":
    main()
