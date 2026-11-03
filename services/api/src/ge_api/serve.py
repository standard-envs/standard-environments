"""Serves the API on a port the next release's copy can share (ge-release.sh)."""

from __future__ import annotations

import argparse
import socket

import uvicorn

APP = "ge_api.main:app"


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


def main(argv: list[str] | None = None) -> None:
    """Load the app before binding, so this copy joins the port only once it answers."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8001)
    args = parser.parse_args(argv)
    config = uvicorn.Config(APP, host=args.host, port=args.port)
    config.load()
    # uvicorn listens on the socket only after the app's lifespan startup has finished.
    uvicorn.Server(config).run(sockets=[bind_shared(args.host, args.port)])


if __name__ == "__main__":
    main()
