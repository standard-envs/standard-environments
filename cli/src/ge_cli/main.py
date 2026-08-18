"""`ge` -- the general-environments CLI.

A thin wrapper over `harbor` (SPEC 4). It adds four things and delegates the
rest: the ge profile, the validity gate, our grading entry point, and platform
I/O. Anyone comfortable with `harbor` can use it directly for most of the loop;
`ge` exists so that the parts which are *ours* have one obvious front door.
"""

from __future__ import annotations

import json
import shutil
import tempfile
from pathlib import Path

import typer

from ge_cli import _harbor, _profile
from ge_cli._profile import Finding

app = typer.Typer(
    name="ge",
    help=(
        "The general-environments CLI -- a thin wrapper over `harbor`.\n\n"
        "Adds the ge task profile, the submission validity gate, and grading "
        "via rewardkit + ge-criteria. Everything else shells out to harbor, so "
        "a ge task stays runnable by stock `harbor run`."
    ),
    no_args_is_help=True,
    add_completion=False,
)

task_app = typer.Typer(
    help="Create, validate, and inspect task bundles.", no_args_is_help=True
)
app.add_typer(task_app, name="task")

criteria_app = typer.Typer(
    help="Inspect the criteria available to a rubric.", no_args_is_help=True
)
app.add_typer(criteria_app, name="criteria")


def _report(title: str, findings: list[Finding]) -> bool:
    """Print a findings block and return whether all of them passed."""
    typer.echo(f"\n{title}")
    for finding in findings:
        color = typer.colors.GREEN if finding.ok else typer.colors.RED
        typer.secho(f"  {finding.marker}  ", fg=color, nl=False)
        typer.echo(f"{finding.name}: {finding.detail}")
    return all(f.ok for f in findings)


# --- ge task init ------------------------------------------------------------


@task_app.command("init")
def task_init(
    name: str = typer.Argument(..., help="Task name, as `org/name` or just `name`."),
    org: str | None = typer.Option(
        None,
        "--org",
        help=(
            "Organization. Required unless `name` is already `org/name` -- "
            "harbor prompts for it otherwise, which breaks scripted use."
        ),
    ),
    tasks_dir: Path = typer.Option(
        Path("."), "--tasks-dir", "-p", help="Directory to create the task in."
    ),
    description: str | None = typer.Option(
        None, "--description", help="One-line task description."
    ),
    verifier_image: str = typer.Option(
        _profile.DEFAULT_VERIFIER_IMAGE,
        "--verifier-image",
        help="Platform verifier image to pin the task's grading to.",
    ),
    shared_verifier: bool = typer.Option(
        False,
        "--shared-verifier",
        help=(
            "Grade in the agent's own container instead of a separate one. "
            "Only for tasks that must read live state rather than artifacts."
        ),
    ),
    no_network: bool = typer.Option(
        False,
        "--no-network",
        help=(
            "Pin the verifier to network_mode = 'no-network'. Requires a Linux "
            "daemon with nftables support -- Docker Desktop for macOS rejects "
            "it. Turn it on in CI; leave it off for local development."
        ),
    ),
) -> None:
    """Scaffold a task: `harbor task init` plus the ge profile.

    The harbor half is not reimplemented -- this shells out for the scaffold
    and then layers our additions on top, so a harbor upgrade that changes the
    template is picked up for free.
    """
    args = [
        "task",
        "init",
        name,
        "--tasks-dir",
        str(tasks_dir),
        "--include-canary-strings",
    ]
    if org:
        args += ["--org", org]
    elif "/" not in name:
        typer.secho(
            "error: pass --org, or name the task `org/name`. Without one, "
            "`harbor task init` prompts and the command cannot be scripted.",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(code=2)
    if description:
        args += ["--description", description]

    result = _harbor.harbor(*args)
    if result.returncode != 0:
        raise typer.Exit(code=result.returncode)

    task_dir = tasks_dir / name.split("/")[-1]
    if not task_dir.is_dir():
        typer.secho(
            f"warning: harbor did not create {task_dir}; skipping ge profile. "
            "Apply it by hand or re-run with the right --tasks-dir.",
            fg=typer.colors.YELLOW,
            err=True,
        )
        raise typer.Exit(code=1)

    added = _profile.apply_profile(task_dir, no_network=no_network)
    _profile.write_test_sh(task_dir)
    _profile.write_example_criteria(task_dir)
    if not shared_verifier:
        _profile.write_verifier_dockerfile(task_dir, verifier_image=verifier_image)

    # harbor's template seeds a pytest stub that rewardkit does not use, and
    # leaving it behind makes the tests/ directory read as two grading systems.
    stub = task_dir / "tests" / "test_outputs.py"
    if stub.is_file() and "def test_outputs" in stub.read_text(encoding="utf-8"):
        stub.unlink()

    typer.secho(f"\nInitialised {task_dir}", fg=typer.colors.GREEN)
    typer.echo("  ge profile: " + ("added" if added else "already present, left alone"))
    if shared_verifier:
        typer.echo("  Verifier:   shared (grades in the agent's container)")
    else:
        network = "no-network" if no_network else "network unrestricted"
        typer.echo(f"  Verifier:   separate, FROM {verifier_image} ({network})")

    typer.echo("\nNext:")
    typer.echo("  1. Write instruction.md and solution/solve.sh")
    typer.echo("  2. Write your criteria in tests/criteria.py")
    if not shared_verifier:
        typer.secho(
            "  3. Declare every file the criteria grade in task.toml:\n"
            '       artifacts = [{ source = "/app/your-output.csv" }]\n'
            "     A separate verifier sees only copied artifacts -- without this\n"
            "     the workspace is empty and everything scores 0.0.",
            fg=typer.colors.YELLOW,
        )
    typer.echo(f"\nThen: ge task validate {task_dir}")


# --- ge task validate --------------------------------------------------------


@task_app.command("validate")
def task_validate(
    task_dir: Path = typer.Argument(Path("."), help="Task directory to validate."),
    skip_run: bool = typer.Option(
        False,
        "--skip-run",
        help="Skip the nop and oracle runs (structure checks only).",
    ),
    skip_quality: bool = typer.Option(
        False, "--skip-quality", help="Skip the LLM quality check (it costs tokens)."
    ),
    quality_model: str = typer.Option(
        "claude-sonnet-4-6", "--quality-model", help="Model for the quality check."
    ),
) -> None:
    """Run the SPEC 3.4 validity gate.

    Five checks, all machine-enforced:

    1. `nop` agent scores 0.0 -- a task passable by doing nothing grades nothing.
    2. `solution/solve.sh` scores 1.0 -- the rubric is satisfiable.
    3. Canary GUID present in instruction.md.
    4. Schema-valid task.toml and ge profile files.
    5. LLM quality check, delegated to `harbor check`.

    Exits non-zero if any check fails, so CI can gate submission on it.
    """
    task_dir = task_dir.resolve()
    if not task_dir.is_dir():
        typer.secho(
            f"error: {task_dir} is not a directory", fg=typer.colors.RED, err=True
        )
        raise typer.Exit(code=2)

    typer.echo(f"Validating {task_dir}")
    passed = True

    passed &= _report("Structure", _profile.check_structure(task_dir))
    passed &= _report("Profile", _profile.check_profile(task_dir))
    passed &= _report("Canary", [_profile.check_canary(task_dir)])

    if skip_run:
        typer.secho(
            "\nSkipped: nop and oracle runs (--skip-run)", fg=typer.colors.YELLOW
        )
    else:
        passed &= _report("Reward bounds", _gate_runs(task_dir))

    if skip_quality:
        typer.secho(
            "\nSkipped: LLM quality check (--skip-quality)", fg=typer.colors.YELLOW
        )
    else:
        passed &= _report("Quality", [_gate_quality(task_dir, quality_model)])

    if passed:
        typer.secho(
            "\nAll checks passed -- task is submittable.", fg=typer.colors.GREEN
        )
    else:
        typer.secho("\nValidity gate FAILED.", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1)


def _gate_runs(task_dir: Path) -> list[Finding]:
    """Check the two reward bounds: nop scores 0.0 and oracle scores 1.0.

    These are the checks that actually establish a task is well-formed. A task
    where nop scores above zero is rewarding something other than the work, and
    one where oracle scores below one has a rubric nobody can satisfy.
    """
    findings = []
    for agent, want, meaning in (
        ("nop", 0.0, "a task doing nothing must not pass"),
        ("oracle", 1.0, "the reference solution must pass"),
    ):
        try:
            score = _score_with_agent(task_dir, agent)
        except Exception as exc:  # noqa: BLE001 -- report any failure as a finding
            findings.append(
                Finding(f"{agent} scores {want}", False, f"run failed: {exc}")
            )
            continue
        findings.append(
            Finding(
                f"{agent} scores {want}",
                score == want,
                f"scored {score} ({meaning})",
            )
        )
    return findings


def _score_with_agent(task_dir: Path, agent: str) -> float:
    """Run one trial with *agent* in a throwaway jobs dir and return its reward."""
    with tempfile.TemporaryDirectory(prefix=f"ge-gate-{agent}-") as tmp:
        jobs_dir = Path(tmp)
        result = _harbor.harbor(
            "run",
            "--path",
            str(task_dir),
            "--agent",
            agent,
            "--jobs-dir",
            str(jobs_dir),
            "--n-attempts",
            "1",
            capture=True,
        )
        try:
            rewards = _harbor.read_reward(jobs_dir)
        except FileNotFoundError as exc:
            tail = (result.stderr or result.stdout or "").strip().splitlines()[-5:]
            raise RuntimeError(f"{exc}; harbor output: {' / '.join(tail)}") from exc
        return _harbor.main_score(rewards)


def _gate_quality(task_dir: Path, model: str) -> Finding:
    """Delegate the LLM quality check to `harbor check`.

    SPEC 3.4 called for porting terminal_bench_qc's 11 checks. Harbor already
    ships that as `harbor check`, with a default rubric and a pluggable one, so
    the port is a delegation.
    """
    result = _harbor.harbor("check", str(task_dir), "--model", model, capture=True)
    if result.returncode == 0:
        return Finding("harbor check", True, "quality rubric passed")
    tail = (result.stdout or result.stderr or "").strip().splitlines()[-3:]
    return Finding("harbor check", False, " / ".join(tail) or "quality rubric failed")


# --- ge run ------------------------------------------------------------------


@app.command(
    "run",
    context_settings={"allow_extra_args": True, "ignore_unknown_options": True},
)
def run(
    ctx: typer.Context,
    task: Path = typer.Option(..., "--task", "-t", help="Task directory to run."),
    agent: str = typer.Option("claude-code", "--agent", "-a", help="Agent to run."),
    model: str | None = typer.Option(
        None, "--model", "-m", help="Model for the agent."
    ),
    attempts: int = typer.Option(1, "--attempts", "-k", help="Attempts per trial."),
    jobs_dir: Path = typer.Option(
        Path("runs"), "--jobs-dir", "-o", help="Where to write run output."
    ),
) -> None:
    """Run a task: `harbor run` plus our `runs/` sidecar output.

    Any unrecognised flags are forwarded to `harbor run` untouched, so the full
    harbor surface stays reachable without `ge` having to mirror it.
    """
    args = [
        "run",
        "--path",
        str(task),
        "--agent",
        agent,
        "--jobs-dir",
        str(jobs_dir),
        "--n-attempts",
        str(attempts),
    ]
    if model:
        args += ["--model", model]
    args += ctx.args  # passthrough

    result = _harbor.harbor(*args)
    if result.returncode != 0:
        raise typer.Exit(code=result.returncode)

    try:
        rewards = _harbor.read_reward(jobs_dir)
    except FileNotFoundError:
        typer.secho(
            "warning: run finished but no reward.json was produced.",
            fg=typer.colors.YELLOW,
            err=True,
        )
        return

    summary = {
        "task": str(task),
        "agent": agent,
        "model": model,
        "rewards": rewards,
    }
    sidecar = jobs_dir / "ge-summary.json"
    sidecar.write_text(json.dumps(summary, indent=2), encoding="utf-8")

    typer.echo("")
    for name, value in sorted(rewards.items()):
        typer.echo(f"  {value:>6.4f}  {name}")
    typer.secho(f"\nWrote {sidecar}", fg=typer.colors.GREEN)


# --- ge grade ----------------------------------------------------------------


@app.command("grade")
def grade(
    tests: Path = typer.Argument(
        Path("tests"), help="Directory of criteria files (.py and .toml)."
    ),
    workspace: Path = typer.Option(
        Path("/app"), "--workspace", "-w", help="Workspace the criteria grade against."
    ),
    output: Path | None = typer.Option(
        None, "--output", "-o", help="Where to write reward.json."
    ),
) -> None:
    """Grade a workspace with rewardkit.

    This is also what a generated `tests/test.sh` calls in-container. Inside the
    platform verifier image it runs the preinstalled `rewardkit` with no network
    access; outside it, it falls back to `uvx`.
    """
    if not tests.is_dir():
        typer.secho(f"error: {tests} is not a directory", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2)

    args = [str(tests), "--workspace", str(workspace)]
    if output:
        output.parent.mkdir(parents=True, exist_ok=True)
        args += ["--output", str(output)]

    raise typer.Exit(code=_harbor.rewardkit(*args))


# --- ge criteria list --------------------------------------------------------


@criteria_app.command("list")
def criteria_list(
    as_json: bool = typer.Option(False, "--json", help="Emit JSON instead of a table."),
) -> None:
    """List every criterion a rubric can call, built-in and ge-criteria.

    Worth running before writing a custom criterion: rewardkit ships 23, and
    the most common authoring mistake is rebuilding one of them.
    """
    try:
        import rewardkit.criteria  # noqa: F401
        from rewardkit.session import _builtin_names, _factory_registry
    except ImportError:
        typer.secho(
            "error: rewardkit is not importable here. Run this inside the "
            "ge-verifier image, or `uv add harbor-rewardkit`.",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(code=1) from None

    groups: dict[str, list[str]] = {"rewardkit (built-in)": sorted(_builtin_names)}
    try:
        import ge_criteria

        for module, names in ge_criteria.CRITERIA.items():
            groups[f"ge-criteria.{module}"] = sorted(names)
    except ImportError:
        typer.secho(
            "note: ge-criteria is not installed; showing built-ins only.",
            fg=typer.colors.YELLOW,
            err=True,
        )

    if as_json:
        typer.echo(json.dumps(groups, indent=2))
        return

    total = 0
    for group, group_names in groups.items():
        typer.secho(f"\n{group} ({len(group_names)})", bold=True)
        for name in group_names:
            registered = "" if name in _factory_registry else "  [NOT REGISTERED]"
            typer.echo(f"  rk.{name}{registered}")
        total += len(group_names)
    typer.echo(f"\n{total} criteria available.")


# --- ge doctor ---------------------------------------------------------------


@app.command("doctor")
def doctor() -> None:
    """Report which external tools `ge` can find, and their versions."""
    rows = []
    for tool, args in (
        ("harbor", ["--version"]),
        ("rewardkit", ["--help"]),
        ("docker", ["--version"]),
    ):
        path = shutil.which(tool)
        if path is None:
            rows.append(Finding(tool, False, "not on PATH"))
            continue
        detail = path
        if tool != "rewardkit":
            import subprocess

            out = subprocess.run([path, *args], capture_output=True, text=True)
            detail = (
                (out.stdout or out.stderr).strip().splitlines()[0]
                if out.stdout or out.stderr
                else path
            )
        rows.append(Finding(tool, True, detail))

    if not _report("Tools", rows):
        raise typer.Exit(code=1)


if __name__ == "__main__":
    app()
