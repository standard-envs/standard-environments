"""Release-chain sidecar behavior: immutable build, recovery and promotion."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[3]
WORKFLOWS = ROOT / ".github" / "workflows"
REGISTRY = "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge"
DIGEST = "sha256:" + "a" * 64


def _workflow(path: Path) -> dict:
    """Parse one workflow file."""
    return yaml.safe_load(path.read_text())


def _load_deploy_decide():
    """Load deploy_decide for its deployable-path registry."""
    spec = importlib.util.spec_from_file_location(
        "deploy_decide", ROOT / "scripts" / "deploy_decide.py"
    )
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_build_images_publishes_an_immutable_egress_sidecar() -> None:
    """Build publishes a commit-tagged sidecar; Deploy alone moves the live tag."""
    build = _workflow(WORKFLOWS / "build-images.yml")
    steps = build["jobs"]["build"]["steps"]
    names = [step.get("name") for step in steps]
    (step,) = [
        step
        for step in steps
        if step.get("name") == "Build and push the egress sidecar"
    ]
    assert names.index("Build and push the egress sidecar") > names.index(
        "Build and push the release images for this commit"
    )
    assert "scripts/build_egress_sidecar_image.py" in step["run"]
    assert '--image-version "sha-${COMMIT}"' in step["run"]
    assert "set -euo pipefail" in step["run"]
    assert "continue-on-error" not in step
    assert "if" not in step
    assert "Decide whether to publish the egress sidecar" not in names


def test_deploy_promotes_the_sidecar_for_the_released_commit() -> None:
    """Deploy moves :main to the release's immutable sidecar after the VM reports."""
    deploy = _workflow(WORKFLOWS / "deploy.yml")
    steps = deploy["jobs"]["apply"]["steps"]
    names = [step.get("name") for step in steps]
    (step,) = [
        step
        for step in steps
        if step.get("name") == "Point the egress sidecar at this release"
    ]
    assert names.index("Point the egress sidecar at this release") > names.index(
        "Release to the main VM and wait for its report"
    )
    assert '"${repository}:main"' in step["run"]
    assert '"${repository}:sha-${commit}"' in step["run"]
    assert "CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE" in step["run"]


def _run_sidecar_promotion(
    tmp_path: Path,
    *,
    inspect: str,
    event: str,
    migrate_event: str,
    head: str,
    commit: str,
) -> tuple[subprocess.CompletedProcess[str], str]:
    """Run the promotion shell with stubbed docker, git and the sidecar builder."""
    work = tmp_path / f"{inspect}-{event}-{migrate_event}-{head[:4]}"
    work.mkdir()
    (work / "scripts").mkdir()
    (work / "scripts" / "retry_network.sh").write_text('#!/bin/bash\nexec "$@"\n')
    (work / "scripts" / "retry_network.sh").chmod(0o755)
    calls = work / "calls"
    bin_dir = work / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text(
        "#!/bin/bash\n"
        f'echo "docker $*" >> {calls}\n'
        'if [[ "$*" == *imagetools\\ inspect* ]]; then\n'
        f'  case "{inspect}" in\n'
        '    missing) echo "manifest unknown" >&2; exit 1;;\n'
        '    transient) echo "unauthorized" >&2; exit 1;;\n'
        "  esac\n"
        "fi\n"
        "exit 0\n"
    )
    docker.chmod(0o755)
    (bin_dir / "git").write_text(f"#!/bin/bash\necho {head}\n")
    (bin_dir / "git").chmod(0o755)
    (bin_dir / "uv").write_text(f'#!/bin/bash\necho "uv $*" >> {calls}\n')
    (bin_dir / "uv").chmod(0o755)
    (work / "payload.json").write_text(
        json.dumps(
            {
                "commit": commit,
                "control_plane": f"{REGISTRY}/control-plane@{DIGEST}",
            }
        )
    )
    step = next(
        step
        for step in _workflow(WORKFLOWS / "deploy.yml")["jobs"]["apply"]["steps"]
        if step.get("name") == "Check the egress sidecar for this release"
    )
    done = subprocess.run(
        ["bash", "-c", step["run"]],
        cwd=work,
        env={
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "RUNNER_TEMP": str(work),
            "EVENT": event,
            "MIGRATE_EVENT": migrate_event,
        },
        capture_output=True,
        text=True,
    )
    return done, calls.read_text() if calls.exists() else ""


def test_sidecar_promotion_handles_missing_and_unreadable_images(
    tmp_path: Path,
) -> None:
    """Only a missing tag for a dispatched main-tip recovery is built; other
    failures stop Deploy rather than leaving :main on the wrong release."""
    commit = "c" * 40
    done, calls = _run_sidecar_promotion(
        tmp_path,
        inspect="ok",
        event="workflow_run",
        migrate_event="workflow_run",
        head=commit,
        commit=commit,
    )
    assert done.returncode == 0, done.stderr
    assert "uv " not in calls

    done, calls = _run_sidecar_promotion(
        tmp_path,
        inspect="missing",
        event="workflow_run",
        migrate_event="workflow_dispatch",
        head=commit,
        commit=commit,
    )
    assert done.returncode == 0, done.stderr
    build = (
        f"uv run python scripts/build_egress_sidecar_image.py "
        f"--image-version sha-{commit}"
    )
    assert build in calls

    done, calls = _run_sidecar_promotion(
        tmp_path,
        inspect="missing",
        event="workflow_dispatch",
        migrate_event="workflow_run",
        head="d" * 40,
        commit=commit,
    )
    assert done.returncode != 0
    assert "uv " not in calls

    done, calls = _run_sidecar_promotion(
        tmp_path,
        inspect="missing",
        event="workflow_run",
        migrate_event="workflow_run",
        head=commit,
        commit=commit,
    )
    assert done.returncode != 0

    done, calls = _run_sidecar_promotion(
        tmp_path,
        inspect="transient",
        event="workflow_run",
        migrate_event="workflow_run",
        head=commit,
        commit=commit,
    )
    assert done.returncode != 0
    assert "uv " not in calls


def test_the_sidecar_builder_is_deployable() -> None:
    """A merge that changes only the sidecar builder still starts Build."""
    assert _load_deploy_decide().deployable(["scripts/build_egress_sidecar_image.py"])
