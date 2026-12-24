"""Harbor checks: the tail after nop and oracle, its supervisor launch, and the card."""

from __future__ import annotations

import asyncio
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import yaml
from harbor.analyze.models import AnalyzeReportResult
from harbor.cli.quality_checker.models import QualityCheckModel, QualityCheckResult

from ge_core import harbor_checks
from ge_core.harbor_checks import (
    CHECKS_CONFIG_KEY,
    CHECKS_JOBS_DIR,
    REPORT_FILE,
    RungScore,
    all_passed,
    line_items,
)
from ge_core.ports.runner import RuntimeState

FIXTURE_TASK = (
    Path(__file__).resolve().parent / "fixtures/task-bundles/q3-ledger-reconcile"
)


@pytest.fixture(autouse=True)
def _keep_sigterm() -> Iterator[None]:
    """`harbor_checks.main` takes SIGTERM for its own process; give pytest's back."""
    previous = signal.getsignal(signal.SIGTERM)
    yield
    signal.signal(signal.SIGTERM, previous)


def _check(outcome: str) -> dict[str, Any]:
    """One check entry with *outcome*, as Harbor's QualityCheckModel dumps it."""
    return QualityCheckModel(explanation="read the files", outcome=outcome).model_dump(
        mode="json"
    )


def _analyze_result(trial: str, *outcomes: str) -> dict[str, Any]:
    """One trial's analyze result: reward_hacking, then task_specification."""
    names = ("reward_hacking", "task_specification")
    return AnalyzeReportResult(
        trial_name=trial,
        summary="the agent did what the task asked",
        checks={
            name: QualityCheckModel(**_check(o))
            for name, o in zip(names, outcomes, strict=False)
        },
    ).model_dump(mode="json")


def _check_result(*outcomes: str) -> dict[str, Any]:
    """A `harbor check` result with one criterion per outcome."""
    result = QualityCheckResult(
        checks={
            f"criterion_{i}": QualityCheckModel(**_check(o))
            for i, o in enumerate(outcomes)
        },
        cost_usd=0.12,
    ).model_dump(mode="json")
    return {
        "checks": result["checks"],
        "cost_usd": result["cost_usd"],
        "result_error": result["error"],
    }


def _report(**steps: dict[str, Any]) -> dict[str, Any]:
    """A tail report whose steps all pass, with *steps* replacing any of them."""
    clean = {
        "analyze": {
            "status": "ran",
            "results": [
                _analyze_result("nop__1", "pass", "not_applicable"),
                _analyze_result("oracle__1", "pass", "pass"),
            ],
        },
        "check": {"status": "ran", **_check_result("pass", "not_applicable", "pass")},
        "lint": {"status": "ran", "findings": []},
    }
    return {"version": 1, "agent": "claude-code", "model": "m", "steps": clean | steps}


CLEAN_NOP = RungScore(reward=0.0, exceptions=0)
CLEAN_ORACLE = RungScore(reward=1.0, exceptions=0)


def _by_step(items: list[harbor_checks.LineItem]) -> dict[str, tuple[bool | None, str]]:
    """Each line item's verdict and result, keyed by step."""
    return {item.step: (item.passed, item.result) for item in items}


def test_a_clean_run_passes_every_numbered_line() -> None:
    """A clean run passes every numbered line."""
    items = line_items(_report(), nop=CLEAN_NOP, oracle=CLEAN_ORACLE)

    assert [(i.number, i.label) for i in items] == [
        (1, "No-op"),
        (2, "Oracle"),
        (3, "Analyze"),
        (4, "Check"),
        (5, "Lint"),
    ]
    assert _by_step(items) == {
        "nop": (True, "0.00"),
        "oracle": (True, "1.00"),
        "analyze": (True, "2 trials, none flagged"),
        "check": (True, "3/3"),
        "lint": (True, "no findings"),
    }
    assert all_passed(items)


def test_a_missed_target_never_reads_as_the_target() -> None:
    """Rewards are means, so an oracle at 0.996 fails; before, it read "1.00" by its ✗,
    and six figures then still read 0.9999999 as "1"."""
    from ge_core.harbor_checks import RungScore, _rung_line
    from ge_core.models.task import GateRung

    assert _rung_line(GateRung.ORACLE, RungScore(0.996, 0)) == (False, "0.996")
    assert _rung_line(GateRung.NOP, RungScore(0.004, 0)) == (False, "0.004")
    # A mean like 0.7 + 0.2 + 0.1 lands a hair under 1; six figures would show "1".
    assert _rung_line(GateRung.ORACLE, RungScore(0.9999999, 0)) == (False, "0.9999999")
    assert _rung_line(GateRung.ORACLE, RungScore(0.7 + 0.2 + 0.1, 0)) == (
        False,
        "0.9999999999999999",
    )
    assert _rung_line(GateRung.ORACLE, RungScore(1.0, 0)) == (True, "1.00")
    assert _rung_line(GateRung.ORACLE, RungScore(0.5, 0)) == (False, "0.50")


def test_each_line_fails_on_its_own_rule() -> None:
    """Each line fails on its own rule."""
    report = _report(
        analyze={
            "status": "ran",
            "results": [
                _analyze_result("nop__1", "pass", "pass"),
                _analyze_result("oracle__1", "fail", "pass"),
            ],
        },
        check={"status": "ran", **_check_result("pass", "fail")},
        lint={
            "status": "ran",
            "findings": [{"rule": "root-agent", "path": "task.toml"}],
        },
    )

    items = _by_step(
        line_items(
            report,
            nop=RungScore(reward=0.5, exceptions=0),
            oracle=RungScore(reward=None, exceptions=1),
        )
    )

    assert items == {
        "nop": (False, "0.50"),
        "oracle": (False, "void"),
        "analyze": (False, "flagged: oracle__1"),
        "check": (False, "1/2"),
        "lint": (False, "1 findings"),
    }


def test_a_rung_failed_by_an_exception_says_so() -> None:
    """A rung at its target reward that raised fails, and its line names the exception;
    before, the line read a bare 1.00 marked failed, with no reason."""
    items = _by_step(
        line_items(
            _report(),
            nop=RungScore(reward=0.0, exceptions=2),
            oracle=RungScore(reward=1.0, exceptions=1),
        )
    )

    assert items["nop"] == (False, "0.00, 2 exceptions")
    assert items["oracle"] == (False, "1.00, 1 exception")


def test_a_step_that_could_not_run_fails_its_line_with_the_reason() -> None:
    """A step that could not run fails its line with the reason."""
    report = _report(check={"status": "error", "error": "RuntimeError: no docker"})

    items = _by_step(line_items(report, nop=CLEAN_NOP, oracle=CLEAN_ORACLE))

    assert items["check"] == (False, "not run: RuntimeError: no docker")
    assert items["lint"] == (True, "no findings")


def test_before_the_tail_reports_its_lines_are_pending_not_failed() -> None:
    """Before the tail reports its lines are pending not failed."""
    items = line_items(None, nop=None, oracle=None)

    assert {item.passed for item in items} == {None}
    assert not all_passed(items)


def test_lint_reports_every_rule_even_ones_the_task_ignores(tmp_path: Path) -> None:
    """Lint reports every rule even ones the task ignores."""
    task = tmp_path / "task"
    shutil.copytree(FIXTURE_TASK, task)
    (task / "task.toml").write_text(
        (task / "task.toml").read_text()
        + '\n[metadata.harbor.lint]\nignore = ["root-agent", "unpinned-image"]\n'
    )

    step = harbor_checks._lint(task)

    rules = {finding["rule"] for finding in step["findings"]}
    assert {"root-agent", "unpinned-image", "unpinned-python-dependency"} <= rules
    assert {f["path"] for f in step["findings"]} >= {
        "task.toml",
        "environment/Dockerfile",
    }


def test_analyze_names_the_agent_each_trial_ran(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Harbor names trial folders by digest, so each result carries its agent."""
    from harbor.analyze.models import AnalyzeReport

    trials = tmp_path / "job"
    for trial, agent in (("sha256-2e74__UMmw", "nop"), ("sha256-2e74__oHWH", "oracle")):
        (trials / trial).mkdir(parents=True)
        # The keys a Harbor 0.25 trial writes to its config.json.
        config = {"task": {}, "trial_name": trial, "trials_dir": str(trials)}
        config |= {"agent": {"name": agent}, "job_id": "4ee6e5ad"}
        (trials / trial / "config.json").write_text(json.dumps(config))

    async def fake_run_analyze(path: Path, **_kwargs: Any) -> tuple[Any, Path]:
        """Pass both trials, plus one result for a trial the job never ran."""
        results = [
            AnalyzeReportResult(**_analyze_result(t, "pass", "pass"))
            for t in ("sha256-2e74__UMmw", "sha256-2e74__oHWH", "sha256-gone")
        ]
        return AnalyzeReport(results=results), path

    monkeypatch.setattr("harbor.analyze.analyzer.run_analyze", fake_run_analyze)
    step = harbor_checks._analyze(trials, tmp_path / "jobs", "claude-code", "m", {}, {})

    assert [r["agent"] for r in step["results"]] == ["nop", "oracle", None]


def test_a_failing_step_never_stops_the_steps_after_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failing step never stops the steps after it."""

    def broken(*_args: object) -> dict[str, Any]:
        """Fail the way a checker that cannot start does."""
        raise RuntimeError("claude-code could not start")

    monkeypatch.setattr(harbor_checks, "_analyze", broken)
    monkeypatch.setattr(harbor_checks, "_check", lambda *_a: _check_result("pass"))
    task = tmp_path / "task"
    shutil.copytree(FIXTURE_TASK, task)

    report = harbor_checks.run_tail(
        task_dir=task,
        trials_dir=tmp_path,
        jobs_dir=tmp_path / "checks",
        agent="claude-code",
        model="m",
        agent_env={},
    )

    steps = report["steps"]
    assert steps["analyze"] == {
        "status": "error",
        "error": "RuntimeError: claude-code could not start",
    }
    assert steps["check"]["status"] == "ran"
    assert steps["lint"]["status"] == "ran"


def _durable_args(tmp_path: Path) -> list[str]:
    """The local runner's durable arguments, with the launch nonce published first."""
    from ge_core.harbor_runtime import write_launch_intent

    run_id = str(uuid4())
    write_launch_intent(tmp_path / "runtime.json", run_id)
    (tmp_path / "plugin-state").mkdir()
    return [
        "--runtime-state",
        str(tmp_path / "runtime.json"),
        "--runtime-id",
        run_id,
        "--job-id",
        str(uuid4()),
        "--recovery-handle",
        str(tmp_path / "recovery.json"),
        "--output-dir",
        str(tmp_path / "out"),
        "--plugin",
        "fake:Plugin",
        "--plugin-state",
        str(tmp_path / "plugin-state"),
    ]


def _run_supervisor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tail: Any,
    *,
    durable: bool = False,
    checks: dict[str, Any] | None = None,
    channel_kwargs: dict[str, Any] | None = None,
    task_files: dict[str, str] | None = None,
    harbor_writes: str = "",
) -> tuple[int, Path]:
    """Run the supervisor on a fake Harbor; *tail* stands in for the tail's Popen.

    *durable* runs it as the local runner does, under a runtime record; *harbor_writes*
    is Python the fake Harbor runs, as a trial's service would."""
    from ge_core.harbor_process import main

    monkeypatch.chdir(tmp_path)
    task = tmp_path / "task"
    task.mkdir()
    for name, text in (task_files or {}).items():
        (task / name).parent.mkdir(parents=True, exist_ok=True)
        (task / name).write_text(text)
    config = tmp_path / "job.yaml"
    config.write_text(
        yaml.safe_dump(
            {
                "agents": [{"name": "nop"}, {"name": "oracle"}],
                "tasks": [{"path": str(task)}],
                "jobs_dir": "jobs",
                "job_name": "j1",
                CHECKS_CONFIG_KEY: checks or {"agent": "claude-code", "model": "m"},
            }
        )
    )
    channel = tmp_path / "agent-channel.json"
    channel.write_text(
        json.dumps(
            {
                "env": {"CLAUDE_CODE_OAUTH_TOKEN": "tok"},
                "unset": [],
                "kwargs": channel_kwargs or {},
            }
        )
    )
    harbor = tmp_path / "harbor"
    harbor.write_text(
        f"""#!{sys.executable}
import json, pathlib, sys, yaml
args = sys.argv[1:]
config = yaml.safe_load(pathlib.Path(args[args.index("-c") + 1]).read_text())
pathlib.Path({str(tmp_path / "observed.json")!r}).write_text(json.dumps(config))
pathlib.Path("jobs/j1").mkdir(parents=True)
{harbor_writes}
"""
    )
    harbor.chmod(0o755)
    real_popen = subprocess.Popen

    def popen(command: list[str], **kwargs: Any) -> subprocess.Popen[bytes]:
        """Start every command but the tail for real; the tail goes to *tail*."""
        if "ge_core.harbor_checks" not in command:
            return real_popen(command, **kwargs)
        return tail(command, real_popen, **kwargs)

    monkeypatch.setattr("ge_core.harbor_process.subprocess.Popen", popen)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "ge_core.harbor_process",
            "--harbor-bin",
            str(harbor),
            "--config",
            str(config),
            "--agent-channel",
            str(channel),
            "--runtime-config",
            str(tmp_path / ".runtime-job.yaml"),
            *(_durable_args(tmp_path) if durable else ["--ephemeral"]),
            "--log",
            str(tmp_path / "harbor.log"),
            "--exit-code",
            str(tmp_path / "exit_code"),
        ],
    )
    return main(), task


def test_supervisor_hides_the_checks_key_from_harbor_then_runs_the_tail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Supervisor hides the checks key from harbor then runs the tail."""
    tail_calls: list[tuple[list[str], str]] = []

    def tail(command: list[str], real_popen: Any, **kwargs: Any) -> Any:
        """Record the tail's command and what it read on stdin."""
        stdin_file = tmp_path / "tail-stdin"
        recorder = (
            "import sys, pathlib; "
            f"pathlib.Path({str(stdin_file)!r}).write_text(sys.stdin.read())"
        )
        tail_calls.append((command, str(stdin_file)))
        return real_popen([sys.executable, "-c", recorder], **kwargs)

    code, task = _run_supervisor(tmp_path, monkeypatch, tail)

    assert code == 0
    assert CHECKS_CONFIG_KEY not in json.loads((tmp_path / "observed.json").read_text())
    assert (tmp_path / "exit_code").read_text() == "0"
    [(command, stdin_file)] = tail_calls
    trials = (tmp_path / "jobs" / "j1").resolve()
    snapshot = (tmp_path / CHECKS_JOBS_DIR / "task").resolve()
    assert command[command.index("--task") + 1] == str(snapshot)
    assert command[command.index("--trials") + 1] == str(trials)
    assert command[command.index("--report") + 1] == str(trials / REPORT_FILE)
    assert command[command.index("--agent") + 1] == "claude-code"
    assert "tok" not in " ".join(command)
    sent = json.loads(Path(stdin_file).read_text())
    assert sent["CLAUDE_CODE_OAUTH_TOKEN"] == "tok"


def test_the_tail_process_has_harbors_usage_reports_off() -> None:
    """`ge_core.harbor_checks` runs Harbor jobs itself, so its own process says off."""
    code = "import os, ge_core.harbor_checks; print(os.environ.get('HARBOR_TELEMETRY'))"
    shown = subprocess.run(
        [sys.executable, "-c", code], env={}, capture_output=True, text=True, check=True
    )

    assert shown.stdout == "0\n"


def test_the_tail_judges_the_task_as_it_was_before_the_trials_ran(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A trial's service may write into the task's own environment dir (a
    `${CONTEXT_DIR}` bind), so check and lint read a copy taken before Harbor starts."""
    commands: list[list[str]] = []

    def tail(command: list[str], real_popen: Any, **kwargs: Any) -> Any:
        """Record the tail's command."""
        commands.append(command)
        return real_popen([sys.executable, "-c", ""], **kwargs)

    task_dir = tmp_path / "task"
    code, task = _run_supervisor(
        tmp_path,
        monkeypatch,
        tail,
        task_files={"environment/docker-compose.yaml": "services: {}\n"},
        harbor_writes=(
            f"env = pathlib.Path({str(task_dir / 'environment')!r})\n"
            "(env / 'docker-compose.yaml').write_text('rewritten')\n"
            "(env / 'data').mkdir()\n"
            "(env / 'data' / 'db').write_text('written by a service')"
        ),
    )

    assert code == 0
    assert (task / "environment" / "docker-compose.yaml").read_text() == "rewritten"
    [command] = commands
    judged = Path(command[command.index("--task") + 1])
    assert judged != task.resolve()
    assert (
        judged / "environment" / "docker-compose.yaml"
    ).read_text() == "services: {}\n"
    assert not (judged / "environment" / "data").exists()


def test_the_checkers_credential_reaches_the_tail_and_never_harbors_agents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The oracle runs the task author's solution, so a presser's token in its env can
    leave the sandbox; before, the agent channel went into both nop and oracle."""
    stdin_file = tmp_path / "tail-stdin"

    def tail(command: list[str], real_popen: Any, **kwargs: Any) -> Any:
        """Record what the tail was sent on stdin."""
        recorder = (
            "import sys, pathlib; "
            f"pathlib.Path({str(stdin_file)!r}).write_text(sys.stdin.read())"
        )
        return real_popen([sys.executable, "-c", recorder], **kwargs)

    code, _ = _run_supervisor(tmp_path, monkeypatch, tail)

    assert code == 0
    assert "tok" not in (tmp_path / "observed.json").read_text()
    assert json.loads(stdin_file.read_text())["CLAUDE_CODE_OAUTH_TOKEN"] == "tok"


def test_the_picks_options_and_the_gateway_channels_kwargs_reach_the_tail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The checker runs with the pick's admitted options and, on a gateway route, the
    channel's kwargs (its base URL); before, the tail took no kwargs at all."""
    seen: list[list[str]] = []

    def tail(command: list[str], real_popen: Any, **kwargs: Any) -> Any:
        """Record the tail's command and exit at once."""
        seen.append(command)
        return real_popen([sys.executable, "-c", "pass"], **kwargs)

    code, _ = _run_supervisor(
        tmp_path,
        monkeypatch,
        tail,
        checks={
            "agent": "goose",
            "model": "deepseek/deepseek-flash",
            "kwargs": {"reasoning_effort": "high"},
        },
        channel_kwargs={"base_url": "https://gw.test"},
    )

    assert code == 0
    command = seen[0]
    sent = json.loads(command[command.index("--agent-kwargs") + 1])
    assert sent == {"reasoning_effort": "high", "base_url": "https://gw.test"}
    assert command[command.index("--model") + 1] == "deepseek/deepseek-flash"


def test_the_tail_hands_its_kwargs_to_analyze_and_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`main` passes `--agent-kwargs` to both Harbor steps beside the stdin env."""
    import io

    from ge_core import harbor_checks

    seen: dict[str, Any] = {}

    def run_tail(**kwargs: Any) -> dict[str, Any]:
        """Record what the tail would run with."""
        seen.update(kwargs)
        return {"version": 1, "steps": {}}

    monkeypatch.setattr(harbor_checks, "run_tail", run_tail)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"K": "v"})))
    report = tmp_path / "report.json"
    harbor_checks.main(
        [
            "--task",
            str(tmp_path),
            "--trials",
            str(tmp_path),
            "--jobs-dir",
            str(tmp_path),
            "--report",
            str(report),
            "--agent",
            "goose",
            "--model",
            "m",
            "--agent-kwargs",
            json.dumps({"reasoning_effort": "high"}),
        ]
    )

    assert seen["agent_kwargs"] == {"reasoning_effort": "high"}
    assert seen["agent_env"] == {"K": "v"}


def test_a_cancel_while_the_tail_starts_stops_it_before_the_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cancel landing while the tail starts finds no handle to forward to; before,
    the supervisor then waited out the whole tail, spending the presser's credential."""

    def tail(command: list[str], real_popen: Any, **kwargs: Any) -> Any:
        """Start a tail that would run 20 s, then cancel before the handle returns."""
        started = real_popen(
            [sys.executable, "-c", "import time; time.sleep(20)"], **kwargs
        )
        os.kill(os.getpid(), signal.SIGTERM)
        return started

    previous = signal.getsignal(signal.SIGTERM)
    began = time.monotonic()
    try:
        _run_supervisor(tmp_path, monkeypatch, tail)
    finally:
        signal.signal(signal.SIGTERM, previous)

    assert time.monotonic() - began < 10
    assert (tmp_path / "exit_code").read_text().strip() == str(128 + signal.SIGTERM)


def test_a_cancel_kills_a_running_tail_that_ignores_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The tail's wait has no deadline: a stop it ignores must still end in SIGKILL."""
    grace = "ge_cli_core.harbor.supervisor._PROCESS_GROUP_GRACE_SECONDS"
    monkeypatch.setattr(grace, 0.2)
    stubborn = (
        "import os, signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "os.kill(os.getppid(), signal.SIGTERM); time.sleep(5)"
    )

    def tail(command: list[str], real_popen: Any, **kwargs: Any) -> Any:
        """Start a tail that asks its supervisor to stop, then ignores the stop."""
        return real_popen([sys.executable, "-c", stubborn], **kwargs)

    previous = [signal.getsignal(n) for n in (signal.SIGTERM, signal.SIGALRM)]
    began = time.monotonic()
    try:
        _run_supervisor(tmp_path, monkeypatch, tail)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGTERM, previous[0])
        signal.signal(signal.SIGALRM, previous[1])

    assert time.monotonic() - began < 4
    assert (tmp_path / "exit_code").read_text().strip() == str(128 + signal.SIGTERM)


def test_the_running_tail_is_the_runtime_record_the_worker_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The worker cancels only spend this record proves live; before, it still named
    Harbor's exited group, so a cancel during analyze or check was deferred."""
    seen = tmp_path / "seen"
    probe = (
        "import pathlib; from ge_core.harbor_runtime import runtime_state; "
        f"pathlib.Path({str(seen)!r}).write_text("
        f"runtime_state(pathlib.Path({str(tmp_path / 'runtime.json')!r})).value)"
    )

    def tail(command: list[str], real_popen: Any, **kwargs: Any) -> Any:
        """Run the probe in the tail's place, under the same interpreter."""
        target = command.index("ge_core.harbor_checks") - 1
        return real_popen([*command[:target], "-c", probe], **kwargs)

    code, _ = _run_supervisor(tmp_path, monkeypatch, tail, durable=True)

    assert code == 0
    assert seen.read_text() == RuntimeState.ACTIVE.value


def _tail_that_cannot_fork(command: list[str], real_popen: Any, **kwargs: Any) -> Any:
    """Popen itself fails, as when the machine cannot fork."""
    raise OSError("fork failed: Cannot allocate memory")


def _tail_gone_before_its_env(
    command: list[str], real_popen: Any, **kwargs: Any
) -> Any:
    """A tail that exits before reading stdin, so writing its env breaks the pipe."""
    process = real_popen([sys.executable, "-c", "pass"], **kwargs)
    process.wait()
    return process


@pytest.mark.parametrize(
    ("tail", "logged"),
    [
        (_tail_that_cannot_fork, "Harbor checks tail did not start: OSError"),
        (_tail_gone_before_its_env, None),
    ],
)
def test_a_tail_that_fails_to_start_still_leaves_harbor_its_exit_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tail: Any, logged: str | None
) -> None:
    """Without the exit code the worker never finishes a run Harbor completed."""
    code, _ = _run_supervisor(tmp_path, monkeypatch, tail)

    assert code == 0
    assert (tmp_path / "exit_code").read_text() == "0"
    if logged is not None:
        assert logged in (tmp_path / "harbor.log").read_text()


def test_tail_cli_writes_the_report_and_reads_env_only_from_stdin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tail cli writes the report and reads env only from stdin."""
    seen: dict[str, Any] = {}

    def fake_tail(**kwargs: Any) -> dict[str, Any]:
        """Record the tail's arguments and return a clean report."""
        seen.update(kwargs)
        return _report()

    monkeypatch.setattr(harbor_checks, "run_tail", fake_tail)
    monkeypatch.setattr(sys, "stdin", __import__("io").StringIO('{"K": "v"}'))
    report = tmp_path / REPORT_FILE

    assert (
        harbor_checks.main(
            [
                "--task",
                str(tmp_path),
                "--trials",
                str(tmp_path),
                "--jobs-dir",
                str(tmp_path / "c"),
                "--report",
                str(report),
                "--agent",
                "claude-code",
                "--model",
                "m",
            ]
        )
        == 0
    )

    assert seen["agent_env"] == {"K": "v"}
    assert json.loads(report.read_text()) == _report()


def test_a_stop_unwinds_the_tails_harbor_job_as_harbor_run_does(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SIGTERM used to kill the tail outright, leaving its job's containers behind."""
    cleaned: list[str] = []

    async def job() -> None:
        """A Harbor job stopped mid-trial, whose `finally` is its container teardown."""
        try:
            os.kill(os.getpid(), signal.SIGTERM)
            await asyncio.sleep(0.5)
        finally:
            cleaned.append("torn down")

    monkeypatch.setattr(harbor_checks, "run_tail", lambda **_: asyncio.run(job()))
    monkeypatch.setattr(sys, "stdin", io.StringIO("{}"))
    args = ["--task", "--trials", "--jobs-dir", "--report"]
    argv = [part for flag in args for part in (flag, str(tmp_path / flag[2:]))]
    # A handler that does nothing, so a tail with none fails here and not in pytest.
    signal.signal(signal.SIGTERM, lambda *_: None)
    with pytest.raises(KeyboardInterrupt):
        harbor_checks.main([*argv, "--agent", "claude-code", "--model", "m"])

    assert cleaned == ["torn down"]
