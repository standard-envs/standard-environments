"""Push and pull one MCP catalogue server through the existing GE login."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Annotated

import httpx
import typer

from ge_cli import _push
from ge_cli._harness import write_archive
from ge_cli_core.harness_package import (
    archive_digest,
    local_files,
    pack,
    scan_source,
)

app = typer.Typer(help="Push and pull catalogue MCP servers.", no_args_is_help=True)


@app.command("push")
def push(
    name: Annotated[str, typer.Option()],
    group: Annotated[str, typer.Option()],
    language: Annotated[str, typer.Option()],
    transport: Annotated[str, typer.Option()],
    folder: Annotated[Path, typer.Argument()] = Path("."),
    upstream: Annotated[str | None, typer.Option()] = None,
    version_or_pin: Annotated[str | None, typer.Option()] = None,
    tool_count: Annotated[int | None, typer.Option(min=0)] = None,
    # Review finding shown invalid: Typer renders this as the pair
    # `--needs-credentials/--no-needs-credentials`, so false is sendable.
    needs_credentials: Annotated[bool | None, typer.Option()] = None,
) -> None:
    """Upload one server directory as an immutable catalogue version."""
    params = {
        "name": name,
        "group": group,
        "language": language,
        "transport": transport,
        **({"upstream": upstream} if upstream is not None else {}),
        **({"version_or_pin": version_or_pin} if version_or_pin is not None else {}),
        **({"tool_count": str(tool_count)} if tool_count is not None else {}),
        **(
            {"needs_credentials": str(needs_credentials).lower()}
            if needs_credentials is not None
            else {}
        ),
    }
    try:
        login = _push.load_login()
        files = local_files(folder)
        scan_source(files)
        data = pack(files)
        with _push.client() as client:
            response = client.post(
                f"{login.url}/mcp-catalog/servers",
                params=params,
                headers={**login.headers, "Content-Type": "application/gzip"},
                content=data,
            )
            if response.status_code != 201:
                raise ValueError(_push._detail(response))
            server = response.json()
    except (ValueError, OSError, httpx.HTTPError) as exc:
        raise typer.BadParameter(str(exc)) from exc
    typer.echo(f"Pushed {server['slug']} ({server['digest']})")
    site = login.url.removesuffix(_push.BRIDGE_PATH)
    typer.echo(f"{site}/mcp/{server['slug']}")


@app.command("pull")
def pull(
    slug: str,
    destination: Annotated[Path, typer.Argument()],
    digest: Annotated[
        str | None,
        typer.Option(help="Archive sha256 to pull; default: the current one"),
    ] = None,
) -> None:
    """Download one catalogue server's archive and check its digest."""
    if destination.exists():
        raise typer.BadParameter("Destination already exists; choose an empty location")
    try:
        expected = None if digest is None else archive_digest(digest)
        login = _push.load_login()
        url = f"{login.url}/mcp-catalog/{slug}"
        with _push.client() as client:
            if expected is None:
                response = client.get(url, headers=login.headers)
                if not response.is_success:
                    raise ValueError(_push._detail(response))
                expected = response.json()["digest"]
            response = client.get(
                f"{url}/archive", headers=login.headers, params={"revision": expected}
            )
            if not response.is_success:
                raise ValueError(_push.archive_error_detail(response))
        got = f"sha256:{hashlib.sha256(response.content).hexdigest()}"
        if got != expected:
            raise ValueError(
                f"The downloaded archive is {got}, not {expected}; nothing was written"
            )
        write_archive(destination, response.content)
    except (ValueError, OSError, httpx.HTTPError) as exc:
        raise typer.BadParameter(str(exc)) from exc
    typer.echo(f"Downloaded {slug} ({expected}) to {destination}")
