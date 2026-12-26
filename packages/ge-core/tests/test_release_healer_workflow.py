"""Event-driven release healer workflow and deadline arm script (STA-1135)."""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

import pytest
from test_deploy_workflow_script import ROOT, WORKFLOWS, _workflow
from test_release_admission import APP, OWNER, STRANGER, _admits

WORKFLOW = WORKFLOWS / "release-healer.yml"
SCRIPT = ROOT / "infra" / "beast" / "arm-release-healer.sh"
CI_PATH = ".github/workflows/ci.yml"
BUILD_PATH = ".github/workflows/build-images.yml"
TIMER_UNIT = "ge-release-healer-deadline.timer"
TIMER_SERVICE = "ge-release-healer-deadline.service"
HEALER_SERVICE = "ge-release-healer.service"

SYSTEMCTL_STUB = """#!/usr/bin/env bash
set -euo pipefail
printf 'systemctl %s\\n' "$*" >>"$TEST_LOG"
case "$*" in
  "--user show -p "*)
    prop="$4"
    unit="$5"
    if [[ "$unit" == "--value" ]]; then
      unit="$6"
    fi
    if [[ "${TEST_SHOW_FAIL:-}" == "$unit" || "${TEST_SHOW_FAIL:-}" == "all" ]]; then
      echo "show failed for $unit" >&2
      exit 1
    fi
    if [[ "$prop" == "LoadState" ]]; then
      if [[ "$unit" == "ge-release-healer-deadline.timer" ]]; then
        echo "${TEST_TIMER_LOAD:-not-found}"
      else
        echo "${TEST_SERVICE_LOAD:-not-found}"
      fi
      exit 0
    fi
    if [[ "$prop" == "ActiveState" ]]; then
      if [[ "$unit" == "ge-release-healer-deadline.timer" ]]; then
        echo "${TEST_TIMER_ACTIVE:-inactive}"
      else
        echo "${TEST_SERVICE_ACTIVE:-inactive}"
      fi
      exit 0
    fi
    ;;
  "--user stop ge-release-healer-deadline.timer" | \
  "--user stop ge-release-healer-deadline.service")
    if [[ -n "${TEST_STOP_FAIL:-}" ]]; then
      echo "stop failed" >&2
      exit 1
    fi
    exit 0
    ;;
  "--user reset-failed ge-release-healer-deadline.timer" | \
  "--user reset-failed ge-release-healer-deadline.service")
    if [[ "${TEST_RESET_FAIL:-}" == "$3" ]]; then
      echo "reset-failed error for $3" >&2
      exit 1
    fi
    exit 0
    ;;
esac
echo "unexpected systemctl call: $*" >&2
exit 99
"""

SYSTEMD_RUN_STUB = """#!/usr/bin/env bash
set -euo pipefail
printf 'systemd-run %s\\n' "$*" >>"$TEST_LOG"
if [[ -n "${TEST_ARM_FAIL:-}" ]]; then
  echo "systemd-run failed" >&2
  exit 1
fi
"""


@pytest.fixture
def arm_box(tmp_path: Path):
    """Stub systemctl and systemd-run on PATH and return a runner for the arm script."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    systemctl = bin_dir / "systemctl"
    systemctl.write_text(SYSTEMCTL_STUB)
    systemctl.chmod(systemctl.stat().st_mode | stat.S_IEXEC)
    systemd_run = bin_dir / "systemd-run"
    systemd_run.write_text(SYSTEMD_RUN_STUB)
    systemd_run.chmod(systemd_run.stat().st_mode | stat.S_IEXEC)
    log = tmp_path / "calls.log"
    log.write_text("")

    def run(**overrides: str) -> subprocess.CompletedProcess[str]:
        """Run arm-release-healer.sh with isolated PATH and stub controls."""
        env = {
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "TEST_LOG": str(log),
            **overrides,
        }
        env.pop("XDG_RUNTIME_DIR", None)
        if "XDG_RUNTIME_DIR" in overrides:
            env["XDG_RUNTIME_DIR"] = overrides["XDG_RUNTIME_DIR"]
        return subprocess.run(
            [str(SCRIPT)], env=env, capture_output=True, text=True, check=False
        )

    return systemctl, log, run


def test_workflow_triggers_on_ci_and_build_images_completion_on_main() -> None:
    """Release healer listens to CI and Build images completions on main only."""
    workflow = _workflow(WORKFLOW)
    triggers = workflow["on"]
    job = workflow["jobs"]["arm"]

    assert set(triggers) == {"workflow_run"}
    assert set(triggers["workflow_run"]["workflows"]) == {"CI", "Build images"}
    assert triggers["workflow_run"]["types"] == ["completed"]
    assert triggers["workflow_run"]["branches"] == ["main"]
    assert workflow["permissions"] == {"contents": "read"}
    assert workflow["concurrency"]["group"] == "release-healer-arm"
    assert workflow["concurrency"]["cancel-in-progress"] is False
    assert job["runs-on"] == ["self-hosted", "beast"]
    assert "environment" not in job
    checkout = job["steps"][0]
    assert checkout["uses"].startswith("actions/checkout@")
    assert checkout["with"]["persist-credentials"] is False
    assert job["steps"][1]["run"] == "./infra/beast/arm-release-healer.sh"


@pytest.mark.parametrize(
    ("context", "admitted"),
    [
        # Owner push CI success arms the deadline for dropped Build/landing events.
        (
            {
                "github.ref": "refs/heads/main",
                "github.actor_id": OWNER,
                "github.event.workflow_run.path": CI_PATH,
                "github.event.workflow_run.event": "push",
                "github.event.workflow_run.conclusion": "success",
            },
            True,
        ),
        # Failed or cancelled push CI is out of scope under Option 2A.
        (
            {
                "github.ref": "refs/heads/main",
                "github.actor_id": OWNER,
                "github.event.workflow_run.path": CI_PATH,
                "github.event.workflow_run.event": "push",
                "github.event.workflow_run.conclusion": "failure",
            },
            False,
        ),
        # Manual CI dispatch and non-owner push CI are skipped.
        (
            {
                "github.ref": "refs/heads/main",
                "github.actor_id": OWNER,
                "github.event.workflow_run.path": CI_PATH,
                "github.event.workflow_run.event": "workflow_dispatch",
                "github.event.workflow_run.conclusion": "success",
            },
            False,
        ),
        (
            {
                "github.ref": "refs/heads/main",
                "github.actor_id": STRANGER,
                "github.event.workflow_run.path": CI_PATH,
                "github.event.workflow_run.event": "push",
                "github.event.workflow_run.conclusion": "success",
            },
            False,
        ),
        # Failed, cancelled, or timed-out Build images runs arm the deadline.
        *[
            (
                {
                    "github.ref": "refs/heads/main",
                    "github.actor_id": OWNER,
                    "github.event.workflow_run.path": BUILD_PATH,
                    "github.event.workflow_run.conclusion": conclusion,
                    "vars.RELEASE_TRIGGER_ACTOR_ID": "",
                },
                True,
            )
            for conclusion in ("failure", "cancelled", "timed_out")
        ],
        # Successful or skipped Build images runs do not arm a repair deadline.
        *[
            (
                {
                    "github.ref": "refs/heads/main",
                    "github.actor_id": OWNER,
                    "github.event.workflow_run.path": BUILD_PATH,
                    "github.event.workflow_run.conclusion": conclusion,
                    "vars.RELEASE_TRIGGER_ACTOR_ID": "",
                },
                False,
            )
            for conclusion in ("success", "skipped")
        ],
        # Private-merge app dispatch failure is admitted when configured.
        (
            {
                "github.ref": "refs/heads/main",
                "github.actor_id": APP,
                "github.event.workflow_run.path": BUILD_PATH,
                "github.event.workflow_run.conclusion": "failure",
                "vars.RELEASE_TRIGGER_ACTOR_ID": APP,
            },
            True,
        ),
        (
            {
                "github.ref": "refs/heads/main",
                "github.actor_id": APP,
                "github.event.workflow_run.path": BUILD_PATH,
                "github.event.workflow_run.conclusion": "failure",
                "vars.RELEASE_TRIGGER_ACTOR_ID": "",
            },
            False,
        ),
        # Non-owner runs are skipped.
        (
            {
                "github.ref": "refs/heads/main",
                "github.actor_id": STRANGER,
                "github.event.workflow_run.path": BUILD_PATH,
                "github.event.workflow_run.conclusion": "failure",
                "vars.RELEASE_TRIGGER_ACTOR_ID": APP,
            },
            False,
        ),
    ],
)
def test_workflow_if_admits_expected_events(
    context: dict[str, str], admitted: bool
) -> None:
    """The job condition matches CI push successes and non-success Build runs."""
    condition = _workflow(WORKFLOW)["jobs"]["arm"]["if"]
    context = {
        "github.repository": "standard-envs/standard-environments",
        "github.event.workflow_run.head_repository.full_name": (
            "standard-envs/standard-environments"
        ),
        **context,
    }
    assert _admits(condition, context) is admitted


def test_workflow_rejects_failed_build_from_another_repository() -> None:
    """A fork's failed build cannot arm the release healer."""
    condition = _workflow(WORKFLOW)["jobs"]["arm"]["if"]
    context = {
        "github.ref": "refs/heads/main",
        "github.repository": "standard-envs/standard-environments",
        "github.event.workflow_run.head_repository.full_name": (
            "fork/standard-environments"
        ),
        "github.event.workflow_run.path": BUILD_PATH,
        "github.event.workflow_run.conclusion": "failure",
        "github.actor_id": OWNER,
        "vars.RELEASE_TRIGGER_ACTOR_ID": "",
    }
    assert not _admits(condition, context)


@pytest.mark.parametrize("state", ["active", "activating", "reloading"])
def test_arm_script_stops_running_transient_service_before_arming(
    arm_box, state
) -> None:
    """An active transient service is stopped before a new deadline is armed."""
    _, log, run = arm_box
    result = run(TEST_SERVICE_LOAD="loaded", TEST_SERVICE_ACTIVE=state)
    assert result.returncode == 0, result.stderr
    calls = log.read_text().splitlines()
    stop = f"systemctl --user stop {TIMER_SERVICE}"
    assert stop in calls
    arm = next(i for i, call in enumerate(calls) if call.startswith("systemd-run "))
    assert calls.index(stop) < arm


def test_arm_script_schedules_one_shot_deadline_fresh(arm_box) -> None:
    """With no existing transient timer, arms a single 20m5s one-shot deadline."""
    systemctl, log, run = arm_box
    uid = os.getuid()

    result = run()

    assert result.returncode == 0, result.stderr
    calls = log.read_text().splitlines()
    assert f"systemctl --user stop {TIMER_UNIT}" not in calls
    assert f"systemctl --user reset-failed {TIMER_UNIT}" not in calls
    assert calls[-1] == (
        "systemd-run --user --collect --unit=ge-release-healer-deadline "
        f"--on-active=20m5s --setenv=XDG_RUNTIME_DIR=/run/user/{uid} "
        f"{systemctl} --user start --no-block {HEALER_SERVICE}"
    )


def test_arm_script_replaces_active_timer_and_preserves_runtime_dir(arm_box) -> None:
    """Stops an armed deadline timer before scheduling the replacement."""
    systemctl, log, run = arm_box

    result = run(
        TEST_TIMER_LOAD="loaded",
        TEST_TIMER_ACTIVE="active",
        XDG_RUNTIME_DIR="/run/user/4242",
    )

    assert result.returncode == 0, result.stderr
    calls = log.read_text().splitlines()
    stop = f"systemctl --user stop {TIMER_UNIT}"
    arm = (
        "systemd-run --user --collect --unit=ge-release-healer-deadline "
        "--on-active=20m5s --setenv=XDG_RUNTIME_DIR=/run/user/4242 "
        f"{systemctl} --user start --no-block {HEALER_SERVICE}"
    )
    assert stop in calls
    assert arm in calls
    assert calls.index(stop) < calls.index(arm)


def test_arm_script_resets_failed_transient_units_before_arming(arm_box) -> None:
    """Clears failed transient timer and service state so systemd-run can reuse it."""
    _, log, run = arm_box

    result = run(
        TEST_TIMER_LOAD="loaded",
        TEST_TIMER_ACTIVE="failed",
        TEST_SERVICE_LOAD="loaded",
        TEST_SERVICE_ACTIVE="failed",
    )

    assert result.returncode == 0, result.stderr
    calls = log.read_text().splitlines()
    assert f"systemctl --user stop {TIMER_UNIT}" not in calls
    assert f"systemctl --user reset-failed {TIMER_UNIT}" in calls
    assert f"systemctl --user reset-failed {TIMER_SERVICE}" in calls
    arm = next(i for i, call in enumerate(calls) if call.startswith("systemd-run "))
    assert calls.index(f"systemctl --user reset-failed {TIMER_UNIT}") < arm
    assert calls.index(f"systemctl --user reset-failed {TIMER_SERVICE}") < arm


@pytest.mark.parametrize(
    "overrides",
    [
        {"TEST_SHOW_FAIL": TIMER_UNIT},
        {
            "TEST_TIMER_LOAD": "loaded",
            "TEST_TIMER_ACTIVE": "active",
            "TEST_STOP_FAIL": "1",
        },
        {
            "TEST_TIMER_LOAD": "loaded",
            "TEST_TIMER_ACTIVE": "failed",
            "TEST_RESET_FAIL": TIMER_UNIT,
        },
        {
            "TEST_SERVICE_LOAD": "loaded",
            "TEST_SERVICE_ACTIVE": "failed",
            "TEST_RESET_FAIL": TIMER_SERVICE,
        },
        {
            "TEST_SERVICE_LOAD": "loaded",
            "TEST_SERVICE_ACTIVE": "active",
            "TEST_STOP_FAIL": "1",
        },
    ],
)
def test_arm_script_aborts_before_systemd_run_on_systemctl_failure(
    arm_box, overrides: dict[str, str]
) -> None:
    """Any failed lookup, stop, or reset stops before calling systemd-run."""
    _, log, run = arm_box

    result = run(**overrides)

    assert result.returncode == 1, result.stderr
    assert "systemd-run" not in log.read_text()


def test_arm_script_propagates_systemd_run_failure(arm_box) -> None:
    """A failed systemd-run returns non-zero."""
    _, log, run = arm_box

    result = run(TEST_ARM_FAIL="1")

    assert result.returncode == 1, result.stderr
    assert "systemd-run" in log.read_text()


def test_arm_script_is_deployable_to_beast() -> None:
    """Deploy ships infra/beast/arm-release-healer.sh to beast's release worktree."""
    from scripts import deploy_decide

    rel = "infra/beast/arm-release-healer.sh"
    assert deploy_decide.deployable([rel]) == [rel]
