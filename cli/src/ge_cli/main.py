"""Wrap Harbor with task profiles, validation, grading and platform I/O."""

from __future__ import annotations

import json
import pathlib
import shlex
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from datetime import UTC
from importlib import import_module
from importlib.util import find_spec
from pathlib import Path
from typing import Any

import httpx
import typer

from ge_cli import (
    COMMAND,
    _gate,
    _github,
    _harbor,
    _profile,
    _push,
    _sandbox_files,
    _sandbox_mcp,
    _sandbox_push,
    _sandbox_schedule,
    _sandbox_template,
)
from ge_cli._eval import app as eval_app
from ge_cli._gate import LocalGate, RungResult
from ge_cli._harness import app as harness_app
from ge_cli._mcp import app as mcp_app
from ge_cli._profile import Finding
from ge_cli._sandbox import app as sandbox_app
from ge_cli._workflow import app as workflow_app
from ge_cli_core.harbor.pin import (
    HARBOR_PINNED_VERSION,
    PinNotDeclared,
    PinUnreadable,
    harbor_pin,
    installed_harbor_commit,
    pinned_harbor_version,
)
from ge_cli_core.harbor.scaffold import build_task_scaffold, write_task_scaffold
from ge_cli_core.models.job_env import (
    JOB_ENV_SELECTOR_VALUES,
    ROUTED_JUDGE_PREFIXES,
    effort_selector,
)

#: The judges and effort-taking judges the selector registry accepts, for help text.
_JUDGES = sorted(JOB_ENV_SELECTOR_VALUES["REWARDKIT_JUDGE"])
_JUDGE_HELP = (
    "RewardKit judge for the oracle rung: "
    + ", ".join([*_JUDGES, *(f"{p}/..." for p in ROUTED_JUDGE_PREFIXES)])
    + " (a routed judge's tail is its provider's reviewed route shape)."
)
_EFFORT_HELP = (
    "Reasoning effort for a judge that takes one ("
    + ", ".join(j for j in _JUDGES if effort_selector(j))
    + "); required for an effort-tiered model."
)

app = typer.Typer(
    name=COMMAND,
    help=(
        "The Standard Environments CLI -- a thin wrapper over `harbor`.\n\n"
        "Adds the `\\[ge]` task profile, the submission validity gate, and grading "
        "via resilient ge-rewardkit. Execution shells out to harbor, so "
        "a task stays runnable by stock `harbor run` unless it relies on a change "
        "the platform has made to Harbor."
    ),
    no_args_is_help=True,
    add_completion=False,
)

task_app = typer.Typer(
    help="Create, validate, and inspect task bundles.", no_args_is_help=True
)
app.add_typer(task_app, name="task")
app.add_typer(_github.app, name="github")
app.add_typer(harness_app, name="harness")
app.add_typer(mcp_app, name="mcp")
app.add_typer(sandbox_app, name="sandbox")
sandbox_app.add_typer(_sandbox_template.app, name="template")
sandbox_app.add_typer(_sandbox_mcp.mcp_app, name="mcp")
sandbox_app.add_typer(_sandbox_schedule.app, name="schedule")
sandbox_app.command("files")(_sandbox_files.files)
sandbox_app.command("push")(_sandbox_push.push)

skills_app = typer.Typer(
    help="Upload edited skills a run injects in place of a task image's own.",
    no_args_is_help=True,
)
app.add_typer(skills_app, name="skills")

traces_app = typer.Typer(
    help="Upload and list your trace groups.", no_args_is_help=True
)
app.add_typer(traces_app, name="traces")

trace_app = typer.Typer(
    help="Live-trace your SE gateway calls and manage recording.",
    no_args_is_help=True,
)
app.add_typer(trace_app, name="trace")
app.add_typer(workflow_app, name="workflow")
app.add_typer(eval_app, name="eval")

criteria_app = typer.Typer(
    help="Inspect the criteria available to a rubric.", no_args_is_help=True
)
app.add_typer(criteria_app, name="criteria")

models_app = typer.Typer(
    help="Refresh the models your CLI sign-ins can run.", no_args_is_help=True
)
app.add_typer(models_app, name="models")

#: Groups needing packages `ge-cli-core` alone lacks: (name, module, attribute, required
#: package, help). Each is offered where `find_spec` finds its package, unimported.
_EXTRA_GROUPS: tuple[tuple[str, str, str, str, str], ...] = (
    (
        "registry",
        "ge_cli._registry",
        "app",
        "ge_cloud_run_identity",
        "Refresh and inspect retained platform registries.",
    ),
    (
        "okf",
        "ge_okf.cli",
        "app",
        "ge_okf",
        "Open Knowledge Format (OKF v0.2) and Graphify tooling.",
    ),
)
for _name, _module, _attribute, _required, _help in _EXTRA_GROUPS:
    if find_spec(_required) is not None:
        app.add_typer(
            getattr(import_module(_module), _attribute), name=_name, help=_help
        )


def _report(title: str, findings: list[Finding]) -> bool:
    """Print a findings block and return whether all of them passed."""
    typer.echo(f"\n{title}")
    for finding in findings:
        color = typer.colors.GREEN if finding.ok else typer.colors.RED
        typer.secho(f"  {finding.marker}  ", fg=color, nl=False)
        typer.echo(f"{finding.name}: {finding.detail}")
    return all(f.ok for f in findings)


# --- se task init ------------------------------------------------------------


@task_app.command("team-plan")
def team_plan(
    task: Path = typer.Argument(..., exists=True, file_okay=False),
    experiment: Path | None = typer.Option(
        None, "--experiment", exists=True, dir_okay=False
    ),
    summary: bool = False,
) -> None:
    """Preview team lineups. Use --summary to count trials without expanding them."""
    from ge_cli_core.team import preview

    try:
        for part in preview(
            (task / "task.toml").read_bytes(),
            experiment.read_bytes() if experiment else b"",
            summary=summary,
        ):
            typer.echo(part)
    except (OSError, TypeError, ValueError) as exc:
        raise typer.BadParameter(str(exc)) from exc


@task_app.command("team-run")
def team_run(
    task: str = typer.Argument(..., help="Task org/name or immutable version UUID."),
    experiment: Path = typer.Option(..., "--experiment", exists=True, dir_okay=False),
    benchmark: str | None = typer.Option(None, "--benchmark"),
    dataset: str | None = typer.Option(None, "--dataset"),
    version: int | None = typer.Option(None, "--version", min=1),
    sandbox: str = typer.Option("docker", "--sandbox"),
    disk_gb: int | None = typer.Option(None, "--disk-gb"),
    provisioning_model: str | None = typer.Option(
        None, "--provisioning-model", help="STANDARD or SPOT, on gcpbatch."
    ),
    dry_run: bool = typer.Option(False, "--dry-run"),
    task_dir: Path | None = typer.Option(None, "--task-dir", file_okay=False),
    idempotency_key: str | None = typer.Option(None, "--idempotency-key"),
) -> None:
    """Preview or submit a team experiment against a benchmark."""
    from ge_cli._team_run import run

    try:
        run(
            task,
            experiment,
            benchmark,
            dataset,
            version,
            sandbox,
            disk_gb,
            provisioning_model,
            dry_run,
            task_dir,
            idempotency_key,
        )
    except (OSError, TypeError, ValueError, httpx.HTTPError) as exc:
        typer.secho(f"error: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2) from exc


@task_app.command("init")
def task_init(
    name: str = typer.Argument(..., help="Task name, as `org/name` or just `name`."),
    org: str | None = typer.Option(
        None,
        "--org",
        help=(
            "Organization. Required unless `name` is already `org/name` -- "
            "the deterministic scaffold never prompts for missing identity."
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
    """Write a pinned Harbor-native task scaffold."""
    if org:
        qualified = f"{org}/{name}"
    elif "/" not in name:
        typer.secho(
            "error: pass --org, or name the task `org/name`. Without one, "
            "the task identity would be incomplete.",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(code=2)
    else:
        qualified = name
    scaffold_org, _, scaffold_name = qualified.partition("/")
    try:
        scaffold = build_task_scaffold(
            org=scaffold_org,
            name=scaffold_name,
            description=description or "",
            verifier_image=verifier_image,
            shared_verifier=shared_verifier,
            no_network=no_network,
        )
        task_dir = tasks_dir / scaffold.name
        write_task_scaffold(scaffold, task_dir)
    except (FileExistsError, RuntimeError, ValueError) as exc:
        typer.secho(
            f"error: cannot initialise task: {exc}",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(code=2) from exc

    typer.secho(f"\nInitialised {task_dir}", fg=typer.colors.GREEN)
    typer.echo("  ge profile: added")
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
            "  3. Fill in the `artifacts = []` at the TOP of task.toml with\n"
            "     every file the criteria grade:\n"
            '       artifacts = [{ source = "/app/your-output.csv" }]\n'
            "     A separate verifier sees only copied artifacts -- without this\n"
            "     the workspace is empty and everything scores 0.0. It has to be\n"
            "     the top-level key; a copy inside a table is not read.",
            fg=typer.colors.YELLOW,
        )
    typer.echo(f"\nThen: {COMMAND} task validate {task_dir}")


# --- se task validate --------------------------------------------------------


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
    judge: str | None = typer.Option(None, "--judge", help=_JUDGE_HELP),
    judge_model: str | None = typer.Option(
        None, "--judge-model", help="A model reviewed for that judge."
    ),
    judge_effort: str | None = typer.Option(None, "--judge-effort", help=_EFFORT_HELP),
    judge_env_file: Path | None = typer.Option(
        None,
        "--judge-env-file",
        help="Mode-0600 RoleCredentialChannel JSON for verifier credentials.",
    ),
    as_json: bool = typer.Option(
        False,
        "--json",
        help=(
            "Emit only the gate result as JSON, in the shape the API stores. "
            "Suppresses the human-readable report so CI can parse stdout."
        ),
    ),
    start_sheet: bool = typer.Option(
        False,
        "--start-sheet",
        help=(
            "Also say what will start on the site and what is missing: sends "
            "task.toml, Dockerfiles, Compose files, the recipes those build from and "
            "the other files' names to the server, which keeps none. Needs `se auth`."
        ),
    ),
) -> None:
    """Run the validity gate on a task.

    Five checks, all machine-enforced:

    1. `nop` agent scores 0.0 -- a task passable by doing nothing grades nothing.
    2. `solution/solve.sh` scores 1.0 -- the rubric is satisfiable.
    3. Canary GUID present in instruction.md.
    4. Schema-valid task.toml and ge profile files.
    5. LLM quality check, delegated to `harbor check`.

    Checks 1 and 2 run as a **ladder**, the same way the platform runs them:
    nop is free, oracle costs a judge call on any task with a
    rubric, and a task nop already scored is one there is no point paying to
    grade. So oracle runs only behind a clean nop.

    Exits non-zero if any check that ran fails, so CI can gate submission on it.
    A check `--skip-run` or `--skip-quality` opted out of is not a check that
    failed -- but it is also not one that passed, and `--json`'s `outcome`
    reports that honestly (see `LocalGate.satisfied`).
    """
    task_dir = task_dir.resolve()
    if not task_dir.is_dir():
        typer.secho(
            f"error: {task_dir} is not a directory", fg=typer.colors.RED, err=True
        )
        raise typer.Exit(code=2)

    if not as_json:
        typer.echo(f"Validating {task_dir}")

    structure = _profile.check_structure(task_dir)
    profile = _profile.check_profile(task_dir)
    canary = _profile.check_canary(task_dir)

    gate = LocalGate(
        canary_present=canary.ok,
        schema_valid=all(f.ok for f in (*structure, *profile)),
        skipped=frozenset(
            name for name, off in (("runs", skip_run), ("quality", skip_quality)) if off
        ),
    )

    if not as_json:
        _report("Structure", structure)
        _report("Profile", profile)
        _report("Canary", [canary])

    if not skip_run:
        try:
            gate.nop, gate.oracle, gate.checked_at = _gate.run_ladder(
                task_dir,
                judge=judge,
                model=judge_model,
                effort=judge_effort,
                judge_env_file=judge_env_file,
            )
        except ValueError as exc:
            typer.secho(f"error: {exc}", fg=typer.colors.RED, err=True)
            raise typer.Exit(code=2) from exc
    if not skip_quality:
        quality = _gate_quality(task_dir, quality_model)
        gate.quality_check_passed = quality.ok
        gate.quality_check_notes = quality.detail
    else:
        gate.quality_check_notes = "skipped (--skip-quality); not established"

    if as_json:
        typer.echo(json.dumps(gate.document(), indent=2))
    else:
        _render_gate(gate, skip_run=skip_run, skip_quality=skip_quality)

    if start_sheet:
        # Under --json it goes to stderr, so stdout stays one JSON document.
        _validate_start_sheet(task_dir, err=as_json)
    elif not as_json:
        typer.echo(
            f"Start sheet not asked for: `{COMMAND} task validate --start-sheet` says "
            "what will start on the site and what is missing."
        )

    if not gate.satisfied:
        raise typer.Exit(code=1)


# --- se task ls / se task pull -----------------------------------------------


@task_app.command("ls")
def task_ls(
    scope: str = typer.Option(
        "visible",
        "--scope",
        help="Task scope: mine, benchmark, or visible.",
    ),
    query: str | None = typer.Option(
        None, "--query", help="Filter by task title or name."
    ),
    limit: int = typer.Option(50, "--limit", min=1, help="Maximum tasks per page."),
    offset: int = typer.Option(0, "--offset", min=0, help="Page offset."),
    as_json: bool = typer.Option(False, "--json", help="Emit raw JSON response."),
) -> None:
    """List visible, benchmark, or owned tasks from the platform."""
    from ge_cli import _task_io

    try:
        parsed_scope = _task_io.TaskScope(scope)
    except ValueError as exc:
        raise typer.BadParameter(
            "scope must be one of: mine, benchmark, visible", param_hint="--scope"
        ) from exc
    try:
        login = _push.load_login()
        with _push.client() as http:
            page = _task_io.list_tasks(
                login,
                http,
                scope=parsed_scope,
                query=query,
                limit=limit,
                offset=offset,
            )
    except (_push.PushRefused, httpx.HTTPError, ValueError) as exc:
        typer.secho(f"error: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2) from exc

    if as_json:
        typer.echo(json.dumps(page, indent=2))
        return

    items = page["items"]
    total = int(page.get("total", len(items)))
    if not items:
        if total > 0:
            typer.echo(f"No tasks on this page ({total} total).")
        else:
            typer.echo("No tasks found.")
        return
    for item in items:
        typer.echo(
            f"{item['org']}/{item['name']}  v{item['version']}  "
            f"{item['visibility']}/{item['provenance']}  {item['task_id']}"
        )
    shown_end = offset + len(items)
    if shown_end < total:
        query_flag = f" --query {shlex.quote(query)}" if query else ""
        typer.echo(
            f"Showing {offset + 1}-{shown_end} of {total}; "
            f"next: {COMMAND} task ls --scope {parsed_scope.value}"
            f"{query_flag} --limit {limit} --offset {shown_end}"
        )


@task_app.command("pull")
def task_pull(
    ref: str = typer.Argument(..., help="Task `org/name` or exact task UUID."),
    destination: Path | None = typer.Argument(
        None, help="New destination path that does not exist (defaults to task name)."
    ),
    version: int | None = typer.Option(
        None, "--version", min=1, help="Exact version number for `org/name`."
    ),
) -> None:
    """Download a visible immutable task archive to a new directory."""
    from ge_cli import _task_io

    try:
        login = _push.load_login()
        with _push.client() as http:
            pulled = _task_io.pull_task(login, http, ref, destination, version=version)
    except (_push.PushRefused, httpx.HTTPError, ValueError, OSError) as exc:
        typer.secho(f"error: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2) from exc

    typer.echo(
        f"Pulled {pulled.qualified_name} v{pulled.version} "
        f"({pulled.task_id}) to {pulled.destination}"
    )
    if not pulled.owned:
        typer.echo(
            f"{pulled.qualified_name} belongs to another author. "
            f"Run `{COMMAND} task fork {pulled.task_id}` to edit a private copy, "
            f"or fork it on the task page ({login.task_link(pulled.task_id)})."
        )


@task_app.command("fork")
def task_fork(
    ref: str = typer.Argument(..., help="Source task `org/name` or exact task UUID."),
    destination: Path | None = typer.Argument(
        None, help="New destination path (defaults to the fork's assigned name)."
    ),
    version: int | None = typer.Option(
        None, "--version", min=1, help="Exact source version for `org/name`."
    ),
) -> None:
    """Create a private copy of a runnable task and check it out for editing."""
    from ge_cli import _task_io

    def announce(fork: _task_io.ForkDetails) -> None:
        """Print the acknowledged fork before beginning local checkout."""
        typer.echo(
            f"Created {fork.qualified_name} v{fork.version} "
            f"({fork.task_id}), visibility {fork.visibility}"
        )

    try:
        login = _push.load_login()
        with _push.client() as http:
            forked = _task_io.fork_task(
                login, http, ref, destination, version=version, on_created=announce
            )
    except (httpx.HTTPError, ValueError, OSError) as exc:
        typer.secho(f"error: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2) from exc

    typer.echo(f"Checked out to {forked.destination}")
    typer.echo(f"After editing, run `{COMMAND} push .` from the checkout directory.")


def _render_gate(gate: LocalGate, *, skip_run: bool, skip_quality: bool) -> None:
    """Print the gate verdict, distinguishing a void from a zero score."""
    typer.echo("\nReward bounds")
    if skip_run:
        typer.secho("  SKIP  nop and oracle runs (--skip-run)", fg=typer.colors.YELLOW)
    else:
        for rung in (gate.nop, gate.oracle):
            typer.echo(f"  {_rung_line(rung)}")

    typer.echo("\nQuality")
    if skip_quality:
        typer.secho(
            "  SKIP  LLM quality check (--skip-quality) -- not established, "
            "so the outcome below cannot be `passing`",
            fg=typer.colors.YELLOW,
        )
    else:
        colour = typer.colors.GREEN if gate.quality_check_passed else typer.colors.RED
        typer.secho(f"  harbor check: {gate.quality_check_notes}", fg=colour)

    outcome = gate.outcome
    # Coloured by `satisfied`, not by `outcome`, so the colour agrees with the
    # exit code. A green `checks_failed` looks odd for exactly one second and
    # then reads correctly: the rungs are clean and only a skipped check keeps
    # it from `passing`. A red line above an exit code of 0 never reads
    # correctly.
    colour = typer.colors.GREEN if gate.satisfied else typer.colors.RED
    typer.echo("")
    typer.secho(f"{outcome.value}: {gate.meaning}", fg=colour, bold=True)
    if gate.gate_error is not None:
        typer.secho(
            f"  cause: {gate.gate_error.value} -- {gate.gate_error_detail}",
            fg=typer.colors.RED,
        )
    if gate.satisfied and not gate.passed:
        typer.secho(
            "Every check that ran is clean; the skipped ones are why this is "
            "not `passing`.",
            fg=typer.colors.YELLOW,
        )


def _rung_line(rung: RungResult) -> str:
    """One rung, said in a way that distinguishes a zero from a non-answer."""
    target = _gate.RUNG_TARGETS[rung.rung]
    if not rung.ran:
        return f"----  {rung.rung.value}: not run (the ladder stopped below it)"
    if not rung.answered:
        return (
            f"VOID  {rung.rung.value}: no trustworthy complete reward "
            f"({rung.error.value if rung.error else 'unknown'})"
        )
    verdict = "ok" if rung.reward == target else f"expected {target}"
    return f"{rung.reward:>4.2f}  {rung.rung.value}: {verdict}"


def _gate_quality(task_dir: Path, model: str) -> Finding:
    """Delegate the LLM quality check to Harbor and its rubric."""
    with tempfile.TemporaryDirectory(prefix="ge-quality-") as raw_jobs_dir:
        jobs_dir = Path(raw_jobs_dir)
        job_name = "quality"
        result = _harbor.harbor(
            "check",
            str(task_dir),
            "--model",
            model,
            "--jobs-dir",
            str(jobs_dir),
            "--job-name",
            job_name,
            capture=True,
        )
        if result.returncode != 0:
            tail = (result.stdout or result.stderr or "").strip().splitlines()[-3:]
            return Finding(
                "harbor check", False, " / ".join(tail) or "quality check failed"
            )

        report_path = jobs_dir / job_name / "check_report.json"
        if not report_path.is_file():
            return Finding("harbor check", False, "quality report is unavailable")
        try:
            report = json.loads(report_path.read_text())
            results = report["results"]
            if not isinstance(results, list) or len(results) != 1:
                raise ValueError("expected one result")
            checked = results[0]
            if not isinstance(checked, dict) or checked.get("error"):
                raise ValueError("quality check errored")
            checks = checked["checks"]
            if not isinstance(checks, dict) or not checks:
                raise ValueError("quality checks are missing")
            outcomes = {
                name: check["outcome"]
                for name, check in checks.items()
                if isinstance(name, str) and isinstance(check, dict)
            }
            if len(outcomes) != len(checks) or not set(outcomes.values()) <= {
                "pass",
                "fail",
                "not_applicable",
            }:
                raise ValueError("quality outcomes are invalid")
        except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError):
            return Finding("harbor check", False, "quality report is invalid")

        failed = sorted(name for name, outcome in outcomes.items() if outcome == "fail")
        if failed:
            return Finding(
                "harbor check", False, f"failed criteria: {', '.join(failed)}"
            )
        return Finding("harbor check", True, "quality rubric passed")


# --- se auth / se push -------------------------------------------------------


@app.command("auth")
def auth(
    url: str = typer.Option(
        ...,
        "--url",
        help="Platform API base, e.g. https://<site>/api/ge (the site's API bridge).",
    ),
    key_stdin: bool = typer.Option(
        False, "--key-stdin", help="Read the API key from stdin instead of a prompt."
    ),
) -> None:
    """Store an API key (`ge-sk-...`, from Settings > API keys) for `se push`."""
    key = (
        typer.get_text_stream("stdin").read().strip()
        if key_stdin
        else typer.prompt("API key", hide_input=True).strip()
    )
    login = _push.Login(url=url.rstrip("/"), key=key)
    try:
        _push.check_url(login.url)
        with _push.client() as http:
            user = _push.whoami(login, http)
        path = _push.save_login(login)
    except (_push.PushRefused, httpx.HTTPError) as exc:
        typer.secho(f"error: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(f"Signed in as {user}; saved to {path}")


@app.command("push")
def push(
    paths: list[Path] = typer.Argument(
        ..., help="Task directories, or folders holding several tasks."
    ),
    trust: bool = typer.Option(
        False,
        "--trust",
        help=(
            "After upload, record each private version's local nop and oracle "
            "scores as a trust receipt; both must pass. Running does not need it."
        ),
    ),
    judge: str | None = typer.Option(
        None, "--judge", help=_JUDGE_HELP + " With --trust."
    ),
    judge_model: str | None = typer.Option(
        None, "--judge-model", help="A model reviewed for that judge (with --trust)."
    ),
    judge_effort: str | None = typer.Option(
        None, "--judge-effort", help=_EFFORT_HELP + " With --trust."
    ),
    judge_env_file: Path | None = typer.Option(
        None,
        "--judge-env-file",
        help="Mode-0600 RoleCredentialChannel JSON for verifier credentials.",
    ),
    allow: list[str] = typer.Option(
        [],
        "--allow",
        help=(
            "A reported path (glob) you checked holds no real credential, e.g. a "
            "repo's test fixtures; each one allowed is printed. Repeatable."
        ),
    ),
    benchmark: str | None = typer.Option(
        None,
        "--benchmark",
        metavar="NAME",
        help="Add to an existing private benchmark you own by exact name.",
    ),
    benchmark_domain: str | None = typer.Option(
        None,
        "--benchmark-domain",
        metavar="KEY",
        help="Deprecated. Ignored with --benchmark.",
    ),
    benchmark_capability: str | None = typer.Option(
        None,
        "--benchmark-capability",
        metavar="KEY",
        help="Deprecated. Ignored with --benchmark.",
    ),
    repo: str | None = typer.Option(
        None,
        "--repo",
        help=(
            "The GitHub repository the tasks come from "
            "(https://github.com/<owner>/<repo>); after the upload, says whether it "
            "is connected."
        ),
    ),
) -> None:
    """Upload private tasks and optionally add them to My Benchmarks."""
    if benchmark is not None:
        benchmark = benchmark.strip()
        if not benchmark:
            raise typer.BadParameter("Provide a name for --benchmark.")
    elif benchmark_domain is not None or benchmark_capability is not None:
        raise typer.BadParameter(
            "--benchmark-domain and --benchmark-capability require --benchmark."
        )
    try:
        _push.check_allow(allow)
        full_name = None if repo is None else _push.github_repo(repo)
        login = _push.load_login()
        tasks = _push.push_targets(paths)
    except (_push.PushRefused, ValueError, OSError) as exc:
        typer.secho(f"error: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2) from exc
    refused = 0
    history_failed = 0
    uploaded: list[dict[str, Any]] = []
    with _push.client() as http:
        try:
            user = _push.whoami(login, http)
        except (_push.PushRefused, httpx.HTTPError) as exc:
            typer.secho(f"error: {exc}", fg=typer.colors.RED, err=True)
            raise typer.Exit(code=2) from exc
        benchmark_id = None
        if benchmark is not None:
            try:
                benchmark_id = _push.owned_benchmark(login, http, benchmark, user)
            except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
                typer.secho(
                    f"Cannot use benchmark {benchmark!r}: {exc}",
                    fg=typer.colors.RED,
                    err=True,
                )
                raise typer.Exit(code=1) from exc
        for task_dir, package in tasks.items():
            try:
                typer.echo(f"{task_dir}")
                with _push.staged(task_dir, package) as staged:
                    body, evidence = _push_one(
                        login,
                        http,
                        staged,
                        trust=trust,
                        judge=_Judge(judge, judge_model, judge_effort, judge_env_file),
                        allow=allow,
                        user=user,
                        package=package is not None,
                    )
                uploaded.append(body["task"])
                if evidence is not None:
                    _trust_one(login, http, body, evidence)
            except (_push.PushRefused, httpx.HTTPError, ValueError, OSError) as exc:
                refused += 1
                typer.secho(f"  refused: {exc}", fg=typer.colors.RED, err=True)
                continue
            try:
                if history := _push.history_files(task_dir):
                    typer.echo(f"  Uploading private history from {task_dir / 'jobs'}")
                    metadata = {
                        "history_task_id": body["task"]["task_id"],
                        "allow": allow or [],
                    }
                    counts: dict[str, int] = {}
                    for batch in _push.history_batches(history, metadata):
                        summary = _push.upload_files(
                            login, http, task_dir, batch, metadata
                        )["history_summary"]
                        for key, count in summary.items():
                            counts[key] = counts.get(key, 0) + count
                    typer.echo(
                        "  History "
                        + ", ".join(f"{count} {key}" for key, count in counts.items())
                    )
            except (_push.PushRefused, httpx.HTTPError, ValueError, OSError) as exc:
                history_failed += 1
                typer.secho(
                    f"  Task saved in My Tasks. Retry to finish history: {exc}",
                    fg=typer.colors.RED,
                    err=True,
                )
        # Nothing to refresh until a task has uploaded.
        if full_name is not None and uploaded:
            _say_connected(login, http, full_name)
        if benchmark_id is not None and refused:
            typer.echo("Upload incomplete. Skipped benchmark append.", err=True)
        elif benchmark_id is not None:
            try:
                link = _push.to_benchmark(login, http, benchmark_id, uploaded)
            except (
                _push.PushRefused,
                httpx.HTTPError,
                ValueError,
                KeyError,
                TypeError,
            ) as exc:
                typer.secho(
                    "Tasks saved in My Tasks. "
                    f"Benchmark update incomplete for {benchmark!r}: {exc}\n"
                    "Retry the push to add any missing versions.",
                    fg=typer.colors.RED,
                    err=True,
                )
                raise typer.Exit(code=1) from exc
            typer.echo(f"Benchmark {benchmark}: {link}")
    if refused:
        typer.secho(f"{refused} of {len(tasks)} refused", fg=typer.colors.RED, err=True)
    if refused or history_failed:
        raise typer.Exit(code=1)


def _say_connected(login: _push.Login, http: httpx.Client, full_name: str) -> None:
    """Say whether *full_name* is connected, so Import evals can refresh the tasks; an
    unreadable list is reported, not raised, since the uploads already stand."""
    try:
        connected = _push.connected_repo(login, http, full_name)
    except (_push.PushRefused, httpx.HTTPError) as exc:
        typer.secho(
            f"could not check whether {full_name} is connected: {exc}",
            fg=typer.colors.YELLOW,
            err=True,
        )
        return
    if connected is not None:
        typer.echo(f"{connected} is connected: Import evals can refresh these tasks")
        return
    typer.secho(
        f"{full_name} is not connected: connect it in Settings > Repositories, "
        f"{login.page_link(_push.REPOSITORIES_PAGE)}",
        fg=typer.colors.YELLOW,
    )


def _refusal(reasons: _push.Findings) -> _push.PushRefused:
    """The refusal for *reasons*, printing every flagged path first: `--allow` asks
    the author to check each one, so none may hide behind a count."""
    for reason in reasons:
        typer.secho(f"  found: {reason}", fg=typer.colors.RED, err=True)
    if reasons.omitted:
        typer.secho(f"  found: {reasons.omitted} more", fg=typer.colors.RED, err=True)
    total = len(reasons) + reasons.omitted
    return _push.PushRefused(
        f"{total} flagged; fix them, or pass --allow for any you checked hold no "
        "real credential"
    )


@dataclass(frozen=True)
class _Judge:
    """The oracle rung's judge as `se push --trust` names it, passed as one value."""

    judge: str | None
    model: str | None
    effort: str | None
    env_file: Path | None


def _push_one(
    login: _push.Login,
    http: httpx.Client,
    task_dir: Path,
    *,
    trust: bool,
    judge: _Judge,
    allow: list[str],
    user: str,
    package: bool,
) -> tuple[dict[str, Any], dict[str, object] | None]:
    """Check and upload one task, printing its link and state; returns the upload's
    answer and the gate document to trust it with (None without `--trust`)."""
    bundle = _push.pack(task_dir, package=package)
    reasons = _push.unsafe_reasons(task_dir, bundle, _push.key_prefix(login.key), allow)
    if reasons:
        raise _refusal(reasons)
    for reason in reasons.allowed:
        typer.secho(f"  allowed: {reason}", fg=typer.colors.YELLOW)
    if reasons.allowed.omitted:
        typer.secho(
            f"  allowed: {reasons.allowed.omitted} more", fg=typer.colors.YELLOW
        )
    structure = (
        _profile.check_structure(task_dir, require_solution=False)
        if package and not trust
        else _profile.check_structure(task_dir)
    )
    if not all(finding.ok for finding in structure):
        raise _push.PushRefused(
            "; ".join(f"{f.name}: {f.detail}" for f in structure if not f.ok)
            or "invalid structure"
        )
    profile = _profile.check_profile(task_dir)
    canary = _profile.check_canary(task_dir)
    for finding in (*profile, canary):
        if not finding.ok:
            typer.secho(
                f"  note: {finding.name}: {finding.detail}", fg=typer.colors.YELLOW
            )
    evidence = None
    if trust:
        with _push.gate_task(task_dir, bundle, user) as gate_dir:
            nop, oracle, checked_at = _gate.run_ladder(
                gate_dir,
                judge=judge.judge,
                model=judge.model,
                effort=judge.effort,
                judge_env_file=judge.env_file,
            )
        for rung in (nop, oracle):
            typer.echo(f"  {_rung_line(rung)}")
        if not (nop.clean and oracle.clean):
            raise _push.PushRefused("the local gate did not pass; nothing uploaded")
        gate = LocalGate(
            nop=nop,
            oracle=oracle,
            canary_present=canary.ok,
            schema_valid=all(f.ok for f in (*structure, *profile)),
            checked_at=checked_at,
            skipped=frozenset({"quality"}),
        )
        evidence = gate.document()
        if _push.pack(task_dir, package=package) != bundle:
            raise _push.PushRefused(
                "task files changed while the gate ran; nothing uploaded"
            )
    body = _push.upload(login, http, task_dir, allow, bundle)
    task = body["task"]
    if task.get("contributor_id") != user:
        raise _push.PushRefused(
            "these exact bytes are another user's task; nothing was added to your "
            f"My tasks. Run `{COMMAND} task fork {task['task_id']}` "
            "to create a private copy."
        )
    typer.echo(
        f"  {task['org']}/{task['name']} v{task['version']}: "
        f"{'uploaded' if body['created'] else 'already uploaded'}, "
        f"state {task['state']}, visibility {task['visibility']}"
    )
    typer.echo(f"  {login.task_link(task['task_id'])}")
    if lines := body.get("start_sheet"):
        _print_start_sheet(lines, task_dir)
    return body, evidence


def _print_start_sheet(
    lines: list[dict[str, Any]], task_dir: Path, *, err: bool = False
) -> None:
    """Print the start sheet, each missing item's fix under its line."""
    typer.echo("  Start sheet (what will start on the site, what is missing):", err=err)
    for line in _push.with_launcher(lines, task_dir):
        typer.echo(f"    {line['heading']}: {_screen(line['text'])}", err=err)
        if fix := line.get("fix"):
            # A fix can be rows to paste, so each keeps a line of its own.
            rows = "\n           ".join(map(_screen, fix.split("\n")))
            typer.secho(f"      fix: {rows}", fg=typer.colors.YELLOW, err=err)


def _screen(text: str) -> str:
    """*text* with its control codes blanked: a task's own names are in it."""
    return "".join(c if c.isprintable() else " " for c in text)


def _validate_start_sheet(task_dir: Path, *, err: bool) -> None:
    """Print the server's sheet of files not uploaded; a sheet that cannot be had is
    said, and changes no exit code."""
    try:
        with _push.client() as http:
            lines = _push.unsent_start_sheet(_push.load_login(), http, task_dir)
    except (_push.PushRefused, httpx.HTTPError, OSError, ValueError, KeyError) as exc:
        typer.secho(f"Start sheet not shown: {exc}", fg=typer.colors.YELLOW, err=True)
        return
    _print_start_sheet(lines, task_dir, err=err)


def _trust_one(
    login: _push.Login,
    http: httpx.Client,
    body: dict[str, Any],
    evidence: dict[str, object],
) -> None:
    """Trust an uploaded version with the gate *evidence*, once the stored archive is
    the one the gate ran."""
    task = body["task"]
    if task.get("archive_digest") != body.get("archive_digest"):
        # Same content digest, other stored bytes (modes): not what the gate ran.
        raise _push.PushRefused(
            "the stored archive differs from this upload (file modes?); "
            "not trusting a version the local gate did not run"
        )
    receipt = _push.trust(login, http, task["task_id"], evidence)
    typer.echo(f"  trusted {receipt['digest']} at {receipt['trusted_at']}")


@skills_app.command("push")
def skills_push(
    skills_dir: Path = typer.Argument(
        ..., help="A folder of skill folders (each with a SKILL.md), or one of them."
    ),
    label: str | None = typer.Option(
        None, "--label", help="A name to pick the overlay by in the launcher."
    ),
    allow: list[str] = typer.Option(
        [],
        "--allow",
        help="A reported path (glob) you checked holds no real credential. Repeatable.",
    ),
) -> None:
    """Upload skill folders as an overlay; a launch names its id to run them."""
    try:
        _push.check_allow(allow)
        login = _push.load_login()
        bundle = _push.pack_skills(skills_dir)
        reasons = _push.unsafe_reasons(
            skills_dir, bundle, _push.key_prefix(login.key), allow
        )
        if reasons:
            raise _refusal(reasons)
        for reason in reasons.allowed:
            typer.secho(f"  allowed: {reason}", fg=typer.colors.YELLOW)
        if reasons.allowed.omitted:
            more = reasons.allowed.omitted
            typer.secho(f"  allowed: {more} more", fg=typer.colors.YELLOW)
        with _push.client() as http:
            overlay = _push.upload_skills(login, http, bundle, label, allow)
    except (_push.PushRefused, httpx.HTTPError, OSError) as exc:
        typer.secho(f"error: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2) from exc
    typer.echo(
        f"overlay {overlay['overlay_id']}: {', '.join(overlay['folders'])} "
        f"({overlay['file_count']} files)"
    )


_KEY_KIND = typer.Option(None, "--key-kind", help="se or job.")
_KEY_PREFIX = typer.Option(None, "--key-prefix", help="One key's 12 hex chars.")
_THIS_KEY = typer.Option(False, "--this-key", help="Only calls made with this key.")
_JSON = typer.Option(False, "--json", help="One JSON object per line.")


def _traced(run: Any) -> None:
    """Run *run* with one client, reporting a refusal as exit 2."""
    try:
        with _push.client() as http:
            run(http)
    except (_push.PushRefused, httpx.HTTPError) as exc:
        _trace_error(exc)


def _trace_filters(
    this_key: bool,
    key_prefix: str | None,
    key_kind: str | None,
    session: str | None,
    saved_key: str | None,
    model: str | None,
    status: str | None,
    since: str | None,
) -> tuple[_push.Login, Any]:
    """The stored login and the record filters the flags name."""
    from datetime import datetime

    from ge_cli import _gateway_trace

    try:
        login = _push.load_login()
    except _push.PushRefused as exc:
        _trace_error(exc)
    prefix = key_prefix
    if this_key:
        prefix = _gateway_trace.parse_se_key_prefix(login.key)
        if prefix is None:
            _trace_error(
                _gateway_trace.TraceRefused(
                    "the stored key has no SE key prefix; drop --this-key"
                )
            )
    try:
        started = (
            _gateway_trace.parse_since(since, datetime.now(UTC)) if since else None
        )
    except _gateway_trace.TraceRefused as exc:
        _trace_error(exc)
    return login, _gateway_trace.Filters(
        se_key_prefix=prefix,
        key_kind=key_kind,
        session=session,
        saved_key=saved_key,
        model=model,
        status=status,
        since=started,
    )


def _page_limit(limit: int) -> None:
    """Refuse a page size below one before any request is sent."""
    if limit < 1:
        _trace_error(ValueError("give --limit a number of 1 or more"))


def _trace_error(exc: Exception) -> None:
    """Report *exc* and exit 2."""
    typer.secho(f"error: {exc}", fg=typer.colors.RED, err=True)
    raise typer.Exit(code=2)


@trace_app.command("live")
def trace_live(
    this_key: bool = _THIS_KEY,
    key_prefix: str | None = _KEY_PREFIX,
    key_kind: str | None = _KEY_KIND,
    session: str | None = typer.Option(None, "--session", help="One session id."),
    saved_key: str | None = typer.Option(
        None, "--saved-key", help="Calls routed through one saved key."
    ),
    model: str | None = typer.Option(
        None, "--model", help="Models whose name contains this."
    ),
    status: str | None = typer.Option(
        None, "--status", help="success, failure or client_disconnected."
    ),
    since: str | None = typer.Option(
        None, "--since", help="An ISO-8601 time, or a duration like 15m."
    ),
    tail: int = typer.Option(20, "--tail", help="Recent calls to show first."),
    as_json: bool = _JSON,
) -> None:
    """Follow your gateway calls as each one is recorded."""
    from ge_cli import _gateway_trace

    login, filters = _trace_filters(
        this_key, key_prefix, key_kind, session, saved_key, model, status, since
    )
    if tail < 0:
        _trace_error(ValueError("give --tail a number of 0 or more"))

    def run(http: httpx.Client) -> None:
        """Warn when recording is off, then follow and print each call."""
        recording = _gateway_trace.recording_status(login, http)
        shown = _gateway_trace.Filters(
            se_key_prefix=filters.se_key_prefix,
            key_kind=filters.key_kind,
            session=filters.session,
            saved_key=filters.saved_key,
            model=filters.model,
            status=filters.status,
            since=filters.since,
            tail=tail,
        )
        for row in _gateway_trace.follow(
            login,
            shown,
            client=http,
            recording=recording,
            sink=typer.get_text_stream("stderr"),
        ):
            typer.echo(_gateway_trace.render(row, as_json=as_json))

    _traced(run)


@trace_app.command("ls")
def trace_ls(
    this_key: bool = _THIS_KEY,
    key_prefix: str | None = _KEY_PREFIX,
    key_kind: str | None = _KEY_KIND,
    session: str | None = typer.Option(None, "--session", help="One session id."),
    saved_key: str | None = typer.Option(
        None, "--saved-key", help="Calls routed through one saved key."
    ),
    model: str | None = typer.Option(
        None, "--model", help="Models whose name contains this."
    ),
    status: str | None = typer.Option(
        None, "--status", help="success, failure or client_disconnected."
    ),
    since: str | None = typer.Option(
        None, "--since", help="An ISO-8601 time, or a duration like 15m."
    ),
    limit: int = typer.Option(50, "--limit", help="Calls per page."),
    cursor: str | None = typer.Option(None, "--cursor", help="A page cursor."),
    as_json: bool = _JSON,
) -> None:
    """List your recorded gateway calls, newest first."""
    from ge_cli import _gateway_trace

    _page_limit(limit)
    login, filters = _trace_filters(
        this_key, key_prefix, key_kind, session, saved_key, model, status, since
    )
    shown = _gateway_trace.Filters(
        se_key_prefix=filters.se_key_prefix,
        key_kind=filters.key_kind,
        session=filters.session,
        saved_key=filters.saved_key,
        model=filters.model,
        status=filters.status,
        since=filters.since,
        limit=limit,
        cursor=cursor,
    )

    def run(http: httpx.Client) -> None:
        """Print one page, and the cursor a later page would start from."""
        page = _gateway_trace.page_records(login, http, shown)
        for row in page["items"]:
            typer.echo(_gateway_trace.render(row, as_json=as_json))
        cursor_next = page.get("next_cursor")
        if cursor_next:
            typer.echo(f"next cursor: {cursor_next}", err=True)
            if since and _gateway_trace._DURATION.match(since) and filters.since:
                typer.echo(
                    f"next page: --since {filters.since.isoformat()}",
                    err=True,
                )

    _traced(run)


@trace_app.command("sessions")
def trace_sessions(
    this_key: bool = _THIS_KEY,
    key_prefix: str | None = _KEY_PREFIX,
    key_kind: str | None = _KEY_KIND,
    limit: int = typer.Option(50, "--limit", help="Sessions per page."),
    cursor: str | None = typer.Option(None, "--cursor", help="A page cursor."),
    as_json: bool = _JSON,
) -> None:
    """List your gateway calls grouped by key and session."""
    from ge_cli import _gateway_trace

    _page_limit(limit)
    login, filters = _trace_filters(
        this_key, key_prefix, key_kind, None, None, None, None, None
    )

    def run(http: httpx.Client) -> None:
        """Print one page of grouped sessions."""
        page = _gateway_trace.fetch_sessions(
            login,
            http,
            se_key_prefix=filters.se_key_prefix,
            key_kind=filters.key_kind,
            cursor=cursor,
            limit=limit,
        )
        for row in page["items"]:
            typer.echo(_gateway_trace.render_session(row, as_json=as_json))
        cursor_next = page.get("next_cursor")
        if cursor_next:
            typer.echo(f"next cursor: {cursor_next}", err=True)

    _traced(run)


@trace_app.command("recording")
def trace_recording(
    action: str = typer.Argument("status", help="status, on or off."),
) -> None:
    """Show or change whether your gateway calls are recorded."""
    from ge_cli import _gateway_trace

    try:
        login = _push.load_login()
    except _push.PushRefused as exc:
        _trace_error(exc)

    def run(http: httpx.Client) -> None:
        """Read the switch, or write it for `on` and `off`."""
        if action == "status":
            enabled = _gateway_trace.recording_status(login, http)
        elif action in {"on", "off"}:
            enabled = _gateway_trace.set_recording(login, http, action == "on")
        else:
            raise _gateway_trace.TraceRefused(f"{action}: say status, on or off")
        typer.echo(f"recording {'on' if enabled else 'off'}")

    _traced(run)


@trace_app.command("delete")
def trace_delete(
    status: bool = typer.Option(False, "--status", help="Show the request, send none."),
    yes: bool = typer.Option(False, "--yes", help="Request deletion without asking."),
) -> None:
    """Delete your saved gateway call records, or show whether that is pending."""
    from ge_cli import _gateway_trace

    try:
        login = _push.load_login()
    except _push.PushRefused as exc:
        _trace_error(exc)

    def run(http: httpx.Client) -> None:
        """Read the request, or send one once the caller confirms."""
        if status:
            body = _gateway_trace.deletion_status(login, http)
        elif yes or typer.confirm(
            "Delete your saved gateway call records?", default=False
        ):
            body = _gateway_trace.request_deletion(login, http)
        else:
            raise typer.Exit(code=1)
        if not body["requested"]:
            typer.echo("deletion not requested")
        elif body["pending"]:
            typer.echo("deletion pending")
        else:
            typer.echo("deletion finished")

    _traced(run)


_SAVED_KEY = typer.Option(..., "--saved-key", help="The saved key to route through.")
_ROUTE_MODEL = typer.Option(None, "--model", help="Pin this model in the route.")
_ROUTE_EFFORT = typer.Option(None, "--effort", help="Pin a reasoning level.")
_ROUTE_SESSION = typer.Option(None, "--session", help="Session id for custom tools.")


def _trace_login() -> _push.Login:
    """The stored login, or exit 2 telling the caller to run `se auth`."""
    try:
        return _push.load_login()
    except _push.PushRefused as exc:
        _trace_error(exc)
        raise


@trace_app.command("env")
def trace_env(
    saved_key: str = _SAVED_KEY,
    model: str | None = _ROUTE_MODEL,
    effort: str | None = _ROUTE_EFFORT,
    session: str | None = _ROUTE_SESSION,
    reveal_key: bool = typer.Option(
        False, "--reveal-key", help="Print your SE key, not a placeholder."
    ),
) -> None:
    """Print the shell lines that route a tool through a saved key."""
    from ge_cli import _gateway_trace

    login = _trace_login()

    def run(http: httpx.Client) -> None:
        """Resolve the saved key's variables and print them."""
        env = _gateway_trace.resolve_gateway_env(
            login, http, saved_key, model=model, effort=effort
        )
        if reveal_key:
            env = _gateway_trace.with_key(env, login.key)
        for line in _gateway_trace.export_lines(env, session):
            typer.echo(line)

    _traced(run)


@trace_app.command("exec", context_settings={"allow_interspersed_args": False})
def trace_exec(
    saved_key: str = _SAVED_KEY,
    model: str | None = _ROUTE_MODEL,
    effort: str | None = _ROUTE_EFFORT,
    session: str | None = _ROUTE_SESSION,
    command: list[str] = typer.Argument(None, help="The command to run, after `--`."),
) -> None:
    """Run a command with a saved key's gateway variables and your SE key set."""
    from ge_cli import _gateway_trace

    if not command:
        _trace_error(_gateway_trace.TraceRefused("give a command to run after `--`"))
    login = _trace_login()
    env: dict[str, str] = {}

    def run(http: httpx.Client) -> None:
        """Resolve the child's variables, warning when calls would go unrecorded."""
        env.update(
            _gateway_trace.exec_env(
                login,
                http,
                saved_key,
                model=model,
                effort=effort,
                session=session,
                sink=typer.get_text_stream("stderr"),
            )
        )

    _traced(run)
    try:
        status = _gateway_trace.run_child(command, env)
    except _gateway_trace.TraceRefused as exc:
        _trace_error(exc)
    raise typer.Exit(code=status)


@trace_app.command("trial")
def trace_trial(
    trial_id: str = typer.Argument(..., help="The trial to follow."),
    as_json: bool = _JSON,
) -> None:
    """Follow a hosted trial's steps as they happen; exit 1 unless it completes."""
    from ge_cli import _gateway_trace

    login = _trace_login()
    status = 0

    def run(http: httpx.Client) -> None:
        """Print each frame of the trial's stream until it closes."""
        nonlocal status
        status = _gateway_trace.stream_trial(
            login,
            http,
            trial_id,
            lambda event, body: typer.echo(
                _gateway_trace.render_trial_event(event, body, as_json=as_json)
            ),
        )

    _traced(run)
    raise typer.Exit(code=status)


@traces_app.command("push")
def traces_push(
    paths: list[Path] = typer.Argument(..., help="Trace files or session directories."),
    folder: str = typer.Option(..., "--folder", help="Your destination folder name."),
    label: str | None = typer.Option(None, "--label", help="Label for each group."),
) -> None:
    """Mask and upload complete trace groups to an owned folder."""
    from ge_cli import _traces

    try:
        login = _push.load_login()
        with _push.client() as http:
            groups = _traces.push(login, http, paths, folder=folder, label=label)
    except (_push.PushRefused, httpx.HTTPError, OSError) as exc:
        typer.secho(f"error: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2) from exc
    for group in groups:
        link = login.page_link(f"/tasks/traces/{group['group_id']}")
        typer.echo(
            f"{group['label']}: {group['status']} ({group['lane_count']} lanes) {link}"
        )


@traces_app.command("ls")
def traces_ls(
    folder: str | None = typer.Option(None, "--folder", help="Filter by folder name."),
) -> None:
    """List visible folders and their trace groups."""
    from ge_cli import _traces

    try:
        login = _push.load_login()
        with _push.client() as http:
            folders = _traces.list_traces(login, http, folder)
    except (_push.PushRefused, httpx.HTTPError, OSError) as exc:
        typer.secho(f"error: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2) from exc
    if not folders:
        typer.echo("No trace folders found.")
    for item in folders:
        typer.echo(item["name"])
        for group in item["groups"]:
            link = login.page_link(f"/tasks/traces/{group['group_id']}")
            typer.echo(
                f"  {group['label']}: {group['status']} "
                f"({group['lane_count']} lanes) {link}"
            )


@models_app.command("refresh")
def models_refresh(
    credential: str | None = typer.Option(
        None, "--credential", help="One credential id; default: every sign-in you hold."
    ),
) -> None:
    """List your CLI sign-ins' models again, so a model the account just gained
    shows in the launcher once the platform has listed it."""
    try:
        login = _push.load_login()
        with _push.client() as http:
            queued = _push.refresh_models(login, http, credential)
    except (_push.PushRefused, httpx.HTTPError) as exc:
        typer.secho(f"error: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2) from exc
    if not queued:
        typer.echo(
            "nothing queued: you hold no sign-in, these sign-ins are revoked, or no "
            "CLI with a cataloged release lists their models"
        )
        return
    for label, harness, version in queued:
        typer.echo(f"{label}: listing {harness} {version} again")


# --- se run ------------------------------------------------------------------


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

    Unrecognised flags are forwarded to `harbor run` except for Harbor's
    environment-consent flag, which must stay coupled to a sanitized launcher.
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
    if "--yes" in ctx.args:
        typer.secho(
            "error: --yes is reserved for the sanitized validity-gate launcher; "
            "run Harbor directly when interactive host-environment consent is needed.",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(code=2)
    args += ctx.args  # passthrough

    result = _harbor.harbor(*args)
    if result.returncode != 0:
        raise typer.Exit(code=result.returncode)

    trial_dir = _harbor.resolve_trial_dir(jobs_dir)
    reward_errors = _harbor.read_reward_errors(jobs_dir, trial_dir=trial_dir)
    try:
        rewards = _harbor.read_reward(jobs_dir, trial_dir=trial_dir)
    except FileNotFoundError:
        if reward_errors:
            rewards = {}
        else:
            typer.secho(
                "error: run is void -- no trustworthy complete reward was produced "
                f"(no {_harbor.REWARD_FILES_TEXT} was written).",
                fg=typer.colors.RED,
                err=True,
            )
            raise typer.Exit(code=1) from None
    except _harbor.EmptyRewardFile as exc:
        if reward_errors:
            rewards = {}
        else:
            typer.secho(
                f"error: run is void -- reward file is untrustworthy: {exc}",
                fg=typer.colors.RED,
                err=True,
            )
            raise typer.Exit(code=1) from None
    except _harbor.InvalidRewardFile as exc:
        typer.secho(
            f"error: run is void -- reward file is untrustworthy: {exc}",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(code=1) from None

    summary = {
        "task": str(task),
        "agent": agent,
        "model": model,
        "rewards": rewards,
        "reward_errors": reward_errors,
    }
    sidecar = jobs_dir / "ge-summary.json"
    sidecar.write_text(json.dumps(summary, indent=2), encoding="utf-8")

    typer.echo("")
    for name, value in sorted(rewards.items()):
        typer.echo(f"  {value:>6.4f}  {name}")
    typer.secho(f"\nWrote {sidecar}", fg=typer.colors.GREEN)
    if reward_errors:
        typer.secho(
            "error: run is void -- no trustworthy complete reward was produced; "
            "see reward_errors in the summary.",
            fg=typer.colors.RED,
            err=True,
        )
        for dimension, outcome in sorted(reward_errors.items()):
            typer.echo(
                f"  {dimension}: {outcome.get('error', 'unknown verifier error')}",
                err=True,
            )
        raise typer.Exit(code=1)


# --- se grade ----------------------------------------------------------------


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
    """Grade a workspace with the resilient Rewardkit runner.

    This is also what a generated `tests/test.sh` calls in-container. Inside the
    platform verifier image it runs preinstalled `ge-rewardkit` with no network
    access. Terminal judge dimensions are written to `reward-errors.json`
    without erasing successful programmatic rewards.
    """
    if not tests.is_dir():
        typer.secho(f"error: {tests} is not a directory", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2)

    args = [str(tests), "--workspace", str(workspace)]
    if output:
        output.parent.mkdir(parents=True, exist_ok=True)
        args += ["--output", str(output)]

    raise typer.Exit(code=_harbor.rewardkit(*args))


# --- se criteria list --------------------------------------------------------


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


# --- se doctor ---------------------------------------------------------------


@app.command("doctor")
def doctor() -> None:
    """Report which external tools `se` can find, and their versions.

    Harbor is checked against the pin, not merely found. Repo rule 1 pins it
    exactly because `tasks.digest` reimplements Harbor's content-digest
    algorithm: a Harbor that is not the pinned one can change that
    algorithm and stop trials resolving to tasks *with no error anywhere*. So
    "harbor is installed" is not the useful answer -- "harbor is the one we
    conform to" is.
    """
    rows = [_check_harbor_version()]
    for tool, args in (
        ("ge-rewardkit", ["--help"]),
        ("docker", ["--version"]),
    ):
        path = shutil.which(tool)
        if path is None:
            rows.append(Finding(tool, False, "not on PATH"))
            continue
        detail = path
        out = subprocess.run([path, *args], capture_output=True, text=True)
        detail = (
            (out.stdout or out.stderr).strip().splitlines()[0]
            if out.stdout or out.stderr
            else path
        )
        rows.append(Finding(tool, out.returncode == 0, detail))

    if not _report("Tools", rows):
        raise typer.Exit(code=1)


def _check_harbor_version() -> Finding:
    """Is the Harbor that will actually run a trial the Harbor we pinned?

    **Three separate installations can disagree, and two of them are invisible
    to a version string.** The pin is a declaration; the importable
    distribution is what our code imports; the binary on PATH is what
    `LocalHarborRunner` executes (`RunnerSettings.harbor_bin` defaults to plain
    `"harbor"`). Observed live: a `uv tool` install of upstream 0.21.0 on PATH
    while the worktree venv held the fork — trials ran against upstream and
    every version comparison said "matches", because a fork's `--version`
    prints its upstream base.

    So every fact is gathered before anything is reported, rather than
    returning on the first mismatch. A commit mismatch that hides the version,
    or a version mismatch that hides the commit, sends someone to fix half the
    problem and re-run.
    """
    try:
        declared = harbor_pin()
        pin = pinned_harbor_version()
    except PinNotDeclared:
        return _check_harbor_without_pin()
    except PinUnreadable as exc:
        return Finding("harbor", False, f"cannot read the pin: {exc}")

    problems: list[str] = []

    # 1. The importable distribution -- what `import harbor` resolves to.
    if declared.kind == "git":
        try:
            module_commit = installed_harbor_commit()
        except PinUnreadable as exc:
            return Finding("harbor", False, f"cannot read the pin: {exc}")
        if module_commit != declared.commit:
            problems.append(
                f"the importable harbor module is at "
                f"{module_commit or 'no recorded commit'}"
            )

    # 2. The binary on PATH -- what actually executes trials.
    path = shutil.which("harbor")
    if path is None:
        # An absent binary must not hide an already-found module mismatch:
        # fixing PATH and re-running would otherwise "cure" a drift that was
        # never reported (Devin, PR 83).
        problems.append(f"not on PATH (pinned at {pin})")
        return Finding("harbor", False, "; ".join(problems))

    installed = _reported_harbor_version(path)
    # Only a version pin can be checked against a version. A fork prints its
    # upstream base, so `--version` says nothing about which tree this is --
    # under a git pin the commit comparisons are the whole check, and comparing
    # the printed version to a `git+<sha>` stamp would fail every correctly
    # pinned environment.
    if declared.kind == "version" and installed != pin:
        problems.append(
            f"the binary at {path} reports {installed or 'unknown'} rather than {pin}"
        )

    if declared.kind == "git":
        on_path_commit = _harbor_commit_of(path)
        if on_path_commit != declared.commit:
            problems.append(
                f"the binary at {path} is {on_path_commit or 'not a git install'}"
            )

    if problems:
        return Finding(
            "harbor",
            False,
            f"ge-core pins {declared.identity}, but "
            + "; ".join(problems)
            + ". Our task digest reimplements Harbor's and drifts silently; set "
            "GE_RUNNER__HARBOR_BIN to the pinned install, or reinstall the tool "
            "from the pin",
        )
    return Finding(
        "harbor", True, f"{installed} at {path} (matches {declared.identity})"
    )


def _check_harbor_without_pin() -> Finding:
    """Without ge-core no pin names the fork's commit, and the fork prints upstream's
    version, so report both installs against the supported release, and fail."""
    problems: list[str] = []
    try:
        importable = pinned_harbor_version()
    except PinUnreadable:
        problems.append("se's Python environment has no harbor")
    else:
        if importable != HARBOR_PINNED_VERSION:
            problems.append(f"se's Python environment has harbor {importable}")
    path = shutil.which("harbor")
    if path is None:
        problems.append("no harbor is on PATH")
    elif (reported := _reported_harbor_version(path)) != HARBOR_PINNED_VERSION:
        problems.append(f"the binary at {path} reports {reported or 'unknown'}")
    found = "; ".join(problems) or (
        f"se's Python environment and the binary at {path} report "
        f"{HARBOR_PINNED_VERSION}, as upstream Harbor does too"
    )
    return Finding(
        "harbor",
        False,
        "ge-core is not installed, so the pinned Harbor fork's commit cannot be "
        f"verified; se supports Harbor {HARBOR_PINNED_VERSION}, and {found}. Run se "
        "from a checkout, whose `uv sync` installs the pinned fork",
    )


def _reported_harbor_version(path: str) -> str:
    """The version the `harbor` binary at *path* prints, or "" when it prints none."""
    out = subprocess.run([path, "--version"], capture_output=True, text=True)
    found = (out.stdout or out.stderr).strip().splitlines()
    installed = found[0].strip() if found else ""
    # `harbor --version` prints a bare version on 0.21.0, but a prefixed form
    # is the more common CLI convention and costs one line to tolerate.
    return installed.rsplit(" ", 1)[-1] if installed else ""


def _harbor_commit_of(path: str) -> str | None:
    """The commit of the `harbor` *binary on PATH*, asked of its shebang's interpreter
    through pin.py (vcs_info alone without ge-cli-core); None fails closed."""
    try:
        shebang = pathlib.Path(path).read_text(encoding="utf-8").splitlines()[0]
    except (OSError, IndexError, UnicodeDecodeError):
        return None
    if not shebang.startswith("#!"):
        return None
    interpreter = shebang[2:].strip()
    probe = (
        "import importlib.metadata as m,json,sys\n"
        "try:\n"
        " from ge_cli_core.harbor.pin import installed_harbor_commit as f\n"
        " c=f() or ''\n"
        "except ImportError:\n"
        " d=m.distribution('harbor').read_text('direct_url.json')\n"
        " c=((json.loads(d).get('vcs_info') or {}) if d else {}).get('commit_id','')\n"
        "sys.stdout.write(c)"
    )
    try:
        out = subprocess.run(
            [interpreter, "-c", probe], capture_output=True, text=True, timeout=30
        )
    except (OSError, subprocess.SubprocessError):
        return None
    commit = out.stdout.strip().lower()
    return commit or None


if __name__ == "__main__":
    app()
