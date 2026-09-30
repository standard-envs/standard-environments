"""scripts/deploy_decide.py and .github/workflows/deploy.yml (KTD9)."""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import re
import subprocess
import sys
import tomllib
from itertools import pairwise
from pathlib import Path

import pytest
import yaml
from test_release_helpers_script import FAKE_GH

ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = ROOT / ".github" / "workflows" / "deploy.yml"


def _load():
    spec = importlib.util.spec_from_file_location(
        "deploy_decide", ROOT / "scripts" / "deploy_decide.py"
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "t")
    (tmp_path / "README.md").write_text("x\n")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "base")
    return tmp_path


def _commit(repo: Path, *paths: str) -> str:
    for path in paths:
        target = repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"{path}\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "change")
    return _git(repo, "rev-parse", "HEAD")


def test_a_docs_and_workflow_only_change_does_not_deploy(repo: Path) -> None:
    mod = _load()
    base = _git(repo, "rev-parse", "HEAD")
    head = _commit(repo, "okf/runbooks/x.md", ".github/workflows/ci.yml")

    assert mod.should_deploy(base, head, cwd=repo) is False


@pytest.mark.parametrize(
    "path",
    [
        "services/api/src/ge_api/main.py",
        "web/src/app/page.tsx",
        "uv.lock",
        # The image build and beast's `uv sync` run from the root workspace.
        "pyproject.toml",
        ".python-version",
    ],
)
def test_a_change_the_images_carry_deploys(repo: Path, path: str) -> None:
    mod = _load()
    base = _git(repo, "rev-parse", "HEAD")
    head = _commit(repo, path)

    assert mod.should_deploy(base, head, cwd=repo) is True


def test_boot_time_vm_files_roll_out_through_terraform_not_a_deploy(
    repo: Path,
) -> None:
    mod = _load()
    base = _git(repo, "rev-parse", "HEAD")
    head = _commit(repo, "infra/main-vm/compose.yaml")

    assert mod.should_deploy(base, head, cwd=repo) is False


def test_with_no_production_deployment_on_record_it_deploys(repo: Path) -> None:
    mod = _load()

    assert mod.should_deploy("", _git(repo, "rev-parse", "HEAD"), cwd=repo) is True


def test_a_rollback_to_another_database_head_is_refused_with_the_runbook(
    tmp_path: Path,
) -> None:
    mod = _load()
    target = tmp_path / "target.json"
    current = tmp_path / "current.json"
    target.write_text(json.dumps({"commit": "1111111", "alembic_head": "aaa"}))
    current.write_text(json.dumps({"commit": "2222222", "alembic_head": "bbb"}))

    status = mod.main(
        ["check-head", "--target", str(target), "--current", str(current)]
    )

    assert status == 1


def test_a_rollback_on_the_same_database_head_is_allowed() -> None:
    mod = _load()

    refusal = mod.release_refusal(
        {"commit": "1111111", "alembic_head": "aaa"},
        {"commit": "2222222", "alembic_head": "aaa"},
    )

    assert refusal is None


def test_the_refusal_names_the_migration_runbook() -> None:
    mod = _load()

    refusal = mod.release_refusal(
        {"commit": "1111111", "alembic_head": "aaa"},
        {"commit": "2222222", "alembic_head": "bbb"},
    )

    assert refusal is not None
    assert "okf/runbooks/approved-database-migrations.md" in refusal
    assert (ROOT / "okf" / "runbooks" / "approved-database-migrations.md").is_file()


def _workflow(path: Path = WORKFLOW) -> dict:
    document = yaml.safe_load(path.read_text())
    # YAML 1.1 reads the `on:` key as True.
    document["on"] = document.pop(True, document.get("on"))
    return document


WORKFLOWS = ROOT / ".github" / "workflows"


def test_every_deploy_job_runs_on_beast_and_releases_only_in_production() -> None:
    jobs = _workflow()["jobs"]

    assert set(jobs) == {"pending", "build", "apply"}
    for name, job in jobs.items():
        assert job["runs-on"] == ["self-hosted", "beast"], name
    assert jobs["build"]["environment"] == "production"
    assert jobs["apply"]["environment"] == "production"


def test_deploys_run_after_migrations_one_at_a_time_and_can_be_paused() -> None:
    workflow = _workflow()

    run = workflow["on"]["workflow_run"]
    assert run["workflows"] == ["Migrate database"]
    assert run["branches"] == ["main"]
    assert workflow["on"]["workflow_dispatch"]["inputs"]["release"]["required"] is True
    assert workflow["jobs"]["apply"]["concurrency"] == {
        "group": "production-deploy",
        "cancel-in-progress": False,
    }
    assert "vars.DEPLOY_PAUSED != 'true'" in workflow["jobs"]["pending"]["if"]


CHAIN = ("ci.yml", "build-images.yml", "migrate-database.yml", "deploy.yml")


def test_releases_have_no_window_or_schedule() -> None:
    """Principal, 2026-09-29: every merge deploys, so the nightly window is gone."""
    assert not (WORKFLOWS / "release-window.yml").exists()
    for name in CHAIN:
        triggers = _workflow(WORKFLOWS / name)["on"]
        assert "schedule" not in triggers, name
        assert "Release window" not in triggers.get("workflow_run", {}).get(
            "workflows", []
        ), name


def test_every_merge_chains_ci_build_migrate_deploy() -> None:
    """Each hop names the previous workflow's `name:`, so a rename cannot silently
    cut a merge off from production."""
    for upstream, downstream in pairwise(CHAIN):
        run = _workflow(WORKFLOWS / downstream)["on"]["workflow_run"]
        assert run == {
            "workflows": [_workflow(WORKFLOWS / upstream)["name"]],
            "types": ["completed"],
            "branches": ["main"],
        }, downstream


def test_every_merge_migrates_after_its_images_build() -> None:
    """Code and schema move together: Migrate follows Build images, then Deploy
    follows Migrate, unless releases are paused."""
    migrate = _workflow(WORKFLOWS / "migrate-database.yml")

    run = migrate["on"]["workflow_run"]
    assert run["workflows"] == ["Build images"]
    assert run["branches"] == ["main"]
    assert "vars.DEPLOY_PAUSED != 'true'" in migrate["jobs"]["pending"]["if"]


def test_every_merge_builds_its_images_on_beast() -> None:
    build = _workflow(WORKFLOWS / "build-images.yml")

    run = build["on"]["workflow_run"]
    assert run["workflows"] == ["CI"]
    assert run["branches"] == ["main"]
    for name, job in build["jobs"].items():
        assert job["runs-on"] == ["self-hosted", "beast"], name
        assert "environment" not in job, name


def test_a_release_reuses_the_images_the_merge_built() -> None:
    """Both workflows tag by the full commit and pass --reuse, so the release payload
    names the digests built on merge rather than a rebuild."""
    for path in (WORKFLOW, WORKFLOWS / "build-images.yml"):
        text = path.read_text()
        assert '--image-version "sha-${COMMIT}"' in text, path.name
        assert "--reuse" in text, path.name


def test_the_release_is_written_to_the_vm_bucket() -> None:
    apply = _workflow()["jobs"]["apply"]

    assert (
        apply["env"]["MAIN_VM_RELEASE_BUCKET"] == "${{ vars.MAIN_VM_RELEASE_BUCKET }}"
    )
    steps = " ".join(step.get("run", "") for step in apply["steps"])
    assert (
        'set-release.sh "$MAIN_VM_INSTANCE" "$MAIN_VM_ZONE" "$MAIN_VM_RELEASE_BUCKET"'
        in steps
    )
    assert 'test -n "$MAIN_VM_RELEASE_BUCKET"' in steps


def _apply_script() -> str:
    return " ".join(
        step.get("run", "") for step in _workflow()["jobs"]["apply"]["steps"]
    )


def test_only_deploy_ymls_own_deployment_is_a_release() -> None:
    """Review of layer 3: Actions makes a payload-less Deployment for each job that
    names `production`; last-release.sh reads only the task deploy.yml sets."""
    assert '"main-vm-release"' in _apply_script()
    assert (
        "task=main-vm-release" in (ROOT / "infra/main-vm/last-release.sh").read_text()
    )


def test_a_rollback_runs_while_releases_are_paused() -> None:
    """Review of layer 3: pause first so the next merge cannot re-release the head
    a rollback undid, then roll back."""
    condition = _workflow()["jobs"]["pending"]["if"]
    dispatch, _, chained = condition.partition(
        "github.event_name == 'workflow_dispatch' ||"
    )
    assert chained, "a rollback dispatch is its own branch of the condition"
    assert "DEPLOY_PAUSED" not in dispatch


def test_a_merge_migrates_and_deploys_the_commit_ci_built() -> None:
    """#532 review: each run's own head_sha is main's tip when it starts; the commit CI
    tested rides Build's and Migrate's run names down to Deploy."""
    build = _workflow(WORKFLOWS / "build-images.yml")
    migrate = _workflow(WORKFLOWS / "migrate-database.yml")
    assert build["run-name"] == "Build images ${{ github.event.workflow_run.head_sha }}"
    assert migrate["run-name"] == (
        "Migrate database ${{ github.event.workflow_run.display_title || github.sha }}"
    )
    (check,) = [
        s for s in migrate["jobs"]["pending"]["steps"] if s.get("id") == "check"
    ]
    assert check["env"]["TESTED_SHA"] == "${{ steps.commit.outputs.sha }}"
    assert migrate["jobs"]["pending"]["outputs"]["commit"] == (
        "${{ steps.commit.outputs.sha }}"
    )
    assert migrate["jobs"]["migrate"]["env"]["MIGRATION_SHA"] == (
        "${{ needs.pending.outputs.commit }}"
    )
    assert (
        "workflow_run.head_sha" not in (WORKFLOWS / "migrate-database.yml").read_text()
    )
    assert "workflow_run.head_sha" not in WORKFLOW.read_text()


def _name_commit(tmp_path: Path, event: str, title: str) -> subprocess.CompletedProcess:
    (step,) = [
        s
        for s in _workflow(WORKFLOWS / "migrate-database.yml")["jobs"]["pending"][
            "steps"
        ]
        if s.get("id") == "commit"
    ]
    output = tmp_path / "output"
    output.write_text("")
    return subprocess.run(
        ["bash", "-c", step["run"]],
        env={
            **dict(os.environ),
            "EVENT": event,
            "TITLE": title,
            "GITHUB_SHA": "b" * 40,
            "GITHUB_OUTPUT": str(output),
        },
        capture_output=True,
        text=True,
    )


def test_migrate_takes_the_commit_from_builds_title(tmp_path: Path) -> None:
    done = _name_commit(tmp_path, "workflow_run", f"Build images {'a' * 40}")
    assert done.returncode == 0, done.stderr
    assert (tmp_path / "output").read_text() == f"sha={'a' * 40}\n"


def test_a_dispatched_migrate_takes_main(tmp_path: Path) -> None:
    done = _name_commit(tmp_path, "workflow_dispatch", "")
    assert done.returncode == 0, done.stderr
    assert (tmp_path / "output").read_text() == f"sha={'b' * 40}\n"


def test_a_build_title_without_a_commit_is_refused(tmp_path: Path) -> None:
    done = _name_commit(tmp_path, "workflow_run", "Build images")
    assert done.returncode == 1
    assert "names no commit" in done.stderr


def test_an_older_merge_never_rolls_back_a_newer_release(repo: Path) -> None:
    """#532 review: apply queues by job, not merge order; a stale merge is skipped."""
    mod = _load()
    older = _commit(repo, "services/a.py")
    newer = _commit(repo, "services/b.py")

    assert mod.superseded(older, newer, cwd=repo) is True
    assert mod.superseded(newer, older, cwd=repo) is False
    assert mod.superseded(newer, newer, cwd=repo) is False
    assert mod.superseded(newer, "", cwd=repo) is False


def test_a_paused_late_code_only_release_never_undoes_a_rollback(repo: Path) -> None:
    """#532 review: a chain admitted before the pause must not re-release over a
    rollback; only one that carries its migration still ships with it."""
    mod = _load()
    rolled_back_to = _commit(repo, "services/a.py")
    late = _commit(repo, "services/b.py")

    assert mod.superseded(late, rolled_back_to, cwd=repo) is False
    assert (
        mod.superseded(
            late, rolled_back_to, cwd=repo, paused=True, built="h1", released="h1"
        )
        is True
    )
    assert (
        mod.superseded(
            late, rolled_back_to, cwd=repo, paused=True, built="h2", released="h1"
        )
        is False
    )


def test_the_skip_reads_the_pause_and_both_heads_while_paused() -> None:
    (skip,) = [
        s
        for s in _workflow()["jobs"]["apply"]["steps"]
        if s.get("name") == "Skip a merge a newer release already carries"
    ]
    assert skip["env"]["PAUSED"] == "${{ vars.DEPLOY_PAUSED }}"
    assert "--paused --built-head" in skip["run"]
    assert "last-release.sh payload" in skip["run"]


def test_a_failed_newer_release_still_supersedes_an_older_merge(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """#532 review: the newest attempt counts too, since a failed release may have
    updated the VM before failing on beast."""
    mod = _load()
    succeeded = _commit(repo, "services/a.py")
    older = _commit(repo, "services/b.py")
    failed = _commit(repo, "services/c.py")
    monkeypatch.setattr(mod, "REPO_ROOT", repo)

    args = ["superseded", "--commit", older, "--last", succeeded, "--last", failed]
    status = mod.main(args)

    assert status == 0
    assert capsys.readouterr().out.strip() == "SUPERSEDED=true"


def test_apply_checks_merge_order_before_releasing() -> None:
    steps = _workflow()["jobs"]["apply"]["steps"]
    (checkout,) = [s for s in steps if "actions/checkout" in s.get("uses", "")]
    assert checkout["with"]["fetch-depth"] == 0
    names = [s.get("name", s.get("uses", "")) for s in steps]
    order = names.index("Skip a merge a newer release already carries")
    skip = steps[order]
    assert skip["if"] == "github.event_name == 'workflow_run'"
    assert "deploy_decide.py superseded" in skip["run"]
    assert "last-release.sh newest-sha" in skip["run"]
    for later in steps[order + 1 :]:
        if later.get("name") == "Record the outcome":
            continue
        assert "env.SUPERSEDED != 'true'" in later.get("if", ""), later


def test_a_rollback_is_judged_against_the_database_head() -> None:
    script = _apply_script()
    assert "last-release.sh schema" in script
    assert "last-release.sh payload > " not in script


def test_a_refusal_names_the_database_head() -> None:
    mod = _load()
    refusal = mod.release_refusal(
        {"commit": "c1", "alembic_head": "h1"}, {"alembic_head": "h2"}
    )
    assert refusal is not None
    assert "the database is at h2" in refusal


def test_a_rerun_migration_never_starts_a_deploy() -> None:
    """PR 527 review: a rerun of Migrate skips its guarded jobs, and skipped jobs
    conclude success, so only a first attempt may start Deploy."""
    condition = _workflow()["jobs"]["pending"]["if"]
    assert "github.event.workflow_run.run_attempt == 1" in condition


def test_every_file_a_released_image_archives_is_deployable() -> None:
    """PR 527 review: what Deploy's images archive must deploy; db-dump rolls out
    through Terraform's db_dump_image instead, like infra/main-vm."""
    mod = _load()
    tree = ast.parse((ROOT / "scripts" / "build_hosted_image.py").read_text())
    (rows,) = [
        node.value
        for node in tree.body
        if isinstance(node, ast.AnnAssign)
        and getattr(node.target, "id", "") == "IMAGES"
    ]
    assert isinstance(rows, ast.Dict)
    stages = {
        ast.literal_eval(key): call.args[2].id
        for key, call in zip(rows.keys, rows.values, strict=True)
        if isinstance(call, ast.Call)
    }
    released = re.search(r"for image in ([\w -]+); do", WORKFLOW.read_text())
    assert released is not None
    wanted = {stages[name] for name in released[1].split()}
    defined = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
    # A stage's own `_stage_*` helpers (control-plane's `_stage_app`) archive for it.
    wanted |= {
        call.func.id
        for name in wanted
        for call in ast.walk(defined[name])
        if isinstance(call, ast.Call)
        and getattr(call.func, "id", "").startswith("_stage_")
    }
    functions = [defined[name] for name in wanted]
    archived = [
        arg.value
        for function in functions
        for call in ast.walk(function)
        if isinstance(call, ast.Call) and getattr(call.func, "id", "") == "_archive"
        for arg in call.args[1:]
        if isinstance(arg, ast.Constant)
    ]
    assert "scripts/temporal-dev.sh" in archived
    # An archived directory (`web`) is covered by its prefix (`web/`).
    uncovered = [path for path in archived if not mod.deployable([path, f"{path}/"])]
    assert uncovered == []


def test_a_deploy_never_cancels_a_waiting_migration() -> None:
    """#532 review: a group keeps one waiting run, so a Deploy sharing Migrate's queue
    cancelled the newer merge's Migrate. Each kind queues alone, on its acting job."""
    migrate = _workflow(WORKFLOWS / "migrate-database.yml")
    deploy = _workflow()
    assert "concurrency" not in migrate and "concurrency" not in deploy
    migrating = migrate["jobs"]["migrate"]["concurrency"]
    releasing = deploy["jobs"]["apply"]["concurrency"]
    assert migrating == {"group": "production-migrate", "cancel-in-progress": False}
    assert releasing == {"group": "production-deploy", "cancel-in-progress": False}
    assert "concurrency" not in migrate["jobs"]["pending"]
    assert "concurrency" not in deploy["jobs"]["pending"]


# `actions/runs/<id>/jobs` for Migrate runs, as read on 2026-09-28 (run 36500855710
# decided no migration was due; a Migrate paused before deciding skips `pending`).
NOTHING_DUE = {
    "total_count": 2,
    "jobs": [
        {"name": "pending", "status": "completed", "conclusion": "success"},
        {"name": "migrate", "status": "completed", "conclusion": "skipped"},
    ],
}
PAUSED = {
    "total_count": 2,
    "jobs": [
        {"name": "pending", "status": "completed", "conclusion": "skipped"},
        {"name": "migrate", "status": "completed", "conclusion": "skipped"},
    ],
}


def test_a_merge_admitted_by_migrate_deploys_even_if_paused_since() -> None:
    """PR 527 review: once Migrate's `pending` decided, its migration may have
    committed, so Deploy follows that decision rather than a later pause."""
    mod = _load()
    assert mod.migration_admitted(NOTHING_DUE) is True
    assert mod.migration_admitted(PAUSED) is False
    condition = _workflow()["jobs"]["pending"]["if"]
    assert "github.event.workflow_run.event == 'workflow_run'" in condition
    check = next(
        s for s in _workflow()["jobs"]["pending"]["steps"] if s.get("id") == "check"
    )
    assert "deploy_decide.py admitted" in check["run"]


def test_after_a_failed_release_the_next_merge_releases_again(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """PR 527 review: a rollback can leave the VM changed and the Deployment failed;
    the next merge must not read "nothing changed" against the older success."""
    mod = _load()
    head = _git(ROOT, "rev-parse", "HEAD")

    assert mod.main(["pending", "--since", head, "--head", head]) == 0
    assert capsys.readouterr().out.strip() == "deploy=false"
    assert mod.main(["pending", "--since", head, "--head", head, "--retry"]) == 0
    assert capsys.readouterr().out.strip() == "deploy=true"
    check = next(
        s for s in _workflow()["jobs"]["pending"]["steps"] if s.get("id") == "check"
    )
    assert "last-release.sh newest-state" in check["run"]


def test_a_forward_release_is_judged_against_the_database_head_too() -> None:
    """PR 527 review: a later merge's Migrate can take the shared queue before this
    run's Deploy starts, so a fresh build is checked like a rollback."""
    (resolve,) = [
        step
        for step in _workflow()["jobs"]["apply"]["steps"]
        if step.get("name", "").startswith("Resolve the release")
    ]
    before_check, found, _ = resolve["run"].partition("deploy_decide.py check-head")
    assert found
    assert "exit 0" not in before_check


REPO_API = "repos/davidbzyk/general-environments"
FAILED_SHA, RELEASED_SHA = "3" * 40, "2" * 40
FAKE_UV = """#!/usr/bin/env bash
echo "$*" >>"$FAKE_API/uv"
echo "SUPERSEDED=false"
"""


def _github(tmp_path: Path, marker: list[str] | None) -> dict[str, str]:
    """Production Deployments newest first, as deploy.yml and release-pause.sh write
    them: a `main-vm-pause` marker with `marker` statuses (None: no marker), then a
    failed release and the successful one before it."""
    api = tmp_path / "api"
    api.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (("gh", FAKE_GH), ("uv", FAKE_UV)):
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)

    def put(path: str, body: object) -> None:
        (api / f"{path.replace('/', '_')}.json").write_text(json.dumps(body))

    listed = [
        {"id": 3, "sha": FAILED_SHA, "task": "main-vm-release"},
        {"id": 2, "sha": RELEASED_SHA, "task": "main-vm-release"},
    ]
    put(f"{REPO_API}/deployments/3/statuses", [{"state": "failure"}])
    put(f"{REPO_API}/deployments/2/statuses", [{"state": "success"}])
    put(
        f"{REPO_API}/deployments/2",
        {"id": 2, "payload": {"commit": RELEASED_SHA, "alembic_head": "head-2"}},
    )
    if marker is not None:
        listed.insert(0, {"id": 6, "sha": FAILED_SHA, "task": "main-vm-pause"})
        put(f"{REPO_API}/deployments/6/statuses", [{"state": s} for s in marker])
    put(f"{REPO_API}/deployments", listed)
    for name in ("output", "env"):
        (tmp_path / name).write_text("")
    return {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "FAKE_API": str(api),
        "GITHUB_REPOSITORY": "davidbzyk/general-environments",
        "GITHUB_OUTPUT": str(tmp_path / "output"),
        "GITHUB_ENV": str(tmp_path / "env"),
        "RUNNER_TEMP": str(tmp_path),
    }


def _run_step(step: dict, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", "-c", step["run"]], cwd=ROOT, env=env, capture_output=True, text=True
    )


def _check_step() -> dict:
    (check,) = [
        s for s in _workflow()["jobs"]["pending"]["steps"] if s.get("id") == "check"
    ]
    return check


def test_a_failed_release_pauses_the_chain() -> None:
    """A release that touched production and failed opens a `main-vm-pause`
    Deployment, so later merges stop at Migrate until the owner clears it."""
    steps = _workflow()["jobs"]["apply"]["steps"]
    (release,) = [s for s in steps if s.get("id") == "release"]
    assert "set -euo pipefail" in release["run"]
    assert '2>&1 | tee "$RUNNER_TEMP/report"' in release["run"]
    (record,) = [s for s in steps if s.get("name") == "Record the outcome"]
    assert record["if"] == "always() && env.DEPLOYMENT_ID != ''"
    assert record["env"]["RELEASE_OUTCOME"] == "${{ steps.release.outcome }}"
    before, found, after = record["run"].partition('if [ "$OUTCOME" = failure ]')
    assert found
    assert "release-pause.sh pause" not in before
    assert 'infra/main-vm/release-pause.sh pause "$COMMIT"' in after
    # The pause is written before the status, so a failed status post cannot skip it.
    assert record["run"].index("release-pause.sh pause") < record["run"].index(
        "/statuses"
    )


def test_deploy_after_a_dispatched_migrate_holds_while_auto_paused(
    tmp_path: Path,
) -> None:
    env = _github(tmp_path, ["failure"])
    env |= {
        "EVENT": "workflow_run",
        "MIGRATE_EVENT": "workflow_dispatch",
        "TITLE": f"Migrate database {RELEASED_SHA}",
        "MIGRATE_RUN": "1",
    }
    assert _check_step()["env"]["MIGRATE_EVENT"] == (
        "${{ github.event.workflow_run.event }}"
    )

    done = _run_step(_check_step(), env)

    assert done.returncode == 0, done.stderr
    assert (tmp_path / "output").read_text() == (
        f"commit={RELEASED_SHA}\ndeploy=false\n"
    )
    assert "actions/runs" not in (tmp_path / "api" / "calls").read_text()


def test_a_rollback_runs_while_auto_paused(tmp_path: Path) -> None:
    env = _github(tmp_path, ["failure"])
    env |= {"EVENT": "workflow_dispatch", "RELEASE": RELEASED_SHA}

    done = _run_step(_check_step(), env)

    assert done.returncode == 0, done.stderr
    assert (tmp_path / "output").read_text() == (
        f"commit={RELEASED_SHA}\ndeploy=true\n"
    )
    assert not (tmp_path / "api" / "calls").exists()


def _skip_step() -> dict:
    (skip,) = [
        s
        for s in _workflow()["jobs"]["apply"]["steps"]
        if s.get("name") == "Skip a merge a newer release already carries"
    ]
    return skip


@pytest.mark.parametrize(
    ("marker", "paused"), [(["failure"], True), (["inactive", "failure"], False)]
)
def test_an_admitted_merge_reaching_apply_while_auto_paused_is_judged_as_paused(
    tmp_path: Path, marker: list[str], paused: bool
) -> None:
    """With DEPLOY_PAUSED unset, a failed release's pause still lets through only a
    release that carries a new database head."""
    env = _github(tmp_path, marker)
    env |= {
        "COMMIT": "4" * 40,
        "PAUSED": "",
        "BUILT": json.dumps({"commit": "4" * 40, "alembic_head": "head-4"}),
    }

    done = _run_step(_skip_step(), env)

    assert done.returncode == 0, done.stderr
    called = (tmp_path / "api" / "uv").read_text()
    flags = "--paused --built-head head-4 --released-head head-2"
    assert (flags in called) is paused
    assert f"--last {RELEASED_SHA} --last {FAILED_SHA}" in called
    assert (tmp_path / "env").read_text() == "SUPERSEDED=false\n"


def test_the_owner_clears_the_pause_with_one_task() -> None:
    tasks = tomllib.loads((ROOT / "mise.toml").read_text())["tasks"]
    run = tasks["main-vm:resume"]["run"]
    assert "infra/main-vm/release-pause.sh clear" in run
    assert "gh repo view --json nameWithOwner" in run
