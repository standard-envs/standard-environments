"""Local checks for sandbox configurations, and SSH into a server's sandboxes."""

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated, Any

import httpx
import typer

from ge_cli import _push, _sandbox_ssh
from ge_cli_core.repo_manifest import (
    DEFAULT_MANIFEST_PATH,
    MAX_MANIFEST_BYTES,
    manifest_candidates,
)
from ge_cli_core.sandbox_manifest import SandboxInvalid, SandboxSection, read_sandbox

app = typer.Typer(
    help="Check sandbox configurations and connect to sandboxes.", no_args_is_help=True
)
setup_app = typer.Typer(
    help="Set up this computer for sandboxes.", no_args_is_help=True
)
app.add_typer(setup_app, name="setup")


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
    """Print a refused or failed call as `error: ...` and exit 2."""
    try:
        yield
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
    **kwargs: Any,
) -> Any:
    """Call the server with the stored login; return its JSON or raise `PushRefused`."""
    active = login or _push.load_login()
    with _push.client() as client:
        response = client.request(
            method, f"{active.url}{path}", headers=active.headers, **kwargs
        )
    if response.status_code == 404 and path == "/sandboxes":
        raise _push.PushRefused("This server does not run sandboxes.")
    if not response.is_success:
        raise _push.PushRefused(_push._detail(response))
    return response.json()


def find(name: str, *, rows: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """The live sandbox with this id, else this name, ignoring case and `.sandbox`."""
    wanted = name.lower().removesuffix(".sandbox")
    items = request("GET", "/sandboxes") if rows is None else rows
    matches = [row for row in items if row["sandbox_id"] == wanted] or [
        row for row in items if row["name"].lower() == wanted
    ]
    if not matches:
        raise _push.PushRefused(f"no sandbox named {wanted}")
    if len(matches) > 1:
        ids = " ".join(row["sandbox_id"] for row in matches)
        raise _push.PushRefused(
            f"several sandboxes are named {wanted}; use an id: {ids}"
        )
    return matches[0]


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
    user: Annotated[str, typer.Option("--user")] = "sandbox",
) -> None:
    """Open an SSH WebSocket relay for OpenSSH `ProxyCommand`."""
    with _errors():
        code = _sandbox_ssh.connect(
            host,
            ssh_dir=ssh_dir,
            socket_dir=socket_dir,
            config_home=config_home,
            port=port,
            user=user,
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
