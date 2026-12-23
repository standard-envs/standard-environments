"""Preview and submit team experiments with saved credential references."""

from __future__ import annotations

import hashlib
import json
import tomllib
from pathlib import Path
from typing import Any
from uuid import UUID

import typer
from pydantic import ValidationError

from ge_cli import _push, _task_io
from ge_cli_core.team import Experiment, LineupPlan, workflow


def _experiment(path: Path) -> tuple[Experiment, dict[str, str]]:
    """Read the experiment and validate profile credentials without reading secrets."""
    data = tomllib.loads(path.read_text())
    credentials = data.pop("profile_credentials", {})
    if not isinstance(credentials, dict):
        raise ValueError("profile_credentials must be a table of credential UUIDs")
    try:
        keys = {name: str(UUID(value)) for name, value in credentials.items()}
        return Experiment.model_validate(data), keys
    except (ValueError, TypeError, AttributeError, ValidationError) as exc:
        raise ValueError("invalid experiment or credential UUID") from exc


def _print_preview(plan: dict) -> None:
    """Show the server's counts and available compute and pricing details."""
    typer.echo(f"Lineups: {plan['lineups']}  Trials: {plan['trials']}")
    compute = plan.get("compute")
    typer.echo(
        f"Compute: {json.dumps(compute, sort_keys=True) if compute else 'unavailable'}"
    )
    pricing = plan.get("pricing")
    typer.echo(
        f"Pricing: {json.dumps(pricing, sort_keys=True) if pricing else 'unavailable'}"
    )


def run(
    task: str,
    experiment: Path,
    benchmark: str | None,
    dataset: str | None,
    version: int | None,
    sandbox: str,
    disk_gb: int | None,
    provisioning_model: str | None,
    dry_run: bool,
    task_dir: Path | None,
    idempotency_key: str | None,
) -> None:
    """Preview a lineup or submit one immutable version to a run group."""
    if bool(benchmark) == bool(dataset):
        raise ValueError("choose exactly one of --benchmark or --dataset")
    source_id = str(UUID(benchmark or dataset or ""))
    plan, credentials = _experiment(experiment)
    if dry_run and credentials and plan.seats:
        raise ValueError("profile_credentials cannot be combined with seat selections")
    grid = bool(plan.profiles or plan.uniform or plan.mixed or plan.axes)
    if dry_run and not grid and next(plan.explicit(), None) is None:
        raise ValueError("the experiment must select at least one lineup")
    if dry_run and grid:
        if task_dir is None:
            raise ValueError("--task-dir is required for a local grid preview")
        local_plan = LineupPlan(workflow((task_dir / "task.toml").read_bytes()), plan)
        typer.echo(
            f"Local task preview: {local_plan.count} lineups, "
            f"{local_plan.count * plan.rounds} trials"
        )
        typer.echo("Compute and pricing: unavailable for local grid previews")
        return

    login = _push.load_login()
    with _push.client() as client:
        task_id = _task_io._resolve_task_id(login, client, task, version=version)
        if dry_run:
            choices = plan.model_dump(
                mode="json", include={"seats"}, exclude_defaults=True, exclude_none=True
            )
            if credentials:
                choices["seats"] = {
                    name: {"credential_id": key} for name, key in credentials.items()
                }
            body = {
                "tasks": {task_id: choices},
                "rounds": plan.rounds,
                "concurrency": plan.concurrency,
            }
            if plan.judge:
                body["judge"] = plan.judge.model_dump(mode="json", exclude_none=True)
            response = client.post(
                f"{login.url}/tasks/team-plans", headers=login.headers, json=body
            )
            if response.status_code != 200:
                raise ValueError(f"team preview refused: {_push._detail(response)}")
            result = response.json()["tasks"][task_id]
            if result is None:
                raise ValueError("the selected task does not declare a team")
            _print_preview(result)
            return

        lineup = plan.model_dump(
            mode="json",
            exclude={"rounds", "concurrency", "judge"},
            exclude_defaults=True,
            exclude_none=True,
        )
        sandbox_body: dict[str, Any] = {"provider": sandbox}
        if disk_gb is not None:
            sandbox_body["disk_gb"] = disk_gb
        if provisioning_model is not None:
            sandbox_body["provisioning_model"] = provisioning_model.upper()
        run_body: dict[str, Any] = {
            "team_lineup": lineup,
            "profile_credentials": credentials,
            "n_attempts": plan.rounds,
            "max_concurrency": plan.concurrency,
            "sandbox": sandbox_body,
        }
        if plan.judge:
            run_body["env"] = plan.judge.env
            if plan.judge.credential_id:
                run_body["judge_credential_id"] = str(plan.judge.credential_id)
        body = {
            "custom_benchmark_id" if benchmark else "dataset_id": source_id,
            "selection": {"mode": "subset", "task_ids": [task_id]},
            "run": run_body,
        }
        digest = hashlib.sha256(
            json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        body["idempotency_key"] = idempotency_key or f"team-run:{digest}"
        response = client.post(
            f"{login.url}/run-groups", headers=login.headers, json=body
        )
        if response.status_code not in (200, 202):
            raise ValueError(f"team launch refused: {_push._detail(response)}")
        group = response.json()
        group_id = group["group_id"]
        source_path = (
            f"/benchmarks/custom/{source_id}"
            if benchmark
            else f"/benchmarks/{source_id}"
        )
        typer.echo(
            f"Run group: {group_id}  Targets: {len(group['targets'])}  "
            f"Slots: {group['attempts']['total_count']}"
        )
        typer.echo(login.page_link(f"{source_path}?view=runs&group={group_id}"))
