"""se sandbox mcp commands."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from ge_cli import _push, _sandbox
from ge_cli.main import app

FIRST = "11111111-1111-4111-8111-111111111111"
SECOND = "22222222-2222-4222-8222-222222222222"
ORG = "99999999-9999-4999-8999-999999999999"
URL = "https://auth.example/linear?state=secret-state"
SERVERS = [
    {
        "key": "linear",
        "name": "Linear",
        "url": "https://mcp.linear.app/mcp",
        "auth_kind": "oauth",
        "icon": "linear",
    },
    {
        "key": "notion",
        "name": "Notion",
        "url": "https://mcp.notion.com/mcp",
        "auth_kind": "oauth",
        "icon": "notion",
    },
]


@pytest.fixture
def sandbox_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Isolate config home and save a fake SE login."""
    cfg = tmp_path / "se-cfg"
    cfg.mkdir()
    monkeypatch.setenv("SE_CONFIG_HOME", str(cfg))
    monkeypatch.delenv("GE_CONFIG_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    program = tmp_path / "bin" / "se"
    program.parent.mkdir()
    program.touch(mode=0o755)
    monkeypatch.setattr("sys.argv", [str(program)])
    _push.save_login(_push.Login(url="https://se.example/api/ge", key="key"))
    return cfg


def _connection(
    *,
    connection_id: str = FIRST,
    organization_id: str | None = None,
    server: str = "linear",
    state: str = "connected",
    account_label: str | None = "me@example.com",
    approved_by: str | None = "user-1",
    approved_by_name: str | None = "Ada Lovelace",
    allowed_tools: list[str] | None = None,
    used_by: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Build a server-shaped connection row from GET /sandbox-connections."""
    owner = f"org_member:{organization_id}" if organization_id else "user:user-1"
    return {
        "connection_id": connection_id,
        "user_id": "user-1",
        "organization_id": organization_id,
        "owner_key": owner,
        "server": server,
        "url": "https://mcp.linear.app/mcp",
        "state": state,
        "account_label": account_label,
        "approved_by": approved_by,
        "approved_by_name": approved_by_name,
        "allowed_tools": allowed_tools,
        "created_at": "2026-12-24T11:00:00Z",
        "used_by": used_by or [],
    }


def _sandbox_row(
    *,
    sandbox_id: str = FIRST,
    name: str = "my-team",
    organization_id: str | None = None,
    mcp: list[str] | None = None,
) -> dict[str, Any]:
    """Build a server-shaped SandboxDetail row."""
    return {
        "sandbox_id": sandbox_id,
        "name": name,
        "user_id": "user-1",
        "organization_id": organization_id,
        "size": "large",
        "vcpus": 8,
        "memory_gib": 16,
        "disk_gib": 100,
        "hourly_price_micros": 400_000,
        "state": "running",
        "end_reason": None,
        "error": None,
        "launched_by": "user",
        "launched_from": None,
        "prompt": "",
        "network": "open",
        "privileged": True,
        "repo": None,
        "branch": None,
        "mcp": mcp,
        "created_at": "2026-12-24T11:00:00Z",
        "started_at": "2026-12-24T11:00:00Z",
        "ready_at": "2026-12-24T11:00:10Z",
        "expires_at": "2099-01-01T00:00:00Z",
        "ended_at": None,
        "latest_expires_at": None,
    }


class _StandIn:
    """Small stand-in for the sandbox MCP routes, with scripted faults."""

    def __init__(
        self,
        rows: list[dict[str, Any]] | None = None,
        *,
        sandboxes: list[dict[str, Any]] | None = None,
        servers: list[dict[str, Any]] | None = None,
    ) -> None:
        self.rows = list(rows or [])
        self.sandboxes = list(sandboxes or [])
        self.servers = SERVERS if servers is None else servers
        self.seen: list[tuple[str, str, dict[str, str]]] = []
        self.bodies: list[tuple[str, str, Any]] = []
        self.faults: dict[tuple[str, str], tuple[Any, Any]] = {}
        self.browser_url = URL

    def __call__(self, request: httpx.Request) -> httpx.Response:
        """Record and answer one request as the real routes do."""
        assert request.headers["Authorization"] == "Bearer key"
        path = request.url.path.removeprefix("/api/ge")
        body = json.loads(request.content) if request.content else None
        self.seen.append((request.method, path, dict(request.url.params)))
        self.bodies.append((request.method, path, body))
        if (fault := self.faults.get((request.method, path))) is not None:
            kind, detail = fault
            if kind == "drop":
                raise httpx.ConnectError("connection dropped", request=request)
            if kind == "badjson":
                return httpx.Response(200, content=b"not json")
            if kind == "raw":
                return httpx.Response(detail, content=b"<html>bad gateway</html>")
            if kind == 204:
                return httpx.Response(204)
            return httpx.Response(kind, json={"detail": detail})
        if request.method == "GET" and path == "/sandbox-connections":
            return httpx.Response(
                200, json={"servers": self.servers, "connections": self.rows}
            )
        if request.method == "POST" and path == "/sandbox-connections":
            server = body["server"]
            if server not in {spec["key"] for spec in self.servers}:
                return httpx.Response(422, json={"detail": "unknown MCP server"})
            organization = body.get("organization_id")
            if organization not in (None, ORG):
                return httpx.Response(404, json={"detail": "no such organization"})
            if any(
                row["server"] == server and row["organization_id"] == organization
                for row in self.rows
            ):
                return httpx.Response(
                    409,
                    json={"detail": "MCP server already connected for this workspace"},
                )
            new_id = f"33333333-3333-4333-8333-{len(self.rows) + 1:012d}"
            row = _connection(
                connection_id=new_id,
                organization_id=organization,
                server=server,
                state="connecting",
                account_label=None,
                approved_by=None,
                approved_by_name=None,
            )
            self.rows.append(row)
            created = {key: value for key, value in row.items() if key != "used_by"}
            return httpx.Response(201, json=created)
        if (
            request.method == "POST"
            and path.startswith("/sandbox-connections/")
            and path.endswith("/sign-in")
        ):
            connection_id = path.split("/")[2]
            row = next(
                (item for item in self.rows if item["connection_id"] == connection_id),
                None,
            )
            if row is None:
                return httpx.Response(404, json={"detail": "no such connection"})
            return httpx.Response(200, json={"url": self.browser_url})
        if request.method == "DELETE" and path.startswith("/sandbox-connections/"):
            connection_id = path.split("/")[2]
            row = next(
                (item for item in self.rows if item["connection_id"] == connection_id),
                None,
            )
            if row is None:
                return httpx.Response(404, json={"detail": "no such connection"})
            self.rows.remove(row)
            return httpx.Response(204)
        if request.method == "GET" and path == "/sandboxes":
            return httpx.Response(200, json=self.sandboxes)
        if request.method == "GET" and path.startswith("/sandboxes/"):
            wanted = path.rsplit("/", 1)[1]
            found = [row for row in self.sandboxes if row["sandbox_id"] == wanted]
            if not found:
                return httpx.Response(404, json={"detail": "no such sandbox"})
            return httpx.Response(200, json=found[0])
        raise AssertionError(f"{request.method} {path}")

    def install(self, monkeypatch: pytest.MonkeyPatch) -> _StandIn:
        """Route `_push.client` through this stand-in and return it."""
        transport = httpx.MockTransport(self)
        monkeypatch.setattr(_push, "client", lambda: httpx.Client(transport=transport))
        return self


def test_mcp_ls_lists_connections_with_owner_state_account_approver_and_tools(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rows show owner, page state words, account, approver and tools."""
    personal = _connection(connection_id=FIRST)
    shared = _connection(
        connection_id=SECOND,
        organization_id=ORG,
        state="needs_sign_in",
        account_label=None,
        approved_by=None,
        approved_by_name=None,
        allowed_tools=["read_issues", "write_issues"],
    )
    server = _StandIn([personal, shared]).install(monkeypatch)
    res = CliRunner().invoke(app, ["sandbox", "mcp", "ls"])
    assert res.exit_code == 0, res.output
    rows = [re.split(r" {2,}", line) for line in res.stdout.splitlines()]
    assert rows == [
        ["SERVER", "OWNER", "STATE", "ACCOUNT", "APPROVED_BY", "TOOLS"],
        ["linear", "you", "Connected", "me@example.com", "Ada Lovelace", "all"],
        ["linear", f"organization {ORG}", "Sign in again", "-", "-", "2 tools"],
    ]
    assert server.seen == [("GET", "/sandbox-connections", {})]

    res = CliRunner().invoke(app, ["sandbox", "mcp", "ls", "--json"])
    assert res.exit_code == 0, res.output
    assert json.loads(res.stdout) == [personal, shared]
    res = CliRunner().invoke(app, ["sandbox", "mcp", "ls", "-q"])
    assert res.stdout == "linear\n"
    res = CliRunner().invoke(app, ["sandbox", "mcp", "ls", "--org", ORG])
    assert res.exit_code == 0, res.output
    assert f"organization {ORG}" in res.stdout and " you " not in res.stdout
    res = CliRunner().invoke(app, ["sandbox", "mcp", "ls", "--org", "not-uuid"])
    assert res.exit_code == 2 and "--org takes the organization's id" in res.stderr


def test_mcp_ls_sandbox_joins_started_servers_and_marks_not_connected(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sandbox lists its mcp names with state; a name without a row says so."""
    personal = _connection(connection_id=FIRST)
    shared = _connection(connection_id=SECOND, organization_id=ORG, state="connecting")
    detail = _sandbox_row(organization_id=ORG, mcp=["linear", "notion"])
    server = _StandIn([personal, shared], sandboxes=[detail]).install(monkeypatch)
    res = CliRunner().invoke(app, ["sandbox", "mcp", "ls", "my-team"])
    assert res.exit_code == 0, res.output
    rows = [re.split(r" {2,}", line) for line in res.stdout.splitlines()]
    assert rows == [
        ["SERVER", "STATE"],
        ["linear", "Connecting"],
        ["notion", "Not connected"],
    ]
    assert server.seen == [
        ("GET", "/sandboxes", {}),
        ("GET", f"/sandboxes/{FIRST}", {}),
        ("GET", "/sandbox-connections", {}),
    ]

    res = CliRunner().invoke(app, ["sandbox", "mcp", "ls", FIRST, "--json"])
    assert res.exit_code == 0, res.output
    assert json.loads(res.stdout) == [
        {"server": "linear", "state": "connecting", "connection": shared},
        {"server": "notion", "state": "not_connected", "connection": None},
    ]
    res = CliRunner().invoke(app, ["sandbox", "mcp", "ls", FIRST, "-q"])
    assert res.stdout == "linear\nnotion\n"
    empty = _sandbox_row(sandbox_id=SECOND, name="empty")
    server.sandboxes.append(empty)
    res = CliRunner().invoke(app, ["sandbox", "mcp", "ls", SECOND])
    assert res.exit_code == 0 and res.stdout == "No MCP servers.\n"
    res = CliRunner().invoke(app, ["sandbox", "mcp", "ls", "missing"])
    assert res.exit_code == 2 and "no sandbox named missing" in res.stderr
    before = list(server.seen)
    res = CliRunner().invoke(app, ["sandbox", "mcp", "ls", FIRST, "--org", ORG])
    assert res.exit_code == 2 and "--org cannot be used with a sandbox" in res.stderr
    assert server.seen == before


def test_mcp_ls_sandbox_requires_a_valid_organization_id(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sandbox detail without a usable organization_id is refused."""
    row = _sandbox_row(name="my-team", mcp=["linear"])
    del row["organization_id"]
    server = _StandIn(sandboxes=[row]).install(monkeypatch)
    res = CliRunner().invoke(app, ["sandbox", "mcp", "ls", "my-team"])
    assert res.exit_code == 2
    assert "missing 'organization_id'" in res.stderr
    row["organization_id"] = "not-a-uuid"
    res = CliRunner().invoke(app, ["sandbox", "mcp", "ls", "my-team"])
    assert res.exit_code == 2
    assert "invalid 'organization_id'" in res.stderr
    assert server.rows == []


def test_mcp_auth_creates_once_then_reuses_and_prints_url(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """First auth creates and signs in; later auth reuses the row, no browser pipe."""
    opened: list[str] = []
    monkeypatch.setattr("webbrowser.open", opened.append)
    monkeypatch.setattr(_sandbox, "_is_tty", lambda: False)
    server = _StandIn().install(monkeypatch)
    res = CliRunner().invoke(app, ["sandbox", "mcp", "auth", "Linear"])
    assert res.exit_code == 0, res.output
    assert res.stdout == (
        "Open this address to sign in to linear:\n"
        f"{URL}\n"
        "Finish there, then run: se sandbox mcp auth status linear\n"
    )
    assert opened == []
    assert [(method, path) for method, path, _ in server.seen] == [
        ("GET", "/sandbox-connections"),
        ("POST", "/sandbox-connections"),
        ("POST", "/sandbox-connections/33333333-3333-4333-8333-000000000001/sign-in"),
    ]
    created = server.rows[0]
    assert created["state"] == "connecting"
    assert server.bodies[1] == (
        "POST",
        "/sandbox-connections",
        {"server": "linear", "organization_id": None},
    )

    server.seen.clear()
    res = CliRunner().invoke(app, ["sandbox", "mcp", "auth", "linear"])
    assert res.exit_code == 0, res.output
    assert [(method, path) for method, path, _ in server.seen] == [
        ("GET", "/sandbox-connections"),
        (
            "POST",
            f"/sandbox-connections/{created['connection_id']}/sign-in",
        ),
    ]

    server.seen.clear()
    res = CliRunner().invoke(app, ["sandbox", "mcp", "auth", "linear", "--json"])
    assert res.exit_code == 0, res.output
    assert json.loads(res.stdout) == {
        "server": "linear",
        "connection_id": created["connection_id"],
        "url": URL,
    }
    assert res.stderr == ("Finish there, then run: se sandbox mcp auth status linear\n")


def test_mcp_auth_on_a_connected_row_keeps_it_connected(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Starting a new sign-in leaves a working connection's state and row alone."""
    row = _connection(connection_id=FIRST, state="connected")
    server = _StandIn([row]).install(monkeypatch)
    res = CliRunner().invoke(app, ["sandbox", "mcp", "auth", "linear"])
    assert res.exit_code == 0, res.output
    assert server.rows == [row]
    assert [(method, path) for method, path, _ in server.seen] == [
        ("GET", "/sandbox-connections"),
        ("POST", f"/sandbox-connections/{FIRST}/sign-in"),
    ]


def test_mcp_auth_opens_browser_only_on_a_terminal(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A terminal opens the sign-in address; piped input does not."""
    opened: list[str] = []
    monkeypatch.setattr("webbrowser.open", opened.append)
    monkeypatch.setattr(_sandbox, "_is_tty", lambda: True)
    monkeypatch.setattr("ge_cli._sandbox_mcp._stdout_is_tty", lambda: True)
    monkeypatch.delenv("SSH_CONNECTION", raising=False)
    monkeypatch.delenv("SSH_TTY", raising=False)
    _StandIn().install(monkeypatch)
    res = CliRunner().invoke(app, ["sandbox", "mcp", "auth", "linear"])
    assert res.exit_code == 0, res.output
    assert opened == [URL]

    opened.clear()
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.setattr(sys, "platform", "linux")
    res = CliRunner().invoke(app, ["sandbox", "mcp", "auth", "linear"])
    assert res.exit_code == 0, res.output
    assert opened == []

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setenv("SSH_TTY", "/dev/ttys001")
    res = CliRunner().invoke(app, ["sandbox", "mcp", "auth", "linear"])
    assert res.exit_code == 0, res.output
    assert opened == []
    monkeypatch.delenv("SSH_TTY")
    res = CliRunner().invoke(app, ["sandbox", "mcp", "auth", "linear", "--json"])
    assert res.exit_code == 0, res.output
    assert opened == []
    monkeypatch.setattr("ge_cli._sandbox_mcp._stdout_is_tty", lambda: False)
    res = CliRunner().invoke(app, ["sandbox", "mcp", "auth", "linear"])
    assert res.exit_code == 0, res.output
    assert opened == []


def test_mcp_auth_org_and_unknown_registry(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`--org` creates and signs in that org's row, leaving yours alone."""
    personal = _connection(connection_id=FIRST, state="connected")
    server = _StandIn([personal]).install(monkeypatch)
    res = CliRunner().invoke(app, ["sandbox", "mcp", "auth", "missing"])
    assert res.exit_code == 2
    assert "missing is not an MCP server here; known: linear notion" in res.stderr
    assert len(server.rows) == 1
    server.seen.clear()
    server.bodies.clear()

    res = CliRunner().invoke(app, ["sandbox", "mcp", "auth", "Linear", "--org", ORG])
    assert res.exit_code == 0, res.output
    assert "se sandbox mcp auth status linear --org " + ORG in res.stdout
    assert personal in server.rows and len(server.rows) == 2
    assert server.bodies[1][2] == {
        "server": "linear",
        "organization_id": ORG,
    }
    assert server.seen[-1][1] == (
        f"/sandbox-connections/{server.rows[1]['connection_id']}/sign-in"
    )


@pytest.mark.parametrize(
    ("fault", "said"),
    [
        (("drop", None), "The connection was lost"),
        ((503, "start failed"), "HTTP 503"),
        (("badjson", None), "The server's answer could not be read"),
    ],
)
def test_mcp_auth_lost_create_answer_names_auth_status(
    sandbox_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    fault: tuple[Any, Any],
    said: str,
) -> None:
    """A lost create answer never claims success; it names auth status."""
    server = _StandIn().install(monkeypatch)
    server.faults[("POST", "/sandbox-connections")] = fault
    res = CliRunner().invoke(app, ["sandbox", "mcp", "auth", "linear", "--org", ORG])
    assert res.exit_code == 2
    assert res.stdout == ""
    assert said in res.stderr
    assert "linear may have been created" in res.stderr
    assert (
        f"Run `se sandbox mcp auth linear --org {ORG}` again to reuse it" in res.stderr
    )
    assert f"se sandbox mcp auth status linear --org {ORG}" in res.stderr


def test_mcp_auth_create_409_reuses_the_row_another_writer_made(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A duplicate create is resolved by one fresh list read, not a second POST."""
    existing = _connection(connection_id=SECOND, state="connecting")
    listed: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Hide the row on the first GET, reveal it after the 409."""
        path = request.url.path.removeprefix("/api/ge")
        if request.method == "GET" and path == "/sandbox-connections":
            return httpx.Response(200, json={"servers": SERVERS, "connections": listed})
        if request.method == "POST" and path == "/sandbox-connections":
            listed.append(existing)
            return httpx.Response(
                409, json={"detail": "MCP server already connected for this workspace"}
            )
        if request.method == "POST" and path.endswith("/sign-in"):
            return httpx.Response(200, json={"url": URL})
        raise AssertionError(f"{request.method} {path}")

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(_push, "client", lambda: httpx.Client(transport=transport))
    res = CliRunner().invoke(app, ["sandbox", "mcp", "auth", "linear"])
    assert res.exit_code == 0, res.output
    assert "se sandbox mcp auth status linear" in res.stdout


def test_mcp_auth_refused_create_shows_server_words(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 404 from create for an inaccessible organization keeps the server's words."""
    _StandIn().install(monkeypatch)
    res = CliRunner().invoke(
        app,
        ["sandbox", "mcp", "auth", "linear", "--org", SECOND],
    )
    assert res.exit_code == 2
    assert "no such organization" in res.stderr


@pytest.mark.parametrize(
    ("fault", "said"),
    [
        ((400, "provider refused"), "provider refused"),
        (("drop", None), "The connection was lost"),
        ((503, "start failed"), "HTTP 503: start failed"),
        (("raw", 502), "HTTP 502;"),
        ((404, "Connection not found"), "Connection not found"),
        (("badjson", None), "The server's answer could not be read"),
    ],
)
def test_mcp_auth_sign_in_failure_names_the_retry_and_never_the_url(
    sandbox_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    fault: tuple[Any, Any],
    said: str,
) -> None:
    """A refused or lost sign-in gives its retry command and never the address."""
    server = _StandIn([_connection(connection_id=FIRST, organization_id=ORG)]).install(
        monkeypatch
    )
    server.faults[("POST", f"/sandbox-connections/{FIRST}/sign-in")] = fault
    res = CliRunner().invoke(app, ["sandbox", "mcp", "auth", "linear", "--org", ORG])
    assert res.exit_code == 2
    assert res.stdout == ""
    assert said in res.stderr
    assert URL not in res.stderr and "secret-state" not in res.stderr
    assert f"auth linear --org {ORG}" in res.stderr
    if fault[0] == 400:
        assert "again to use the same connection" in res.stderr
    if fault[0] == 404:
        assert "run `se sandbox mcp auth linear --org " + ORG + "` again" in res.stderr
        assert "same connection" not in res.stderr
    if fault == ("raw", 502):
        assert "HTTP 502: HTTP 502" not in res.stderr


def test_mcp_auth_refuses_a_non_https_or_control_sign_in_address(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unusable sign-in address is refused without echoing it."""
    server = _StandIn().install(monkeypatch)
    for bad in ("http://auth.example/linear?state=secret-state", f"{URL}\n"):
        server.browser_url = bad
        res = CliRunner().invoke(app, ["sandbox", "mcp", "auth", "linear"])
        assert res.exit_code == 2
        assert "unusable sign-in address" in res.stderr
        assert "secret-state" not in res.stderr and bad.strip() not in res.stderr


def test_mcp_auth_status_reads_only_the_list_and_prints_states(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Status is one GET: no sign-in call, no tools call, no token refresh."""
    personal = _connection(connection_id=FIRST)
    shared = _connection(
        connection_id=SECOND,
        organization_id=ORG,
        state="needs_sign_in",
        allowed_tools=[],
    )
    server = _StandIn([personal, shared]).install(monkeypatch)
    res = CliRunner().invoke(app, ["sandbox", "mcp", "auth", "status"])
    assert res.exit_code == 0, res.output
    assert "linear  Connected  me@example.com  Ada Lovelace" in res.stdout
    assert ORG not in res.stdout
    assert server.seen == [("GET", "/sandbox-connections", {})]

    res = CliRunner().invoke(
        app, ["sandbox", "mcp", "auth", "status", "linear", "--org", ORG, "--json"]
    )
    assert res.exit_code == 0, res.output
    assert json.loads(res.stdout) == [shared]

    res = CliRunner().invoke(app, ["sandbox", "mcp", "auth", "status", "notion"])
    assert res.exit_code == 0, res.output
    rows = [re.split(r" {2,}", line) for line in res.stdout.splitlines()]
    assert rows == [
        ["SERVER", "STATE", "ACCOUNT", "APPROVED_BY"],
        ["notion", "Not connected", "-", "-"],
    ]
    res = CliRunner().invoke(
        app, ["sandbox", "mcp", "auth", "status", "notion", "--json"]
    )
    assert res.exit_code == 0 and json.loads(res.stdout) == [
        {"server": "notion", "state": "not_connected"}
    ]
    res = CliRunner().invoke(app, ["sandbox", "mcp", "auth", "status", "nope"])
    assert res.exit_code == 2 and "known: linear notion" in res.stderr


def test_mcp_auth_status_empty_and_unknown_owner(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No rows reads `No connections.`; another org's row is not yours."""
    shared = _connection(connection_id=SECOND, organization_id=ORG)
    _StandIn([shared]).install(monkeypatch)
    res = CliRunner().invoke(app, ["sandbox", "mcp", "auth", "status"])
    assert res.exit_code == 0 and res.stdout == "No connections.\n"
    res = CliRunner().invoke(app, ["sandbox", "mcp", "auth", "status", "--json"])
    assert res.exit_code == 0 and json.loads(res.stdout) == []


def test_mcp_auth_rm_without_terminal_or_force_makes_no_request(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No terminal and no -f exits 2 before any request."""
    monkeypatch.setattr(_sandbox, "_is_tty", lambda: False)
    server = _StandIn([_connection()]).install(monkeypatch)
    res = CliRunner().invoke(app, ["sandbox", "mcp", "auth", "rm", "linear"])
    assert res.exit_code == 2
    assert "pass --force to disconnect" in res.stderr
    assert server.seen == []


def test_mcp_auth_rm_asks_with_used_by_and_deletes_only_on_yes(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The question names used_by setups and page wording; n deletes nothing."""
    row = _connection(
        used_by=[
            {"setup_id": FIRST, "name": "alpha"},
            {"setup_id": SECOND, "name": "beta"},
        ]
    )
    server = _StandIn([row]).install(monkeypatch)
    monkeypatch.setattr(_sandbox, "_is_tty", lambda: True)
    res = CliRunner().invoke(
        app,
        ["sandbox", "mcp", "auth", "rm", "linear"],
        input="n\n",
    )
    assert res.exit_code == 1
    assert res.stderr == (
        "Disconnect your linear connection? Used by: alpha, beta. "
        "Those setups then start without this server's tools. "
        "Running sandboxes stay. [y/N]: "
    )
    assert server.seen == [("GET", "/sandbox-connections", {})]
    assert server.rows == [row]

    res = CliRunner().invoke(
        app,
        ["sandbox", "mcp", "auth", "rm", "linear"],
        input="y\n",
    )
    assert res.exit_code == 0, res.output
    assert res.stdout == "disconnected linear\n"
    assert server.seen[-1] == ("DELETE", f"/sandbox-connections/{FIRST}", {})
    assert server.rows == []


def test_mcp_auth_rm_force_org_json_and_empty_used_by(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Force skips the prompt; --org deletes only that owner; JSON names action."""
    personal = _connection(connection_id=FIRST)
    shared = _connection(connection_id=SECOND, organization_id=ORG)
    server = _StandIn([personal, shared]).install(monkeypatch)
    res = CliRunner().invoke(
        app,
        ["sandbox", "mcp", "auth", "rm", "linear", "--org", ORG, "-f", "--json"],
    )
    assert res.exit_code == 0, res.output
    assert json.loads(res.stdout) == {
        "server": "linear",
        "action": "disconnected",
        "organization_id": ORG,
    }
    assert server.rows == [personal]

    server.faults[("DELETE", f"/sandbox-connections/{FIRST}")] = (404, "gone")
    res = CliRunner().invoke(app, ["sandbox", "mcp", "auth", "rm", "linear", "-f"])
    assert res.exit_code == 2 and "linear was already gone" in res.stderr


@pytest.mark.parametrize(
    ("fault", "said"),
    [
        (("drop", None), "The connection was lost"),
        ((503, "failed"), "HTTP 503"),
        (("badjson", None), "The server's answer could not be read"),
    ],
)
def test_mcp_auth_rm_lost_answer_never_says_disconnected(
    sandbox_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    fault: tuple[Any, Any],
    said: str,
) -> None:
    """A lost DELETE answer says it may be deleted and names auth status."""
    server = _StandIn([_connection(connection_id=FIRST)]).install(monkeypatch)
    server.faults[("DELETE", f"/sandbox-connections/{FIRST}")] = fault
    res = CliRunner().invoke(app, ["sandbox", "mcp", "auth", "rm", "linear", "-f"])
    assert res.exit_code == 2
    assert res.stdout == ""
    assert said in res.stderr
    assert "linear may be deleted" in res.stderr
    assert "se sandbox mcp auth status linear" in res.stderr
    assert "disconnected" not in res.stderr


def test_mcp_auth_options_before_status_or_rm(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Options may come before the status or rm subcommand."""
    personal = _connection(connection_id=FIRST)
    shared = _connection(connection_id=SECOND, organization_id=ORG)
    server = _StandIn([personal, shared]).install(monkeypatch)
    res = CliRunner().invoke(
        app, ["sandbox", "mcp", "auth", "--json", "status", "linear"]
    )
    assert res.exit_code == 0, res.output
    assert json.loads(res.stdout) == [personal]
    res = CliRunner().invoke(
        app,
        ["sandbox", "mcp", "auth", "--org", ORG, "rm", "linear", "-f"],
    )
    assert res.exit_code == 0, res.output
    assert "disconnected linear" in res.stdout
    assert server.rows == [personal]


def test_mcp_ls_owner_uses_organization_id_not_owner_key(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row with no organization is yours even with an odd owner_key."""
    row = _connection(connection_id=FIRST)
    row["owner_key"] = ""
    _StandIn([row]).install(monkeypatch)
    res = CliRunner().invoke(app, ["sandbox", "mcp", "ls"])
    assert res.exit_code == 0, res.output
    assert re.split(r" {2,}", res.stdout.splitlines()[1])[1] == "you"


def test_mcp_registry_skips_entries_without_a_string_key(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A registry entry with no key cannot become the name None."""
    server = _StandIn(servers=[{"name": "x"}, {"key": None}]).install(monkeypatch)
    res = CliRunner().invoke(app, ["sandbox", "mcp", "auth", "none"])
    assert res.exit_code == 2
    assert "none is not an MCP server here; known: none" in res.stderr
    assert [(method, path) for method, path, _ in server.seen] == [
        ("GET", "/sandbox-connections")
    ]


def test_mcp_rejects_a_non_object_connection_entry(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A malformed list entry is a refusal, not a traceback."""

    def handler(request: httpx.Request) -> httpx.Response:
        """Return one null element in the connections list."""
        return httpx.Response(200, json={"servers": SERVERS, "connections": [None]})

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(_push, "client", lambda: httpx.Client(transport=transport))
    res = CliRunner().invoke(app, ["sandbox", "mcp", "ls"])
    assert res.exit_code == 2
    assert "non-object entry" in res.stderr and "Traceback" not in res.stderr


def test_mcp_auth_rm_checks_the_id_before_asking(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row without a connection id is refused before the confirmation prompt."""
    row = _connection()
    del row["connection_id"]
    _StandIn([row]).install(monkeypatch)
    monkeypatch.setattr(_sandbox, "_is_tty", lambda: True)
    res = CliRunner().invoke(app, ["sandbox", "mcp", "auth", "rm", "linear"])
    assert res.exit_code == 2
    assert "connection_id" in res.stderr and "[y/N]" not in res.stderr


def test_mcp_auth_rm_no_row_and_wrong_owner(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A missing row says which owner was checked; unknown names list the registry."""
    shared = _connection(connection_id=SECOND, organization_id=ORG)
    _StandIn([shared]).install(monkeypatch)
    res = CliRunner().invoke(app, ["sandbox", "mcp", "auth", "rm", "linear", "-f"])
    assert res.exit_code == 2 and "you have no MCP connection for linear" in res.stderr
    res = CliRunner().invoke(app, ["sandbox", "mcp", "auth", "rm", "nope", "-f"])
    assert res.exit_code == 2 and "known: linear notion" in res.stderr
    res = CliRunner().invoke(
        app, ["sandbox", "mcp", "auth", "rm", "nope", "--org", ORG, "-f"]
    )
    assert res.exit_code == 2 and "known: linear notion" in res.stderr


@pytest.mark.parametrize(
    "argv",
    [
        ["sandbox", "mcp", "ls"],
        ["sandbox", "mcp", "auth", "status"],
        ["sandbox", "mcp", "auth", "linear"],
        ["sandbox", "mcp", "auth", "rm", "linear", "-f"],
    ],
)
def test_mcp_commands_name_a_server_without_sandboxes(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch, argv: list[str]
) -> None:
    """A bare 404 on the connections list reads as no sandboxes on this server."""

    def handler(request: httpx.Request) -> httpx.Response:
        """Refuse the missing collection route as an older server does."""
        return httpx.Response(404, json={"detail": "Not Found"})

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(_push, "client", lambda: httpx.Client(transport=transport))
    res = CliRunner().invoke(app, argv)
    assert res.exit_code == 2
    assert "This server does not run sandboxes." in res.stderr
