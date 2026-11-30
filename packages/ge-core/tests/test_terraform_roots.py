"""infra/terraform-roots.toml, scripts/terraform_roots.py and terraform_apply_root.sh:
every Terraform root is applied by Deploy or exempt with a reason."""

from __future__ import annotations

import importlib.util
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
APPLY = ROOT / "scripts" / "terraform_apply_root.sh"
WORKFLOW = ROOT / ".github" / "workflows" / "deploy.yml"


def _roots():
    """Load scripts/terraform_roots.py by path."""
    spec = importlib.util.spec_from_file_location(
        "terraform_roots", ROOT / "scripts" / "terraform_roots.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _write(base: Path, files: dict[str, str]) -> Path:
    """Write each relative path's text under *base* and return *base*."""
    for path, text in files.items():
        target = base / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    return base


REGISTRY_TWO = """
[[roots]]
path = "infra/app"
job = "terraform"

[[roots]]
path = "infra/app/bootstrap"
exempt = "one-time state bucket on local state"
"""


def _repo(tmp_path: Path, registry: str = REGISTRY_TWO, **extra: str) -> Path:
    """A repo with one module, one applied root and one exempt root."""
    files = {
        "infra/terraform-roots.toml": registry,
        "infra/app/main.tf": 'module "db" {\n  source = "../modules/db"\n}\n',
        "infra/app/bootstrap/main.tf": 'resource "x" "y" {}\n',
        "infra/modules/db/main.tf": 'resource "x" "z" {}\n',
    }
    files.update(extra)
    return _write(tmp_path, files)


def test_this_repository_registers_every_root_it_has() -> None:
    assert _roots().problems(ROOT) == []


def test_deploy_applies_the_live_roots_in_registry_order() -> None:
    assert _roots().deployed(ROOT) == ["infra/control-plane/dev", "infra/gcpbatch"]


def test_a_module_is_not_a_root_and_registered_roots_pass(tmp_path: Path) -> None:
    roots = _roots()
    repo = _repo(tmp_path)

    assert roots.find_roots(repo) == {"infra/app", "infra/app/bootstrap"}
    assert roots.problems(repo) == []


def test_an_unregistered_root_is_refused(tmp_path: Path) -> None:
    repo = _repo(tmp_path, **{"infra/new/main.tf": 'resource "x" "n" {}\n'})

    assert _roots().problems(repo) == [
        "infra/new is a Terraform root that infra/terraform-roots.toml does not name"
    ]


def test_an_entry_for_a_missing_root_is_refused(tmp_path: Path) -> None:
    registry = REGISTRY_TWO + '\n[[roots]]\npath = "infra/gone"\njob = "terraform"\n'

    assert _roots().problems(_repo(tmp_path, registry)) == [
        "infra/gone is in infra/terraform-roots.toml but is not a Terraform root"
    ]


@pytest.mark.parametrize(
    ("entry", "problem"),
    [
        ('job = "terraform"\nexempt = "both"', "names both a job and exempt"),
        ("", "names neither a job nor exempt with its reason"),
        ('exempt = "  "', "names neither a job nor exempt with its reason"),
        ('job = "nightly"', "names job nightly, which deploy.yml does not have"),
    ],
)
def test_each_entry_is_applied_by_a_deploy_job_or_exempt_with_a_reason(
    tmp_path: Path, entry: str, problem: str
) -> None:
    registry = (
        f'[[roots]]\npath = "infra/app"\n{entry}\n\n'
        '[[roots]]\npath = "infra/app/bootstrap"\nexempt = "one-time"\n'
    )
    repo = _repo(tmp_path, registry)
    _write(repo, {".github/workflows/deploy.yml": "jobs:\n  terraform: {}\n"})

    assert _roots().problems(repo) == [f"infra/app {problem}"]


def test_a_secret_version_an_apply_would_destroy_is_refused(tmp_path: Path) -> None:
    deleting = (
        'resource "google_secret_manager_secret_version" "config" {\n'
        '  secret = "a"\n}\n'
    )
    kept = (
        'resource "google_secret_manager_secret_version" "key" {\n'
        '  secret          = "b"\n  deletion_policy = "ABANDON"\n}\n'
    )
    repo = _repo(tmp_path, **{"infra/app/secrets.tf": deleting + kept})

    assert _roots().problems(repo) == [
        "infra/app/secrets.tf: google_secret_manager_secret_version.config would be "
        'destroyed on replacement; set deletion_policy = "ABANDON"'
    ]


def test_check_exits_red_with_an_annotation(tmp_path: Path) -> None:
    repo = _repo(tmp_path, **{"infra/new/main.tf": 'resource "x" "n" {}\n'})
    done = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "terraform_roots.py"),
            "check",
            "--repo",
            str(repo),
        ],
        capture_output=True,
        text=True,
        check=False,
    )

    assert done.returncode == 1
    assert done.stdout.startswith(
        "::error title=Terraform root not deployed::infra/new"
    )


# -- terraform_apply_root.sh, against a fake terraform -------------------------


def _fake_terraform(tmp_path: Path, plans: list[int], apply_code: int = 0) -> Path:
    """A `terraform` that logs each call and answers successive plans with *plans*."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    plan_codes = tmp_path / "plans"
    plan_codes.write_text("".join(f"{code}\n" for code in plans))
    script = bin_dir / "terraform"
    script.write_text(
        "#!/usr/bin/env bash\n"
        f'echo "$*" >> "{tmp_path}/calls"\n'
        'case "$*" in\n'
        '  *" plan "*)\n'
        f'    code="$(head -n 1 "{plan_codes}")"; sed -i.bak 1d "{plan_codes}"\n'
        '    exit "$code" ;;\n'
        f'  *" apply "*) exit {apply_code} ;;\n'
        "esac\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return bin_dir


def _apply(tmp_path: Path, plans: list[int], apply_code: int = 0):
    """Run the apply script on a root in *tmp_path* with a fake terraform."""
    _write(tmp_path, {"infra/app/x.auto.tfvars": 'project_id = "proj-1"\n'})
    bin_dir = _fake_terraform(tmp_path, plans, apply_code)
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "RUNNER_TEMP": str(tmp_path / "rt"),
    }
    done = subprocess.run(
        ["bash", str(APPLY), "infra/app"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    calls = (tmp_path / "calls").read_text().splitlines()
    return done, [call.split()[1] for call in calls]


def test_an_empty_plan_applies_nothing(tmp_path: Path) -> None:
    done, calls = _apply(tmp_path, [0])

    assert done.returncode == 0, done.stdout + done.stderr
    assert calls == ["init", "plan"]


def test_a_non_empty_plan_is_applied_and_checked_by_a_fresh_plan(
    tmp_path: Path,
) -> None:
    done, calls = _apply(tmp_path, [2, 0])

    assert done.returncode == 0, done.stdout + done.stderr
    assert calls == ["init", "plan", "apply", "plan"]
    init = (tmp_path / "calls").read_text().splitlines()[0]
    assert "-backend-config=bucket=proj-1-tfstate" in init


def test_changes_left_after_the_apply_turn_the_step_red(tmp_path: Path) -> None:
    done, calls = _apply(tmp_path, [2, 2])

    assert done.returncode == 1
    assert calls == ["init", "plan", "apply", "plan"]
    assert "::error title=Terraform drift::infra/app" in done.stdout


def test_a_failed_apply_turns_the_step_red(tmp_path: Path) -> None:
    done, calls = _apply(tmp_path, [2], apply_code=1)

    assert done.returncode == 1
    assert calls == ["init", "plan", "apply"]
    assert "::error title=Terraform not applied::infra/app" in done.stdout


def test_a_failed_plan_turns_the_step_red(tmp_path: Path) -> None:
    done, calls = _apply(tmp_path, [1])

    assert done.returncode == 1
    assert calls == ["init", "plan"]
    assert "::error title=Terraform not applied::infra/app" in done.stdout


# -- deploy.yml's terraform job ------------------------------------------------


def _job() -> dict:
    """deploy.yml's terraform job."""
    return yaml.safe_load(WORKFLOW.read_text())["jobs"]["terraform"]


def test_the_job_applies_merges_only_one_at_a_time_and_pauses_with_deploy() -> None:
    job = _job()

    assert job["needs"] == "pending"
    assert (
        job["if"]
        == "github.event_name == 'workflow_run' && vars.DEPLOY_PAUSED != 'true'"
    )
    assert job["concurrency"] == {
        "group": "terraform-apply",
        "cancel-in-progress": False,
    }
    assert job["environment"] == "production"


def test_the_job_refuses_unregistered_roots_before_it_applies_any() -> None:
    runs = [step.get("run", "") for step in _job()["steps"]]
    check = next(i for i, run in enumerate(runs) if "terraform_roots.py check" in run)
    apply = next(i for i, run in enumerate(runs) if "terraform_apply_root.sh" in run)

    assert check < apply
    assert "terraform_roots.py deploy" in runs[apply]


def test_the_job_applies_only_mains_tip_so_an_older_merge_never_undoes_a_newer() -> (
    None
):
    steps = _job()["steps"]
    tip = next(step for step in steps if step.get("id") == "tip")
    apply = next(
        step for step in steps if "terraform_apply_root.sh" in step.get("run", "")
    )

    assert "commits/main" in tip["run"]
    assert apply["if"] == "steps.tip.outputs.apply == 'true'"
