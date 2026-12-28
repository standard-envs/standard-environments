"""Workflow admission and one-shot deadlines for the release healer."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest
from test_deploy_workflow_script import ROOT, WORKFLOWS, _workflow
from test_release_admission import APP, OWNER, STRANGER, _admits

WORKFLOW = WORKFLOWS / "release-healer.yml"
SCRIPT = ROOT / "infra" / "beast" / "arm-release-healer.sh"
CI_PATH = ".github/workflows/ci.yml"
BUILD_PATH = ".github/workflows/build-images.yml"
STOP = "systemctl --user stop -- ge-release-healer-deadline-*.timer"


def test_workflow_serializes_completion_events_on_beast() -> None:
    """The upstream workflow names must match and arms must run serially on beast."""
    workflow = _workflow(WORKFLOW)
    trigger = workflow["on"]["workflow_run"]
    assert set(workflow["on"]) == {"workflow_run"}
    assert set(trigger["workflows"]) == {
        _workflow(ROOT / path)["name"] for path in (CI_PATH, BUILD_PATH)
    }
    assert trigger["types"] == ["completed"]
    assert trigger["branches"] == ["main"]
    assert workflow["permissions"] == {"contents": "read"}
    group = workflow["concurrency"]["group"]
    assert group and "${{" not in group
    assert workflow["concurrency"]["cancel-in-progress"] is False
    job = workflow["jobs"]["arm"]
    assert "beast" in job["runs-on"]
    checkout, arm = job["steps"]
    assert checkout["uses"].startswith("actions/checkout@")
    assert checkout["with"]["persist-credentials"] is False
    assert arm["run"] == f"./{SCRIPT.relative_to(ROOT)}"


@pytest.mark.parametrize(
    ("path", "event", "actor", "app", "conclusion", "admitted"),
    [
        (CI_PATH, "push", OWNER, "", "success", True),
        (CI_PATH, "push", OWNER, "", "failure", False),
        (CI_PATH, "push", OWNER, "", "cancelled", False),
        (CI_PATH, "workflow_dispatch", OWNER, "", "success", False),
        (CI_PATH, "push", STRANGER, "", "success", False),
        (CI_PATH, "push", APP, APP, "success", False),
        (BUILD_PATH, "workflow_run", OWNER, "", "failure", True),
        (BUILD_PATH, "workflow_run", OWNER, "", "cancelled", True),
        (BUILD_PATH, "workflow_run", OWNER, "", "timed_out", True),
        (BUILD_PATH, "workflow_run", OWNER, "", "success", False),
        (BUILD_PATH, "workflow_run", OWNER, "", "skipped", False),
        (BUILD_PATH, "workflow_dispatch", APP, APP, "failure", True),
        (BUILD_PATH, "workflow_dispatch", APP, "", "failure", False),
        (BUILD_PATH, "workflow_dispatch", STRANGER, APP, "failure", False),
        (".github/workflows/other.yml", "push", OWNER, "", "success", False),
    ],
)
def test_workflow_if_admits_expected_events(
    path: str, event: str, actor: str, app: str, conclusion: str, admitted: bool
) -> None:
    """Check the job condition against CI pushes, Build completions and dispatches."""
    condition = _workflow(WORKFLOW)["jobs"]["arm"]["if"]
    context = {
        "github.actor_id": actor,
        "vars.RELEASE_TRIGGER_ACTOR_ID": app,
        "github.repository": "standard-envs/standard-environments",
        "github.event.workflow_run.head_repository.full_name": (
            "standard-envs/standard-environments"
        ),
        "github.event.workflow_run.path": path,
        "github.event.workflow_run.event": event,
        "github.event.workflow_run.conclusion": conclusion,
    }
    assert _admits(condition, context) is admitted
    if path == BUILD_PATH:
        context["github.event.workflow_run.head_repository.full_name"] = "fork/repo"
        assert not _admits(condition, context)


@pytest.fixture
def arm_box(tmp_path: Path):
    """Keep transient service names occupied across separate arm invocations."""
    log = tmp_path / "calls"
    systemctl = tmp_path / "systemctl"
    systemctl.write_text(
        """#!/usr/bin/env bash
echo "systemctl $*" >> "$TEST_LOG"
exit "${STOP_RC:-0}"
"""
    )
    systemctl.chmod(0o755)
    systemd_run = tmp_path / "systemd-run"
    systemd_run.write_text(
        """#!/usr/bin/env bash
echo "systemd-run $*" >> "$TEST_LOG"
for arg in "$@"; do
    if [[ "$arg" == --unit=* ]]; then
        mkdir "$TEST_LOG.${arg#--unit=}.service" || exit 17
    fi
done
exit "${ARM_RC:-0}"
"""
    )
    systemd_run.chmod(0o755)

    def run(**overrides: str) -> subprocess.CompletedProcess[str]:
        """Run the checked-in script with isolated systemd commands."""
        env = {
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "TEST_LOG": str(log),
            **overrides,
        }
        return subprocess.run([str(SCRIPT)], env=env, capture_output=True, text=True)

    return systemctl, log, run


@pytest.mark.parametrize(
    ("env", "prefix"),
    [
        ({}, "manual"),
        ({"GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": "2"}, "123-2"),
        ({"GITHUB_RUN_ID": "bad", "GITHUB_RUN_ATTEMPT": "2"}, "manual"),
        ({"GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": "bad"}, "manual"),
    ],
)
def test_arm_script_uses_unique_unit_names_and_stops_prior_deadline_glob(
    arm_box, env: dict[str, str], prefix: str
) -> None:
    """An uncollected service must not prevent the next arm in the same attempt."""
    systemctl, log, run = arm_box
    first = run(**env)
    assert first.returncode == 0, first.stderr
    second = run(**env, XDG_RUNTIME_DIR="/run/user/4242")
    assert second.returncode == 0, second.stderr

    stop1, arm1, stop2, arm2 = log.read_text().splitlines()
    assert stop1 == stop2 == STOP
    for arm, runtime in [(arm1, f"/run/user/{os.getuid()}"), (arm2, "/run/user/4242")]:
        assert re.fullmatch(
            "systemd-run --user --collect "
            rf"--unit=ge-release-healer-deadline-{prefix}-\d+-\d+ "
            rf"--on-active=20m5s --setenv=XDG_RUNTIME_DIR={runtime} "
            f"{re.escape(str(systemctl))} --user start --no-block "
            r"ge-release-healer\.service",
            arm,
        )


@pytest.mark.parametrize(("stop", "arm", "expected"), [(5, 0, 0), (1, 0, 1), (0, 5, 5)])
def test_arm_script_handles_vanished_timer_and_propagates_errors(
    arm_box, stop: int, arm: int, expected: int
) -> None:
    """Exit 5 is harmless during stop, but a failed arm must fail the job."""
    _, log, run = arm_box
    result = run(STOP_RC=str(stop), ARM_RC=str(arm))
    assert result.returncode == expected, result.stderr
    calls = log.read_text().splitlines()
    assert calls[0] == STOP
    if stop == 1:
        assert calls == [STOP]
    else:
        assert calls[1].startswith("systemd-run ")


def test_arm_script_is_deployable_to_beast() -> None:
    """The release change detector includes the new beast script."""
    from scripts import deploy_decide

    rel = str(SCRIPT.relative_to(ROOT))
    assert deploy_decide.deployable([rel]) == [rel]


@pytest.mark.parametrize(
    ("newer_input", "deploy"),
    [
        ("", True),
        ("landing", False),
        ("web/src/lib/analytics-consent.ts", False),
        ("web/src/lib/tag-manager.ts", False),
    ],
)
def test_landing_compare_skips_only_when_a_build_input_changed(
    tmp_path: Path, newer_input: str, deploy: bool
) -> None:
    """Run the deploy decision with an input's newer object ID at main."""
    workflow = _workflow(WORKFLOWS / "deploy-landing.yml")
    step = next(
        step
        for step in workflow["jobs"]["deploy"]["steps"]
        if step.get("id") == "newest"
    )
    gh = tmp_path / "gh"
    gh.write_text(
        """#!/usr/bin/env bash
for argument in "$@"; do
  case "$argument" in
    site=*|consent=*|tags=*)
      if [[ "${argument#*=}" == "main:$NEWER_INPUT" ]]; then
        printf 'new\n'
      else
        printf 'old\n'
      fi
      ;;
  esac
done
"""
    )
    gh.chmod(0o755)
    output = tmp_path / "output"
    sources = {
        name: value for name, value in step["env"].items() if name.endswith("_SOURCE")
    }
    env = {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "NEWER_INPUT": newer_input,
        "GITHUB_OUTPUT": str(output),
        "GITHUB_REPOSITORY": "test/site",
        "GITHUB_REPOSITORY_OWNER": "test",
        "GITHUB_SHA": "previous",
        **sources,
    }
    result = subprocess.run(
        ["bash", "-c", step["run"]], env=env, capture_output=True, text=True, timeout=1
    )
    assert result.returncode == 0, result.stderr
    assert output.read_text() == f"deploy={str(deploy).lower()}\n"
