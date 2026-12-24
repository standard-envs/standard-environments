"""The local validity gate: outcome vocabulary, void handling, and the pin.

None of this needs Harbor. What it does need is to agree with the server, and
the way it is written to guarantee that is by driving `ge_core`'s own
`gate_outcome` through `LocalGate` -- so a test here that passes and a gate row
there that disagrees is impossible by construction rather than by convention.
The real `harbor run` half lives in `test_harbor_loop.py` behind the `harbor`
marker.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from ge_cli import _gate, _harbor
from ge_cli import main as main_module
from ge_cli._gate import LocalGate, RungResult
from ge_cli.main import app
from ge_cli_core.harbor import pin as pin_module
from ge_cli_core.harbor.errors import classify_exception
from ge_cli_core.harbor.pin import PinUnreadable
from ge_core.models.task import GateError, GateOutcome, GateRung

runner = CliRunner()

NOW = datetime(2026, 8, 17, tzinfo=UTC)


def _rung(rung: GateRung, reward: float | None, exceptions: int | None = 0, **kw):
    return RungResult(rung=rung, reward=reward, exceptions=exceptions, **kw)


def _gate_for(nop, oracle, **kw) -> LocalGate:
    return LocalGate(
        nop=nop,
        oracle=oracle,
        canary_present=kw.pop("canary_present", True),
        schema_valid=kw.pop("schema_valid", True),
        quality_check_passed=kw.pop("quality_check_passed", True),
        checked_at=kw.pop("checked_at", NOW),
        **kw,
    )


# --- the four SPEC 8.4b outcomes --------------------------------------------


def test_a_clean_ladder_is_passing():
    gate = _gate_for(_rung(GateRung.NOP, 0.0), _rung(GateRung.ORACLE, 1.0))
    assert gate.outcome is GateOutcome.PASSING
    assert gate.passed and gate.satisfied
    assert "gradeable" in gate.meaning


def test_a_scoring_nop_says_the_task_measures_nothing():
    gate = _gate_for(_rung(GateRung.NOP, 0.5), RungResult(rung=GateRung.ORACLE))
    assert gate.outcome is GateOutcome.NOP_POSITIVE
    assert "not measuring anything" in gate.meaning


def test_an_oracle_below_one_says_the_reference_solution_fails():
    gate = _gate_for(_rung(GateRung.NOP, 0.0), _rung(GateRung.ORACLE, 0.0))
    assert gate.outcome is GateOutcome.ORACLE_BELOW_ONE
    assert "reference solution" in gate.meaning


def test_a_rung_that_produced_no_reward_file_is_void_not_a_zero():
    """The distinction the old rendering destroyed (`main.py` pre-011).

    A void trial reported as `run failed: ...` under a red FAIL mark reads, to
    anyone scanning output, as a score of zero. The reward must stay NULL and
    the outcome must be `void`.
    """
    gate = _gate_for(
        _rung(GateRung.NOP, 0.0),
        RungResult(
            rung=GateRung.ORACLE,
            exceptions=1,
            error=GateError.REWARD_FILE_MISSING,
            detail="no reward.json",
        ),
    )
    assert gate.outcome is GateOutcome.VOID
    assert gate.document()["oracle_reward"] is None
    assert gate.document()["gate_error"] == "reward_file_missing"
    assert "void, not failed" in gate.meaning


def test_void_outranks_a_nop_that_also_scored():
    """Precedence is `GATE_OUTCOME_PRECEDENCE`'s, not this module's."""
    gate = _gate_for(
        _rung(GateRung.NOP, None, exceptions=1, error=GateError.IMAGE_UNRESOLVABLE),
        RungResult(rung=GateRung.ORACLE),
    )
    assert gate.outcome is GateOutcome.VOID


def test_skipping_the_runs_reports_not_run_rather_than_a_verdict():
    gate = LocalGate(
        canary_present=True, schema_valid=True, skipped=frozenset({"runs"})
    )
    assert gate.outcome is GateOutcome.NOT_RUN


# --- skipped is not passed ---------------------------------------------------


def test_a_skipped_quality_check_cannot_be_passing_but_does_not_fail_the_exit():
    """The one place `passed` and the exit code part company.

    `passed` is the database's five-of-five answer and `--json` reports it
    unchanged, so CI and the server read one number. The exit code is the
    laptop's question -- did anything I asked for fail -- and a check the
    operator skipped did not.
    """
    gate = _gate_for(
        _rung(GateRung.NOP, 0.0),
        _rung(GateRung.ORACLE, 1.0),
        quality_check_passed=False,
        skipped=frozenset({"quality"}),
    )
    assert gate.outcome is GateOutcome.CHECKS_FAILED
    assert gate.passed is False
    assert gate.satisfied is True
    assert "skipped check is not a passed one" in gate.meaning


def test_a_quality_check_that_actually_failed_fails_the_exit():
    gate = _gate_for(
        _rung(GateRung.NOP, 0.0),
        _rung(GateRung.ORACLE, 1.0),
        quality_check_passed=False,
    )
    assert gate.outcome is GateOutcome.CHECKS_FAILED
    assert gate.satisfied is False


def test_a_skipped_check_does_not_hide_an_executed_structure_failure():
    gate = _gate_for(
        _rung(GateRung.NOP, 0.0),
        _rung(GateRung.ORACLE, 1.0),
        schema_valid=False,
        quality_check_passed=False,
        skipped=frozenset({"quality"}),
    )
    assert gate.outcome is GateOutcome.CHECKS_FAILED
    assert "structural or profile validation failed" in gate.meaning
    assert "was skipped" not in gate.meaning


def test_skipped_runs_still_name_a_missing_canary():
    gate = LocalGate(
        canary_present=False,
        schema_valid=True,
        skipped=frozenset({"runs", "quality"}),
    )
    assert gate.outcome is GateOutcome.NOT_RUN
    assert "instruction canary is missing" in gate.meaning


# --- the JSON contract -------------------------------------------------------


def test_the_json_document_carries_every_field_the_api_stores():
    """`--json` is 009's read model, so CI and the server share a vocabulary."""
    gate = _gate_for(_rung(GateRung.NOP, 0.0), _rung(GateRung.ORACLE, 1.0))
    document = gate.document()
    for key in (
        "outcome",
        "passed",
        "nop_reward",
        "oracle_reward",
        "nop_exceptions",
        "oracle_exceptions",
        "gate_error",
        "gate_error_detail",
        "canary_present",
        "schema_valid",
        "quality_check_passed",
        "quality_check_notes",
        "checked_at",
    ):
        assert key in document, key
    # The acceptance's rollup, beside the per-rung counts rather than instead
    # of them: "which rung voided" is the question an author actually has.
    assert document["exceptions"] == 0
    assert json.loads(json.dumps(document))["outcome"] == "passing"


def test_json_mode_prints_only_json(tmp_path: Path, monkeypatch):
    """CI parses stdout, so a colour block in front of it is a broken contract."""
    monkeypatch.setattr(
        _gate,
        "run_ladder",
        lambda task_dir, **_kwargs: (
            _rung(GateRung.NOP, 0.0),
            _rung(GateRung.ORACLE, 1.0),
            NOW,
        ),
    )
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    result = runner.invoke(
        app, ["task", "validate", str(task_dir), "--skip-quality", "--json"]
    )
    document = json.loads(result.output)
    assert document["nop_reward"] == 0.0
    assert document["oracle_reward"] == 1.0


def test_task_validate_passes_the_judge_effort_to_the_ladder(
    tmp_path: Path, monkeypatch
):
    """--judge-effort reaches the ladder from task validate, as it does from push."""
    seen: dict = {}

    def ladder(task_dir, **kwargs):
        """Record the ladder's options and pass both rungs."""
        seen.update(kwargs)
        return _rung(GateRung.NOP, 0.0), _rung(GateRung.ORACLE, 1.0), NOW

    monkeypatch.setattr(_gate, "run_ladder", ladder)
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    runner.invoke(
        app,
        [
            "task",
            "validate",
            str(task_dir),
            "--skip-quality",
            "--json",
            "--judge",
            "agy",
            "--judge-model",
            "gemini-3.6-flash",
            "--judge-effort",
            "low",
        ],
    )
    assert (seen["judge"], seen["model"], seen["effort"]) == (
        "agy",
        "gemini-3.6-flash",
        "low",
    )


def _fake_quality_report(monkeypatch, report: dict | None):
    def fake(*args: str, **_kwargs: object):
        if report is not None and "--jobs-dir" in args:
            jobs_dir = Path(args[args.index("--jobs-dir") + 1])
            job_name = args[args.index("--job-name") + 1]
            output = jobs_dir / job_name
            output.mkdir(parents=True)
            (output / "check_report.json").write_text(json.dumps(report))
        return subprocess.CompletedProcess(
            args, 0, stdout="harbor completed", stderr=""
        )

    monkeypatch.setattr(_harbor, "harbor", fake)


def test_quality_gate_reads_failed_criteria_instead_of_trusting_exit_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _fake_quality_report(
        monkeypatch,
        {
            "results": [
                {
                    "task_name": "demo",
                    "error": None,
                    "checks": {
                        "correctness": {"outcome": "pass", "explanation": "ok"},
                        "robustness": {"outcome": "fail", "explanation": "broken"},
                    },
                }
            ]
        },
    )

    result = main_module._gate_quality(tmp_path, "claude-sonnet-4-6")

    assert not result.ok
    assert result.detail == "failed criteria: robustness"


def test_quality_gate_accepts_pass_and_not_applicable_criteria(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _fake_quality_report(
        monkeypatch,
        {
            "results": [
                {
                    "task_name": "demo",
                    "error": None,
                    "checks": {
                        "correctness": {"outcome": "pass", "explanation": "ok"},
                        "state": {
                            "outcome": "not_applicable",
                            "explanation": "stateless",
                        },
                    },
                }
            ]
        },
    )

    result = main_module._gate_quality(tmp_path, "claude-sonnet-4-6")

    assert result.ok
    assert result.detail == "quality rubric passed"


def test_quality_gate_fails_closed_when_harbor_omits_its_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _fake_quality_report(monkeypatch, None)

    result = main_module._gate_quality(tmp_path, "claude-sonnet-4-6")

    assert not result.ok
    assert result.detail == "quality report is unavailable"


# --- reading a real harbor job directory ------------------------------------


def test_a_trial_exception_is_read_off_harbors_own_result_json(tmp_path: Path):
    """The shape verified against harbor 0.21.0 output, not invented here."""
    trial = tmp_path / "2026-01-01__00-00-00" / "demo__abc"
    trial.mkdir(parents=True)
    (trial / "result.json").write_text(
        json.dumps(
            {
                "id": "t1",
                "exception_info": {
                    "exception_type": "FileNotFoundError",
                    "exception_message": "Solution script not found",
                },
            }
        )
    )
    thrown = _gate._trial_exception(trial)
    assert thrown is not None
    assert thrown.exception_type == "FileNotFoundError"
    assert thrown.detail == "FileNotFoundError: Solution script not found"


def test_a_clean_trial_reports_no_exception(tmp_path: Path):
    trial = tmp_path / "job" / "demo__abc"
    trial.mkdir(parents=True)
    (trial / "result.json").write_text(json.dumps({"id": "t1", "exception_info": None}))
    assert _gate._trial_exception(trial) is None


def test_a_step_exception_cannot_replace_the_clean_trial_exception(tmp_path: Path):
    trial = tmp_path / "job" / "demo__abc"
    step = trial / "steps" / "analyze"
    step.mkdir(parents=True)
    (trial / "result.json").write_text(json.dumps({"id": "t1", "exception_info": None}))
    (step / "result.json").write_text(
        json.dumps(
            {
                "exception_info": {
                    "exception_type": "HandledStepError",
                    "exception_message": "step recovered",
                }
            }
        )
    )

    assert _gate._trial_exception(trial) is None


def _fake_harbor_artifacts(
    monkeypatch: pytest.MonkeyPatch,
    *,
    reward: object | None = None,
    reward_text: str | None = None,
    reward_txt: str | None = None,
    reward_errors: object | None = None,
    exception_type: str | None = None,
    exception_message: str = "",
    agent: str | None = None,
) -> None:
    """Patch Harbor's run to write one trial's verifier files and result.json, with
    `agent` as the result's agent name when given."""

    def fake(**kwargs: object):
        jobs_dir = Path(str(kwargs["jobs_dir"]))
        trial = jobs_dir / "job" / "demo__trial"
        verifier = trial / "verifier"
        verifier.mkdir(parents=True)
        if reward_text is not None:
            (verifier / "reward.json").write_text(reward_text)
        elif reward is not None:
            (verifier / "reward.json").write_text(json.dumps(reward))
        if reward_txt is not None:
            (verifier / "reward.txt").write_text(reward_txt)
        if reward_errors is not None:
            (verifier / "reward-errors.json").write_text(json.dumps(reward_errors))
        (trial / "result.json").write_text(
            json.dumps(
                {
                    "agent_info": {"name": agent} if agent else None,
                    "exception_info": (
                        {
                            "exception_type": exception_type,
                            "exception_message": exception_message,
                        }
                        if exception_type
                        else None
                    ),
                }
            )
        )
        # Newer job-level result documents have no verifier directory of their
        # own; the CLI must still resolve the trial sidecar below them.
        (trial.parent / "result.json").write_text(json.dumps({"stats": {}}))
        return subprocess.CompletedProcess([], 0, "", "")

    monkeypatch.setattr(_harbor, "secure_gate_run", fake)


def test_terminal_dimension_error_voids_numeric_survivors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _fake_harbor_artifacts(
        monkeypatch,
        reward={"programmatic": 1.0},
        reward_errors={
            "judged": {
                "status": "errored",
                "kind": "llm",
                "error": "RateLimitError: provider overloaded",
                "attempts": 3,
            }
        },
    )

    rung = _gate.run_rung(tmp_path, GateRung.ORACLE)

    assert rung.reward is None
    assert rung.exceptions == 1
    assert rung.error is GateError.JUDGE_UNAVAILABLE
    assert "judged" in (rung.detail or "")
    assert "3 attempt" in (rung.detail or "")


def test_a_reward_txt_trial_is_scored_not_void(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A verifier that writes only Harbor's reward.txt is scored, not void."""
    _fake_harbor_artifacts(monkeypatch, reward_txt="0\n")

    rung = _gate.run_rung(tmp_path, GateRung.NOP)

    assert (rung.reward, rung.exceptions, rung.error) == (0.0, 0, None)


@pytest.mark.parametrize("agent", ["oracle", "claude-code"])
def test_a_non_zero_agent_exit_voids_the_rung_for_every_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, agent: str
):
    """Harbor 0.28 records the oracle's non-zero `solve.sh` exit as it does any agent's,
    and the gate reports it as an error whatever the verifier scored."""
    _fake_harbor_artifacts(
        monkeypatch,
        reward={"reward": 1.0},
        exception_type="NonZeroAgentExitCodeError",
        exception_message="Oracle solution exited with code 3",
        agent=agent,
    )

    rung = _gate.run_rung(tmp_path, GateRung.ORACLE)

    assert (rung.exceptions, rung.error) == (1, GateError.HARNESS_ERROR)


def test_gate_auto_consent_uses_only_the_secure_launcher(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", "/trusted/bin:/usr/bin")
    monkeypatch.setenv("OPENAI_API_KEY", "must-not-reach-harbor")
    observed: dict[str, object] = {}

    def fake(**kwargs: object) -> subprocess.CompletedProcess[str]:
        observed.update(kwargs)
        jobs_dir = Path(str(kwargs["jobs_dir"]))
        trial = jobs_dir / "job" / "demo__trial"
        verifier = trial / "verifier"
        verifier.mkdir(parents=True)
        (verifier / "reward.json").write_text('{"reward": 0.0}')
        (trial / "result.json").write_text('{"exception_info": null}')
        return subprocess.CompletedProcess([], 0, "", "")

    monkeypatch.setattr(_harbor, "secure_gate_run", fake)

    rung = _gate.run_rung(tmp_path, GateRung.NOP)

    assert rung.reward == 0.0
    assert observed["rung"] is GateRung.NOP
    assert observed["task_dir"] == tmp_path
    assert "OPENAI_API_KEY" not in _harbor.bootstrap_env()
    assert _harbor.bootstrap_env()["PATH"] == os.environ["PATH"]


def test_direct_harbor_api_refuses_detached_auto_consent() -> None:
    with pytest.raises(ValueError, match="secure_gate_run"):
        _harbor.harbor("run", "--yes", env={"PATH": "/trusted/bin"})


def test_se_starts_harbor_with_its_usage_reports_off(tmp_path: Path) -> None:
    """`se run` and the quality check hand Harbor this process's environment."""
    seen = tmp_path / "telemetry"
    harbor = tmp_path / "harbor"
    harbor.write_text(
        '#!/bin/sh\nprintf %s "${HARBOR_TELEMETRY-unset}" > ' + f"'{seen}'\n"
    )
    harbor.chmod(0o755)

    subprocess.run(
        [sys.executable, "-c", "from ge_cli import _harbor; _harbor.harbor('run')"],
        env={"PATH": str(tmp_path)},
        check=True,
    )

    assert seen.read_text() == "0"


def test_the_gate_keeps_a_telemetry_value_set_on_purpose(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A user who set the variable keeps their value on the gate's Harbor too."""
    monkeypatch.setenv("HARBOR_TELEMETRY", "1")

    assert _harbor.bootstrap_env()["HARBOR_TELEMETRY"] == "1"


def test_free_secure_gate_uses_stock_harbor_with_only_bootstrap_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    task_dir = tmp_path / "task"
    jobs_dir = tmp_path / "jobs"
    task_dir.mkdir()
    jobs_dir.mkdir()
    harbor_binary = tmp_path / "harbor-real"
    harbor_binary.write_text("")
    harbor_link = tmp_path / "harbor"
    harbor_link.symlink_to(harbor_binary)
    monkeypatch.setenv("OPENAI_API_KEY", "ambient-must-not-cross")
    monkeypatch.delenv("HARBOR_TELEMETRY", raising=False)
    monkeypatch.setattr(_harbor, "require", lambda *_args: str(harbor_link))
    observed: dict[str, object] = {}

    def fake_run(
        command: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        observed["command"] = command
        observed["env"] = kwargs["env"]
        config_path = Path(command[command.index("--config") + 1])
        observed["config"] = json.loads(config_path.read_text())
        return subprocess.CompletedProcess(command, 0, "stock output", "")

    monkeypatch.setattr(_harbor, "_run_until_harbor_exits", fake_run)

    result = _harbor.secure_gate_run(
        task_dir=task_dir,
        rung=GateRung.NOP,
        jobs_dir=jobs_dir,
    )

    assert observed["command"] == [
        str(harbor_binary),
        "run",
        "--config",
        str(jobs_dir / ".ge-launch/job.json"),
        "--yes",
    ]
    assert observed["env"] == {"PATH": os.environ["PATH"], "HARBOR_TELEMETRY": "0"}
    assert observed["config"] == {
        "n_attempts": 1,
        "agents": [{"name": "nop"}],
        "tasks": [{"path": str(task_dir)}],
        "jobs_dir": str(jobs_dir),
    }
    assert not (jobs_dir / ".ge-launch/verifier-channel.json").exists()
    assert result.returncode == 0


@pytest.mark.parametrize("launch", ["gate", "run"])
def test_ctrl_c_waits_for_harbor_to_remove_its_containers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, launch: str
) -> None:
    """The terminal interrupts Harbor too; killing it then left its containers."""
    cleaned = tmp_path / "cleaned"
    harbor = tmp_path / "harbor"
    harbor.write_text(
        f"""#!{sys.executable}
import os, pathlib, signal, time
os.kill(os.getppid(), signal.SIGINT)
time.sleep(0.5)
pathlib.Path({str(cleaned)!r}).touch()
"""
    )
    harbor.chmod(0o755)
    (tmp_path / "jobs").mkdir()
    monkeypatch.setattr(_harbor, "require", lambda *_args: str(harbor))
    previous = signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        with pytest.raises(KeyboardInterrupt):
            if launch == "gate":
                _harbor.secure_gate_run(
                    task_dir=tmp_path, rung=GateRung.NOP, jobs_dir=tmp_path / "jobs"
                )
            else:
                _harbor.harbor("run", capture=True)
    finally:
        signal.signal(signal.SIGINT, previous)

    assert cleaned.exists()


@pytest.mark.parametrize("ignores", [False, True])
def test_a_ctrl_c_only_se_got_still_ends_harbor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ignores: bool
) -> None:
    """SIGINT sent to `se` alone misses Harbor: after its grace `se` stops it."""
    cleaned = tmp_path / "cleaned"
    harbor = tmp_path / "harbor"
    handler = "signal.SIG_IGN" if ignores else "stop"
    harbor.write_text(
        f"""#!{sys.executable}
import os, pathlib, signal, sys, time
def stop(*_):
    pathlib.Path({str(cleaned)!r}).touch()
    sys.exit(130)
signal.signal(signal.SIGINT, {handler})
os.kill(os.getppid(), signal.SIGINT)
time.sleep(5)
"""
    )
    harbor.chmod(0o755)
    monkeypatch.setattr(_harbor, "PROCESS_GROUP_GRACE_SECONDS", 0.3)
    monkeypatch.setattr(_harbor, "require", lambda *_args: str(harbor))
    previous = signal.signal(signal.SIGINT, signal.default_int_handler)
    began = time.monotonic()
    try:
        with pytest.raises(KeyboardInterrupt):
            _harbor.harbor("run")
    finally:
        signal.signal(signal.SIGINT, previous)

    assert time.monotonic() - began < 4
    assert cleaned.exists() is not ignores


def test_secure_gate_transports_exact_judge_secret_outside_argv_and_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "sk-local-gate-exact\nline=two"
    source = tmp_path / "judge-source.json"
    source.write_text(
        json.dumps({"env": {"OPENAI_API_KEY": secret}, "unset": ["CODEX_HOME"]})
    )
    source.chmod(0o600)
    task_dir = tmp_path / "task"
    jobs_dir = tmp_path / "jobs"
    task_dir.mkdir()
    jobs_dir.mkdir()
    monkeypatch.setenv("OPENAI_API_KEY", "ambient-must-not-cross")
    monkeypatch.delenv("HARBOR_TELEMETRY", raising=False)
    monkeypatch.setattr(_harbor, "require", lambda *_args: "/usr/bin/true")
    observed: dict[str, object] = {}

    def fake_run(
        command: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        observed["command"] = command
        observed["env"] = kwargs["env"]
        channel_path = Path(command[command.index("--verifier-channel") + 1])
        observed["channel"] = json.loads(channel_path.read_text())
        exit_path = Path(command[command.index("--exit-code") + 1])
        log_path = Path(command[command.index("--log") + 1])
        exit_path.write_text("0")
        log_path.write_text("safe output")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(subprocess, "run", fake_run)

    result = _harbor.secure_gate_run(
        task_dir=task_dir,
        rung=GateRung.ORACLE,
        jobs_dir=jobs_dir,
        judge="codex",
        model="gpt-5.2",
        judge_env_file=source,
    )

    command = observed["command"]
    assert isinstance(command, list)
    assert "--ephemeral" in command
    assert "--job-id" not in command
    assert "--recovery-handle" not in command
    assert "--plugin" not in command
    assert "--plugin-state" not in command
    assert secret not in " ".join(command)
    assert observed["env"] == {"PATH": os.environ["PATH"], "HARBOR_TELEMETRY": "0"}
    assert observed["channel"] == {
        "env": {
            "OPENAI_API_KEY": secret,
            "REWARDKIT_JUDGE": "codex",
            "REWARDKIT_MODEL": "gpt-5.2",
            # No --judge-effort: the launch default (2026-11-10).
            "CODEX_MODEL_EFFORT": "medium",
        },
        "unset": ["CODEX_HOME"],
    }
    assert source.exists()
    assert result.returncode == 0


def test_secure_gate_supervisor_imports_without_platform_packages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A judge rung's supervisor imports with neither `ge_core` nor PyYAML present,
    as in a standalone `ge-cli` install."""
    task_dir = tmp_path / "task"
    jobs_dir = tmp_path / "jobs"
    task_dir.mkdir()
    jobs_dir.mkdir()
    monkeypatch.setattr(_harbor, "require", lambda *_args: "/usr/bin/true")
    real_run = subprocess.run
    observed: dict[str, list[str]] = {}

    def fake_run(
        command: list[str], **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        """Record the supervisor command the gate would launch, without running it."""
        observed["command"] = command
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(subprocess, "run", fake_run)

    _harbor.secure_gate_run(
        task_dir=task_dir,
        rung=GateRung.ORACLE,
        jobs_dir=jobs_dir,
        judge="claude-code",
    )

    command = observed["command"]
    module = command[command.index("-m") + 1]
    probe = (
        "import importlib, sys\n"
        "for name in ('ge_core', 'yaml', 'harbor', 'google', 'ge_api'):\n"
        "    sys.modules[name] = None\n"
        f"importlib.import_module({module!r})\n"
    )
    result = real_run(
        [sys.executable, "-I", "-c", probe],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_secure_gate_refuses_deletion_only_force_value_without_echo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    value = "opaque-force-value"
    source = tmp_path / "judge-source.json"
    source.write_text(json.dumps({"env": {"CLAUDE_FORCE_OAUTH": value}, "unset": []}))
    source.chmod(0o600)
    task_dir = tmp_path / "task"
    jobs_dir = tmp_path / "jobs"
    task_dir.mkdir()
    jobs_dir.mkdir()
    monkeypatch.setattr(_harbor, "require", lambda *_args: "/usr/bin/true")

    with pytest.raises(ValueError, match="CLAUDE_FORCE_OAUTH") as excinfo:
        _harbor.secure_gate_run(
            task_dir=task_dir,
            rung=GateRung.ORACLE,
            jobs_dir=jobs_dir,
            judge_env_file=source,
        )

    assert value not in str(excinfo.value)


def test_malformed_dimension_error_sidecar_matches_servers_reserved_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _fake_harbor_artifacts(
        monkeypatch,
        reward={"programmatic": 1.0},
        reward_errors={"judged": {"status": "errored", "attempts": 3}},
    )

    rung = _gate.run_rung(tmp_path, GateRung.ORACLE)

    assert rung.reward is None
    assert rung.exceptions == 1
    assert rung.error is GateError.VERIFIER_FAILED
    assert "__verifier__" in (rung.detail or "")
    assert "unreadable or malformed" in (rung.detail or "")


@pytest.mark.parametrize("reward_text", ["{not-json", '{"reward": "bad"}'])
def test_malformed_reward_remains_verifier_failure_with_judge_sidecar(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reward_text: str,
):
    _fake_harbor_artifacts(
        monkeypatch,
        reward_text=reward_text,
        reward_errors={
            "judged": {
                "status": "errored",
                "kind": "llm",
                "error": "judge unavailable",
                "attempts": 3,
            }
        },
    )

    rung = _gate.run_rung(tmp_path, GateRung.ORACLE)

    assert rung.reward is None
    assert rung.error is GateError.VERIFIER_FAILED
    assert "reward" in (rung.detail or "")
    assert "judge unavailable" not in (rung.detail or "")


def test_explicit_verifier_dimension_error_is_not_mislabeled_as_judge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _fake_harbor_artifacts(
        monkeypatch,
        reward={"programmatic": 1.0},
        reward_errors={
            "configuration": {
                "status": "errored",
                "kind": "verifier",
                "error": "verifier configuration is invalid",
                "attempts": 0,
            }
        },
    )

    rung = _gate.run_rung(tmp_path, GateRung.ORACLE)

    assert rung.reward is None
    assert rung.error is GateError.VERIFIER_FAILED


@pytest.mark.parametrize(
    "kind",
    ["programmatic", "aggregate", "pending", None, [], {}],
    ids=["programmatic", "aggregate", "pending", "missing", "list", "object"],
)
def test_only_judge_kinds_are_classified_as_judge_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: object
):
    outcome: dict[str, object] = {
        "status": "errored",
        "error": "dimension did not produce trustworthy evidence",
        "attempts": 0,
    }
    if kind is not None:
        outcome["kind"] = kind
    _fake_harbor_artifacts(
        monkeypatch,
        reward={"programmatic": 1.0},
        reward_errors={"configuration": outcome},
    )

    rung = _gate.run_rung(tmp_path, GateRung.ORACLE)

    assert rung.reward is None
    assert rung.error is GateError.VERIFIER_FAILED


def test_mixed_judge_and_verifier_errors_fail_closed_deterministically(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _fake_harbor_artifacts(
        monkeypatch,
        reward={"programmatic": 1.0},
        reward_errors={
            "a-judge": {
                "status": "errored",
                "kind": "llm",
                "error": "judge unavailable",
                "attempts": 3,
            },
            "z-verifier": {
                "status": "errored",
                "kind": "programmatic",
                "error": "programmatic verifier crashed",
                "attempts": 0,
            },
        },
    )

    rung = _gate.run_rung(tmp_path, GateRung.ORACLE)

    assert rung.error is GateError.VERIFIER_FAILED
    assert "z-verifier" in (rung.detail or "")


def test_cli_reader_collects_root_and_namespaced_step_errors(tmp_path: Path):
    trial = tmp_path / "job" / "demo__trial"
    root = trial / "verifier/reward-errors.json"
    root.parent.mkdir(parents=True)
    root.write_text(
        json.dumps(
            {
                "root": {
                    "status": "errored",
                    "kind": "llm",
                    "error": "root failure",
                    "attempts": 1,
                }
            }
        )
    )
    step = trial / "steps/analyze/verifier/reward-errors.json"
    step.parent.mkdir(parents=True)
    step.write_text(
        json.dumps(
            {
                "judged": {
                    "status": "errored",
                    "kind": "llm",
                    "error": "step failure",
                    "attempts": 2,
                }
            }
        )
    )
    # A step may carry its own result document. It is still not the trial root:
    # the collector must see and namespace every sibling step from above it.
    (step.parent.parent / "result.json").write_text(
        json.dumps({"step_name": "analyze"})
    )
    (trial / "result.json").write_text(json.dumps({"exception_info": None}))
    (trial.parent / "result.json").write_text(json.dumps({"stats": {}}))

    errors = _harbor.read_reward_errors(tmp_path)

    assert set(errors) == {"root", "analyze/judged"}


@pytest.mark.parametrize(
    "reward_text",
    [
        "{not-json",
        "{}",
        "[]",
        '{"reward": "not-a-number"}',
        '{"reward": 1.0, "note": "mixed invalid value"}',
    ],
)
def test_bad_reward_file_is_a_structured_json_void(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reward_text: str
):
    _fake_harbor_artifacts(monkeypatch, reward_text=reward_text)

    def ladder(task_dir: Path, **_kwargs: object):
        return (
            _gate.run_rung(task_dir, GateRung.NOP),
            RungResult(rung=GateRung.ORACLE),
            NOW,
        )

    monkeypatch.setattr(_gate, "run_ladder", ladder)
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    result = runner.invoke(
        app, ["task", "validate", str(task_dir), "--skip-quality", "--json"]
    )

    document = json.loads(result.output)
    assert result.exit_code == 1
    assert document["outcome"] == "void"
    assert document["nop_reward"] is None
    assert document["gate_error"] == "verifier_failed"


def test_unreadable_reward_file_has_a_typed_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    reward = tmp_path / "reward.json"
    reward.write_text('{"reward": 1.0}')
    original = _harbor.read_confined_text

    def unreadable(path: Path, *args, **kwargs):
        if path == reward:
            raise PermissionError("permission denied")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(_harbor, "read_confined_text", unreadable)
    with pytest.raises(_harbor.InvalidRewardFile, match="permission denied"):
        _harbor.read_reward(tmp_path)


def test_unreadable_reward_file_is_a_structured_json_void(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _fake_harbor_artifacts(monkeypatch, reward={"reward": 1.0})
    original = _harbor.read_confined_text

    def unreadable(path: Path, *args, **kwargs):
        if path.name == "reward.json":
            raise PermissionError("permission denied")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(_harbor, "read_confined_text", unreadable)

    def ladder(task_dir: Path, **_kwargs: object):
        return (
            _gate.run_rung(task_dir, GateRung.NOP),
            RungResult(rung=GateRung.ORACLE),
            NOW,
        )

    monkeypatch.setattr(_gate, "run_ladder", ladder)
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    result = runner.invoke(
        app, ["task", "validate", str(task_dir), "--skip-quality", "--json"]
    )

    document = json.loads(result.output)
    assert result.exit_code == 1
    assert document["outcome"] == "void"
    assert document["gate_error"] == "verifier_failed"
    assert "permission denied" in document["gate_error_detail"]


def test_exception_classification_uses_type_not_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _fake_harbor_artifacts(
        monkeypatch,
        exception_type="FileNotFoundError",
        exception_message="authentication policy file is missing",
    )

    rung = _gate.run_rung(tmp_path, GateRung.ORACLE)

    assert rung.error is GateError.HARNESS_ERROR
    assert "authentication policy" in (rung.detail or "")


@pytest.mark.parametrize(
    ("thrown", "code"),
    [
        ("RewardFileNotFoundError", GateError.REWARD_FILE_MISSING),
        ("ImagePullError", GateError.IMAGE_UNRESOLVABLE),
        ("JudgeUnavailable", GateError.JUDGE_UNAVAILABLE),
        ("TrialTimeoutError", GateError.TIMEOUT),
        ("FileNotFoundError", GateError.HARNESS_ERROR),
    ],
)
def test_the_cli_classifies_exceptions_with_the_servers_taxonomy(thrown, code):
    """One table in `ge-core`, so a failure gets one code wherever it is seen."""
    assert classify_exception(thrown) is code


# --- the harbor pin ----------------------------------------------------------


def test_the_pin_is_read_from_ge_cores_own_metadata():
    """002's grep-uniqueness rule, restated for the git shape (ticket 125).

    The invariant is that the pinned thing is written down in exactly one
    place, not that it is spelled `harbor==`. What the metadata reports has to
    appear verbatim in the pyproject either way.
    """
    import re

    from ge_cli_core.harbor.pin import harbor_pin

    pin = harbor_pin()
    declared = (
        Path(__file__).parents[2] / "packages" / "ge-core" / "pyproject.toml"
    ).read_text()
    if pin.kind == "version":
        assert declared.count(f"harbor=={pin.version}") == 1
        return
    # The commit appears once per pinned distribution -- `harbor` and
    # `harbor-rewardkit`, whose `agy` judge backend lives in the same tree.
    # "Written down once" therefore becomes "one *value* written down", which
    # is the invariant that was ever load-bearing: two SHAs here would be two
    # Harbors in one run.
    assert set(re.findall(r"\b[0-9a-f]{40}\b", declared)) == {pin.commit}


@pytest.mark.parametrize(
    ("requirement", "expected"),
    [
        ("harbor==0.21.0; extra == 'harbor'", "0.21.0"),
        ('harbor==0.21.0; extra=="harbor"', "0.21.0"),
        ("Harbor == 0.21.0 ; extra  ==  'Harbor'", "0.21.0"),
    ],
)
def test_pin_parser_accepts_equivalent_metadata_spacing_and_spelling(
    monkeypatch: pytest.MonkeyPatch, requirement: str, expected: str
):
    monkeypatch.setattr(pin_module, "requires", lambda _distribution: [requirement])
    monkeypatch.setattr(pin_module, "version", lambda _distribution: expected)
    assert pin_module.pinned_harbor_version() == expected


def test_doctor_fails_when_the_installed_harbor_is_not_the_pinned_one(monkeypatch):
    """`se doctor` has to say *which* harbor, not merely that there is one.

    Our `tasks.digest` reimplements Harbor's content-digest algorithm (002), so
    an unpinned Harbor stops trials resolving to tasks with no error anywhere.
    """
    from ge_cli_core.harbor.pin import HarborPin

    # A *version* pin, because a version comparison is what this test is about;
    # under a git pin the printed version says nothing (a fork prints its base).
    monkeypatch.setattr(
        main_module, "harbor_pin", lambda: HarborPin("version", "9.9.9", None, None)
    )
    monkeypatch.setattr(main_module, "pinned_harbor_version", lambda: "9.9.9")
    finding = main_module._check_harbor_version()
    assert finding.ok is False
    assert "9.9.9" in finding.detail


def test_doctor_catches_a_matching_version_over_the_wrong_commit(monkeypatch, tmp_path):
    """The drift that ran silently for a whole trial before this existed.

    The binary on PATH is a *different installation* from the importable
    distribution, and it is what actually executes trials
    (`RunnerSettings.harbor_bin` defaults to plain `"harbor"`). Observed live: a
    `uv tool` install of upstream 0.21.0 on PATH while the venv held the fork.
    Every version comparison said "matches" -- a fork's `--version` prints its
    upstream base, so the version could never have caught it.
    """
    from ge_cli_core.harbor.pin import HarborPin

    sha = "a" * 40
    binary = tmp_path / "harbor"
    binary.write_text("#!/nonexistent/python\n")
    monkeypatch.setattr(
        main_module, "harbor_pin", lambda: HarborPin("git", None, "https://x/y", sha)
    )
    monkeypatch.setattr(main_module, "pinned_harbor_version", lambda: "0.21.0")
    monkeypatch.setattr(main_module, "installed_harbor_commit", lambda: sha)
    monkeypatch.setattr(main_module.shutil, "which", lambda _n: str(binary))
    monkeypatch.setattr(
        main_module.subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(stdout="0.21.0", stderr="", returncode=0),
        raising=False,
    )
    # The PATH binary is not a git install -- exactly the upstream tool case.
    monkeypatch.setattr(main_module, "_harbor_commit_of", lambda _p: None)

    finding = main_module._check_harbor_version()

    assert finding.ok is False
    assert "not a git install" in finding.detail
    assert "GE_RUNNER__HARBOR_BIN" in finding.detail


def test_doctor_reports_every_disagreement_not_just_the_first(monkeypatch, tmp_path):
    """A git pin still compares versions; a version mismatch still shows the SHA.

    Returning on the first mismatch sends someone to fix half the problem and
    re-run. All three installations are checked before anything is reported.
    """
    from ge_cli_core.harbor.pin import HarborPin

    sha = "c" * 40
    binary = tmp_path / "harbor"
    binary.write_text("#!/nonexistent/python\n")
    monkeypatch.setattr(
        main_module, "harbor_pin", lambda: HarborPin("git", None, "https://x/y", sha)
    )
    monkeypatch.setattr(main_module, "pinned_harbor_version", lambda: "0.21.0")
    # Every one of the three disagrees.
    monkeypatch.setattr(main_module, "installed_harbor_commit", lambda: "d" * 40)
    monkeypatch.setattr(main_module.shutil, "which", lambda _n: str(binary))
    monkeypatch.setattr(
        main_module.subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(stdout="0.20.0", stderr="", returncode=0),
        raising=False,
    )
    monkeypatch.setattr(main_module, "_harbor_commit_of", lambda _p: "e" * 40)

    finding = main_module._check_harbor_version()

    assert finding.ok is False
    # Both commit facts surface together rather than the first one short-
    # circuiting the second. The printed version is deliberately not compared
    # under a git pin -- a fork prints its upstream base.
    assert "importable harbor module" in finding.detail
    assert "d" * 40 in finding.detail
    assert "e" * 40 in finding.detail


def test_doctor_passes_when_the_path_binary_is_the_pinned_commit(monkeypatch, tmp_path):
    from ge_cli_core.harbor.pin import HarborPin

    sha = "b" * 40
    binary = tmp_path / "harbor"
    binary.write_text("#!/nonexistent/python\n")
    monkeypatch.setattr(
        main_module, "harbor_pin", lambda: HarborPin("git", None, "https://x/y", sha)
    )
    monkeypatch.setattr(main_module, "pinned_harbor_version", lambda: "0.21.0")
    monkeypatch.setattr(main_module, "installed_harbor_commit", lambda: sha)
    monkeypatch.setattr(main_module.shutil, "which", lambda _n: str(binary))
    monkeypatch.setattr(
        main_module.subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(stdout="0.21.0", stderr="", returncode=0),
        raising=False,
    )
    monkeypatch.setattr(main_module, "_harbor_commit_of", lambda _p: sha)

    assert main_module._check_harbor_version().ok is True


def test_harbor_commit_of_reads_the_binarys_own_interpreter(tmp_path):
    """A console script's shebang names the environment it runs in."""
    import sys

    from ge_cli_core.harbor.pin import harbor_pin

    script = tmp_path / "harbor"
    script.write_text(f"#!{sys.executable}\n")
    # A fabricated console script pointing at *this* interpreter reports this
    # environment's harbor -- which is the pinned fork. That is the whole
    # mechanism: the shebang, not the file's location, decides the answer.
    pin = harbor_pin()
    if pin.kind == "git":
        assert main_module._harbor_commit_of(str(script)) == pin.commit

    # Unreadable, missing, and non-script paths all fail closed.
    assert main_module._harbor_commit_of(str(tmp_path / "missing")) is None

    no_shebang = tmp_path / "plain"
    no_shebang.write_text("not a script\n")
    assert main_module._harbor_commit_of(str(no_shebang)) is None


_PROBE_SITECUSTOMIZE = """
import sys
from pathlib import Path
from types import SimpleNamespace
if {block_ge_core!r}:
    class _NoGeCore:
        def find_spec(self, name, path=None, target=None):
            if name.split(".")[0] in ("ge_core", "ge_cli_core"):
                raise ImportError(name)
    sys.meta_path.insert(0, _NoGeCore())
    import importlib.metadata
    vcs = Path({vcs_record!r}).read_text()
    importlib.metadata.distribution = lambda _name: SimpleNamespace(
        read_text={{"direct_url.json": vcs}}.get
    )
else:
    import ge_cli_core.harbor.pin as pin
    record = Path({record!r}).read_text()
    pin.distribution = lambda _name: SimpleNamespace(
        read_text={{"direct_url.json": record}}.get
    )
    pin.WHEEL_MANIFEST_PATH = Path({manifest!r})
"""


def _wheel_installed_interpreter(tmp_path, monkeypatch, *, block_ge_core=False):
    """A `harbor` script whose interpreter sees a prod-shaped wheel install proven for
    `c` * 40, or, with ge-core and ge-cli-core hidden, a git install for `d` * 40."""
    import hashlib
    import sys

    from ge_cli_core.harbor.pin import HarborPin, write_wheel_manifest

    wheel = tmp_path / "stage" / "harbor-0.22.0-py3-none-any.whl"
    wheel.parent.mkdir()
    wheel.write_bytes(b"harbor wheel")
    digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
    record = tmp_path / "direct_url.json"
    # pip's record for `pip install /stage/<wheel>`, as prod's ge-api-1 holds it.
    record.write_text(
        json.dumps(
            {
                "archive_info": {
                    "hash": f"sha256={digest}",
                    "hashes": {"sha256": digest},
                },
                "url": f"file:///stage/{wheel.name}",
            }
        )
    )
    fork = HarborPin(kind="git", version=None, url="https://x.invalid", commit="c" * 40)
    manifest = write_wheel_manifest(fork, [wheel], tmp_path)
    vcs_record = tmp_path / "vcs_direct_url.json"
    # uv's record for a git install, which a `uv tool` Harbor without ge-core holds.
    vcs_record.write_text(
        json.dumps({"url": "https://x.invalid", "vcs_info": {"commit_id": "d" * 40}})
    )
    site = tmp_path / "site"
    site.mkdir()
    (site / "sitecustomize.py").write_text(
        _PROBE_SITECUSTOMIZE.format(
            block_ge_core=block_ge_core,
            record=str(record),
            manifest=str(manifest),
            vcs_record=str(vcs_record),
        )
    )
    monkeypatch.setenv("PYTHONPATH", str(site))
    script = tmp_path / "harbor"
    script.write_text(f"#!{sys.executable}\n")
    return script


def test_harbor_commit_of_reports_a_proven_wheel_install(tmp_path, monkeypatch):
    """Images install Harbor from a wheel; the probe must ask pin.py, not vcs_info."""
    script = _wheel_installed_interpreter(tmp_path, monkeypatch)

    assert main_module._harbor_commit_of(str(script)) == "c" * 40


def test_harbor_commit_of_falls_back_to_vcs_info_without_ge_core(tmp_path, monkeypatch):
    """A `uv tool` Harbor has no ge-core or ge-cli-core; its own `direct_url.json`
    still answers."""
    script = _wheel_installed_interpreter(tmp_path, monkeypatch, block_ge_core=True)

    assert main_module._harbor_commit_of(str(script)) == "d" * 40


def test_doctor_says_so_when_the_pin_itself_cannot_be_read(monkeypatch):
    def explode() -> str:
        raise PinUnreadable("ge-core declares no `harbor` extra")

    monkeypatch.setattr(main_module, "pinned_harbor_version", explode)
    finding = main_module._check_harbor_version()
    assert finding.ok is False
    assert "cannot read the pin" in finding.detail


def test_doctor_fails_when_a_present_tool_cannot_run(monkeypatch):
    monkeypatch.setattr(
        main_module,
        "_check_harbor_version",
        lambda: main_module.Finding("harbor", True, "0.21.0"),
    )
    monkeypatch.setattr(main_module.shutil, "which", lambda tool: f"/tools/{tool}")
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_args, **_kwargs: subprocess.CompletedProcess(
            args=[], returncode=1, stdout="", stderr="broken import"
        ),
    )

    result = runner.invoke(app, ["doctor"])

    assert result.exit_code == 1
    assert "broken import" in result.output


@pytest.mark.parametrize(
    ("judge", "model", "effort", "selector"),
    [
        ("agy", "gemini-3.6-flash", "low", "AGY_MODEL_EFFORT"),
        ("codex", "gpt-5.4", "high", "CODEX_MODEL_EFFORT"),
    ],
)
def test_secure_gate_sends_the_judges_effort_as_its_own_selector(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    judge: str,
    model: str,
    effort: str,
    selector: str,
) -> None:
    """Each effort-taking judge gets its effort under its registry row's selector."""
    task_dir = tmp_path / "task"
    jobs_dir = tmp_path / "jobs"
    task_dir.mkdir()
    jobs_dir.mkdir()
    monkeypatch.setattr(_harbor, "require", lambda *_args: "/usr/bin/true")
    observed: dict[str, object] = {}

    def fake_run(
        command: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        """Read the verifier channel the supervisor would receive."""
        channel_path = Path(command[command.index("--verifier-channel") + 1])
        observed["channel"] = json.loads(channel_path.read_text())
        Path(command[command.index("--exit-code") + 1]).write_text("0")
        Path(command[command.index("--log") + 1]).write_text("")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    _harbor.secure_gate_run(
        task_dir=task_dir,
        rung=GateRung.ORACLE,
        jobs_dir=jobs_dir,
        judge=judge,
        model=model,
        effort=effort,
    )
    assert observed["channel"] == {
        "env": {
            "REWARDKIT_JUDGE": judge,
            "REWARDKIT_MODEL": model,
            selector: effort,
        },
        "unset": [],
    }


@pytest.mark.parametrize(
    ("judge", "model", "selector", "level"),
    [
        ("codex", "gpt-5.4", "CODEX_MODEL_EFFORT", "medium"),
        ("agy", "gemini-3.7-flash-high", "AGY_MODEL_EFFORT", "high"),
    ],
)
def test_secure_gate_runs_a_judge_naming_no_level_at_its_default(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    judge: str,
    model: str,
    selector: str,
    level: str,
) -> None:
    """A local gate naming no --judge-effort runs its judge as a launch does: at
    `medium`, else at the slug's only tier."""
    task_dir = tmp_path / "task"
    jobs_dir = tmp_path / "jobs"
    task_dir.mkdir()
    jobs_dir.mkdir()
    monkeypatch.setattr(_harbor, "require", lambda *_args: "/usr/bin/true")
    observed: dict[str, object] = {}

    def fake_run(
        command: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        """Read the verifier channel the supervisor would receive."""
        channel_path = Path(command[command.index("--verifier-channel") + 1])
        observed["channel"] = json.loads(channel_path.read_text())
        Path(command[command.index("--exit-code") + 1]).write_text("0")
        Path(command[command.index("--log") + 1]).write_text("")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    _harbor.secure_gate_run(
        task_dir=task_dir,
        rung=GateRung.ORACLE,
        jobs_dir=jobs_dir,
        judge=judge,
        model=model,
    )
    assert observed["channel"] == {
        "env": {"REWARDKIT_JUDGE": judge, "REWARDKIT_MODEL": model, selector: level},
        "unset": [],
    }


def test_secure_gate_refuses_an_effort_for_a_judge_without_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A self-hosted judge's endpoint fixes its reasoning (every other judge takes a
    level since 2026-11-10), so --judge-effort is refused before Harbor."""
    monkeypatch.setattr(_harbor, "require", lambda *_args: "/usr/bin/true")
    with pytest.raises(ValueError, match="takes no --judge-effort"):
        _harbor.secure_gate_run(
            task_dir=tmp_path,
            rung=GateRung.ORACLE,
            jobs_dir=tmp_path,
            judge="openai/sh-0123abcd-qwen",
            effort="low",
        )


def test_secure_gate_asks_for_a_judge_when_only_an_effort_is_given(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An effort alone names the missing --judge, not a judge called None."""
    monkeypatch.setattr(_harbor, "require", lambda *_args: "/usr/bin/true")
    with pytest.raises(ValueError, match="--judge-effort needs --judge"):
        _harbor.secure_gate_run(
            task_dir=tmp_path, rung=GateRung.ORACLE, jobs_dir=tmp_path, effort="low"
        )


def test_secure_gate_refuses_an_effort_outside_the_judges_vocabulary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unlisted effort is refused by the registry rule before Harbor launches."""
    monkeypatch.setattr(_harbor, "require", lambda *_args: "/usr/bin/true")
    launched: list[object] = []
    monkeypatch.setattr(subprocess, "run", lambda *args, **_kw: launched.append(args))
    with pytest.raises(
        ValueError, match="unsupported judge selectors: AGY_MODEL_EFFORT"
    ):
        _harbor.secure_gate_run(
            task_dir=tmp_path,
            rung=GateRung.ORACLE,
            jobs_dir=tmp_path,
            judge="agy",
            model="gemini-3.6-flash",
            effort="extreme",
        )
    assert launched == []


def test_the_ladder_passes_the_judge_effort_to_both_rungs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real ladder hands the effort to the launcher for nop and for oracle."""
    seen: list[tuple[GateRung, object]] = []

    def fake(**kwargs: object) -> subprocess.CompletedProcess[str]:
        """Record each rung's effort and write the reward that rung earns."""
        rung = kwargs["rung"]
        assert isinstance(rung, GateRung)
        seen.append((rung, kwargs["effort"]))
        trial = Path(str(kwargs["jobs_dir"])) / "job" / "demo__trial"
        (trial / "verifier").mkdir(parents=True)
        reward = 0.0 if rung is GateRung.NOP else 1.0
        (trial / "verifier" / "reward.json").write_text(json.dumps({"reward": reward}))
        (trial / "result.json").write_text('{"exception_info": null}')
        return subprocess.CompletedProcess([], 0, "", "")

    monkeypatch.setattr(_harbor, "secure_gate_run", fake)

    nop, oracle, _ = _gate.run_ladder(
        tmp_path, judge="agy", model="gemini-3.6-flash", effort="low"
    )

    assert (nop.reward, oracle.reward) == (0.0, 1.0)
    assert seen == [(GateRung.NOP, "low"), (GateRung.ORACLE, "low")]
