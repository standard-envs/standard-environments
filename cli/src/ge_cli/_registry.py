"""`se registry`: refresh and inspect retained platform registries, offered where
`ge_cloud_run_identity` is installed."""

from __future__ import annotations

import asyncio
from pathlib import Path

import typer

#: Its help is its row in `ge_cli.main._EXTRA_GROUPS`.
app = typer.Typer(no_args_is_help=True)


@app.command("refresh-harnesses")
def registry_refresh_harnesses(
    output: Path | None = typer.Option(
        None,
        "--output",
        help="Snapshot path; defaults to GE_DATA_DIR/registry/harnesses.json.",
    ),
    force: bool = typer.Option(False, "--force", help="Refresh even when current."),
) -> None:
    """Materialize the complete harness roster from the pinned Harbor factory."""
    from ge_core.config import Settings
    from ge_core.harbor.harness_registry import refresh_harness_registry

    settings = Settings()
    destination = output or settings.data_dir / "registry" / "harnesses.json"
    try:
        result = refresh_harness_registry(
            destination,
            seed_proof_path=settings.registry.smoke_proof_seed,
            force=force,
        )
    except Exception as exc:
        typer.secho(
            f"error: harness refresh failed: {exc}", fg=typer.colors.RED, err=True
        )
        raise typer.Exit(code=1) from exc
    count = len(result.snapshot["harnesses"])
    if result.status == "stale":
        typer.secho(
            f"stale {count} Harbor harnesses retained -> {destination}",
            fg=typer.colors.YELLOW,
            err=True,
        )
        typer.secho(f"error: {result.error}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1)
    typer.secho(
        f"{result.status} {count} Harbor harnesses -> {destination}",
        fg=typer.colors.GREEN,
    )


@app.command("smoke-gateway")
def registry_smoke_gateway(
    task: Path = typer.Option(..., "--task", help="Trusted smoke task directory."),
    harness: str = typer.Option("goose", "--harness", help="Harness to prove."),
    model: str = typer.Option(..., "--model", help="Exact platform gateway model."),
    timeout_seconds: float = typer.Option(
        1200.0, "--timeout-seconds", min=1, help="Whole Harbor smoke timeout."
    ),
    judge: str | None = typer.Option(
        None, "--judge", help="Self-hosted alias the task's verifier judges with."
    ),
    record_dir: Path | None = typer.Option(
        None, "--record-dir", help="Benchmark jobs folder to keep the Harbor job in."
    ),
    record_tag: str | None = typer.Option(
        None, "--record-tag", help="Folder tag under --record-dir (<day>__<tag>)."
    ),
) -> None:
    """Run one sanitized gateway canary and retain its exact proof."""
    from ge_cli._gateway_smoke import run_gateway_smoke
    from ge_core.config import Settings

    settings = Settings()
    registry_dir = settings.data_dir / "registry"
    proof_path = registry_dir / "gateway-smokes.json"
    registry_path = registry_dir / "harnesses.json"
    try:
        proof = asyncio.run(
            run_gateway_smoke(
                settings=settings,
                task=task,
                harness=harness,
                gateway_model=model,
                proof_path=proof_path,
                registry_path=registry_path,
                timeout_seconds=timeout_seconds,
                judge=judge,
                record_dir=record_dir,
                record_tag=record_tag,
            )
        )
    except Exception as exc:
        typer.secho(
            f"error: gateway smoke failed: {exc}", fg=typer.colors.RED, err=True
        )
        raise typer.Exit(code=1) from exc
    typer.secho(
        f"proven {proof.harness} -> {proof.gateway_model} ({proof.trial_id})",
        fg=typer.colors.GREEN,
    )
    typer.echo(f"retained -> {proof_path}")
    if record_dir is not None:
        typer.echo(f"recorded under -> {record_dir}")
