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
from typer.core import TyperCommand, TyperGroup

from ge_cli import COMMAND, _push, _sandbox

_STATES = {
    "connecting": "Connecting",
    "connected": "Connected",
    "needs_sign_in": "Sign in again",
}
_BAD_URL = re.compile(r"[\x00-\x20\x7f-\x9f]")
_Org = Annotated[str | None, typer.Option("--org", help="Organization id.")]
_Json = Annotated[bool, typer.Option("--json", help="Emit JSON.")]
_Server = Annotated[str, typer.Argument(help="MCP server key.")]
_AnyServer = Annotated[str | None, typer.Argument(help="MCP server key; all without.")]
_SandboxArg = Annotated[str | None, typer.Argument(help="Sandbox name or id.")]
_Quiet = Annotated[bool, typer.Option("-q", "--quiet", help="Server names only.")]
_Force = Annotated[bool, typer.Option("--force", "-f", help="Do not ask.")]


class _StartCommand(TyperCommand):
    """Show the hidden start command as `auth SERVER`."""

    def format_usage(self, ctx: Any, formatter: Any) -> None:
        """Write the parent auth path with SERVER instead of `start`."""
        parent = ctx.parent.command_path if ctx.parent else ctx.command_path
        formatter.write_usage(parent, "SERVER [OPTIONS]")


class _ServerFirst(TyperGroup):
    """`auth SERVER` beside `auth status` and `auth rm`."""

    def parse_args(self, ctx: Any, args: list[str]) -> list[str]:
        """Send anything that is not a subcommand to the hidden `start`."""
        if args and args[0] not in {*self.commands, "--help"}:
            args = ["start", *args]
        return super().parse_args(ctx, args)


mcp_app: typer.Typer = typer.Typer(
    help="Manage sandbox MCP connections.", no_args_is_help=True
)
auth_app = typer.Typer(
    cls=_ServerFirst,
    help="Authorize MCP servers; `auth start SERVER` handles reserved names.",
    no_args_is_help=True,
)
mcp_app.add_typer(auth_app, name="auth")


def _stdout_is_tty() -> bool:
    """Whether standard output is a terminal."""
    return sys.stdout.isatty()


def _connections(login: _push.Login, client: httpx.Client) -> dict[str, Any]:
    """Read the registry and connections once."""
    return _sandbox.request("GET", "/sandbox-connections", login=login, client=client)


def _server_key(name: str, servers: list[Any]) -> str:
    """The registry key matching *name*, or a refusal naming the registry."""
    keys = sorted(spec["key"] for spec in servers)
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
        if row["organization_id"] == organization and row["server"].lower() == wanted:
            return row
    return None


def _command(server: str, organization: str | None, *, status: bool = False) -> str:
    """The auth or auth status command for *server* in its owner."""
    suffix = f" --org {organization}" if organization else ""
    verb = "auth status" if status else "auth"
    return f"{COMMAND} sandbox mcp {verb} {_sandbox._cell(server)}{suffix}"


def _cells(row: dict[str, Any]) -> tuple[str, str, str, str, str, str]:
    """The table cells for one connection row."""
    org = row["organization_id"]
    owner = "you" if org is None else f"organization {_sandbox._cell(org)}"
    tools = row["allowed_tools"]
    count = None if tools is None else len(tools)
    label = "none" if count == 0 else f"{count} tool" + ("" if count == 1 else "s")
    approved = row["approved_by_name"] or row["approved_by"] or "-"
    return (
        _sandbox._cell(row["server"]),
        owner,
        _STATES.get(row["state"], _sandbox._cell(row["state"])),
        _sandbox._cell(row["account_label"] or "-"),
        _sandbox._cell(approved),
        "all" if count is None else label,
    )


def _ls_sandbox(
    name: str, quiet: bool, as_json: bool, login: _push.Login, client: httpx.Client
) -> None:
    """List one sandbox's servers and their connection state."""
    target = name.lower().removesuffix(".sandbox")
    sandbox_id = _sandbox._uuid_str(target)
    if sandbox_id is None:
        rows = _sandbox.request("GET", "/sandboxes", login=login, client=client)
        sandbox_id = str(_sandbox.find(name, rows=rows)["sandbox_id"])
    detail = _sandbox.request(
        "GET", f"/sandboxes/{sandbox_id}", login=login, client=client
    )
    rows = _connections(login, client)["connections"]
    owner = detail["organization_id"]
    entries = [
        (server, _find_row(rows, server, owner)) for server in (detail["mcp"] or [])
    ]
    if as_json:
        out = [
            {
                "server": server,
                "state": row["state"] if row else "not_connected",
                "connection": row,
            }
            for server, row in entries
        ]
        typer.echo(json.dumps(out, indent=2))
        return
    if quiet:
        for server, _ in entries:
            typer.echo(_sandbox._cell(server))
        return
    if not entries:
        typer.echo("No MCP servers.")
        return
    table: list[tuple[str, ...]] = []
    for server, row in entries:
        cells = _cells(row) if row else None
        table.append(
            (cells[0], cells[2]) if cells else (_sandbox._cell(server), "Not connected")
        )
    _sandbox._print_table(("SERVER", "STATE"), table)


@mcp_app.command("ls")
def mcp_ls(
    sandbox: _SandboxArg = None,
    quiet: _Quiet = False,
    org: _Org = None,
    as_json: _Json = False,
) -> None:
    """List MCP connections, or one sandbox's servers and their connection state."""
    with _sandbox._errors():
        if sandbox is not None and org is not None:
            raise _push.PushRefused("--org cannot be used with a sandbox")
        login = _push.load_login()
        with _push.client() as http:
            if sandbox is not None:
                _ls_sandbox(sandbox, quiet, as_json, login, http)
                return
            organization = _sandbox._organization(org)
            rows = _connections(login, http)["connections"]
    if organization is not None:
        rows = [row for row in rows if row["organization_id"] == organization]
    if as_json:
        typer.echo(json.dumps(rows, indent=2))
        return
    ordered = sorted(
        rows, key=lambda row: (row["server"], row["organization_id"] or "")
    )
    if quiet:
        for name in dict.fromkeys(_sandbox._cell(row["server"]) for row in ordered):
            typer.echo(name)
    elif not ordered:
        typer.echo("No connections.")
    else:
        _sandbox._print_table(
            ("SERVER", "OWNER", "STATE", "ACCOUNT", "APPROVED_BY", "TOOLS"),
            [_cells(row) for row in ordered],
        )


@auth_app.command("start", hidden=True, cls=_StartCommand)
def auth_start(server: _Server, org: _Org = None, as_json: _Json = False) -> None:
    """Start sign-in for one registry server and print its address once."""
    with _sandbox._errors():
        organization = _sandbox._organization(org)
        login = _push.load_login()
        with _push.client() as http:
            payload = _connections(login, http)
            key = _server_key(server, payload["servers"])
            row = _find_row(payload["connections"], key, organization)
            if row is None:
                advice = (
                    f"{_sandbox._cell(key)} may have been created. Run "
                    f"`{_command(key, organization)}` again to reuse it, or check "
                    f"`{_command(key, organization, status=True)}`"
                )
                try:
                    with _sandbox._unsure(advice):
                        row = _sandbox.request(
                            "POST",
                            "/sandbox-connections",
                            login=login,
                            client=http,
                            json={"server": key, "organization_id": organization},
                        )
                except _sandbox.Refused as exc:
                    if exc.status != 409:
                        raise
                    row = _find_row(
                        _connections(login, http)["connections"], key, organization
                    )
                    if row is None:
                        raise
            assert row is not None
            again = _command(key, organization)
            try:
                with _sandbox._unsure(f"run `{again}` again"):
                    answer = _sandbox.request(
                        "POST",
                        f"/sandbox-connections/{row['connection_id']}/sign-in",
                        login=login,
                        client=http,
                    )
            except _sandbox.CreditRefused:
                raise
            except _sandbox.Refused as exc:
                if 400 <= exc.status < 500:
                    suffix = "" if exc.status == 404 else " to use the same connection"
                    raise _push.PushRefused(
                        f"{_sandbox._cell(str(exc))}; run `{again}` again{suffix}"
                    ) from None
                raise
            url = answer.get("url") if isinstance(answer, dict) else None
            if (
                not isinstance(url, str)
                or not url.startswith("https://")
                or _BAD_URL.search(url)
            ):
                raise _push.PushRefused(
                    "the server returned an unusable sign-in address"
                )
    follow = _command(key, organization, status=True)
    if as_json:
        data = {"server": key, "connection_id": row["connection_id"], "url": url}
        typer.echo(json.dumps(data))
        typer.echo(f"Finish there, then run: {follow}", err=True)
    else:
        typer.echo(f"Open this address to sign in to {_sandbox._cell(key)}:")
        typer.echo(url)
        typer.echo(f"Finish there, then run: {follow}")
    if not as_json and _sandbox._is_tty() and _stdout_is_tty():
        local = (
            sys.platform in ("darwin", "win32")
            or os.environ.get("DISPLAY")
            or os.environ.get("WAYLAND_DISPLAY")
        )
        if local and not (
            os.environ.get("SSH_CONNECTION") or os.environ.get("SSH_TTY")
        ):
            webbrowser.open(url)


@auth_app.command("status")
def auth_status(
    server: _AnyServer = None, org: _Org = None, as_json: _Json = False
) -> None:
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
                if row["organization_id"] == organization
            ]
            if server is not None:
                wanted = server.lower()
                rows = [row for row in rows if row["server"].lower() == wanted]
                if not rows:
                    missing = _server_key(server, payload["servers"])
    if as_json:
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
    ordered = sorted(rows, key=lambda row: row["server"])
    _sandbox._print_table(
        ("SERVER", "STATE", "ACCOUNT", "APPROVED_BY"),
        [(cells[0], cells[2], cells[3], cells[4]) for cells in map(_cells, ordered)],
    )


@auth_app.command("rm")
def auth_rm(
    server: _Server, org: _Org = None, force: _Force = False, as_json: _Json = False
) -> None:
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
            key = row["server"]
            used = ", ".join(_sandbox._cell(item["name"]) for item in row["used_by"])
            consequence = (
                f"Used by: {used}. Those setups then start without this server's "
                "tools. Running sandboxes stay."
                if used
                else "No setups use this server. Running sandboxes stay."
            )
            whose = "the organization's" if organization else "your"
            question = (
                f"Disconnect {whose} {_sandbox._cell(key)} connection? {consequence}"
            )
            if not force and not _sandbox._confirm(question):
                raise typer.Exit(1)
            _sandbox._delete(
                f"/sandbox-connections/{row['connection_id']}",
                _sandbox._cell(key),
                _command(key, organization, status=True),
                login=login,
                client=http,
            )
    if as_json:
        data = {
            "server": key,
            "action": "disconnected",
            "organization_id": organization,
        }
        typer.echo(json.dumps(data))
    else:
        typer.echo(f"disconnected {_sandbox._cell(key)}")
