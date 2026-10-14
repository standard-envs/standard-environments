"""Local source checkout, packaging and upload commands for the harness library."""

from __future__ import annotations

import json
import os
import subprocess
import tomllib
from pathlib import Path
from typing import Annotated
from uuid import UUID

import httpx
import pathspec
import typer

from ge_cli import _push
from ge_core.harness_package import (
    MAX_FILES,
    MAX_UNPACKED,
    HarnessManifest,
    SourceFiles,
    manifest,
    pack,
    safe_path,
    scan_source,
    unpack,
)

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


def local_files(root: Path) -> dict[str, bytes]:
    """Collect publishable files without symlinks or local environment files."""
    root = root.resolve()
    files = SourceFiles()
    total = 0
    ignored = {".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache"}
    for directory, directories, filenames in os.walk(root, followlinks=False):
        current = Path(directory)
        directories[:] = [
            name
            for name in directories
            if name not in ignored and not (current / name).is_symlink()
        ]
        for name in filenames:
            file = current / name
            relative = safe_path(file.relative_to(root).as_posix())
            if file.is_symlink() or any(
                part.startswith(".env") for part in file.relative_to(root).parts
            ):
                continue
            excluded = False
            for parent in [root, *reversed(file.parent.parents), file.parent]:
                if not parent.is_relative_to(root):
                    continue
                ignore = parent / ".gitignore"
                if ignore.is_file():
                    spec = pathspec.GitIgnoreSpec.from_lines(
                        ignore.read_text().splitlines()
                    )
                    match = spec.check_file(file.relative_to(parent).as_posix())
                    if match.include is not None:
                        excluded = match.include
            if excluded:
                continue
            total += file.stat().st_size
            if total > MAX_UNPACKED or len(files) >= MAX_FILES:
                raise ValueError(
                    "Harness tree exceeds expanded size or file count limit"
                )
            files[relative] = file.read_bytes()
            if file.stat().st_mode & 0o111:
                files.executables.add(relative)
    return files


@app.command("init")
def initialize(
    folder: Annotated[Path, typer.Argument()] = Path("."),
    name: str = typer.Option("my-harness"),
    adapter: bool = typer.Option(True, "--adapter/--no-adapter"),
) -> None:
    """Add harness metadata and an optional starter without changing native code."""
    HarnessManifest(name=name)
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / "ge.toml"
    existing = target.read_text() if target.exists() else "schema = 1\n"
    if "harness" in tomllib.loads(existing):
        raise typer.BadParameter("ge.toml already declares [harness]; edit it directly")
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
            except ValueError as not_version:
                response = client.get(
                    f"{login.url}/harnesses/{source}/tree",
                    params={
                        "view": "original",
                        **({"revision": revision} if revision else {}),
                    },
                    headers=login.headers,
                )
                if not response.is_success:
                    raise ValueError(_push._detail(response)) from not_version
                tree = response.json()
                from urllib.parse import urlparse

                from ge_core.harness_package import safe_path

                url = tree["repository"]
                if url == "Installed Harbor source":
                    response = client.get(
                        f"{login.url}/harnesses/{source}/archive",
                        params={"view": "original", "revision": tree["revision"]},
                        headers=login.headers,
                    )
                    if not response.is_success:
                        raise ValueError(_push._detail(response)) from not_version
                    write_archive(destination, response.content)
                    typer.echo(
                        f"Downloaded {source} at {tree['revision']} to {destination}"
                    )
                    return
                if urlparse(url).netloc != "github.com" or not url.startswith(
                    "https://github.com/"
                ):
                    raise ValueError(
                        "Only GitHub source cloning is supported"
                    ) from not_version
                subprocess.run(
                    ["git", "clone", "--", url, str(destination)], check=True
                )
                subprocess.run(
                    [
                        "git",
                        "-C",
                        str(destination),
                        "checkout",
                        "--detach",
                        tree["revision"],
                    ],
                    check=True,
                )
                if adapter:
                    response = client.get(
                        f"{login.url}/harnesses/{source}/tree",
                        params={"view": "adapter"},
                        headers=login.headers,
                    )
                    if not response.is_success:
                        raise ValueError(
                            "Source cloned; no adapter available. "
                            "Use ge harness init for a starter"
                        ) from not_version
                    integration = response.json()
                    for path in integration["entrypoints"] or integration["paths"]:
                        file_response = client.get(
                            f"{login.url}/harnesses/{source}/file",
                            params={
                                "view": "adapter",
                                "revision": integration["revision"],
                                "path": path,
                            },
                            headers=login.headers,
                        )
                        file_response.raise_for_status()
                        target = destination / ".ge-adapter" / safe_path(path)
                        target.parent.mkdir(parents=True, exist_ok=True)
                        target.write_bytes(file_response.content)
                typer.echo(
                    f"Cloned {source} at {tree['revision']}; native source is unchanged"
                )
                return
            response = client.get(
                f"{login.url}/harnesses/versions/{source}/archive",
                headers=login.headers,
            )
            if not response.is_success:
                raise ValueError(_push._detail(response))
            write_archive(destination, response.content)
        typer.echo(f"Downloaded version {source} to {destination}")
    except (ValueError, OSError, httpx.HTTPError, subprocess.CalledProcessError) as exc:
        raise typer.BadParameter(str(exc)) from exc
