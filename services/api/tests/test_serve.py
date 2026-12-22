"""ge_api.serve: the next release's API can listen on the port this one still holds."""

from __future__ import annotations

import gc
import logging
import runpy
import socket
from collections.abc import Callable
from typing import Any

import fastapi.routing
import pytest
from fastapi import APIRouter, Depends, FastAPI
from fastapi.testclient import TestClient
from starlette.middleware.gzip import GZipMiddleware

from ge_api import serve
from ge_api.adapters import harbor_roster


@pytest.fixture(autouse=True)
def roster(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The agent list's builds in order, none of which imports Harbor here."""
    built: list[str] = []

    def definitions() -> tuple[()]:
        """Record the build."""
        built.append("agents")
        return ()

    monkeypatch.setattr(harbor_roster, "native_agent_definitions", definitions)
    return built


def _routed_app() -> GZipMiddleware:
    """An app behind a middleware, its one route on an included router."""
    router = APIRouter()

    @router.get("/page")
    def page(found: str = Depends(lambda: "answered")) -> str:
        """Answer with what the dependency found."""
        return found

    app = FastAPI()
    app.include_router(router)
    return GZipMiddleware(app)


def _served(
    monkeypatch: pytest.MonkeyPatch, app: object, at_bind: Callable[[], None]
) -> list[str]:
    """Run `main` over *app* with no socket and no server, calling *at_bind* in place of
    the bind; the steps that ran."""
    steps: list[str] = []

    def bind(host: str, port: int) -> str:
        """Look at the state of the process as the port is taken."""
        del host, port
        steps.append("bind")
        at_bind()
        return "sock"

    monkeypatch.setattr(
        serve.uvicorn.Config, "load", lambda self: setattr(self, "loaded_app", app)
    )
    monkeypatch.setattr(serve, "bind_shared", bind)
    monkeypatch.setattr(
        serve.uvicorn.Server, "run", lambda self, sockets=None: steps.append("run")
    )
    serve.main([])
    return steps


def test_what_the_first_request_would_build_is_built_before_the_port_is_taken(
    monkeypatch: pytest.MonkeyPatch, roster: list[str]
) -> None:
    """The bind finds the agent list built, and a request then builds no route."""
    app = _routed_app()
    calls: list[str] = []
    analyse = fastapi.routing.get_dependant

    def counted(**kwargs: Any) -> object:
        """Count each route or dependency FastAPI analyses, which it does once built."""
        calls.append(str(kwargs["path"]))
        return analyse(**kwargs)

    monkeypatch.setattr(fastapi.routing, "get_dependant", counted)
    at_bind: list[tuple[list[str], int]] = []
    steps = _served(
        monkeypatch, app, lambda: at_bind.append((list(roster), len(calls)))
    )

    [(agents, routes)] = at_bind
    assert steps == ["bind", "run"] and agents == ["agents"] and routes
    assert TestClient(app).get("/page").json() == "answered"
    assert len(calls) == routes


@pytest.mark.parametrize("broken", ["routes", "agents"])
def test_a_build_that_fails_is_logged_and_the_port_is_still_taken(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    roster: list[str],
    broken: str,
) -> None:
    """One failed build stops neither the other one nor the start."""

    def fail(*_args: object) -> None:
        """Break as an import or a route's annotation would."""
        raise ImportError("no such module")

    if broken == "routes":
        monkeypatch.setattr(fastapi.routing, "iter_route_contexts", fail)
    else:
        monkeypatch.setattr(harbor_roster, "native_agent_definitions", fail)
    with caplog.at_level(logging.INFO):
        steps = _served(monkeypatch, _routed_app(), lambda: None)

    assert steps == ["bind", "run"]
    assert roster == (["agents"] if broken == "routes" else [])
    lines = [r.getMessage().split(" seconds=")[0] for r in caplog.records]
    failed = f"early build failed step={broken}"
    assert failed in lines and len([x for x in lines if "early build" in x]) == 2


def test_a_fastapi_without_the_route_walk_still_starts_this_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The module loads without that name: compose answers a failed import of it with
    plain uvicorn, whose port the next release cannot share."""
    monkeypatch.delattr(fastapi.routing, "iter_route_contexts")
    runpy.run_path(serve.__file__, run_name="loaded_again")
    assert _served(monkeypatch, _routed_app(), lambda: None) == ["bind", "run"]


def test_two_copies_listen_on_one_port_at_once() -> None:
    """The next release's api can bind and listen on the port this one holds."""
    first = serve.bind_shared("127.0.0.1", 0)
    port = first.getsockname()[1]
    second = serve.bind_shared("127.0.0.1", port)
    try:
        first.listen()
        second.listen()
        with socket.create_connection(("127.0.0.1", port), timeout=2):
            pass
    finally:
        first.close()
        second.close()


def test_the_app_loads_before_the_port_is_bound(
    monkeypatch: pytest.MonkeyPatch, roster: list[str]
) -> None:
    """The port takes this copy only after the app import and the early builds."""
    order: list[object] = []

    def bind(host: str, port: int) -> str:
        """Record the bind in call order instead of opening a socket."""
        order.append(("bind", host, port, tuple(roster)))
        return "sock"

    monkeypatch.setattr(serve.uvicorn.Config, "load", lambda self: order.append("load"))
    monkeypatch.setattr(serve, "bind_shared", bind)
    monkeypatch.setattr(
        serve.uvicorn.Server,
        "run",
        lambda self, sockets=None: order.append(("run", sockets)),
    )

    serve.main(["--port", "18001"])

    assert order == [
        "load",
        ("bind", "127.0.0.1", 18001, ("agents",)),
        ("run", ["sock"]),
    ]


@pytest.mark.asyncio
async def test_graceful_server_sets_stream_shutdown_before_super_shutdown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Shutdown signals open SSE streams before uvicorn waits for tasks to finish."""
    import asyncio
    from types import SimpleNamespace

    shutdown_event = asyncio.Event()
    wrapped = SimpleNamespace(
        application=SimpleNamespace(
            state=SimpleNamespace(stream_shutdown=shutdown_event)
        )
    )
    config = serve.uvicorn.Config(wrapped)
    config.load()
    saw_set: list[bool] = []

    async def fake_super_shutdown(self, sockets=None) -> None:
        """Record whether stream_shutdown was set before uvicorn drained."""
        saw_set.append(shutdown_event.is_set())

    monkeypatch.setattr(serve.uvicorn.Server, "shutdown", fake_super_shutdown)

    server = serve._GracefulServer(config)
    await server.shutdown()

    assert saw_set == [True]


@pytest.mark.asyncio
async def test_graceful_server_freezes_startup_objects_after_super_startup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Startup collects then freezes tracked objects after uvicorn startup finishes."""
    events: list[tuple[str, int]] = []
    real_collect = gc.collect
    real_freeze = gc.freeze

    def spy_collect(*args: object, **kwargs: object) -> int:
        """Record collection order and delegate to real gc.collect."""
        del args, kwargs
        events.append(("collect", gc.get_freeze_count()))
        return real_collect()

    def spy_freeze() -> None:
        """Record freeze order and delegate to real gc.freeze."""
        events.append(("freeze", gc.get_freeze_count()))
        real_freeze()

    async def fake_super_startup(self, sockets=None) -> None:
        """Record freeze count before returning from parent startup."""
        del sockets
        events.append(("super_startup", gc.get_freeze_count()))

    async def run_startup() -> tuple[int, int]:
        """Run startup in a nested frame so local server/config drop before restore."""
        config = serve.uvicorn.Config(lambda *_args: None)
        server = serve._GracefulServer(config)
        before_count = gc.get_freeze_count()
        await server.startup()
        return before_count, gc.get_freeze_count()

    monkeypatch.setattr(serve.uvicorn.Server, "startup", fake_super_startup)
    monkeypatch.setattr(serve.gc, "collect", spy_collect)
    monkeypatch.setattr(serve.gc, "freeze", spy_freeze)

    try:
        before, after = await run_startup()
    finally:
        gc.unfreeze()
        real_collect()
        real_freeze()

    assert events == [
        ("super_startup", before),
        ("collect", before),
        ("freeze", before),
    ]
    assert after > before


def test_serve_loads_the_callers_application(monkeypatch: pytest.MonkeyPatch) -> None:
    """The composed app uses the same graceful server as the default."""
    from unittest.mock import Mock

    server = Mock()
    monkeypatch.setattr(serve, "_GracefulServer", server)
    monkeypatch.setattr(serve, "bind_shared", Mock())
    monkeypatch.setattr(serve.uvicorn.Config, "load", Mock())
    serve.main([], app="example.api:app")
    assert server.call_args.args[0].app == "example.api:app"
    server.return_value.run.assert_called_once()


@pytest.mark.asyncio
async def test_the_running_line_is_logged_once_the_shared_socket_listens() -> None:
    """Review (PR 4210): ge-release.sh waits for uvicorn's running line, which uvicorn
    skips for sockets it did not bind, so the server logs it once this one listens."""
    import logging

    sock = serve.bind_shared("127.0.0.1", 0)
    port = sock.getsockname()[1]
    seen: list[tuple[str, bool]] = []

    class Probe(logging.Handler):
        """Record each running line and whether the port took a connection then."""

        def emit(self, record: logging.LogRecord) -> None:
            """Try the port as the line is logged."""
            message = record.getMessage()
            if message.startswith("Uvicorn running on"):
                try:
                    socket.create_connection(("127.0.0.1", port), timeout=1).close()
                    seen.append((message, True))
                except OSError:
                    seen.append((message, False))

    config = serve.uvicorn.Config(lambda *_args: None, port=port, lifespan="off")
    config.load()
    # After Config, whose logging setup drops handlers already on uvicorn's loggers.
    probe = Probe()
    logging.getLogger("uvicorn.error").addHandler(probe)
    server = serve._GracefulServer(config)
    # What uvicorn's Server._serve sets up before it calls startup.
    server.lifespan = config.lifespan_class(config)
    try:
        await server.startup(sockets=[sock])
    finally:
        logging.getLogger("uvicorn.error").removeHandler(probe)
        for listener in getattr(server, "servers", []):
            listener.close()
        sock.close()
        gc.unfreeze()
        gc.collect()
        gc.freeze()

    want = f"Uvicorn running on http://127.0.0.1:{port} (Press CTRL+C to quit)"
    assert seen == [(want, True)]
