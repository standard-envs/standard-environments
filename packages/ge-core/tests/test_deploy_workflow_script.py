"""scripts/deploy_decide.py and .github/workflows/deploy.yml (KTD9)."""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from itertools import pairwise
from pathlib import Path

import pytest
import yaml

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
        # The web image installs .nvmrc's Node release.
        ".nvmrc",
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


def test_a_step_that_builds_images_leaves_git_its_own_github_login() -> None:
    """beast's git gets GitHub logins from `gh`, which takes GH_TOKEN first, so a job
    token there fails the private harbor-patches clone; the lookup has its own name."""
    steps = [
        (
            path.name,
            {**flow.get("env", {}), **job.get("env", {}), **step.get("env", {})},
        )
        for path in (WORKFLOWS / "build-images.yml", WORKFLOWS / "deploy.yml")
        for flow in [_workflow(path)]
        for job in flow["jobs"].values()
        for step in job.get("steps", [])
        if "build_hosted_image.py" in step.get("run", "")
    ]

    assert len(steps) == 2
    for name, env in steps:
        assert not {"GH_TOKEN", "GITHUB_TOKEN"} & set(env), name
        assert env["GE_RELEASES_TOKEN"] == "${{ github.token }}", name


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
    """The head is read from the scripts of the commit the database last migrated to."""
    script = _apply_script()
    assert "last-release.sh schema-sha" in script
    assert 'git archive "$applied" services/api/migrations' in script
    assert "python -m ge_api.db.schema_revision" in script
    assert "last-release.sh payload > " not in script


def test_the_head_read_syncs_with_beasts_own_git_login() -> None:
    """PR 1598 review: beast's git asks `gh`, which prefers `GH_TOKEN`; the job token
    cannot read the private harbor-patches pin an uncached sync would fetch."""
    reads = [
        line
        for line in _apply_script().splitlines()
        if "ge_api.db.schema_revision" in line
    ]
    assert reads and all("env -u GH_TOKEN -u GITHUB_TOKEN uv run" in r for r in reads)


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
    """PR 527 review: what Deploy's images archive must deploy."""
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


def _staged(path: str, staged: list[str]) -> bool:
    """Whether a repo path (an import may omit its extension) lies in a staged path."""
    return any(
        path in (item, f"{item}/")
        or path.startswith(f"{item}/")
        or item.startswith(f"{path}.")
        for item in staged
    )


def test_staged_paths_exist_and_the_web_dockerfile_copies_only_them() -> None:
    """Merge of #1260: `_stage_web` archived a deleted file and missed one the web
    imports; staged paths must exist and cover the web's imports and Docker copies."""
    tree = ast.parse((ROOT / "scripts" / "build_hosted_image.py").read_text())
    archived = {
        function.name: [
            arg.value
            for call in ast.walk(function)
            if isinstance(call, ast.Call) and getattr(call.func, "id", "") == "_archive"
            for arg in call.args[1:]
            if isinstance(arg, ast.Constant)
        ]
        for function in tree.body
        if isinstance(function, ast.FunctionDef)
    }
    missing = [
        path
        for paths in archived.values()
        for path in paths
        if not (ROOT / path).exists()
    ]
    assert missing == []
    web = archived["_stage_web"]
    copied = [
        source
        for line in (ROOT / "images" / "web" / "Dockerfile").read_text().splitlines()
        if line.startswith("COPY ") and "--from=" not in line
        for source in line.split()[1:-1]
    ]
    unstaged = [source for source in copied if not _staged(source, web)]
    assert copied and unstaged == []
    # The build resolves each relative import that leaves `web/` inside its context.
    outside = {
        os.path.relpath(os.path.normpath(file.parent / spec), ROOT)
        for file in (ROOT / "web" / "src").rglob("*.ts*")
        for spec in re.findall(
            r"""(?:from|import\()\s*['"](\.[^'"]+)['"]""", file.read_text()
        )
    }
    imported = sorted(p for p in outside if not p.startswith(("web/", "..")))
    assert imported and [p for p in imported if not _staged(p, web)] == []
    # A staged directory covers an import only when the imported file is in it.
    absent = [
        path
        for path in imported
        if not any(
            (ROOT / f"{path}{suffix}").is_file()
            for suffix in ("", ".ts", ".tsx", ".js", ".json", "/index.ts")
        )
    ]
    assert absent == []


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


def test_deploy_follows_migrates_conclusion_without_reading_its_jobs() -> None:
    """#1150: the jobs endpoint misread a finished Migrate in 3 of 40 runs and Deploy
    skipped silently; a Migrate that skipped `pending` concludes `skipped` anyway."""
    pending = _workflow()["jobs"]["pending"]
    assert "github.event.workflow_run.conclusion == 'success'" in pending["if"]
    assert "github.event.workflow_run.event == 'workflow_run'" in pending["if"]
    check = next(s for s in pending["steps"] if s.get("id") == "check")
    assert "/jobs" not in check["run"] and "admitted" not in check["run"]
    assert not hasattr(_load(), "migration_admitted")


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


def test_a_skip_says_why_and_a_release_names_its_paths(repo: Path) -> None:
    """#1150's skip left no line in the log; each decision now states its reason."""
    mod = _load()
    base = _git(repo, "rev-parse", "HEAD")
    docs = _commit(repo, "okf/runbooks/x.md")
    deploy, why = mod.pending_decision(base, docs, cwd=repo)
    assert deploy is False
    assert why == f"nothing deployable changed in {base}...{docs}"
    code = _commit(repo, "services/api/src/ge_api/main.py")
    deploy, why = mod.pending_decision(base, code, cwd=repo)
    assert deploy is True
    assert why == f"{base}...{code} changes services/api/src/ge_api/main.py"
    deploy, why = mod.pending_decision(base, docs, cwd=repo, retry=True)
    assert deploy is True and "did not succeed" in why
    assert mod.pending_decision("", code, cwd=repo) == (
        True,
        "no successful production release on record",
    )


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


def _point_plugin_job(tmp_path: Path, payload: dict[str, str]) -> tuple[int, str]:
    """Run deploy.yml's plugin-job step on *payload*, on the VM's metadata as main_vm.tf
    writes it."""
    return _point_job(
        tmp_path,
        "Point the plugin-run job at the release",
        payload,
        [
            {"key": "ge-plugin-run-job", "value": "ge-plugin-run-eu"},
            {"key": "ge-plugin-run-region", "value": "europe-west4"},
        ],
    )


def _point_job(
    tmp_path: Path, name: str, payload: dict[str, str], metadata: list[dict[str, str]]
) -> tuple[int, str]:
    """Run deploy.yml's step *name* on *payload* with a recording `gcloud`; its exit
    status and the gcloud arguments it passed (empty when it never called gcloud)."""
    (step,) = [
        s
        for s in _workflow(WORKFLOW)["jobs"]["apply"]["steps"]
        if s.get("name") == name
    ]
    (tmp_path / "payload.json").write_text(json.dumps(payload))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "gcloud.args"
    described = json.dumps({"metadata": {"items": metadata}})
    (bin_dir / "gcloud").write_text(
        f'#!/bin/bash\necho "$*" >> {calls}\n'
        'if [[ "$1 $2 $3" == "compute instances describe" ]]; then '
        f"echo {described!r}; fi\n"
    )
    (bin_dir / "gcloud").chmod(0o755)
    done = subprocess.run(
        ["bash", "-c", step["run"]],
        env={
            **dict(os.environ),
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "RUNNER_TEMP": str(tmp_path),
            "MAIN_VM_INSTANCE": "ge-dev-main",
            "MAIN_VM_ZONE": "us-east1-b",
        },
        capture_output=True,
        text=True,
    )
    return done.returncode, calls.read_text() if calls.exists() else ""


REGISTRY = "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge"
DIGEST = "sha256:" + "a" * 64


def test_the_plugin_job_takes_only_an_image_from_the_releases_own_registry(
    tmp_path: Path,
) -> None:
    """As ge-release.sh pins each image to the VM's registry, the job's image must sit
    beside the control-plane image the VM accepted, never in another project."""
    elsewhere = "us-east1-docker.pkg.dev/someone-else/ge/plugin-run@" + DIGEST
    status, calls = _point_plugin_job(
        tmp_path,
        {
            "control_plane": f"{REGISTRY}/control-plane@{DIGEST}",
            "plugin_run": elsewhere,
        },
    )

    assert status != 0 and calls == ""


def test_the_plugin_job_is_released_with_the_sandbox_launcher(tmp_path: Path) -> None:
    """The release's own plugin-run digest is set together with the launcher flag."""
    image = f"{REGISTRY}/plugin-run@{DIGEST}"
    status, calls = _point_plugin_job(
        tmp_path,
        {"control_plane": f"{REGISTRY}/control-plane@{DIGEST}", "plugin_run": image},
    )

    assert status == 0
    assert f"--image {image} --sandbox-launcher" in calls


BILLING_JOB = [
    {"key": "ge-billing-job", "value": "ge-billing"},
    {"key": "ge-billing-region", "value": "us-east1"},
]


def test_the_billing_job_runs_the_releases_control_plane_digest(tmp_path: Path) -> None:
    """Each release points the job at the image the VM just accepted."""
    image = f"{REGISTRY}/control-plane@{DIGEST}"
    status, calls = _point_job(
        tmp_path,
        "Point the billing job at the release",
        {"control_plane": image, "billing_job": image},
        BILLING_JOB,
    )

    assert status == 0
    assert f"run jobs update ge-billing --region us-east1 --image {image}" in calls


def test_the_billing_job_refuses_anything_but_a_registry_digest(tmp_path: Path) -> None:
    """The job runs as the runtime account, so a tag or other host never reaches it."""
    status, calls = _point_job(
        tmp_path,
        "Point the billing job at the release",
        {
            "control_plane": f"{REGISTRY}/control-plane@{DIGEST}",
            "billing_job": "evil.example/control-plane:latest",
        },
        BILLING_JOB,
    )

    assert status != 0 and "run jobs update" not in calls


def test_a_rollback_past_the_billing_job_leaves_its_image(tmp_path: Path) -> None:
    """A release from before the job holds no `ge_worker.billing_job`, so it names no
    image and the job keeps the one that can run."""
    status, calls = _point_job(
        tmp_path,
        "Point the billing job at the release",
        {"control_plane": f"{REGISTRY}/control-plane@{DIGEST}"},
        BILLING_JOB,
    )

    assert status == 0 and "run jobs update" not in calls


def test_a_build_names_the_billing_job_image_in_its_release() -> None:
    """Only a release built with the job carries the marker the rollback reads."""
    (step,) = [
        s
        for s in _workflow(WORKFLOW)["jobs"]["build"]["steps"]
        if s.get("name") == "Assemble the release payload"
    ]

    assert "billing_job: $control[0].ref" in step["run"]


def test_a_vm_naming_no_billing_job_changes_no_job(tmp_path: Path) -> None:
    """The merge that adds the job deploys before Terraform creates it."""
    image = f"{REGISTRY}/control-plane@{DIGEST}"
    status, calls = _point_job(
        tmp_path,
        "Point the billing job at the release",
        {"control_plane": image, "billing_job": image},
        [],
    )

    assert status == 0 and "run jobs update" not in calls


def test_a_rollback_without_a_plugin_image_leaves_the_job(tmp_path: Path) -> None:
    """A release recorded before plugin-run existed changes nothing on the job."""
    status, calls = _point_plugin_job(
        tmp_path, {"control_plane": f"{REGISTRY}/control-plane@{DIGEST}"}
    )

    assert status == 0 and calls == ""


def test_the_plugin_job_is_found_where_terraform_put_it(tmp_path: Path) -> None:
    """Review (PR 854): Deploy updates the job named by the VM's metadata, in its
    region, never a name and region written into the workflow."""
    image = f"{REGISTRY}/plugin-run@{DIGEST}"
    status, calls = _point_plugin_job(
        tmp_path,
        {"control_plane": f"{REGISTRY}/control-plane@{DIGEST}", "plugin_run": image},
    )

    assert status == 0
    assert "compute instances describe ge-dev-main --zone us-east1-b" in calls
    assert "beta run jobs update ge-plugin-run-eu --region europe-west4" in calls


@pytest.mark.parametrize("filename", ["build-images.yml", "deploy.yml"])
def test_web_build_reads_the_persistent_zero_url(filename: str) -> None:
    """Automatic and recovery builds preserve the configured Zero endpoint."""
    build = _workflow(WORKFLOWS / filename)["jobs"]["build"]
    assert build["env"]["NEXT_PUBLIC_GE_ZERO_URL"] == (
        "${{ vars.NEXT_PUBLIC_GE_ZERO_URL }}"
    )


def _point_zero_vm(
    tmp_path: Path, payload: dict[str, str], *, gcloud_exit: int = 0
) -> tuple[int, str, str, str]:
    """Run deploy.yml's Zero step on *payload* with a recording `gcloud`; its exit
    status, stdout, the gcloud arguments and the bytes `gcloud storage cp -` got."""
    (step,) = [
        s
        for s in _workflow(WORKFLOW)["jobs"]["apply"]["steps"]
        if s.get("name") == "Point the Zero VM at the release"
    ]
    (tmp_path / "payload.json").write_text(json.dumps(payload))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "gcloud").write_text(
        f'#!/bin/bash\necho "$*" >> {tmp_path}/gcloud.args\n'
        f"cat > {tmp_path}/gcloud.stdin\n"
        f"exit {gcloud_exit}\n"
    )
    (bin_dir / "gcloud").chmod(0o755)
    done = subprocess.run(
        ["bash", "-c", step["run"]],
        env={
            **dict(os.environ),
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "RUNNER_TEMP": str(tmp_path),
            "GITHUB_ENV": str(tmp_path / "github_env"),
            "COMMIT": "c" * 40,
            "MAIN_VM_RELEASE_BUCKET": "ge-main-vm-release",
        },
        capture_output=True,
        text=True,
    )

    def read(name: str) -> str:
        """A file the stub wrote, empty when gcloud never ran."""
        path = tmp_path / name
        return path.read_text() if path.exists() else ""

    return done.returncode, done.stdout, read("gcloud.args"), read("gcloud.stdin")


def test_the_zero_vm_is_pointed_at_the_releases_own_image(tmp_path: Path) -> None:
    """zero.json carries the digest the release recorded, as the Zero VM reads it."""
    image = f"{REGISTRY}/zero@{DIGEST}"
    status, _, args, body = _point_zero_vm(
        tmp_path,
        {"control_plane": f"{REGISTRY}/control-plane@{DIGEST}", "zero": image},
    )

    assert status == 0
    assert "storage cp - gs://ge-main-vm-release/zero.json" in args
    assert json.loads(body) == {"image": image, "commit": "c" * 40}


def test_a_failed_zero_write_warns_and_never_fails_the_release(tmp_path: Path) -> None:
    """The next release retries; users read over REST meanwhile."""
    image = f"{REGISTRY}/zero@{DIGEST}"
    status, out, _, _ = _point_zero_vm(
        tmp_path,
        {"control_plane": f"{REGISTRY}/control-plane@{DIGEST}", "zero": image},
        gcloud_exit=1,
    )

    assert status == 0
    assert "::warning title=Zero image not released::" in out
    # Pruning then leaves Zero alone: it still runs a build this release does not name.
    assert (tmp_path / "github_env").read_text() == "ZERO_KEPT=true\n"


def test_a_zero_image_from_another_registry_is_refused_with_a_warning(
    tmp_path: Path,
) -> None:
    """As for plugin-run, the image must sit beside the control-plane image."""
    elsewhere = "us-east1-docker.pkg.dev/someone-else/ge/zero@" + DIGEST
    status, out, args, _ = _point_zero_vm(
        tmp_path,
        {"control_plane": f"{REGISTRY}/control-plane@{DIGEST}", "zero": elsewhere},
    )

    assert status == 0 and args == ""
    assert "::warning title=Zero image not released::" in out


def test_a_rollback_without_a_zero_image_leaves_the_vm(tmp_path: Path) -> None:
    """A release recorded before Zero was built by the pipeline changes nothing."""
    status, _, args, _ = _point_zero_vm(
        tmp_path, {"control_plane": f"{REGISTRY}/control-plane@{DIGEST}"}
    )

    assert status == 0 and args == ""


ZERO_FIRST = "Release Zero first and wait for its report"
ZERO_VM_METADATA = [
    {"key": "ge-zero-instance", "value": "ge-dev-zero"},
    {"key": "ge-zero-zone", "value": "us-east1-b"},
]


def _release_zero_first(
    tmp_path: Path,
    payload: dict[str, str],
    *,
    metadata: list[dict[str, str]] = ZERO_VM_METADATA,
    reported: str | None = None,
    later: str | None = None,
    poll_seconds: str | None = "0.1",
    timeout_seconds: str = "1",
) -> tuple[int, str, str, str]:
    """Run deploy.yml's forward Zero step on a stub reading *reported*, then *later*
    plus the attempt; returns status, output, gcloud args and `storage cp -` bytes."""
    (step,) = [
        s
        for s in _workflow(WORKFLOW)["jobs"]["apply"]["steps"]
        if s.get("name") == ZERO_FIRST
    ]
    (tmp_path / "payload.json").write_text(json.dumps(payload))
    if reported is not None:
        (tmp_path / "attribute").write_text(reported)
    described = json.dumps({"metadata": {"items": metadata}})
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "gcloud").write_text(
        f'#!/bin/bash\necho "$*" >> {tmp_path}/gcloud.args\n'
        'case "$1 $2 $3" in\n'
        f"  'compute instances describe') echo {described!r} ;;\n"
        "  'compute instances get-guest-attributes')\n"
        + (
            f'    if [ -s {tmp_path}/reads ]; then echo "{later} attempt '
            f'$(jq -r .attempt {tmp_path}/gcloud.stdin)"; '
            f"else cat {tmp_path}/attribute 2>/dev/null; fi\n"
            if later is not None
            else f"    cat {tmp_path}/attribute 2>/dev/null\n"
        )
        + f"    echo read >> {tmp_path}/reads ;;\n"
        f"  'storage cp -') cat > {tmp_path}/gcloud.stdin ;;\n"
        "esac\n"
    )
    (bin_dir / "gcloud").chmod(0o755)
    if poll_seconds is None:
        # A sleep that records its interval, then fails the step to end the wait.
        (bin_dir / "sleep").write_text(
            f'#!/bin/bash\necho "$1" > {tmp_path}/slept\nexit 1\n'
        )
        (bin_dir / "sleep").chmod(0o755)
    poll = (
        {} if poll_seconds is None else {"GE_ZERO_RELEASE_POLL_SECONDS": poll_seconds}
    )
    done = subprocess.run(
        ["bash", "-c", step["run"]],
        env={
            **dict(os.environ),
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "RUNNER_TEMP": str(tmp_path),
            "COMMIT": "c" * 40,
            "MAIN_VM_INSTANCE": "ge-dev-main",
            "MAIN_VM_ZONE": "us-east1-b",
            "MAIN_VM_RELEASE_BUCKET": "ge-main-vm-release",
            "GE_ZERO_RELEASE_TIMEOUT_SECONDS": timeout_seconds,
            **poll,
        },
        capture_output=True,
        cwd=ROOT,
        text=True,
    )

    def read(name: str) -> str:
        """A file the stub wrote, empty when gcloud never wrote it."""
        path = tmp_path / name
        return path.read_text() if path.exists() else ""

    return (
        done.returncode,
        done.stdout + done.stderr,
        read("gcloud.args"),
        read("gcloud.stdin"),
    )


def test_a_forward_release_moves_zero_before_the_web_and_a_rollback_after() -> None:
    """zero-cache serves every older client but refuses a newer one (Zero 1.10's sync
    protocol v52 against 1.9): it is never older than the web it serves (#1195)."""
    steps = [s.get("name") for s in _workflow(WORKFLOW)["jobs"]["apply"]["steps"]]
    by_name = {s.get("name"): s for s in _workflow(WORKFLOW)["jobs"]["apply"]["steps"]}
    web = steps.index("Release to the main VM and wait for its report")
    assert (
        steps.index(ZERO_FIRST) < web < steps.index("Point the Zero VM at the release")
    )
    assert "env.BUILT != ''" in by_name[ZERO_FIRST]["if"]
    assert "env.BUILT == ''" in by_name["Point the Zero VM at the release"]["if"]


def test_the_web_waits_until_the_zero_vm_runs_the_releases_image(
    tmp_path: Path,
) -> None:
    """The Zero VM named by the main VM's metadata reports the release's own digest."""
    image = f"{REGISTRY}/zero@{DIGEST}"
    status, out, args, body = _release_zero_first(
        tmp_path,
        {"control_plane": f"{REGISTRY}/control-plane@{DIGEST}", "zero": image},
        later=f"running {image}",
        # Bash counts whole seconds, so a 1 s wait can end after the first read.
        timeout_seconds="30",
    )

    assert status == 0, out
    written = json.loads(body)
    assert written.pop("attempt")  # a rerun is a new attempt the poller retries
    assert written == {"image": image, "commit": "c" * 40}
    assert "storage cp - gs://ge-main-vm-release/zero.json" in args
    assert (
        "compute instances get-guest-attributes ge-dev-zero --zone us-east1-b" in args
    )


@pytest.mark.parametrize(
    "reported",
    [
        None,
        f"running {REGISTRY}/zero@sha256:{'b' * 64}",
        f"running {REGISTRY}/zero@{DIGEST}",
        "could not start it; restored",
    ],
)
def test_a_zero_vm_that_never_runs_the_image_holds_the_web(
    tmp_path: Path, reported: str | None
) -> None:
    """Silence, another digest, a report from before this attempt (review, #1203), or a
    failed swap all end the release before the web."""
    status, out, _, _ = _release_zero_first(
        tmp_path,
        {
            "control_plane": f"{REGISTRY}/control-plane@{DIGEST}",
            "zero": f"{REGISTRY}/zero@{DIGEST}",
        },
        reported=reported,
    )

    assert status != 0
    assert "did not report" in out


def test_a_forward_release_without_a_zero_image_holds_the_web(tmp_path: Path) -> None:
    """A fresh build that made no Zero image cannot vouch for the client it ships."""
    status, out, args, _ = _release_zero_first(
        tmp_path, {"control_plane": f"{REGISTRY}/control-plane@{DIGEST}", "zero": ""}
    )

    assert status != 0 and "storage cp" not in args
    assert "::error title=Zero not released::" in out


def test_a_zero_image_from_another_registry_holds_the_web(tmp_path: Path) -> None:
    """As for plugin-run, the image must sit beside the control-plane image."""
    elsewhere = "us-east1-docker.pkg.dev/someone-else/ge/zero@" + DIGEST
    status, _, args, _ = _release_zero_first(
        tmp_path,
        {"control_plane": f"{REGISTRY}/control-plane@{DIGEST}", "zero": elsewhere},
    )

    assert status != 0 and "storage cp" not in args


def test_a_main_vm_that_names_no_zero_vm_holds_the_web(tmp_path: Path) -> None:
    """Without Terraform's ge-zero-instance key, Zero off and unknown look alike."""
    status, out, args, _ = _release_zero_first(
        tmp_path,
        {
            "control_plane": f"{REGISTRY}/control-plane@{DIGEST}",
            "zero": f"{REGISTRY}/zero@{DIGEST}",
        },
        metadata=[],
    )

    assert status != 0 and "storage cp" not in args
    assert "ge-zero-instance" in out


def test_a_zero_key_with_no_value_reads_as_zero_off(tmp_path: Path) -> None:
    """Review: an empty metadata value may come back without its `value` field."""
    status, out, args, _ = _release_zero_first(
        tmp_path,
        {
            "control_plane": f"{REGISTRY}/control-plane@{DIGEST}",
            "zero": f"{REGISTRY}/zero@{DIGEST}",
        },
        metadata=[{"key": "ge-zero-instance"}, {"key": "ge-zero-zone"}],
    )

    assert status == 0, out
    assert "storage cp" not in args


def test_the_zero_wait_stays_under_the_guest_attribute_quota(tmp_path: Path) -> None:
    """Review, #1203: Compute Engine allows 10 guest-attribute queries a minute per VM
    and may drop an attribute being written past that, so Deploy reads at most 6."""
    _release_zero_first(
        tmp_path,
        {
            "control_plane": f"{REGISTRY}/control-plane@{DIGEST}",
            "zero": f"{REGISTRY}/zero@{DIGEST}",
        },
        poll_seconds=None,
    )

    assert float((tmp_path / "slept").read_text()) >= 10


@pytest.mark.parametrize("zero", [f"{REGISTRY}/zero@{DIGEST}", ""])
def test_with_zero_off_the_web_releases_alone(tmp_path: Path, zero: str) -> None:
    """zero_enabled=false leaves ge-zero-instance empty: no zero-cache to outrun."""
    status, _, args, _ = _release_zero_first(
        tmp_path,
        {"control_plane": f"{REGISTRY}/control-plane@{DIGEST}", "zero": zero},
        metadata=[
            {"key": "ge-zero-instance", "value": ""},
            {"key": "ge-zero-zone", "value": ""},
        ],
    )

    assert status == 0 and "storage cp" not in args


@pytest.mark.parametrize("filename", ["build-images.yml", "deploy.yml"])
def test_both_workflows_build_the_zero_image(filename: str) -> None:
    """Zero is built on merge like the other release images."""
    text = (WORKFLOWS / filename).read_text()
    assert "for image in control-plane web plugin-run; do" in text
    assert 'build_hosted_image.py zero --image-version "sha-${COMMIT}" --reuse' in text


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


def test_build_avoids_an_arrival_ordered_concurrency_group() -> None:
    """The older #1097 Build arrived late and cancelled #1099 on 2026-10-19."""
    build = _workflow(WORKFLOWS / "build-images.yml")
    assert "concurrency" not in build
    assert all("concurrency" not in job for job in build["jobs"].values())


def _image_step(path: Path, name: str) -> str:
    """The run script of *path*'s build-job step called *name*."""
    (step,) = [
        s for s in _workflow(path)["jobs"]["build"]["steps"] if s.get("name") == name
    ]
    return step["run"]


def _build_without_zero(
    tmp_path: Path, path: Path, name: str
) -> subprocess.CompletedProcess[str]:
    """Run *path*'s image step *name* with a `uv` stub whose Zero build fails."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "uv").write_text(
        '#!/bin/bash\ncase " $* " in *" zero "*) exit 1 ;; esac\n'
        'echo "$*" >> "$RUNNER_TEMP/built"\necho \'{"ref": "r"}\'\n'
    )
    (bin_dir / "uv").chmod(0o755)
    return subprocess.run(
        ["bash", "-c", _image_step(path, name)],
        env={
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "RUNNER_TEMP": str(tmp_path),
            "COMMIT": "c" * 40,
        },
        capture_output=True,
        text=True,
    )


def test_a_failed_zero_image_on_merge_leaves_it_to_deploy(tmp_path: Path) -> None:
    """Principal, 2026-10-25: Build images still ships the app images; Deploy builds
    Zero again with --reuse, and that build is the one the release waits on."""
    done = _build_without_zero(
        tmp_path,
        WORKFLOWS / "build-images.yml",
        "Build and push the release images for this commit",
    )
    assert done.returncode == 0, done.stderr
    assert "::warning title=Zero image not built::" in done.stdout
    assert (tmp_path / "built").read_text().count("--reuse") == 3


def test_a_release_whose_zero_image_cannot_be_built_leaves_the_hold_to_the_zero_step(
    tmp_path: Path,
) -> None:
    """Review, #1203: with Zero off nothing needs the image, so the build only warns;
    with Zero on, the empty ref holds the web in the Zero step (tested below)."""
    done = _build_without_zero(
        tmp_path,
        WORKFLOW,
        "Name the release images by digest, reusing what Build images pushed on merge",
    )
    assert done.returncode == 0, done.stderr
    assert "::warning title=Zero image not built::" in done.stdout
    assert json.loads((tmp_path / "zero.json").read_text()) == {"ref": ""}
