"""Local checks for sandbox configurations."""

from pathlib import Path
from typing import Annotated

import typer

from ge_cli_core.repo_manifest import (
    DEFAULT_MANIFEST_PATH,
    MAX_MANIFEST_BYTES,
    manifest_candidates,
)
from ge_cli_core.sandbox_manifest import SandboxInvalid, SandboxSection, read_sandbox

app = typer.Typer(help="Check sandbox configurations.", no_args_is_help=True)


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
