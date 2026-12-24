"""Local checks for sandbox configurations, and sandbox management commands."""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any
from uuid import UUID

import httpx
import typer

from ge_cli import COMMAND, _push, _sandbox_ssh
from ge_cli_core.repo_manifest import (
    DEFAULT_MANIFEST_PATH,
    MAX_MANIFEST_BYTES,
    manifest_candidates,
)
from ge_cli_core.sandbox_manifest import (
    SandboxInvalid,
    SandboxSection,
    duration,
    read_sandbox,
)

app = typer.Typer(
    help="Check sandbox configurations and manage sandboxes.", no_args_is_help=True
)
setup_app = typer.Typer(
    help="Set up this computer for sandboxes.", no_args_is_help=True
)
app.add_typer(setup_app, name="setup")

_COLLECTION_PATHS = frozenset({"/sandboxes", "/sandbox-setups", "/sandbox-sizes"})
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f-\x9f]")


class CreditRefused(_push.PushRefused):
    """Server refused a sandbox call for lack of prepaid credit (HTTP 402)."""


class ServerError(_push.PushRefused):
    """Server returned 5xx, so a write may or may not have landed."""


class InvalidResponse(_push.PushRefused):
    """Server answered with non-JSON bytes."""


def _load(folder: Path) -> SandboxSection:
    """Read the newest manifest name present and check its build file."""
    for name in manifest_candidates(DEFAULT_MANIFEST_PATH):
        try:
            with (folder / name).open("rb") as stream:
                raw = stream.read(MAX_MANIFEST_BYTES + 1)
        except FileNotFoundError:
            continue
        except OSError:
            raise SandboxInvalid(f"cannot read {name}") from None
        try:
            section = read_sandbox(raw)
        except SandboxInvalid as exc:
            raise SandboxInvalid(f"{name}: {exc}") from None
        if section is None:
            raise SandboxInvalid(f"{name} has no [sandbox] table")
        try:
            exists = (folder / section.dockerfile).is_file()
        except OSError:
            exists = False
        if not exists:
            raise SandboxInvalid("sandbox.dockerfile must name an existing file")
        return section
    raise SandboxInvalid(f"missing {DEFAULT_MANIFEST_PATH}")


@app.command()
def check(
    path: Annotated[Path, typer.Argument(help="Repository root.")] = Path("."),
) -> None:
    """Check the sandbox in se.toml locally and show the effective settings."""
    try:
        section = _load(path)
    except SandboxInvalid as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(2) from None
    typer.echo(section.model_dump_json(indent=2))
    typer.echo("Platform: linux/amd64. Rebuild ARM-only images for linux/amd64.")
    if not section.start.command:
        typer.echo(
            "A blank start.command opens an idle shell and skips the image's CMD."
        )


@contextmanager
def _errors() -> Iterator[None]:
    """Print a refused or failed call as `error: ...` and exit 2 (3 on 402)."""
    try:
        yield
    except CreditRefused as exc:
        typer.secho(f"error: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(3) from exc
    except ImportError as exc:
        if "socks" not in str(exc).lower():
            raise
        typer.secho(
            "error: SOCKS proxies are not supported for sandbox SSH.",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(2) from exc
    except (ValueError, OSError, httpx.HTTPError) as exc:
        typer.secho(f"error: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(2) from exc


def request(
    method: str,
    path: str,
    *,
    login: _push.Login | None = None,
    client: httpx.Client | None = None,
    **kwargs: Any,
) -> Any:
    """Call the server with the stored login; return its JSON or raise `PushRefused`."""
    active = login or _push.load_login()
    cm = nullcontext(client) if client is not None else _push.client()
    with cm as http:
        response = http.request(
            method, f"{active.url}{path}", headers=active.headers, **kwargs
        )
    if response.status_code == 404 and path in _COLLECTION_PATHS:
        raise _push.PushRefused("This server does not run sandboxes.")
    if response.status_code == 402:
        raise CreditRefused(_push._detail(response))
    if response.status_code >= 500:
        raise ServerError(_push._detail(response))
    if not response.is_success:
        raise _push.PushRefused(_push._detail(response))
    try:
        return response.json()
    except ValueError as exc:
        raise InvalidResponse(f"invalid JSON from server: {exc}") from exc


def find(
    name: str,
    *,
    rows: list[dict[str, Any]] | None = None,
    login: _push.Login | None = None,
    client: httpx.Client | None = None,
    id_only_for_uuid: bool = False,
) -> dict[str, Any]:
    """The live sandbox with this id, else this name, ignoring case and `.sandbox`."""
    wanted = name.lower().removesuffix(".sandbox")
    items = (
        request("GET", "/sandboxes", login=login, client=client)
        if rows is None
        else rows
    )
    matches = [row for row in items if row["sandbox_id"] == wanted]
    if not matches and not (id_only_for_uuid and _uuid_str(wanted) is not None):
        matches = [row for row in items if row["name"].lower() == wanted]
    if not matches:
        raise _push.PushRefused(f"no sandbox named {wanted}")
    if len(matches) > 1:
        ids = " ".join(row["sandbox_id"] for row in matches)
        raise _push.PushRefused(
            f"several sandboxes are named {wanted}; use an id: {ids}"
        )
    return matches[0]


def _cell(value: object) -> str:
    """Replace control chars so server strings cannot break tables or terminals."""
    return _CONTROL_CHARS.sub("?", str(value))


def _parse_utc(value: str) -> datetime:
    """Parse an ISO-8601 timestamp into an aware UTC datetime."""
    return datetime.fromisoformat(value).astimezone(UTC)


def _format_timestamp(value: str | None) -> str:
    """Format an ISO-8601 timestamp in UTC, or `-` when absent."""
    if value is None:
        return "-"
    return f"{_parse_utc(value):%Y-%m-%d %H:%M} UTC"


def _format_price(hourly_price_micros: int | None) -> str:
    """Format hourly micro-dollars with 2 to 4 decimal places, or `-`."""
    if hourly_price_micros is None:
        return "-"
    val = (Decimal(hourly_price_micros) / Decimal(1_000_000)).quantize(
        Decimal("0.0001")
    )
    whole, _, frac = f"{val:f}".partition(".")
    return f"{whole}.{frac.rstrip('0').ljust(2, '0')}"


def _format_remaining(
    expires_at: str, *, ended_at: str | None = None, now: datetime | None = None
) -> str:
    """Format time remaining until *expires_at*, or `ended`/`expired`."""
    if ended_at is not None:
        return "ended"
    remaining = _parse_utc(expires_at) - (now or datetime.now(UTC))
    seconds = int(remaining.total_seconds())
    if seconds <= 0:
        return "expired"
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m"
    return f"{secs}s"


def _uuid_str(value: str) -> str | None:
    """Return canonical lowercase UUID text when *value* parses as a UUID."""
    try:
        return str(UUID(value))
    except ValueError:
        return None


def _print_table(headers: tuple[str, ...], rows: list[tuple[str, ...]]) -> None:
    """Echo an aligned plain-text table."""
    widths = [
        max(len(headers[i]), *(len(row[i]) for row in rows))
        for i in range(len(headers))
    ]
    for line_cells in (headers, *rows):
        line = "  ".join(
            cell.ljust(widths[i]) for i, cell in enumerate(line_cells)
        ).rstrip()
        typer.echo(line)


@app.command("ls")
def list_sandboxes(
    ended: Annotated[
        bool, typer.Option("--ended", help="Include ended sandboxes.")
    ] = False,
    as_json: Annotated[
        bool, typer.Option("--json", help="Emit JSON instead of a table.")
    ] = False,
) -> None:
    """List your live sandboxes (also the ended ones with --ended)."""
    with _errors():
        login = _push.load_login()
        with _push.client() as http:
            kwargs: dict[str, Any] = {"params": {"ended": "true"}} if ended else {}
            rows = request("GET", "/sandboxes", login=login, client=http, **kwargs)
            if as_json:
                typer.echo(json.dumps(rows, indent=2))
                return
            if not rows:
                typer.echo("No sandboxes.")
                return
            me = (
                _push.whoami(login, http)
                if any(row.get("launched_by") == "user" for row in rows)
                else None
            )
    now = datetime.now(UTC)
    table: list[tuple[str, ...]] = []
    for row in rows:
        if row.get("launched_by") == "user":
            uid = row.get("user_id")
            sender = "you" if uid == me else _cell(uid or "-")
        else:
            sender = _cell(row.get("launched_by") or "-")
        cells = (
            _cell(row["name"]),
            _cell(row["state"]),
            _cell(row["size"]),
            _format_price(row.get("hourly_price_micros")),
            _format_remaining(row["expires_at"], ended_at=row.get("ended_at"), now=now),
            sender,
        )
        table.append((_cell(row["sandbox_id"]), *cells) if ended else cells)
    headers: tuple[str, ...] = ("NAME", "STATE", "SIZE", "$/HOUR", "EXPIRES IN", "FROM")
    if ended:
        headers = ("ID", *headers)
    _print_table(headers, table)


@app.command()
def inspect(
    name: Annotated[str, typer.Argument(help="Sandbox name or id.")],
    as_json: Annotated[
        bool, typer.Option("--json", help="Emit JSON instead of text.")
    ] = False,
) -> None:
    """Show one sandbox's details."""
    with _errors():
        login = _push.load_login()
        with _push.client() as http:
            rows = request("GET", "/sandboxes", login=login, client=http)
            candidate = name.lower().removesuffix(".sandbox")
            try:
                sandbox_id = str(find(name, rows=rows)["sandbox_id"])
            except _push.PushRefused as exc:
                parsed = _uuid_str(candidate)
                if parsed is None or not str(exc).startswith("no sandbox named "):
                    raise
                sandbox_id = parsed
            detail = request(
                "GET", f"/sandboxes/{sandbox_id}", login=login, client=http
            )
    if as_json:
        typer.echo(json.dumps(detail, indent=2))
        return
    repo = _cell(detail["repo"]) if detail.get("repo") else "none"
    if detail.get("repo") and detail.get("branch"):
        repo = f"{repo}, branch {_cell(detail['branch'])}"
    price = (
        f"${_format_price(detail.get('hourly_price_micros'))} per hour"
        if detail.get("hourly_price_micros") is not None
        else "-"
    )
    fields = [
        ("ID", _cell(detail["sandbox_id"])),
        ("Name", _cell(detail["name"])),
        ("State", _cell(detail["state"])),
        ("Repo", repo),
        (
            "Size",
            f"{_cell(detail['size'])} ({detail['vcpus']} vCPU, "
            f"{detail['memory_gib']} GB memory, {detail['disk_gib']} GB disk)",
        ),
        ("Platform", "linux/amd64"),
        ("Privileged", "yes" if detail["privileged"] else "no"),
        ("Price", price),
        ("Expires", _format_timestamp(detail["expires_at"])),
        ("Latest expiry", _format_timestamp(detail.get("latest_expires_at"))),
    ]
    if (
        detail["state"] == "running"
        and detail.get("ready_at") is not None
        and not detail.get("error")
    ):
        fields.append(("SSH", f"ssh {_cell(detail['name'])}.sandbox"))
    if detail.get("end_reason"):
        fields.append(("End reason", _cell(detail["end_reason"])))
    if detail.get("error"):
        fields.append(("Error", _cell(detail["error"])))
    width = max(len(label) for label, _ in fields)
    for label, value in fields:
        typer.echo(f"{label.ljust(width)}  {value}")


@app.command()
def ttl(
    first: Annotated[
        str,
        typer.Argument(
            help="Sandbox name or id, or +DURATION before it (for example +4h)."
        ),
    ],
    second: Annotated[
        str | None,
        typer.Argument(help="Sandbox name or id when +DURATION is given."),
    ] = None,
    as_json: Annotated[
        bool, typer.Option("--json", help="Emit JSON instead of text.")
    ] = False,
) -> None:
    """Show a sandbox's expiry, or add time to it (`ttl +4h NAME`)."""
    with _errors():
        if second is None:
            if first.startswith("+"):
                raise _push.PushRefused("missing sandbox name after duration")
            target, add = first, None
        else:
            if not first.startswith("+"):
                raise _push.PushRefused(
                    "expected +DURATION before sandbox name "
                    f"(for example: `{COMMAND} sandbox ttl +4h NAME`)"
                )
            add = first[1:]
            try:
                duration(add)
            except SandboxInvalid as exc:
                raise _push.PushRefused(str(exc)) from exc
            target = second
        login = _push.load_login()
        with _push.client() as http:
            sandbox_id = str(find(target, login=login, client=http)["sandbox_id"])
            if add is None:
                row = request(
                    "GET", f"/sandboxes/{sandbox_id}", login=login, client=http
                )
            else:
                try:
                    row = request(
                        "POST",
                        f"/sandboxes/{sandbox_id}/ttl",
                        login=login,
                        client=http,
                        json={"add": add},
                    )
                except (httpx.TransportError, ServerError, InvalidResponse) as exc:
                    raise _push.PushRefused(
                        f"{exc}; the time may have been added — check with "
                        f"`{COMMAND} sandbox ttl {target}`"
                    ) from exc
    if as_json:
        typer.echo(json.dumps(row, indent=2))
        return
    left = _format_remaining(row["expires_at"], ended_at=row.get("ended_at"))
    typer.echo(f"Expires {_format_timestamp(row['expires_at'])} ({left})")


def _is_tty() -> bool:
    """True when standard input is an interactive terminal."""
    return sys.stdin.isatty()


def _confirm_delete(name: str) -> bool:
    """Prompt on stderr for deletion without touching stdout, defaulting to No."""
    typer.echo(
        f"Delete {_cell(name)}? Files in it are not saved. [y/N]: ",
        nl=False,
        err=True,
    )
    return sys.stdin.readline().strip().lower() in {"y", "yes"}


@app.command()
def rm(
    name: Annotated[str, typer.Argument(help="Sandbox name or id.")],
    force: Annotated[
        bool,
        typer.Option(
            "--force",
            "-f",
            help="Delete without asking (files in it are not saved).",
        ),
    ] = False,
    as_json: Annotated[
        bool, typer.Option("--json", help="Emit JSON instead of text.")
    ] = False,
) -> None:
    """Delete a sandbox (files in it are not saved)."""
    with _errors():
        if not force and not _is_tty():
            raise _push.PushRefused(
                "cannot confirm without a terminal; pass --force to delete "
                "(files in it are not saved)"
            )
        login = _push.load_login()
        with _push.client() as http:
            row = find(name, login=login, client=http, id_only_for_uuid=True)
            if not force and not _confirm_delete(row["name"]):
                raise typer.Exit(1)
            answered = request(
                "POST",
                f"/sandboxes/{row['sandbox_id']}/delete",
                login=login,
                client=http,
            )
    if as_json:
        typer.echo(json.dumps(answered, indent=2))
        return
    typer.echo(
        f"delete requested; {_cell(answered['name'])}: {_cell(answered['state'])}"
    )


@app.command("exec")
def exec_command(
    name: Annotated[str, typer.Argument(help="Sandbox name or id.")],
    command: Annotated[
        list[str],
        typer.Argument(help="Command to run, after --."),
    ],
) -> None:
    """Run one command inside a sandbox, over SSH."""
    with _errors():
        code = _sandbox_ssh.run(find(name)["sandbox_id"], command, join=True, tty=False)
    raise typer.Exit(code)


@app.command()
def ssh(
    name: Annotated[str, typer.Argument(help="Sandbox name or id.")],
    command: Annotated[
        list[str] | None,
        typer.Argument(help="Command to run, after --. A shell without one."),
    ] = None,
) -> None:
    """Open a shell in a sandbox, or run one command in it."""
    with _errors():
        code = _sandbox_ssh.run(find(name)["sandbox_id"], command or [])
    raise typer.Exit(code)


@app.command("ssh-connect", hidden=True)
def ssh_connect(
    host: Annotated[str, typer.Argument(help="Target sandbox host (`%h`).")],
    ssh_dir: Annotated[Path | None, typer.Option("--dir")] = None,
    socket_dir: Annotated[Path | None, typer.Option("--socket-dir")] = None,
    config_home: Annotated[Path | None, typer.Option("--config-home")] = None,
    port: Annotated[int, typer.Option("--port")] = 22,
) -> None:
    """Open an SSH WebSocket relay for OpenSSH `ProxyCommand`."""
    with _errors():
        code = _sandbox_ssh.connect(
            host,
            ssh_dir=ssh_dir,
            socket_dir=socket_dir,
            config_home=config_home,
            port=port,
        )
    raise typer.Exit(code)


@setup_app.command("ssh")
def setup_ssh() -> None:
    """Make `ssh NAME.sandbox` work, by adding an Include to ~/.ssh/config."""
    # Review note: in-app docs and llms.txt entries for sandbox SSH ship in a
    # separate documentation change; this module only wires the CLI commands.
    with _errors():
        path, changed = _sandbox_ssh.include(_sandbox_ssh.write_config())
    typer.echo(f"{'Added an Include to' if changed else 'Already included in'} {path}")
    typer.echo("Connect with: ssh NAME.sandbox")
