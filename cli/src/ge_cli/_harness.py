"""Local source checkout, packaging and upload commands for the harness library."""

from __future__ import annotations

import json
import subprocess
import tomllib
from pathlib import Path
from typing import Annotated
from uuid import UUID

import httpx
import typer

# CLI commands deliberately share this internal login and error-handling module.
from ge_cli import COMMAND, _push
from ge_cli_core.harness_package import (
    HarnessManifest,
    is_exact_commit,
    local_files,
    manifest,
    pack,
    repository_name,
    scan_source,
    unpack,
)
from ge_cli_core.repo_manifest import DEFAULT_MANIFEST_PATH, manifest_candidates

app = typer.Typer(
    help="Explore, modify and upload harness source.", no_args_is_help=True
)

STARTER = '''"""Harbor integration, separate from the native harness."""
from harbor.agents.base import BaseAgent


class Harness(BaseAgent):
    """Connect your native harness to Harbor's environment and result contract."""

    @staticmethod
    def name() -> str:
        """The local adapter name."""
        return "custom-harness"

    def version(self) -> str | None:
        """The local implementation version."""
        return "0.1.0"

    async def setup(self, environment) -> None:
        """Prepare dependencies inside the task environment."""
        raise NotImplementedError("Implement harness setup before running in GE")

    async def run(self, instruction, environment, context) -> None:
        """Run the native harness and record its result in context."""
        raise NotImplementedError("Connect your native harness here")
'''


@app.command("init")
def initialize(
    folder: Annotated[Path, typer.Argument()] = Path("."),
    name: str = typer.Option("my-harness"),
    adapter: bool = typer.Option(True, "--adapter/--no-adapter"),
) -> None:
    """Add harness metadata and an optional starter without changing native code."""
    HarnessManifest(name=name)
    folder.mkdir(parents=True, exist_ok=True)
    # The manifest already there under any name, else a new `se.toml`.
    target = next(
        (
            folder / name
            for name in manifest_candidates(DEFAULT_MANIFEST_PATH)
            if (folder / name).exists()
        ),
        folder / DEFAULT_MANIFEST_PATH,
    )
    existing = target.read_text() if target.exists() else "schema = 1\n"
    if "harness" in tomllib.loads(existing):
        raise typer.BadParameter(
            f"{target.name} already declares [harness]; edit it directly"
        )
    if adapter and (folder / "ge_harness.py").exists():
        raise typer.BadParameter(
            "ge_harness.py already exists; preserve it and declare its entrypoint"
        )
    if adapter:
        (folder / "ge_harness.py").write_text(STARTER)
    target.write_text(
        existing
        + f"\n[harness]\nname = {json.dumps(name)}\n"
        + ('entrypoint = "ge_harness:Harness"\n' if adapter else "")
    )
    typer.echo(
        "Created harness metadata"
        + (
            " and adapter starter; implement setup/run before execution"
            if adapter
            else ""
        )
    )


@app.command("validate")
def validate(folder: Annotated[Path, typer.Argument()] = Path(".")) -> None:
    """Check portable metadata and packaging without executing the harness."""
    try:
        files = local_files(folder)
        metadata = manifest(files)
        scan_source(files)
        data = pack(files)
    except (ValueError, OSError) as exc:
        raise typer.BadParameter(str(exc)) from exc
    typer.echo(f"Package valid: {metadata.name}, {len(files)} files, {len(data)} bytes")
    typer.echo(
        "Adapter declared; runtime validation still required"
        if metadata.entrypoint
        else "Source only; add a Harbor adapter to run in GE"
    )


@app.command("push")
def push(folder: Annotated[Path, typer.Argument()] = Path(".")) -> None:
    """Upload a new private immutable version using the existing GE login."""
    try:
        login = _push.load_login()
        files = local_files(folder)
        manifest(files)
        scan_source(files)
        data = pack(files)
        with _push.client() as client:
            response = client.post(
                f"{login.url}/harnesses/versions",
                headers={**login.headers, "Content-Type": "application/gzip"},
                content=data,
            )
            if response.status_code != 201:
                raise ValueError(_push._detail(response))
            version = response.json()
    except (ValueError, OSError, httpx.HTTPError) as exc:
        raise typer.BadParameter(str(exc)) from exc
    typer.echo(
        f"Pushed {version['name']}@{version['version_id']} ({version['digest']})"
    )
    site = login.url.removesuffix(_push.BRIDGE_PATH)
    typer.echo(f"{site}/harnesses/versions/{version['version_id']}")


def write_archive(destination: Path, data: bytes) -> None:
    """Extract validated source files and retain executable permissions."""
    files = unpack(data)
    destination.mkdir(parents=True)
    for path, content in files.items():
        target = destination / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        if path in files.executables:
            target.chmod(0o755)


def download_archive(
    client: httpx.Client,
    login: _push.Login,
    url: str,
    destination: Path,
    params: dict[str, str] | None = None,
) -> None:
    """Download one authenticated archive and restore its source files."""
    response = client.get(url, headers=login.headers, params=params)
    if not response.is_success:
        raise ValueError(_push.archive_error_detail(response))
    write_archive(destination, response.content)


def pull_adapter(
    client: httpx.Client, login: _push.Login, source: str, destination: Path
) -> None:
    """Download the complete adapter snapshot alongside an upstream clone."""
    response = client.get(
        f"{login.url}/harnesses/{source}/tree",
        params={"view": "adapter"},
        headers=login.headers,
    )
    if response.status_code == 404:
        raise ValueError(
            f"Source cloned; no adapter available. Use {COMMAND} harness init "
            "for a starter"
        )
    if not response.is_success:
        raise ValueError(_push._detail(response))
    integration = response.json()
    download_archive(
        client,
        login,
        f"{login.url}/harnesses/{source}/archive",
        destination / ".ge-adapter",
        {"view": "adapter", "revision": integration["revision"]},
    )


def pull_catalog(
    client: httpx.Client,
    login: _push.Login,
    source: str,
    destination: Path,
    adapter: bool,
    revision: str | None,
) -> None:
    """Resolve a catalog source and download its installed bytes or clone its commit."""
    response = client.get(
        f"{login.url}/harnesses/{source}/tree",
        params={"view": "original", **({"revision": revision} if revision else {})},
        headers=login.headers,
    )
    if not response.is_success:
        raise ValueError(_push._detail(response))
    tree = response.json()
    if tree["kind"] == "harbor":
        download_archive(
            client,
            login,
            f"{login.url}/harnesses/{source}/archive",
            destination,
            {"view": "original", "revision": tree["revision"]},
        )
        typer.echo(f"Downloaded {source} at {tree['revision']} to {destination}")
        return
    if not is_exact_commit(tree.get("revision")):
        raise ValueError("Source response must contain an exact lowercase commit")
    url = tree["repository"]
    repository_name(url)
    subprocess.run(["git", "clone", "--", url, str(destination)], check=True)
    subprocess.run(
        ["git", "-C", str(destination), "fetch", "origin", tree["revision"]],
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(destination), "checkout", "--detach", tree["revision"]],
        check=True,
    )
    if adapter:
        pull_adapter(client, login, source, destination)
    typer.echo(f"Cloned {source} at {tree['revision']}; native source is unchanged")


@app.command("pull")
def pull(
    source: str,
    destination: Path,
    adapter: bool = typer.Option(False, "--adapter/--no-adapter"),
    revision: str | None = typer.Option(None, help="Exact upstream commit to clone."),
) -> None:
    """Clone a catalog upstream or download an owned immutable version."""
    if destination.exists():
        raise typer.BadParameter("Destination already exists; choose an empty location")
    try:
        login = _push.load_login()
        with _push.client() as client:
            try:
                UUID(source)
            except ValueError:
                pull_catalog(client, login, source, destination, adapter, revision)
            else:
                download_archive(
                    client,
                    login,
                    f"{login.url}/harnesses/versions/{source}/archive",
                    destination,
                )
                typer.echo(f"Downloaded version {source} to {destination}")
    except (ValueError, OSError, httpx.HTTPError, subprocess.CalledProcessError) as exc:
        raise typer.BadParameter(str(exc)) from exc
