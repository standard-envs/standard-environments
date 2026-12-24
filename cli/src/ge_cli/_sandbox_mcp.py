"""Sandbox MCP connection commands."""

from __future__ import annotations

import json
import os
import re
import sys
import webbrowser
from typing import Annotated, Any

import httpx
import typer

from ge_cli import COMMAND, _push, _sandbox

mcp_app: typer.Typer = typer.Typer(
    help="Manage sandbox MCP connections.", no_args_is_help=True
)


_STATES = {
    "connecting": "Connecting",
    "connected": "Connected",
    "needs_sign_in": "Sign in again",
}
_BAD_URL = re.compile(r"[\x00-\x20\x7f-\x9f]")


def _open_browser(url: str) -> None:
    """Open *url* only where a terminal has a local graphical browser."""
    if os.environ.get("SSH_CONNECTION") or os.environ.get("SSH_TTY"):
        return
    if (
        sys.platform in ("darwin", "win32")
        or os.environ.get("DISPLAY")
        or os.environ.get("WAYLAND_DISPLAY")
    ):
        webbrowser.open(url)


def _stdout_is_tty() -> bool:
    """Whether standard output is a terminal."""
    return sys.stdout.isatty()


def _connections(login: _push.Login, client: httpx.Client) -> dict[str, Any]:
    """Read the registry and connections once, or name a server without sandboxes."""
    try:
        payload = _sandbox.request(
            "GET", "/sandbox-connections", login=login, client=client
        )
    except _sandbox.Refused as exc:
        if exc.status == 404 and str(exc) in ("Not Found", "HTTP 404"):
            raise _sandbox.Refused("This server does not run sandboxes.", 404) from None
        raise
    if (
        not isinstance(payload, dict)
        or not isinstance(payload.get("servers"), list)
        or not isinstance(payload.get("connections"), list)
    ):
        raise _sandbox.InvalidResponse(
            "server response missing 'servers' or 'connections'", 200
        )
    if not all(
        isinstance(item, dict)
        for item in [*payload["servers"], *payload["connections"]]
    ):
        raise _sandbox.InvalidResponse("server response has a non-object entry", 200)
    return payload


def _server_key(name: str, servers: list[Any]) -> str:
    """The registry key matching *name*, or a refusal naming the registry."""
    keys = sorted(
        spec["key"]
        for spec in servers
        if isinstance(spec, dict) and isinstance(spec.get("key"), str) and spec["key"]
    )
    for key in keys:
        if key.lower() == name.lower():
            return key
    known = " ".join(_sandbox._cell(key) for key in keys) or "none"
    raise _push.PushRefused(
        f"{_sandbox._cell(name)} is not an MCP server here; known: {known}"
    )


def _find_row(
    rows: list[dict[str, Any]], server: str, organization: str | None
) -> dict[str, Any] | None:
    """The connection of one owner and server, ignoring case."""
    wanted = server.lower()
    for row in rows:
        if (
            row.get("organization_id") == organization
            and str(row.get("server", "")).lower() == wanted
        ):
            return row
    return None


def _connection_id(row: Any, status: int) -> str:
    """The canonical connection id from *row*, or an unreadable-answer refusal."""
    value = row.get("connection_id") if isinstance(row, dict) else None
    canonical = _sandbox._uuid_str(str(value)) if value is not None else None
    if canonical is None:
        raise _sandbox.InvalidResponse(
            "server response missing 'connection_id'", status
        )
    return canonical


def _status_command(server: str, organization: str | None) -> str:
    """The command that reads one connection's state in its owner."""
    suffix = f" --org {organization}" if organization else ""
    return f"{COMMAND} sandbox mcp auth status {_sandbox._cell(server)}{suffix}"


def _auth_command(server: str, organization: str | None) -> str:
    """The command that starts this connection's sign-in again."""
    suffix = f" --org {organization}" if organization else ""
    return f"{COMMAND} sandbox mcp auth {_sandbox._cell(server)}{suffix}"


def _state_word(row: dict[str, Any]) -> str:
    """The page's word for a connection state."""
    state = str(row.get("state", ""))
    return _STATES.get(state, _sandbox._cell(state or "-"))


def _owner_text(row: dict[str, Any]) -> str:
    """`you` or `organization <id>` for a connection row."""
    organization = row.get("organization_id")
    if organization is None:
        return "you"
    return f"organization {_sandbox._cell(organization)}"


def _tools_text(row: dict[str, Any]) -> str:
    """`all`, `none`, or how many tools the connection permits."""
    tools = row.get("allowed_tools")
    if tools is None:
        return "all"
    if not tools:
        return "none"
    count = len(tools)
    return f"{count} tool" if count == 1 else f"{count} tools"


def _server_text(row: dict[str, Any]) -> str:
    """The connection's server key."""
    return _sandbox._cell(row.get("server") or "-")


def _account_text(row: dict[str, Any]) -> str:
    """The connection's account label, or `-`."""
    return _sandbox._cell(row.get("account_label") or "-")


def _approved_text(row: dict[str, Any]) -> str:
    """Who approved the connection, or `-`."""
    return _sandbox._cell(row.get("approved_by_name") or row.get("approved_by") or "-")


def _sandbox_detail(
    name: str, *, login: _push.Login, client: httpx.Client
) -> dict[str, Any]:
    """Resolve a sandbox name or id to its detail row."""
    target = name.lower().removesuffix(".sandbox")
    sandbox_id = _sandbox._uuid_str(target)
    if sandbox_id is None:
        rows = _sandbox.request("GET", "/sandboxes", login=login, client=client)
        sandbox_id = str(_sandbox.find(name, rows=rows)["sandbox_id"])
    return _sandbox.request(
        "GET", f"/sandboxes/{sandbox_id}", login=login, client=client
    )


@mcp_app.command("ls")
def mcp_ls(
    sandbox: Annotated[
        str | None, typer.Argument(help="Sandbox name or id; all connections without.")
    ] = None,
    quiet: Annotated[
        bool, typer.Option("-q", "--quiet", help="Show server names only.")
    ] = False,
    org: Annotated[
        str | None,
        typer.Option("--org", help="Organization id; all yours and theirs without."),
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    """List MCP connections, or one sandbox's servers and their connection state."""
    entries: list[tuple[str, dict[str, Any] | None]] = []
    organization: str | None = None
    rows: list[dict[str, Any]] = []
    with _sandbox._errors():
        if sandbox is not None and org is not None:
            raise _push.PushRefused("--org cannot be used with a sandbox")
        login = _push.load_login()
        with _push.client() as http:
            if sandbox is not None:
                detail = _sandbox_detail(sandbox, login=login, client=http)
                rows = _connections(login, http)["connections"]
                if "organization_id" not in detail:
                    raise _sandbox.InvalidResponse(
                        "server response missing 'organization_id'", 200
                    )
                raw_owner = detail["organization_id"]
                if raw_owner is None:
                    owner = None
                else:
                    owner = _sandbox._uuid_str(str(raw_owner))
                    if owner is None:
                        raise _sandbox.InvalidResponse(
                            "server response has an invalid 'organization_id'", 200
                        )
                entries = [
                    (str(name), _find_row(rows, str(name), owner))
                    for name in (detail.get("mcp") or [])
                ]
            else:
                organization = _sandbox._organization(org)
                rows = _connections(login, http)["connections"]
    if sandbox is not None:
        if as_json:
            typer.echo(
                json.dumps(
                    [
                        {
                            "server": name,
                            "state": (
                                str(row.get("state", ""))
                                if row is not None
                                else "not_connected"
                            ),
                            "connection": row,
                        }
                        for name, row in entries
                    ],
                    indent=2,
                )
            )
        elif not entries:
            typer.echo("No MCP servers.")
        elif quiet:
            for name, _ in entries:
                typer.echo(_sandbox._cell(name))
        else:
            _sandbox._print_table(
                ("SERVER", "STATE"),
                [
                    (
                        _sandbox._cell(name),
                        _state_word(row) if row is not None else "Not connected",
                    )
                    for name, row in entries
                ],
            )
        return
    if organization is not None:
        rows = [row for row in rows if row.get("organization_id") == organization]
    if as_json:
        typer.echo(json.dumps(rows, indent=2))
        return
    ordered = sorted(
        rows,
        key=lambda row: (
            str(row.get("server", "")),
            str(row.get("organization_id") or ""),
        ),
    )
    if not ordered:
        typer.echo("No connections.")
    elif quiet:
        seen: set[str] = set()
        for row in ordered:
            name = _server_text(row)
            if name not in seen:
                seen.add(name)
                typer.echo(name)
    else:
        _sandbox._print_table(
            ("SERVER", "OWNER", "STATE", "ACCOUNT", "APPROVED_BY", "TOOLS"),
            [
                (
                    _server_text(row),
                    _owner_text(row),
                    _state_word(row),
                    _account_text(row),
                    _approved_text(row),
                    _tools_text(row),
                )
                for row in ordered
            ],
        )


def _create_lost(message: str, server: str, organization: str | None) -> str:
    """Say a create may have made a row and how to reuse or check it."""
    return (
        f"{message}; {_sandbox._cell(server)} may have been created. Run "
        f"`{_auth_command(server, organization)}` again to reuse it, or check "
        f"`{_status_command(server, organization)}`"
    )


def _create_connection(
    server: str,
    organization: str | None,
    *,
    login: _push.Login,
    client: httpx.Client,
) -> dict[str, Any]:
    """Create this owner's connecting row, or reuse one made meanwhile."""
    body: dict[str, Any] = {"server": server, "organization_id": organization}
    try:
        row = _sandbox.request(
            "POST", "/sandbox-connections", login=login, client=client, json=body
        )
    except httpx.TransportError:
        raise _push.PushRefused(
            _create_lost("The connection was lost", server, organization)
        ) from None
    except _sandbox.ServerError as exc:
        raise _push.PushRefused(
            _create_lost(f"HTTP {exc.status}", server, organization)
        ) from None
    except _sandbox.InvalidResponse:
        raise _push.PushRefused(
            _create_lost("The server's answer could not be read", server, organization)
        ) from None
    except _sandbox.Refused as exc:
        if exc.status == 409:
            rows = _connections(login, client)["connections"]
            found = _find_row(rows, server, organization)
            if found is not None:
                return found
        raise
    _connection_id(row, 201)
    return row


def _sign_in(
    connection_id: str,
    server: str,
    organization: str | None,
    *,
    login: _push.Login,
    client: httpx.Client,
) -> str:
    """Start one sign-in and return its https address, never echoing it on errors."""
    again = _auth_command(server, organization)
    try:
        answer = _sandbox.request(
            "POST",
            f"/sandbox-connections/{connection_id}/sign-in",
            login=login,
            client=client,
        )
    except httpx.TransportError:
        raise _push.PushRefused(
            f"The connection was lost; run `{again}` again"
        ) from None
    except _sandbox.ServerError as exc:
        message = _sandbox._cell(str(exc))
        if not message.startswith("HTTP "):
            message = f"HTTP {exc.status}: {message}"
        raise _push.PushRefused(f"{message}; run `{again}` again") from None
    except _sandbox.InvalidResponse:
        raise _push.PushRefused(
            f"The server's answer could not be read; run `{again}` again"
        ) from None
    except _sandbox.CreditRefused:
        raise
    except _sandbox.Refused as exc:
        if 400 <= exc.status < 500:
            message = _sandbox._cell(str(exc))
            if exc.status == 404:
                raise _push.PushRefused(f"{message}; run `{again}` again") from None
            raise _push.PushRefused(
                f"{message}; run `{again}` again to use the same connection"
            ) from None
        raise
    url = answer.get("url") if isinstance(answer, dict) else None
    if (
        not isinstance(url, str)
        or not url.startswith("https://")
        or _BAD_URL.search(url)
    ):
        raise _push.PushRefused("the server returned an unusable sign-in address")
    return url


_AUTH_USAGE = (
    f"use `{COMMAND} sandbox mcp auth SERVER`, "
    f"`{COMMAND} sandbox mcp auth status [SERVER]` or "
    f"`{COMMAND} sandbox mcp auth rm SERVER`"
)


def _parse_args(
    args: list[str], *, force: bool = False
) -> tuple[list[str], str | None, bool, bool]:
    """Split MCP auth arguments into positionals, --org, --json and -f."""
    positional: list[str] = []
    org: str | None = None
    as_json = False
    forced = False
    index = 0
    while index < len(args):
        token = args[index]
        if token == "--json":
            as_json = True
        elif token == "--org":
            index += 1
            if index >= len(args):
                raise _push.PushRefused("--org takes the organization's id")
            org = args[index]
        elif token.startswith("--org="):
            org = token.split("=", 1)[1]
        elif force and token in ("-f", "--force"):
            forced = True
        elif token.startswith("-"):
            raise _push.PushRefused(f"no such option: {token}")
        else:
            positional.append(token)
        index += 1
    return positional, org, as_json, forced


def _run_auth(server: str, org: str | None, as_json: bool) -> None:
    """Start sign-in for one registry server and print its address once."""
    with _sandbox._errors():
        organization = _sandbox._organization(org)
        login = _push.load_login()
        with _push.client() as http:
            payload = _connections(login, http)
            key = _server_key(server, payload["servers"])
            row = _find_row(payload["connections"], key, organization)
            created = row is None
            if row is None:
                row = _create_connection(key, organization, login=login, client=http)
            connection_id = _connection_id(row, 201 if created else 200)
            url = _sign_in(connection_id, key, organization, login=login, client=http)
    if as_json:
        typer.echo(
            json.dumps(
                {
                    "server": key,
                    "connection_id": connection_id,
                    "url": url,
                }
            )
        )
        typer.echo(
            f"Finish there, then run: {_status_command(key, organization)}",
            err=True,
        )
    else:
        typer.echo(f"Open this address to sign in to {_sandbox._cell(key)}:")
        typer.echo(url)
        typer.echo(f"Finish there, then run: {_status_command(key, organization)}")
    if not as_json and _sandbox._is_tty() and _stdout_is_tty():
        _open_browser(url)


def _run_status(server: str | None, org: str | None, as_json: bool) -> None:
    """Show MCP sign-in state from one list read, without starting sign-in."""
    with _sandbox._errors():
        organization = _sandbox._organization(org)
        login = _push.load_login()
        missing: str | None = None
        with _push.client() as http:
            payload = _connections(login, http)
            rows = [
                row
                for row in payload["connections"]
                if row.get("organization_id") == organization
            ]
            if server is not None:
                wanted = server.lower()
                rows = [
                    row for row in rows if str(row.get("server", "")).lower() == wanted
                ]
                if not rows:
                    missing = _server_key(server, payload["servers"])
    if as_json:
        if missing is not None:
            typer.echo(
                json.dumps(
                    [{"server": missing, "state": "not_connected"}],
                    indent=2,
                )
            )
        else:
            typer.echo(json.dumps(rows, indent=2))
        return
    if missing is not None:
        _sandbox._print_table(
            ("SERVER", "STATE", "ACCOUNT", "APPROVED_BY"),
            [(_sandbox._cell(missing), "Not connected", "-", "-")],
        )
        return
    if not rows:
        typer.echo("No connections.")
        return
    ordered = sorted(rows, key=lambda row: str(row.get("server", "")))
    _sandbox._print_table(
        ("SERVER", "STATE", "ACCOUNT", "APPROVED_BY"),
        [
            (
                _server_text(row),
                _state_word(row),
                _account_text(row),
                _approved_text(row),
            )
            for row in ordered
        ],
    )


def _run_rm(server: str, org: str | None, force: bool, as_json: bool) -> None:
    """Disconnect one MCP server after naming the setups that use it."""
    with _sandbox._errors():
        if not force and not _sandbox._is_tty():
            raise _push.PushRefused(
                "cannot confirm without a terminal; pass --force to disconnect"
            )
        organization = _sandbox._organization(org)
        login = _push.load_login()
        with _push.client() as http:
            payload = _connections(login, http)
            row = _find_row(payload["connections"], server, organization)
            if row is None:
                key = _server_key(server, payload["servers"])
                holder = "the organization has" if organization else "you have"
                raise _push.PushRefused(
                    f"{holder} no MCP connection for {_sandbox._cell(key)}"
                )
            key = str(row.get("server") or server)
            connection_id = _connection_id(row, 200)
            used = [
                _sandbox._cell(item.get("name"))
                for item in (row.get("used_by") or [])
                if isinstance(item, dict) and item.get("name")
            ]
            if used:
                consequence = (
                    f"Used by: {', '.join(used)}. Those setups then start "
                    "without this server's tools. Running sandboxes stay."
                )
            else:
                consequence = "No setups use this server. Running sandboxes stay."
            whose = "the organization's" if organization else "your"
            question = (
                f"Disconnect {whose} {_sandbox._cell(key)} connection? {consequence}"
            )
            if not force and not _sandbox._confirm(question):
                raise typer.Exit(1)
            _sandbox._delete(
                f"/sandbox-connections/{connection_id}",
                _sandbox._cell(key),
                _status_command(key, organization),
                login=login,
                client=http,
            )
    if as_json:
        typer.echo(
            json.dumps(
                {
                    "server": key,
                    "action": "disconnected",
                    "organization_id": organization,
                }
            )
        )
    else:
        typer.echo(f"disconnected {_sandbox._cell(key)}")


@mcp_app.command(
    "auth", context_settings={"allow_extra_args": True, "ignore_unknown_options": True}
)
def mcp_auth(ctx: typer.Context) -> None:
    """Authorize a server, show `status`, or `rm` it with `--org`, `--json` or `-f`."""
    with _sandbox._errors():
        args = list(ctx.args)
        if not args:
            raise _push.PushRefused(_AUTH_USAGE)
        positional, org, as_json, forced = _parse_args(args, force=True)
        if not positional:
            raise _push.PushRefused(_AUTH_USAGE)
        # `status` and `rm` are reserved subcommands, not server keys.
        command, rest = positional[0], positional[1:]
        if command == "status":
            if forced:
                raise _push.PushRefused("only auth rm takes --force")
            if len(rest) > 1:
                raise _push.PushRefused("auth status takes at most one server")
            _run_status(rest[0] if rest else None, org, as_json)
        elif command == "rm":
            if len(rest) != 1:
                raise _push.PushRefused("auth rm takes one server")
            _run_rm(rest[0], org, forced, as_json)
        else:
            if forced:
                raise _push.PushRefused("only auth rm takes --force")
            if rest:
                raise _push.PushRefused("auth takes one server")
            _run_auth(command, org, as_json)
