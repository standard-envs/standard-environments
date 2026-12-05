"""Local-only, single-generation browser terminal and dashboard relay."""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import secrets
import time
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, urlsplit

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response

from scripts.trace_studio_spike.browser_origins import (
    SyntheticHttpsProfile,
    validate_browser_origins,
)

# The loopback fixture loads both modules together, and the launcher owns the PTY
# size format.
from scripts.trace_studio_spike.launcher import (
    READ_ONLY_DASHBOARD_METHODS,
    WRITE_OUTCOME_UNKNOWN_CODE,
    valid_terminal_dimension,
)

TICKET_SECONDS = 60
COOKIE_SECONDS = 300
COOKIE_NAME = "trace_dashboard"
_WRITE_OUTCOME_UNKNOWN = "Dashboard write outcome unknown. Do not retry."
HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
    "host",
    "content-length",
}


@dataclass(frozen=True, slots=True)
class Binding:
    """Identify the one synthetic principal and session generation."""

    user_id: str
    session_id: str
    generation: int


@dataclass(frozen=True, slots=True)
class _Authority:
    """Bind a short-lived bearer to its exact intended use."""

    binding: Binding
    purpose: str
    expires: float


@dataclass(slots=True)
class _DashboardDispatch:
    """Track authorization and whether one dashboard write may have left relay."""

    binding: Binding
    expires: float | None
    mutating: bool
    started: bool = False


class LocalRelay:
    """Own disposable authority and active connections for one local session."""

    def __init__(
        self,
        binding: Binding,
        app_origin: str,
        relay_origin: str,
        launcher_token: str,
        *,
        https_profile: SyntheticHttpsProfile | None = None,
    ) -> None:
        """Keep trusted configuration outside all browser and shell messages."""
        if https_profile is None:
            app_origin, relay_origin = validate_browser_origins(
                app_origin, relay_origin
            )
        elif (
            app_origin != https_profile.app_origin
            or relay_origin != https_profile.relay_origin
            or binding
            != Binding(
                "synthetic-admin", https_profile.session_id, https_profile.generation
            )
        ):
            raise ValueError("Synthetic HTTPS profile binding refused.")
        self.https_profile = https_profile
        if not launcher_token:
            raise ValueError("A launcher credential is required.")
        self.binding = binding
        self.app_origin = app_origin
        self.relay_origin = relay_origin
        self._launcher_token = launcher_token
        self._active = True
        self._revoked = asyncio.Event()
        self._tickets: dict[str, _Authority] = {}
        self._cookies: dict[str, _Authority] = {}
        self._browser: WebSocket | None = None
        self._launcher: WebSocket | None = None
        self._sockets: set[WebSocket] = set()
        self._pending: dict[str, asyncio.Future[dict]] = {}
        self._dispatches: dict[str, _DashboardDispatch] = {}
        self._launcher_send = asyncio.Lock()
        self._browser_send = asyncio.Lock()
        self.launcher_connected = asyncio.Event()
        self.browser_connected = asyncio.Event()

    def current(self, binding: Binding) -> bool:
        """Fence authority against revocation and the current trusted generation."""
        return self._active and binding == self.binding

    def issue_ticket(self, purpose: str) -> str:
        """Mint one-use authority for the configured synthetic principal."""
        if not self._active or purpose not in {"terminal", "dashboard"}:
            raise HTTPException(403, "Session unavailable")
        self._discard_expired()
        token = secrets.token_urlsafe(32)
        self._tickets[token] = _Authority(
            self.binding, purpose, time.monotonic() + TICKET_SECONDS
        )
        return token

    def consume_ticket(self, token: str, purpose: str, binding: Binding) -> bool:
        """Consume a ticket once, including when a wrong binding presents it."""
        self._discard_expired()
        authority = self._tickets.pop(token, None)
        return bool(
            authority
            and authority.purpose == purpose
            and authority.binding == binding
            and self.current(binding)
            and authority.expires > time.monotonic()
        )

    def _discard_expired(self) -> None:
        """Drop obsolete authority when another mint or exchange occurs."""
        now = time.monotonic()
        for registry in (self._tickets, self._cookies):
            expired = [
                token
                for token, authority in registry.items()
                if authority.expires <= now
            ]
            for token in expired:
                registry.pop(token)

    def _fail_pending(self) -> None:
        """Wake dashboard requests immediately when their transport is lost."""
        for future in self._pending.values():
            if not future.done():
                future.set_exception(HTTPException(503, "Launcher unavailable"))
        self._pending.clear()

    async def revoke(self) -> None:
        """Invalidate all authority and close both live transports on an event."""
        self._active = False
        self._revoked.set()
        self._tickets.clear()
        self._cookies.clear()
        self._fail_pending()
        self.launcher_connected.clear()
        self.browser_connected.clear()
        sockets = self._sockets | {
            socket for socket in (self._browser, self._launcher) if socket
        }
        await asyncio.gather(
            *(self._close(socket, 4403) for socket in sockets), return_exceptions=True
        )

    async def _close(self, socket: WebSocket, code: int) -> None:
        """Close a transport while tolerating an already disconnected peer."""
        with suppress(RuntimeError, WebSocketDisconnect):
            await socket.close(code=code)

    async def _send(self, message: dict) -> None:
        """Serialize terminal and dashboard writes over the single launcher."""
        async with self._launcher_send:
            if not self._active:
                raise HTTPException(403, "Session unavailable")
            if self._launcher is None:
                raise HTTPException(503, "Launcher unavailable")
            if message.get("type") == "dashboard_request":
                pending = self._pending.get(message["id"])
                if pending is None or pending.done():
                    raise HTTPException(503, "Launcher unavailable")
                dispatch = self._dispatches[message["id"]]
                if not self.current(dispatch.binding):
                    raise HTTPException(403, "Session unavailable")
                if (
                    dispatch.expires is not None
                    and dispatch.expires <= time.monotonic()
                ):
                    raise HTTPException(403, "Dashboard authorization required")
                dispatch.started = True
            try:
                await self._launcher.send_json(message)
            except (RuntimeError, WebSocketDisconnect) as error:
                raise HTTPException(503, "Launcher unavailable") from error

    async def dashboard(
        self, message: dict, binding: Binding, *, expires: float | None = None
    ) -> dict:
        """Wait on one correlated launcher response without recurring reads."""
        if not self.current(binding):
            raise HTTPException(403, "Session unavailable")
        request_id = secrets.token_urlsafe(18)
        future = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        dispatch = _DashboardDispatch(
            binding, expires, message.get("method") not in READ_ONLY_DASHBOARD_METHODS
        )
        self._dispatches[request_id] = dispatch
        try:
            try:
                remaining = None if expires is None else expires - time.monotonic()
                async with asyncio.timeout(remaining):
                    await self._send(
                        {"type": "dashboard_request", "id": request_id, **message}
                    )
                    response = await future
                    if not self.current(binding):
                        raise HTTPException(403, "Session unavailable")
            except (HTTPException, TimeoutError) as error:
                if dispatch.mutating and dispatch.started:
                    raise HTTPException(502, _WRITE_OUTCOME_UNKNOWN) from error
                if isinstance(error, TimeoutError):
                    raise HTTPException(
                        403, "Dashboard authorization required"
                    ) from error
                raise
            if (
                dispatch.mutating
                and response.get("error") == WRITE_OUTCOME_UNKNOWN_CODE
            ):
                raise HTTPException(502, _WRITE_OUTCOME_UNKNOWN)
            return response
        finally:
            self._pending.pop(request_id, None)
            self._dispatches.pop(request_id, None)
            if not future.done():
                future.cancel()
            elif not future.cancelled():
                future.exception()


def _binding(relay: LocalRelay, session_id: str, generation: int) -> Binding:
    """Resolve a path only against the trusted principal and current generation."""
    binding = Binding(relay.binding.user_id, session_id, generation)
    if not relay.current(binding):
        raise HTTPException(403, "Session unavailable")
    return binding


def _app() -> FastAPI:
    """Create a disposable app without exposed documentation endpoints."""
    return FastAPI(docs_url=None, redoc_url=None, openapi_url=None)


async def _receive_text(socket: WebSocket) -> str:
    """Reject binary frames and recognize disconnection before decoding payloads."""
    message = await socket.receive()
    if message["type"] == "websocket.disconnect":
        raise WebSocketDisconnect(message.get("code", 1000))
    data = message.get("text")
    if not isinstance(data, str):
        raise ValueError("A text frame is required")
    return data


def _dashboard_path(binding: Binding) -> str:
    """Scope the host-only cookie to one generation's dashboard subtree."""
    return f"/dashboard/{quote(binding.session_id, safe='')}/{binding.generation}/"


async def _request_disconnected(request: Request) -> None:
    """Wait on incoming ASGI events until the pending browser request disconnects."""
    while (await request.receive())["type"] != "http.disconnect":
        pass


async def _synthetic_launcher_ready(relay: LocalRelay, request: Request) -> None:
    """Wait once for trusted readiness, revocation or the request's disconnection."""
    if relay.launcher_connected.is_set():
        return
    ready = asyncio.create_task(relay.launcher_connected.wait())
    ended = asyncio.create_task(relay._revoked.wait())
    disconnected = asyncio.create_task(_request_disconnected(request))
    tasks = {ready, ended, disconnected}
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        if ended in done or disconnected in done or not relay.current(relay.binding):
            raise HTTPException(403, "Session unavailable")
        if not relay.launcher_connected.is_set():
            raise HTTPException(503, "Launcher unavailable")
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def create_relay(relay: LocalRelay, *, bootstrap_token: str | None = None) -> FastAPI:
    """Expose authenticated local terminal and scoped dashboard transports."""
    if bootstrap_token is not None and (
        relay.https_profile is None or not bootstrap_token
    ):
        raise ValueError(
            "Synthetic ticket issuance requires the explicit HTTPS profile."
        )
    app = _app()
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[relay.app_origin],
        allow_credentials=True,
        allow_methods=["POST"],
        allow_headers=["content-type"]
        + (["x-trace-studio-bootstrap"] if bootstrap_token is not None else []),
    )

    @app.middleware("http")
    async def browser_host(request: Request, call_next):
        """Refuse browser HTTP authority addressed to any other host or port."""
        if request.headers.getlist("host") != [urlsplit(relay.relay_origin).netloc] or (
            relay.https_profile is not None and request.url.scheme != "https"
        ):
            return JSONResponse({"detail": "Host refused"}, status_code=403)
        return await call_next(request)

    if bootstrap_token is not None:

        def authorize_synthetic(request: Request) -> None:
            """Require the exact origin, bootstrap bearer and live synthetic binding."""
            if request.headers.getlist("origin") != [relay.app_origin]:
                raise HTTPException(403, "Origin refused")
            if (
                len(request.headers.getlist("x-trace-studio-bootstrap")) != 1
                or not secrets.compare_digest(
                    request.headers.get("x-trace-studio-bootstrap", "").encode(),
                    bootstrap_token.encode(),
                )
                or not relay.current(relay.binding)
            ):
                raise HTTPException(403, "Bootstrap refused")

        @app.post("/synthetic-tickets")
        async def synthetic_tickets(
            request: Request, purpose: str | None = None
        ) -> dict:
            """Require trusted bootstrap authority for synthetic tickets."""
            authorize_synthetic(request)
            if purpose not in {None, "dashboard"}:
                raise HTTPException(400, "Invalid ticket purpose")
            await _synthetic_launcher_ready(relay, request)
            authorize_synthetic(request)
            return _issue_browser_tickets(relay, purpose)

        @app.post("/synthetic-revoke")
        async def synthetic_revoke(request: Request) -> dict:
            """Revoke only the configured synthetic generation."""
            authorize_synthetic(request)
            await relay.revoke()
            return {"revoked": True}

    @app.websocket("/terminal/{session_id}/{generation}")
    async def terminal(socket: WebSocket, session_id: str, generation: int) -> None:
        """Reject foreign origins before upgrade or ticket consumption."""
        binding = Binding(relay.binding.user_id, session_id, generation)
        if (
            socket.headers.getlist("host") != [urlsplit(relay.relay_origin).netloc]
            or socket.headers.getlist("origin") != [relay.app_origin]
            or (relay.https_profile is not None and socket.url.scheme != "wss")
            or not relay.current(binding)
        ):
            await socket.close(code=4403)
            return
        if relay.https_profile is not None:
            protocols = socket.headers.getlist("sec-websocket-protocol")
            parts = protocols[0].split(",") if len(protocols) == 1 else []
            parts = [part.strip() for part in parts]
            if (
                len(parts) != 2
                or parts[0] != "trace-studio"
                or not relay.consume_ticket(parts[1], "terminal", binding)
            ):
                await socket.close(code=4403)
                return
            await socket.accept(subprotocol="trace-studio")
        else:
            await socket.accept()
        relay._sockets.add(socket)
        try:
            if not relay.current(binding):
                await relay._close(socket, 4403)
                return
            if relay.https_profile is None:
                ticket = await _receive_text(socket)
                if not relay.consume_ticket(ticket, "terminal", binding):
                    await relay._close(socket, 4403)
                    return
            if relay._browser is not None:
                await relay._close(socket, 4409)
                return
            relay._browser = socket
            relay.browser_connected.set()
            while relay.current(binding):
                message = json.loads(await _receive_text(socket))
                if not relay.current(binding):
                    raise ValueError("Session unavailable")
                if not isinstance(message, dict):
                    raise ValueError("Invalid terminal command")
                if message.get("type") == "input" and isinstance(
                    message.get("data"), str
                ):
                    command = {"type": "input", "data": message["data"]}
                elif message.get("type") == "resize" and all(
                    valid_terminal_dimension(message.get(key))
                    for key in ("cols", "rows")
                ):
                    command = {
                        "type": "resize",
                        "cols": message["cols"],
                        "rows": message["rows"],
                    }
                elif message.get("type") == "refresh":
                    command = {"type": "refresh"}
                else:
                    raise ValueError("Invalid terminal command")
                await relay._send(command)
        except (ValueError, HTTPException):
            await relay._close(socket, 4403)
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            relay._sockets.discard(socket)
            if relay._browser is socket:
                relay._browser = None
                relay.browser_connected.clear()

    @app.websocket("/launcher/{session_id}/{generation}")
    async def launcher(socket: WebSocket, session_id: str, generation: int) -> None:
        """Authenticate the trusted launcher before pairing any session bytes."""
        binding = Binding(relay.binding.user_id, session_id, generation)
        port = urlsplit(relay.relay_origin).port or 80
        host = (
            urlsplit(relay.relay_origin).netloc
            if relay.https_profile is not None
            else "127.0.0.1" + (f":{port}" if port != 80 else "")
        )
        if (
            socket.headers.getlist("host") != [host]
            or socket.headers.getlist("origin")
            or (relay.https_profile is not None and socket.url.scheme != "wss")
            or not relay.current(binding)
        ):
            await socket.close(code=4403)
            return
        if relay.https_profile is not None and (
            len(socket.headers.getlist("authorization")) != 1
            or not secrets.compare_digest(
                socket.headers.get("authorization", "").encode(),
                f"Bearer {relay._launcher_token}".encode(),
            )
            or relay._launcher is not None
        ):
            await socket.close(code=4403)
            return
        await socket.accept()
        relay._sockets.add(socket)
        try:
            if not relay.current(binding):
                await relay._close(socket, 4403)
                return
            token = (
                await _receive_text(socket)
                if relay.https_profile is None
                else relay._launcher_token
            )
            if (
                not secrets.compare_digest(
                    token.encode(), relay._launcher_token.encode()
                )
                or not relay.current(binding)
                or relay._launcher is not None
            ):
                await relay._close(socket, 4403)
                return
            relay._launcher = socket
            relay.launcher_connected.set()
            while relay.current(binding):
                message = json.loads(await _receive_text(socket))
                if not relay.current(binding):
                    raise ValueError("Session unavailable")
                if not isinstance(message, dict):
                    raise ValueError("Invalid launcher message")
                if message.get("type") == "pty" and isinstance(
                    message.get("data"), str
                ):
                    async with relay._browser_send:
                        browser = relay._browser
                        if browser is not None and relay.current(binding):
                            with suppress(WebSocketDisconnect, RuntimeError):
                                await browser.send_text(message["data"])
                elif message.get("type") == "dashboard_response":
                    request_id = message.get("id")
                    if not isinstance(request_id, str):
                        raise ValueError("Invalid dashboard response")
                    future = relay._pending.get(request_id)
                    if future is not None and not future.done():
                        future.set_result(message)
                else:
                    raise ValueError("Invalid launcher message")
        except ValueError:
            await relay._close(socket, 4403)
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            relay._sockets.discard(socket)
            if relay._launcher is socket:
                relay._launcher = None
                relay.launcher_connected.clear()
                relay._fail_pending()
                if relay._browser is not None:
                    await relay._close(relay._browser, 1012)

    @app.post("/dashboard-cookie/{session_id}/{generation}")
    async def dashboard_cookie(
        request: Request, session_id: str, generation: int
    ) -> Response:
        """Exchange one origin-bound ticket for a short-lived host-only cookie."""
        if request.headers.getlist("origin") != [relay.app_origin]:
            raise HTTPException(403, "Origin refused")
        binding = _binding(relay, session_id, generation)
        try:
            body = await request.json()
        except ValueError as error:
            raise HTTPException(400, "Invalid ticket") from error
        ticket = body.get("ticket") if isinstance(body, dict) else None
        if not isinstance(ticket, str) or not relay.consume_ticket(
            ticket, "dashboard", binding
        ):
            raise HTTPException(403, "Invalid ticket")
        cookie = secrets.token_urlsafe(32)
        relay._cookies[cookie] = _Authority(
            binding, "dashboard", time.monotonic() + COOKIE_SECONDS
        )
        response = JSONResponse({"ready": True}, headers={"Cache-Control": "no-store"})
        response.set_cookie(
            COOKIE_NAME,
            cookie,
            max_age=COOKIE_SECONDS,
            path=_dashboard_path(binding),
            secure=True,
            httponly=True,
            samesite="none" if relay.https_profile is not None else "strict",
        )
        return response

    @app.api_route(
        "/dashboard/{session_id}/{generation}/{path:path}",
        methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    )
    async def dashboard(
        request: Request, session_id: str, generation: int, path: str
    ) -> Response:
        """Forward a cookie-authorized path to the launcher's fixed upstream."""
        binding = _binding(relay, session_id, generation)
        authority = relay._cookies.get(request.cookies.get(COOKIE_NAME, ""))
        if not (
            authority
            and authority.binding == binding
            and authority.expires > time.monotonic()
        ):
            raise HTTPException(403, "Dashboard authorization required")
        origins = request.headers.getlist("origin")
        origin = origins[0] if len(origins) == 1 else None
        if len(origins) > 1 or (origin and origin != relay.relay_origin):
            raise HTTPException(403, "Origin refused")
        if (
            request.method not in READ_ONLY_DASHBOARD_METHODS
            and origin != relay.relay_origin
        ):
            raise HTTPException(403, "Origin required")
        if (
            path.startswith("/")
            or any(part in {".", ".."} for part in path.split("/"))
            or "\\" in path
        ):
            raise HTTPException(400, "Invalid dashboard path")
        upstream_path = "/" + quote(path, safe="/:@!$&'()*+,;=-._~")
        if request.url.query:
            upstream_path += "?" + request.url.query
        try:
            async with asyncio.timeout(authority.expires - time.monotonic()):
                body = await request.body()
        except TimeoutError as error:
            raise HTTPException(403, "Dashboard authorization required") from error
        result = await relay.dashboard(
            {
                "method": request.method,
                "path": upstream_path,
                "headers": {
                    key: value
                    for key, value in request.headers.items()
                    if key.lower() not in HOP_HEADERS | {"cookie", "authorization"}
                },
                "body": base64.b64encode(body).decode("ascii"),
            },
            binding,
            expires=authority.expires,
        )
        try:
            status = result["status"]
            headers = result["headers"]
            content = base64.b64decode(result["body"], validate=True)
            if (
                type(status) is not int
                or not 200 <= status <= 599
                or not isinstance(headers, dict)
            ):
                raise ValueError("Invalid dashboard response")
            if any(
                not isinstance(key, str)
                or not isinstance(value, str)
                or any(character in key + value for character in "\r\n")
                for key, value in headers.items()
            ):
                raise ValueError("Invalid dashboard response headers")
            headers = {
                key: value
                for key, value in headers.items()
                if key.lower()
                not in HOP_HEADERS
                | {
                    "set-cookie",
                    "x-frame-options",
                    "content-security-policy",
                    "content-encoding",
                }
            }
        except (KeyError, TypeError, ValueError, binascii.Error) as error:
            detail = (
                "Invalid dashboard response"
                if request.method in READ_ONLY_DASHBOARD_METHODS
                else _WRITE_OUTCOME_UNKNOWN
            )
            raise HTTPException(502, detail) from error
        headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; "
            f"frame-ancestors {relay.app_origin}; base-uri 'self'; object-src 'none'; "
            "form-action 'none'"
        )
        headers["Cache-Control"] = "no-store"
        headers["X-Content-Type-Options"] = "nosniff"
        return Response(content=content, status_code=status, headers=headers)

    return app


def _issue_browser_tickets(relay: LocalRelay, purpose: str | None) -> dict:
    """Issue the same purpose-scoped authority for each authenticated fixture issuer."""
    if purpose not in {None, "dashboard"}:
        raise HTTPException(400, "Invalid ticket purpose")
    binding = relay.binding
    issued = {
        "dashboard_ticket": relay.issue_ticket("dashboard"),
        "relay_origin": relay.relay_origin,
        "session_id": binding.session_id,
        "generation": binding.generation,
    }
    if relay.https_profile is not None:
        issued["terminal_auth"] = "subprotocol"
    if purpose is None:
        issued["terminal_ticket"] = relay.issue_ticket("terminal")
    return issued


def create_page_app(
    relay: LocalRelay,
    *,
    bootstrap_token: str,
    xterm_js: Path | None = None,
    xterm_css: Path | None = None,
) -> FastAPI:
    """Serve a local page and trusted installed assets without fetching dependencies."""
    if not bootstrap_token:
        raise ValueError("A browser bootstrap credential is required.")
    app = _app()
    directory = Path(__file__).parent
    terminal_assets = {
        "/xterm.js": (
            xterm_js.read_bytes() if xterm_js is not None else None,
            "text/javascript",
        ),
        "/xterm.css": (
            xterm_css.read_bytes() if xterm_css is not None else None,
            "text/css",
        ),
    }

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        """Restrict the local page to its declared relay and local static assets."""
        if request.headers.getlist("host") != [urlsplit(relay.app_origin).netloc]:
            return JSONResponse({"detail": "Host refused"}, status_code=403)
        response = await call_next(request)
        websocket_origin = relay.relay_origin.replace("https://", "wss://").replace(
            "http://", "ws://"
        )
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            f"connect-src 'self' {relay.relay_origin} {websocket_origin}; "
            f"frame-src {relay.relay_origin}; frame-ancestors 'none'; "
            "base-uri 'none'; object-src 'none'; form-action 'none'"
        )
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.get("/")
    async def index() -> FileResponse:
        """Return the disposable browser page beside this module."""
        return FileResponse(directory / "index.html", media_type="text/html")

    @app.get("/index.js")
    async def javascript() -> FileResponse:
        """Return the trusted page script with an explicit JavaScript content type."""
        return FileResponse(directory / "index.js", media_type="text/javascript")

    @app.get("/xterm.js")
    @app.get("/xterm.css")
    async def terminal_asset(request: Request) -> Response:
        """Serve installed xterm bytes captured before the terminal can modify files."""
        content, media_type = terminal_assets[request.url.path]
        if content is None:
            raise HTTPException(404, "Local xterm asset unavailable")
        return Response(content, media_type=media_type)

    @app.post("/tickets")
    async def tickets(request: Request, purpose: str | None = None) -> dict:
        """Require trusted bootstrap authority before minting browser tickets."""
        if request.headers.getlist("origin") != [relay.app_origin]:
            raise HTTPException(403, "Origin refused")
        if not secrets.compare_digest(
            request.headers.get("x-trace-studio-bootstrap", "").encode(),
            bootstrap_token.encode(),
        ):
            raise HTTPException(403, "Bootstrap refused")
        return _issue_browser_tickets(relay, purpose)

    return app
