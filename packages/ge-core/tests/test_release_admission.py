"""Build supersession and automatic Deploy image admission."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from test_deploy_workflow_script import (
    DIGEST,
    ROOT,
    WORKFLOWS,
    _commit,
    _git,
    _load,
    _workflow,
)
from test_deploy_workflow_script import repo as repo


def test_only_hosted_build_admission_checks_freshness_and_can_cancel() -> None:
    """Keep a queued Beast build eligible while newer main CI is pending."""
    workflow = _workflow(WORKFLOWS / "build-images.yml")
    pending = workflow["jobs"]["pending"]
    build = workflow["jobs"]["build"]

    assert workflow["permissions"]["actions"] == "read"
    assert pending["permissions"]["actions"] == "write"
    assert pending["runs-on"] == "ubuntu-latest"
    assert "github.event.workflow_run.event == 'push'" in pending["if"]
    assert build["runs-on"] == ["self-hosted", "beast"]
    assert "permissions" not in build
    assert "environment" not in pending and "environment" not in build

    admit = next(s for s in pending["steps"] if s.get("id") == "admission")
    image_push = next(
        s for s in build["steps"] if "Build and push" in s.get("name", "")
    )
    assert "--cancel-older" in admit["run"]
    assert all("build-admission" not in step.get("run", "") for step in build["steps"])
    assert build["if"] == "needs.pending.outputs.build == 'true'"
    assert "if" not in image_push


@pytest.mark.parametrize("cancel_returncode", [0, 1])
def test_stale_build_requests_its_own_cancellation_and_cannot_succeed(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    cancel_returncode: int,
) -> None:
    """A failed or delayed self-cancel must still block Migrate."""
    mod = _load()
    older = _commit(repo, "services/api/migrations/versions/added.py")
    latest = _commit(repo, "README.md")
    summary = repo / "summary"
    requests: list[int] = []
    waits: list[float] = []

    def run(command: list[str], **_kwargs) -> subprocess.CompletedProcess[str]:
        """Check both the cancel target and the summary already on disk."""
        if command[2].endswith("/git/ref/heads/main"):
            return subprocess.CompletedProcess(command, 0, latest + "\n", "")
        assert command == [
            "gh",
            "api",
            "--method",
            "POST",
            "repos/example/ge/actions/runs/42/cancel",
        ]
        assert older in summary.read_text()
        assert latest in summary.read_text()
        requests.append(42)
        stderr = "gh: Conflict (HTTP 409)" if cancel_returncode else ""
        return subprocess.CompletedProcess(command, cancel_returncode, "", stderr)

    monkeypatch.setenv("GITHUB_RUN_ID", "42")
    monkeypatch.setattr(mod.subprocess, "run", run)
    monkeypatch.setattr(mod, "sleep", waits.append, raising=False)
    code = mod.main(
        [
            "build-admission",
            "--head",
            older,
            "--repository",
            "example/ge",
            "--summary",
            str(summary),
            "--cancel-older",
        ]
    )
    assert code != 0
    assert "current=" not in capsys.readouterr().out
    assert requests == [42]
    assert len(waits) == 1 and waits[0] > 0


@pytest.mark.parametrize(
    ("moved", "missing_image", "deploy", "registry_reads"),
    [
        (True, "plugin-run", "false", True),
        (True, "", "true", True),
        (False, "plugin-run", "true", False),
    ],
)
def test_deploy_only_builds_missing_images_for_the_tip(
    repo: Path,
    moved: bool,
    missing_image: str,
    deploy: str,
    registry_reads: bool,
) -> None:
    """Run Deploy's admission against real history and stubbed APIs."""
    released = _git(repo, "rev-parse", "HEAD")
    commit = _commit(repo, "services/a.py")
    tip = _commit(repo, "services/b.py") if moved else commit
    commands = repo / "bin"
    commands.mkdir()
    for file in ("scripts/deploy_decide.py", "infra/main-vm/last-release.sh"):
        target = repo / file
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / file, target)
    stubs = {
        "gh": (
            'case "$*" in\n'
            f"  *git/ref/heads/main*) echo {tip};;\n"
            "  *deployments/1/statuses*) echo success;;\n"
            "  *deployments/2/statuses*) echo failure;;\n"
            f'  *"task=main-vm-release&per_page=1"*) echo 2:{released};;\n'
            f"  *task=main-vm-release*) echo 1:{released};;\n"
            "  *) exit 2;;\nesac\n"
        ),
        "uv": (
            'shift\nif [ "$1" = "--no-project" ]; then shift; fi\n'
            f'shift\nexec {shlex.quote(sys.executable)} "$@"\n'
        ),
        "docker": (
            'echo "$4" >> "$REGISTRY_READS"\n'
            'case "$4" in\n'
            '  *"/$MISSING_IMAGE:"*) echo "tag not found" >&2; exit 1;;\n'
            f'  *) echo \'{{"digest":"{DIGEST}"}}\';;\n'
            "esac\n"
        ),
    }
    for name, body in stubs.items():
        executable = commands / name
        executable.write_text("#!/bin/bash\n" + body)
        executable.chmod(0o755)
    output = repo / "outputs"
    inspected = repo / "inspected"
    pending = _workflow()["jobs"]["pending"]
    check = next(step for step in pending["steps"] if step.get("id") == "check")
    result = subprocess.run(
        ["bash", "-c", check["run"]],
        cwd=repo,
        env={
            **os.environ,
            "PATH": f"{commands}:{os.environ['PATH']}",
            "PYTHONPATH": str(ROOT / "scripts"),
            "EVENT": "workflow_run",
            "TITLE": f"Migrate database Build images {commit}",
            "GITHUB_REPOSITORY": "example/ge",
            "GITHUB_OUTPUT": str(output),
            "REGISTRY_READS": str(inspected),
            "MISSING_IMAGE": missing_image,
        },
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert output.read_text().splitlines() == [f"commit={commit}", f"deploy={deploy}"]
    assert inspected.exists() is registry_reads
    if deploy == "false":
        assert f"superseded by main {tip}" in result.stdout
    if moved and deploy == "true":
        assert {
            tag.rsplit("/", 1)[1] for tag in inspected.read_text().splitlines()
        } == {
            f"{image}:sha-{commit}"
            for image in ("control-plane", "web", "plugin-run", "zero")
        }


def test_only_the_newest_build_supersedes_older_runs(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Supersede waiting ancestors while their started peers finish on Beast."""
    mod = _load()
    older = _commit(repo, "services/a.py")
    latest = _commit(repo, "services/b.py")
    _git(repo, "switch", "-c", "side", older)
    side = _commit(repo, "services/side.py")
    _git(repo, "switch", "main")
    listed = [
        (11, older, "in_progress", "workflow_run", "main"),
        (12, older, "in_progress", "workflow_run", "main"),
        (13, older, "pending", "workflow_run", "main"),
        (14, latest, "in_progress", "workflow_run", "main"),
        (15, side, "queued", "workflow_run", "main"),
        (16, older, "queued", "workflow_dispatch", "main"),
        (17, older, "queued", "workflow_run", "other"),
        (18, older, "completed", "workflow_run", "main"),
        (19, older, "in_progress", "workflow_run", "main"),
        (20, older, "queued", "workflow_run", "main"),
    ]
    jobs = {
        11: [("pending", "completed"), ("build", "queued")],
        12: [("pending", "completed"), ("build", "in_progress")],
        13: [("pending", "queued")],
        19: [("pending", "completed"), ("build", "completed")],
        20: [],
    }
    requested: list[str] = []
    original_run = subprocess.run

    def run(command: list[str], **kwargs) -> subprocess.CompletedProcess[str]:
        """Record calls to the fixed Build endpoint and use real Git for ancestry."""
        if command[0] != "gh":
            return original_run(command, **kwargs)
        if command[2].endswith("/git/ref/heads/main"):
            return subprocess.CompletedProcess(command, 0, latest + "\n", "")
        if "/actions/workflows/build-images.yml/runs?" in command[2]:
            status = command[2].split("status=", 1)[1].split("&", 1)[0]
            page = [
                {
                    "id": run_id,
                    "display_title": f"Build images {sha}",
                    "status": state,
                    "event": event,
                    "head_branch": branch,
                }
                for run_id, sha, state, event, branch in listed
                if state == status
            ]
            return subprocess.CompletedProcess(
                command, 0, json.dumps([{"workflow_runs": page}]), ""
            )
        if "/jobs?filter=latest" in command[2]:
            run_id = int(command[2].split("/")[-2])
            page = [{"name": name, "status": state} for name, state in jobs[run_id]]
            return subprocess.CompletedProcess(
                command, 0, json.dumps([{"jobs": page}]), ""
            )
        assert command[1:4] == ["api", "--method", "POST"]
        assert command[4].startswith("repos/example/ge/actions/runs/")
        assert command[4].endswith("/cancel")
        run_id = command[4].split("/")[-2]
        requested.append(run_id)
        if run_id == "13":
            return subprocess.CompletedProcess(
                command, 1, "", "gh: Conflict (HTTP 409)"
            )
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(mod.subprocess, "run", run)
    summary = tmp_path / "summary"
    assert (
        mod.build_admission(
            older, "example/ge", cwd=repo, summary=summary, cancel_older=True
        )
        is False
    )
    assert requested == []
    assert (
        mod.build_admission(
            latest, "example/ge", cwd=repo, summary=summary, cancel_older=True
        )
        is True
    )
    assert set(requested) == {"11", "13", "20"}
    assert len(requested) == 3
    assert "cancellation conflicted" in summary.read_text()
    assert f"Superseded by {latest}" in summary.read_text()
    assert all(f"/actions/runs/{run_id}" in summary.read_text() for run_id in requested)
