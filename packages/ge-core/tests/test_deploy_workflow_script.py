"""scripts/deploy_decide.py and .github/workflows/deploy.yml (KTD9)."""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from scripts.repo_scans import scanned_files

ROOT = Path(__file__).resolve().parents[3]
#: The files this guard reads (grammar: `scripts/repo_scans.py`).
SCANS = ("web/src/**/*.ts*",)
WORKFLOW = ROOT / ".github" / "workflows" / "deploy.yml"


def _load():
    spec = importlib.util.spec_from_file_location(
        "deploy_decide", ROOT / "scripts" / "deploy_decide.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A git repo with one base commit on main."""
    return _repo(tmp_path)


def _repo(tmp_path: Path) -> Path:
    """Make *tmp_path* a git repo with one base commit on main."""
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
    """Docs and workflow files ride no image, so a release of them deploys nothing."""
    mod = _load()
    base = _git(repo, "rev-parse", "HEAD")
    head = _commit(repo, "okf/runbooks/x.md", ".github/workflows/ci.yml")

    assert mod.pending_decision(base, head, cwd=repo)[0] is False


@pytest.mark.parametrize(
    "path",
    [
        "services/api/src/ge_api/main.py",
        "web/src/app/page.tsx",
        "scripts/hosted_image_apt.sh",
        "scripts/hosted_build_record.py",
        "uv.lock",
        # The image build and beast's `uv sync` run from the root workspace.
        "pyproject.toml",
        ".python-version",
        # The web image installs .nvmrc's Node release.
        ".nvmrc",
    ],
)
def test_a_change_the_images_carry_deploys(repo: Path, path: str) -> None:
    """Any path an image is built from makes the release deploy."""
    mod = _load()
    base = _git(repo, "rev-parse", "HEAD")
    head = _commit(repo, path)

    assert mod.pending_decision(base, head, cwd=repo)[0] is True


def test_main_vm_runtime_files_roll_out_through_a_deploy(repo: Path) -> None:
    """The two runtime files are deployable; startup-only files are not."""
    mod = _load()
    base = _git(repo, "rev-parse", "HEAD")
    head = _commit(repo, "infra/main-vm/compose.yaml")

    assert mod.pending_decision(base, head, cwd=repo)[0] is True


def test_with_no_production_deployment_on_record_it_deploys(repo: Path) -> None:
    """With no successful production deployment on record, everything is new."""
    mod = _load()
    head = _git(repo, "rev-parse", "HEAD")

    assert mod.pending_decision("", head, cwd=repo)[0] is True


def _sandbox_pair(commit: str, tree: str = "a" * 40) -> dict:
    """Make a paired payload whose app and sidecar images are unchanged."""
    return {
        "commit": commit,
        "pair": {"private": {"sha": tree}, "release_id": "12-1"},
        "run_number": 5,
        "sandbox_recipe_tree": tree,
        **dict.fromkeys(
            (
                "web",
                "control_plane",
                "zero",
                "plugin_run",
                "runtime",
                "sidecar",
                "alembic_head",
            ),
            "unchanged",
        ),
    }


@pytest.mark.parametrize("change", ["recipe", "shell", "ca", "unfinished", "none"])
def test_sandbox_base_decides_independently_of_app(repo: Path, change: str) -> None:
    """The recipe, shell, configured CA or unfinished attempt can arm the bake."""
    mod = _load()
    base = _commit(
        repo,
        "sandbox_image/shell.digest",
        "infra/sandboxes/outputs.tf",
        "infra/sandboxes/kms.tf",
        "infra/control-plane/dev/main_vm.tf",
    )
    released = _sandbox_pair(base)
    inputs = mod.sandbox_base_inputs(released, base, cwd=repo)
    prior = {"inputs": inputs, "outcome": "ready"}
    candidate = released
    infra = base
    if change == "recipe":
        candidate = _sandbox_pair(base, "b" * 40)
        assert not mod.pending_decision(
            base, base, candidate=candidate, released=released, cwd=repo
        )[0]
    elif change == "shell":
        (repo / "sandbox_image/shell.digest").write_text("another digest\n")
        _git(repo, "commit", "-qam", "new shell")
        candidate = _sandbox_pair(_git(repo, "rev-parse", "HEAD"))
    elif change == "ca":
        (repo / "infra/sandboxes/outputs.tf").write_text("a different CA version\n")
        _git(repo, "commit", "-qam", "new CA output")
        infra = _git(repo, "rev-parse", "HEAD")
    elif change == "unfinished":
        prior["outcome"] = "in_progress"
    else:
        infra = _commit(repo, "okf/runbooks/note.md")

    inputs = mod.sandbox_base_inputs(candidate, infra, cwd=repo)
    assert mod.sandbox_base_pending(inputs, prior) == (change != "none")
    assert not mod.sandbox_base_pending(
        mod.sandbox_base_inputs({"commit": base}, infra, cwd=repo), prior
    )


def test_sandbox_base_job_pins_hosted_and_runs_independently() -> None:
    """Only a forward unpaused release starts the serial bake after Terraform."""
    job = _workflow()["jobs"]["sandbox-base"]
    assert job["needs"] == ["pending", "build", "terraform"]
    assert job["environment"] == "production"
    assert job["permissions"]["id-token"] == "write"
    assert job["concurrency"] == {
        "group": "sandbox-base-bake",
        "cancel-in-progress": False,
        "queue": "max",
    }
    assert "github.event_name == 'workflow_run'" in job["if"]
    assert "vars.DEPLOY_PAUSED != 'true'" in job["if"]
    assert "needs.pending.outputs.sandbox_base == 'true'" in job["if"]
    reader = next(s for s in job["steps"] if s.get("id") == "bake_reader")
    assert reader["with"]["permission-contents"] == "read"
    checkout = next(s for s in job["steps"] if s.get("id") == "bake_checkout")
    assert checkout["with"]["ref"] == "${{ steps.bake_preflight.outputs.hosted_sha }}"
    assert checkout["with"]["persist-credentials"] is False
    assert checkout["with"]["path"] == ".hosted"
    cleanup = next(
        s for s in job["steps"] if "Remove the hosted checkout" in s.get("name", "")
    )
    assert "always()" in cleanup["if"]
    assert "needs.pending.outputs.sandbox_base_waiting == 'true'" in job["if"]


def test_sandbox_gateway_runbook_stays_under_terraform_settings() -> None:
    """Keep the gateway procedure with the metadata and Terraform steps it uses."""
    note = (ROOT / "okf/runbooks/main-vm.md").read_text()
    gateway = note.index("\n### Sandbox gateway rollouts\n")
    assert (
        note[:gateway]
        .rsplit("\n## ", 1)[-1]
        .startswith("Sandbox settings from Terraform\n")
    )


def test_sandbox_base_fresh_compares_a_newer_commit_and_same_commit_build(
    repo: Path,
) -> None:
    """A delayed job cannot replace the selection of either newer release."""
    mod = _load()
    base = _git(repo, "rev-parse", "HEAD")
    later = _commit(repo, "example")
    build = _sandbox_pair(base)
    newer_attempt = {**build, "pair": {**build["pair"], "release_id": "12-2"}}
    newer_build = {**build, "run_number": 6}
    assert mod.sandbox_base_fresh(build, [build], main_ref=later, cwd=repo)
    for selection in (_sandbox_pair(later), newer_build, newer_attempt):
        assert not mod.sandbox_base_fresh(build, [selection], main_ref=later, cwd=repo)
    assert mod.sandbox_base_fresh(
        newer_build, [newer_attempt], main_ref=later, cwd=repo
    )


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

    assert status == 3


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
    """Each Deploy job runs on beast, and each that releases uses `production`."""
    jobs = _workflow()["jobs"]

    assert set(jobs) == {
        "pending",
        "build",
        "apply",
        "billing",
        "gateway",
        "terraform",
        "sandbox-gateway",
        "sandbox-base",
    }
    for name, job in jobs.items():
        assert job["runs-on"] == ["self-hosted", "beast"], name
    assert jobs["build"]["environment"] == "production"
    assert jobs["apply"]["environment"] == "production"
    assert jobs["billing"]["environment"] == "production"
    assert jobs["gateway"]["environment"] == "production"
    assert jobs["sandbox-gateway"]["environment"] == "production"
    assert jobs["sandbox-gateway"]["concurrency"] == {
        "group": "sandbox-gateway-apply",
        "cancel-in-progress": False,
    }
    assert jobs["sandbox-gateway"]["needs"] == [
        "pending",
        "build",
        "apply",
        "terraform",
    ]


def test_deploys_run_after_migrations_one_at_a_time_and_can_be_paused() -> None:
    workflow = _workflow()

    run = workflow["on"]["workflow_run"]
    assert run["workflows"] == ["Migrate database"]
    assert run["branches"] == ["main"]
    assert workflow["on"]["workflow_dispatch"]["inputs"]["release"]["required"] is True
    assert workflow["jobs"]["apply"]["concurrency"] == {
        "group": "production-deploy",
        "cancel-in-progress": False,
        "queue": "max",
    }
    assert "vars.DEPLOY_PAUSED != 'true'" in workflow["jobs"]["pending"]["if"]


#: What a merge runs, and what a published release runs (ADR-0028).
MERGE_CHAIN = ("ci.yml", "build-images.yml")
RELEASE_CHAIN = ("release.yml", "migrate-database.yml", "deploy.yml")
CHAIN = (*MERGE_CHAIN, *RELEASE_CHAIN)


def test_only_the_hourly_tick_starts_a_release() -> None:
    """ADR-0028 with the owner's 12-11 decision: a merge starts no release, no window
    workflow exists, and the one clock is Migrate's hourly schedule (STA-582)."""
    assert not (WORKFLOWS / "release-window.yml").exists()
    for name in CHAIN:
        triggers = _workflow(WORKFLOWS / name)["on"]
        if name == "migrate-database.yml":
            assert triggers["schedule"] == [{"cron": "23 * * * *"}]
        else:
            assert "schedule" not in triggers, name
        assert "Release window" not in triggers.get("workflow_run", {}).get(
            "workflows", []
        ), name


def _follows(downstream: str) -> dict[str, object]:
    """The workflow_run trigger `downstream` follows."""
    return _workflow(WORKFLOWS / downstream)["on"]["workflow_run"]


def _name(upstream: str) -> str:
    """The `name:` a workflow_run trigger names `upstream` by."""
    return _workflow(WORKFLOWS / upstream)["name"]


def test_a_merge_builds_images_and_a_release_migrates_and_deploys() -> None:
    """ADR-0028: each hop names the previous workflow's `name:`, so a rename cannot
    silently cut a release off from production; a merge reaches only Build images."""
    ci, build = MERGE_CHAIN
    release, migrate, deploy = RELEASE_CHAIN
    on_main = {"types": ["completed"], "branches": ["main"]}
    assert _follows(build) == {"workflows": [_name(ci)], **on_main}
    assert _workflow(WORKFLOWS / release)["on"] == {"release": {"types": ["published"]}}
    # A release run's head_branch is its tag, so Migrate filters no branch.
    assert _follows(migrate) == {"workflows": [_name(release)], "types": ["completed"]}
    assert _follows(deploy) == {"workflows": [_name(migrate)], **on_main}
    for name in CHAIN:
        assert _name(build) not in str(_workflow(WORKFLOWS / name)["on"]), name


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


def test_a_release_migrates_and_deploys_its_tag_commit() -> None:
    """Each run's own head_sha is main's tip when it starts; the release's
    tag commit rides Release's and Migrate's run names down to Deploy (ADR-0028)."""
    build = _workflow(WORKFLOWS / "build-images.yml")
    release = _workflow(WORKFLOWS / "release.yml")
    migrate = _workflow(WORKFLOWS / "migrate-database.yml")
    assert build["run-name"] == (
        "Build images ${{ github.event.workflow_run.head_sha || github.sha }}"
    )
    assert release["run-name"] == (
        "Release ${{ github.event.release.tag_name }} ${{ github.sha }}"
    )
    assert migrate["run-name"] == (
        "Migrate database ${{ github.event.workflow_run.display_title || github.sha }}"
    )
    (check,) = [
        s for s in migrate["jobs"]["pending"]["steps"] if s.get("id") == "check"
    ]
    # The preflight's choice (a tick's may be behind the tip); a dispatch skips it.
    named = "steps.built.outputs.sha || steps.commit.outputs.sha"
    selected = f"${{{{ steps.pair.outputs.public_sha || {named} }}}}"
    (pair,) = [s for s in migrate["jobs"]["pending"]["steps"] if s.get("id") == "pair"]
    assert pair["env"]["SHA"] == f"${{{{ {named} }}}}"
    assert check["env"]["TESTED_SHA"] == selected
    assert migrate["jobs"]["pending"]["outputs"]["commit"] == selected
    jobs = _workflow()["jobs"]
    assert jobs["pending"]["outputs"]["commit"] == (
        "${{ steps.check.outputs.app_commit || steps.check.outputs.commit }}"
    )
    assert (
        jobs["pending"]["outputs"]["infra_commit"]
        == "${{ steps.check.outputs.commit }}"
    )
    for job in ("gateway", "terraform"):
        assert jobs[job]["env"]["COMMIT"] == "${{ needs.pending.outputs.infra_commit }}"
    assert (
        jobs["terraform"]["steps"][0]["with"]["ref"]
        == "${{ needs.pending.outputs.infra_commit }}"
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


def test_migrate_takes_the_commit_from_releases_title(tmp_path: Path) -> None:
    """A release-triggered Migrate ships the commit Release's title ends with."""
    done = _name_commit(tmp_path, "workflow_run", f"Release r20261210-1200 {'a' * 40}")
    assert done.returncode == 0, done.stderr
    assert (tmp_path / "output").read_text() == f"sha={'a' * 40}\n"


def test_a_dispatched_migrate_takes_main(tmp_path: Path) -> None:
    done = _name_commit(tmp_path, "workflow_dispatch", "")
    assert done.returncode == 0, done.stderr
    assert (tmp_path / "output").read_text() == f"sha={'b' * 40}\n"


def test_a_scheduled_migrate_takes_mains_tip(tmp_path: Path) -> None:
    """A tick starts from main's tip; the preflight then picks the newest built one."""
    done = _name_commit(tmp_path, "schedule", "")
    assert done.returncode == 0, done.stderr
    assert (tmp_path / "output").read_text() == f"sha={'b' * 40}\n"


def _release_check(target: str, tag_commit: str) -> subprocess.CompletedProcess:
    """Release's one step, as the `release` event runs it: `GITHUB_SHA` is the tag's
    commit and `TARGET` the `--target` the release was cut with."""
    (step,) = _workflow(WORKFLOWS / "release.yml")["jobs"]["named"]["steps"]
    return subprocess.run(
        ["bash", "-c", step["run"]],
        env={
            **dict(os.environ),
            "TAG": "r20261211-1200",
            "TARGET": target,
            "GITHUB_SHA": tag_commit,
        },
        capture_output=True,
        text=True,
    )


def test_release_reads_its_target_and_tag_from_the_event() -> None:
    (step,) = _workflow(WORKFLOWS / "release.yml")["jobs"]["named"]["steps"]
    assert step["env"] == {
        "TAG": "${{ github.event.release.tag_name }}",
        "TARGET": "${{ github.event.release.target_commitish }}",
    }


def test_a_release_whose_tag_sits_on_its_target_passes() -> None:
    done = _release_check("a" * 40, "a" * 40)
    assert done.returncode == 0, done.stderr
    assert f"ships {'a' * 40}" in done.stdout


def test_a_tag_that_already_existed_at_another_commit_is_refused() -> None:
    """`--target B` with a tag someone made at A first releases A; Release
    fails, so Migrate and Deploy never ship A."""
    done = _release_check("b" * 40, "a" * 40)
    assert done.returncode == 1
    assert f"is at {'a' * 40}, not the requested {'b' * 40}" in done.stderr


@pytest.mark.parametrize("target", ["main", "a" * 12, "A" * 40, ""])
def test_a_release_not_cut_at_a_full_commit_is_refused(target: str) -> None:
    """The event carries no SHA for a branch target, so only a full SHA is accepted."""
    done = _release_check(target, "a" * 40)
    assert done.returncode == 1
    assert "not a full commit SHA" in done.stderr


def test_a_release_title_without_a_commit_is_refused(tmp_path: Path) -> None:
    """A Release title with no commit as its last word stops Migrate."""
    done = _name_commit(tmp_path, "workflow_run", "Release r20261210-1200")
    assert done.returncode == 1
    assert "No full commit to ship" in done.stderr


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
        if s.get("name") == "Skip a release a newer release already carries"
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
    order = names.index("Skip a release a newer release already carries")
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
    (resolve,) = [
        step
        for step in _workflow()["jobs"]["apply"]["steps"]
        if step.get("name", "").startswith("Resolve the release")
    ]
    script = resolve["run"]
    assert "last-release.sh schema-sha" in script
    assert 'git archive "$applied" services/api/migrations' in script
    assert "python -m ge_api.db.schema_revision" in script
    assert "last-release.sh payload > " not in script
    assert '--current "$RUNNER_TEMP/current.json"' in script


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
        and key is not None
        and isinstance(call.args[2], ast.Name)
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
        and isinstance(call.func, ast.Name)
        and call.func.id.startswith("_stage_")
    }
    functions = [defined[name] for name in wanted]
    archived = [
        path for function in functions for path in _archive_paths(tree, function)
    ]
    assert "scripts/temporal-dev.sh" in archived
    # An archived directory (`web`) is covered by its prefix (`web/`).
    uncovered = [path for path in archived if not mod.deployable([path, f"{path}/"])]
    assert uncovered == []


def test_bun_version_is_deployable() -> None:
    """A `.bun-version`-only change must trigger Build and Deploy."""
    mod = _load()
    assert mod.deployable([".bun-version"]) == [".bun-version"]


def test_the_sandbox_shell_digest_is_deployable() -> None:
    """A shell pin bump must trigger Build images and Deploy."""
    mod = _load()
    assert mod.deployable(["sandbox_image/shell.digest"]) == [
        "sandbox_image/shell.digest"
    ]


def _staged(path: str, staged: list[str]) -> bool:
    """Whether a repo path (an import may omit its extension) lies in a staged path."""
    return any(
        path in (item, f"{item}/")
        or path.startswith(f"{item}/")
        or item.startswith(f"{path}.")
        for item in staged
    )


def _archive_paths(tree: ast.Module, function: ast.FunctionDef) -> list[str]:
    """Read literal archive paths and shared tuples from the builder's syntax."""
    groups = {
        node.targets[0].id: ast.literal_eval(node.value)
        for node in tree.body
        if isinstance(node, ast.Assign)
        and isinstance(node.targets[0], ast.Name)
        and isinstance(node.value, ast.Tuple)
        and all(isinstance(item, ast.Constant) for item in node.value.elts)
    }
    paths = []
    for call in ast.walk(function):
        if not isinstance(call, ast.Call) or getattr(call.func, "id", "") != "_archive":
            continue
        for arg in call.args[1:]:
            if isinstance(arg, ast.Constant):
                assert isinstance(arg.value, str)
                paths.append(arg.value)
            elif isinstance(arg, ast.Starred) and isinstance(arg.value, ast.Name):
                paths.extend(groups[arg.value.id])
    return paths


def test_staged_paths_exist_and_the_web_dockerfile_copies_only_them() -> None:
    """Merge of #1260: `_stage_web` archived a deleted file and missed one the web
    imports; staged paths must exist and cover the web's imports and Docker copies."""
    tree = ast.parse((ROOT / "scripts" / "build_hosted_image.py").read_text())
    archived = {
        function.name: _archive_paths(tree, function)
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
        for file in scanned_files(ROOT, SCANS, untracked=True)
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


def test_a_migration_waits_for_a_running_deploy_and_neither_cancels_the_other() -> None:
    """STA-1553: a migration landed inside a running Deploy and the workers stopped.
    One queue orders them; `max` keeps every waiting run, which #532's group did not."""
    migrate = _workflow(WORKFLOWS / "migrate-database.yml")
    deploy = _workflow()
    assert "concurrency" not in migrate and "concurrency" not in deploy
    migrating = migrate["jobs"]["migrate"]["concurrency"]
    releasing = deploy["jobs"]["apply"]["concurrency"]
    assert migrating == releasing
    assert releasing == {
        "group": "production-deploy",
        "cancel-in-progress": False,
        "queue": "max",
    }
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


def test_deploy_admits_a_migrate_the_four_hourly_tick_started() -> None:
    """A tick's Migrate carries the owner's actor into Deploy, as a release's does; a
    pause after the tick's Migrate decided lets its Deploy finish, at the newer head."""
    condition = _workflow()["jobs"]["pending"]["if"]
    assert condition == (
        "github.ref == 'refs/heads/main'"
        " && github.actor_id == '130847618'"
        " && (github.event_name == 'workflow_dispatch'"
        " || (github.event.workflow_run.conclusion == 'success'"
        " && github.event.workflow_run.run_attempt == 1"
        " && (github.event.workflow_run.event == 'workflow_run'"
        " || github.event.workflow_run.event == 'schedule'"
        " || vars.DEPLOY_PAUSED != 'true')))"
    )


def test_a_tick_with_nothing_to_ship_skips_every_job_that_opens_a_deployment() -> None:
    """STA-582: GitHub opens an environment Deployment for every job that names one,
    whatever its steps decide, so a no-op tick must skip the jobs themselves."""
    workflow = _workflow()
    jobs = workflow["jobs"]
    assert jobs["pending"]["outputs"]["noop"] == "${{ steps.check.outputs.noop }}"
    check = {step.get("name"): step for step in jobs["pending"]["steps"]}[
        "Decide whether anything deployable changed since the last production release"
    ]
    assert (
        check["env"]["TICK"] == "${{ github.event.workflow_run.event == 'schedule' }}"
    )
    assert 'echo "noop=true" >> "$GITHUB_OUTPUT"' in check["run"]
    # The mark needs the gateway's and Terraform's own decisions (a skipped or failed
    # apply keeps its job); the gateway compares against its own last apply.
    assert (
        'gateway_since="$(infra/main-vm/last-release.sh gateway-sha)"' in check["run"]
    )
    assert (
        '--since "$gateway_since" --head "$HEAD_SHA" --failed "$gateway_failed"'
        in (check["run"])
    )
    assert '"$decision" == *deploy=false*' in check["run"]
    assert (
        '--commit "$HEAD_SHA" --last "$last" --failed "$failed" --tick'
        in (check["run"])
    )
    assert (
        '"$gateway" == *gateway=false* && "$terraform" == *SUPERSEDED=true*'
        in (check["run"])
    )
    # Build and apply gate on deploy. The Terraform and gateway jobs gate on noop.
    # Sandbox-base and billing have separate guards.
    assert {name for name, job in jobs.items() if "environment" in job} == {
        "build",
        "apply",
        "billing",
        "gateway",
        "terraform",
        "sandbox-gateway",
        "sandbox-base",
    }
    for name in ("gateway", "terraform", "sandbox-gateway"):
        assert "needs.pending.outputs.noop != 'true'" in jobs[name]["if"], name
    assert "needs.pending.outputs.sandbox_base == 'true'" in jobs["sandbox-base"]["if"]
    assert "vars.SANDBOX_GATEWAY_PROJECT != ''" in jobs["sandbox-gateway"]["if"]
    assert "needs.apply.outputs.superseded" not in jobs["sandbox-gateway"]["if"]
    assert "github.event_name == 'workflow_dispatch'" in jobs["sandbox-gateway"]["if"]
    assert (
        jobs["sandbox-gateway"]["env"]["ROLLBACK"]
        == "${{ needs.pending.outputs.rollback }}"
    )
    assert (
        jobs["sandbox-gateway"]["env"]["BUILT"]
        == "${{ needs.build.outputs.payload || needs.pending.outputs.selected }}"
    )
    assert "superseded" not in jobs["apply"].get("outputs", {})
    assert not any(s.get("id") == "supersession" for s in jobs["apply"]["steps"])
    gw_steps = jobs["sandbox-gateway"]["steps"]
    assert "actions/checkout" in gw_steps[0].get("uses", "")
    assert gw_steps[1] == jobs["billing"]["steps"][1]
    assert gw_steps[1]["if"] == "github.event_name == 'workflow_run'"
    for name in ("build", "apply"):
        assert "needs.pending.outputs.deploy == 'true'" in jobs[name]["if"], name
    assert jobs["billing"]["needs"] == ["pending", "build"]


@pytest.mark.parametrize(
    ("rollback_payload", "last_digest", "expect_rollout"),
    [
        (
            '{"sandbox_gateway":"r/sandbox-gateway@sha256:' + "a" * 64 + '"}',
            "r/sandbox-gateway@sha256:" + "b" * 64,
            "true",
        ),
        (
            '{"sandbox_gateway":"r/sandbox-gateway@sha256:' + "a" * 64 + '"}',
            "r/sandbox-gateway@sha256:" + "a" * 64,
            "false",
        ),
        ('{"commit":"abc"}', "r/sandbox-gateway@sha256:" + "b" * 64, "false"),
    ],
)
def test_sandbox_gateway_rollback_selects_recorded_digest(
    tmp_path: Path,
    rollback_payload: str,
    last_digest: str,
    expect_rollout: str,
) -> None:
    """With unchanged startup inputs, rollback needs a different recorded image."""
    step = next(
        s
        for s in _workflow()["jobs"]["sandbox-gateway"]["steps"]
        if s.get("id") == "decide"
    )
    done, outputs, _ = _run_deploy_step(
        tmp_path,
        step["name"],
        "sandbox-gateway",
        LAST_RELEASE_STUB,
        EVENT="workflow_dispatch",
        ROLLBACK=rollback_payload,
        SANDBOX_GATEWAY_DIGEST=last_digest,
    )
    assert done.returncode == 0, done.stderr
    lines = dict(line.split("=", 1) for line in outputs.splitlines())
    assert lines["rollout"] == expect_rollout


@pytest.mark.parametrize(
    ("event", "commit_role", "main_last_role", "gw_last_role", "expect_rollout"),
    [
        # Newer gateway-only release succeeded; older arrives, apply skipped in both.
        ("workflow_run", "older", "", "newer", "false"),
        # Newer main release succeeded; older arrives with apply skipped.
        ("workflow_run", "older", "newer", "", "false"),
        # Newer gateway-only release after an older one still rolls out.
        ("workflow_run", "newer", "", "older", "true"),
        # Dispatch rollback intentionally moves back to an older commit.
        ("workflow_dispatch", "older", "newer", "newer", "true"),
        # Empty BUILT with matching main release must not crash *skip-superseded.
        ("workflow_run", "newer", "newer", "older", "true"),
    ],
)
def test_sandbox_gateway_skips_superseded_and_preserves_rollback(
    tmp_path: Path,
    event: str,
    commit_role: str,
    main_last_role: str,
    gw_last_role: str,
    expect_rollout: str,
) -> None:
    """Skip older workflow_run releases (main or gateway); keep dispatch rollbacks."""
    repo = tmp_path / "repo"
    repo.mkdir()
    git = ["git", "-C", str(repo)]
    git_env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.com",
    }
    subprocess.run([*git, "init", "-q"], check=True, env=git_env)
    subprocess.run(
        [*git, "commit", "-q", "--allow-empty", "-m", "older"], check=True, env=git_env
    )
    older = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
    subprocess.run(
        [*git, "commit", "-q", "--allow-empty", "-m", "newer"], check=True, env=git_env
    )
    newer = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
    shas = {"": "", "older": older, "newer": newer}

    (repo / "scripts").mkdir()
    (repo / "scripts" / "deploy_decide.py").write_text(
        (ROOT / "scripts" / "deploy_decide.py").read_text()
    )
    (repo / "infra" / "main-vm").mkdir(parents=True)
    last_release = repo / "infra" / "main-vm" / "last-release.sh"
    digest_a = "r/sandbox-gateway@sha256:" + "a" * 64
    digest_b = "r/sandbox-gateway@sha256:" + "b" * 64
    last_release.write_text(
        "#!/usr/bin/env bash\n"
        'case "$1" in\n'
        f"  sha|newest-sha) echo '{shas[main_last_role]}' ;;\n"
        "  last-payload|newest-payload) echo '{}' ;;\n"
        f"  sandbox-gateway-sha) echo '{shas[gw_last_role]}' ;;\n"
        f"  sandbox-gateway-digest) echo '{digest_b}' ;;\n"
        "  sandbox-gateway-startup-hash) ;;\n"
        "  sandbox-gateway-input-snapshot)\n"
        """    echo '{"startup_hash":"","managed_template_digest":""}' ;;\n"""
        "  *) exit 1 ;;\n"
        "esac\n"
    )
    last_release.chmod(0o755)

    steps = _workflow()["jobs"]["sandbox-gateway"]["steps"]
    skip = next(
        (
            s
            for s in steps
            if s.get("name") == "Skip a release a newer release already carries"
        ),
        None,
    )
    decide = next(s for s in steps if s.get("id") == "decide")
    github_env = tmp_path / "github_env"
    github_env.write_text("")
    github_output = tmp_path / "github_output"
    github_output.write_text("")
    payload = f'{{"sandbox_gateway":"{digest_a}"}}'
    built = "" if (commit_role == "newer" and main_last_role == "newer") else payload
    run_env = {
        **os.environ,
        "COMMIT": shas[commit_role],
        "INFRA_COMMIT": shas[commit_role],
        "BUILT": built if event == "workflow_run" else "",
        "SELECTED": payload if (event == "workflow_run" and not built) else "",
        "ROLLBACK": payload if event == "workflow_dispatch" else "",
        "EVENT": event,
        "PAUSED": "false",
        "GITHUB_ENV": str(github_env),
        "GITHUB_OUTPUT": str(github_output),
    }
    if skip is not None and event == "workflow_run":
        done = subprocess.run(
            ["bash", "-c", skip["run"]],
            cwd=repo,
            text=True,
            capture_output=True,
            env=run_env,
        )
        assert done.returncode == 0, done.stderr
        for line in github_env.read_text().splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                run_env[k] = v
    done = subprocess.run(
        ["bash", "-c", decide["run"]],
        cwd=repo,
        text=True,
        capture_output=True,
        env=run_env,
    )
    assert done.returncode == 0, done.stderr
    lines = dict(line.split("=", 1) for line in github_output.read_text().splitlines())
    assert lines["rollout"] == expect_rollout


def test_a_tick_skips_only_an_apply_that_succeeded_at_the_same_commit() -> None:
    """STA-582: a failed Terraform attempt still runs, or a partial apply would wait for
    a newer commit; a release re-applies its commit as before."""
    mod = _load()
    commit = "a" * 40

    assert mod.superseded(commit, commit, tick=True) is True
    assert mod.superseded(commit, commit, tick=True, failed=commit) is False
    assert mod.superseded(commit, commit) is False
    assert mod.superseded(commit, "", tick=True) is False


#: A release lookup as main has it, and one from before `terraform-failed` (STA-582).
LAST_RELEASE_STUB = """#!/usr/bin/env bash
case "${1:-}" in
  pending-args) echo "--since=${SINCE:-${SHA}}${RETRY:+ --retry}" ;;
  sha|terraform-sha) echo "${SHA}" ;;
  gateway-sha) echo "${GATEWAY_SHA-cccccccccccccccccccccccccccccccccccccccc}" ;;
  terraform-failed) echo "${TERRAFORM_FAILED:-}" ;;
  gateway-failed) echo "${GATEWAY_FAILED:-}" ;;
  sandbox-gateway-digest) echo "${SANDBOX_GATEWAY_DIGEST:-}" ;;
  sandbox-gateway-startup-hash) echo "${LAST_HASH:-}" ;;
  sandbox-gateway-input-hash|sandbox-gateway-input-snapshot)
    if [[ "$1" == sandbox-gateway-input-hash ]]; then
      [[ "$2" == "$TICK_COMMIT" ]] || exit 1
      echo "$CURRENT_HASH"
    else
      echo "${2:-$APPLIED}" >> "$RUNNER_TEMP/snapshots"
      jq -cn --arg h "$CURRENT_HASH" --arg d "$MANAGED" \\
        '{startup_hash:$h,managed_template_digest:$d}'
    fi ;;
  last-payload) echo '{}' ;;
  sandbox-gateway-sha) echo "" ;;
  *) echo "usage: last-release.sh sha | pending-args | terraform-failed" >&2; exit 2 ;;
esac
"""
OLDER_LAST_RELEASE_STUB = """#!/usr/bin/env bash
case "${1:-}" in
  pending-args) echo "--since=${SINCE:-${SHA}}${RETRY:+ --retry}" ;;
  sha|terraform-sha) echo "${SHA}" ;;
  gateway-sha) echo "${GATEWAY_SHA-cccccccccccccccccccccccccccccccccccccccc}" ;;
  gateway-failed) echo "${GATEWAY_FAILED:-}" ;;
  *) echo "usage: last-release.sh sha | pending-args" >&2; exit 2 ;;
esac
"""
UV_STUB = """#!/usr/bin/env bash
echo "$*" >> "${UV_LOG}"
case "$*" in
  *"deploy_decide.py pending"*)
    if [[ "$*" == *--retry* ]]; then echo deploy=true
    else echo "deploy=${PENDING:-false}"; fi ;;
  *"deploy_decide.py gateway"*)
    gw="${GATEWAY_SHA-cccccccccccccccccccccccccccccccccccccccc}"
    if [ -n "${GATEWAY_FAILED:-}" ]; then echo gateway=true
    elif [[ "$*" == *"--since $gw --head"* ]]
    then echo gateway=false
    else echo gateway=true; fi ;;
  *"deploy_decide.py superseded"*)
    case "$*" in
      *--tick*)
        if [ -n "${TERRAFORM_FAILED:-}" ]; then echo SUPERSEDED=false
        else echo SUPERSEDED=true; fi ;;
      *) echo SUPERSEDED=false ;;
    esac ;;
  *) echo "unexpected: $*" >&2; exit 2 ;;
esac
"""


#: Migrate run 77's tick-commit artifact, extracted where `gh run download` puts it.
TICK_COMMIT_STUB = """#!/usr/bin/env bash
want="run download 77 -R o/r -n tick-commit"
[ "${*:1:7}" = "$want" ] || { echo "unexpected: $*" >&2; exit 2; }
mkdir -p "$9" && printf '%s\\n' "$TICK_COMMIT" > "$9/tick-commit"
"""


def _run_deploy_step(
    tmp_path: Path, name: str, job: str, last_release: str, **env: str
) -> tuple[subprocess.CompletedProcess, str, str]:
    """Run one deploy.yml step against stubbed release lookups and `uv`."""
    repo = tmp_path / "repo"
    (repo / "infra/main-vm").mkdir(parents=True, exist_ok=True)
    (repo / "scripts").mkdir(exist_ok=True)
    script = repo / "infra/main-vm/last-release.sh"
    script.write_text(last_release)
    script.chmod(0o755)
    (repo / "scripts/deploy_decide.py").write_text("")
    retry = repo / "scripts/retry_network.sh"
    retry.write_text((ROOT / "scripts/retry_network.sh").read_text())
    retry.chmod(0o755)
    binaries = tmp_path / "bin"
    binaries.mkdir(exist_ok=True)
    for binary, text in (("uv", UV_STUB), ("gh", TICK_COMMIT_STUB)):
        (binaries / binary).write_text(text)
        (binaries / binary).chmod(0o755)
    output, log = tmp_path / "output", tmp_path / "uv.log"
    output.write_text("")
    log.write_text("")
    step = {s.get("name"): s for s in _workflow()["jobs"][job]["steps"]}[name]
    done = subprocess.run(
        ["bash", "-c", step["run"]],
        cwd=repo,
        env={
            **dict(os.environ),
            "PATH": f"{binaries}:{os.environ['PATH']}",
            "GH_TOKEN": "test",
            "GITHUB_OUTPUT": str(output),
            "GITHUB_ENV": str(output),
            "SHA": "a" * 40,
            "UV_LOG": str(log),
            "EVENT": "workflow_run",
            "TITLE": f"Migrate database {'a' * 40}",
            "RELEASE": "",
            "TICK": "true",
            "TICK_COMMIT": "a" * 40,
            "MIGRATE_RUN": "77",
            "GITHUB_REPOSITORY": "o/r",
            "RUNNER_TEMP": str(tmp_path),
            "COMMIT": "a" * 40,
            **env,
        },
        capture_output=True,
        text=True,
    )
    return done, output.read_text(), log.read_text()


DECIDE = "Decide whether anything deployable changed since the last production release"
SKIP_APPLY = "Skip a merge a newer Terraform apply already carries"


def test_gateway_override_is_shared_across_rollout_decisions() -> None:
    """The scheduled comparison and the production job use one repository override."""
    jobs = _workflow()["jobs"]
    pending = jobs["pending"]
    check = next(s for s in pending["steps"] if s.get("id") == "check")
    override = "${{ vars.SANDBOX_GATEWAY_TEMPLATE }}"
    assert check["env"].get("SANDBOX_GATEWAY_TEMPLATE") == override
    assert pending["outputs"]["gateway_template"] == override
    gateway = jobs["sandbox-gateway"]
    assert (
        gateway["env"]["SANDBOX_GATEWAY_TEMPLATE"]
        == "${{ needs.pending.outputs.gateway_template }}"
    )
    deploy = next(
        s for s in gateway["steps"] if "deploy_sandbox_gateway.py" in s.get("run", "")
    )
    assert (
        deploy["env"]["TEMPLATE_DIGEST"]
        == "${{ steps.decide.outputs.managed_template_digest }}"
    )
    assert '--template "$SANDBOX_GATEWAY_TEMPLATE"' in deploy["run"]
    assert '--template-digest "$TEMPLATE_DIGEST"' in deploy["run"]
    assert deploy["env"]["LAST_DIGEST"] == "${{ steps.decide.outputs.last }}"


@pytest.mark.parametrize("previous", ["", "c" * 64, "b" * 64])
@pytest.mark.parametrize("candidate", [True, False])
def test_tick_retries_gateway_startup_changes(
    tmp_path: Path, previous: str, candidate: bool
) -> None:
    """A successful Terraform apply cannot hide a failed gateway replacement."""
    scripts = tmp_path / "repo/scripts"
    scripts.mkdir(parents=True)
    image = "r/sandbox-gateway@sha256:" + "a" * 64
    payload = json.dumps(
        {
            "pair": {"release_id": "1-2"},
            "commit": "a" * 40,
            **({"sandbox_gateway": image} if candidate else {}),
        }
    )
    (scripts / "hosted_build_record.py").write_text(
        "import sys\nfrom pathlib import Path\n"
        f"Path(sys.argv[1]).write_text({payload!r})"
    )
    done, outputs, _ = _run_deploy_step(
        tmp_path,
        DECIDE,
        "pending",
        LAST_RELEASE_STUB,
        READER_APP_ID="1",
        SANDBOX_GATEWAY_PROJECT="test",
        SANDBOX_GATEWAY_DIGEST=image,
        TICK_COMMIT="b" * 40,
        LAST_HASH=previous,
        CURRENT_HASH="b" * 64,
    )
    assert done.returncode == 0, done.stderr
    assert ("noop=true" in outputs) == (previous == "b" * 64)


@pytest.mark.parametrize("event", ["workflow_run", "workflow_dispatch"])
def test_gateway_startup_change_clears_digest_skip(tmp_path: Path, event: str) -> None:
    """Use the selected infra commit on release and applied infra on rollback."""
    job = _workflow()["jobs"]["sandbox-gateway"]
    step = next(s for s in job["steps"] if s.get("id") == "decide")
    image = "r/sandbox-gateway@sha256:" + "a" * 64
    payload = json.dumps({"sandbox_gateway": image})
    done, outputs, _ = _run_deploy_step(
        tmp_path,
        step["name"],
        "sandbox-gateway",
        LAST_RELEASE_STUB,
        EVENT=event,
        BUILT=payload if event == "workflow_run" else "",
        ROLLBACK=payload if event == "workflow_dispatch" else "",
        SANDBOX_GATEWAY_DIGEST=image,
        LAST_HASH="c" * 64,
        CURRENT_HASH="b" * 64,
        MANAGED="e" * 64,
        APPLIED="d" * 40,
        INFRA_COMMIT="b" * 40,
    )
    assert done.returncode == 0, done.stderr
    expected = ("b" if event == "workflow_run" else "d") * 40
    assert "rollout=true" in outputs
    assert (tmp_path / "snapshots").read_text().splitlines() == [expected]
    assert dict(line.split("=", 1) for line in outputs.splitlines()) == {
        "rollout": "true",
        "image": image,
        "last": "",
        "startup_hash": "b" * 64,
        "managed_template_digest": "e" * 64,
    }
    assert job["env"]["INFRA_COMMIT"] == "${{ needs.pending.outputs.infra_commit }}"
    opened = next(s for s in job["steps"] if s.get("name") == "Open the Deployment")
    assert opened["env"]["STARTUP_HASH"] == "${{ steps.decide.outputs.startup_hash }}"
    assert "startup_hash: $startup_hash" in opened["run"]


@pytest.mark.parametrize(
    ("event", "prior", "changed", "replace"),
    [
        ("workflow_run", True, True, True),
        ("workflow_run", True, False, False),
        ("workflow_run", False, True, False),
        ("workflow_dispatch", True, True, False),
    ],
)
def test_gateway_without_a_candidate_image(
    tmp_path: Path, event: str, prior: bool, changed: bool, replace: bool
) -> None:
    """Reuse a previous image for a startup change on release, never on rollback."""
    step = next(
        s
        for s in _workflow()["jobs"]["sandbox-gateway"]["steps"]
        if s.get("id") == "decide"
    )
    image = "r/sandbox-gateway@sha256:" + "a" * 64
    payload = json.dumps({"commit": "a" * 40})
    done, outputs, _ = _run_deploy_step(
        tmp_path,
        step["name"],
        "sandbox-gateway",
        LAST_RELEASE_STUB,
        EVENT=event,
        BUILT=payload if event == "workflow_run" else "",
        ROLLBACK=payload if event == "workflow_dispatch" else "",
        SANDBOX_GATEWAY_DIGEST=image if prior else "",
        LAST_HASH="c" * 64 if changed else "b" * 64,
        CURRENT_HASH="b" * 64,
        MANAGED="e" * 64,
        APPLIED="d" * 40,
        INFRA_COMMIT="b" * 40,
    )
    assert done.returncode == 0, done.stderr
    if replace:
        assert dict(line.split("=", 1) for line in outputs.splitlines()) == {
            "rollout": "true",
            "image": image,
            "last": "",
            "startup_hash": "b" * 64,
            "managed_template_digest": "e" * 64,
        }
    else:
        assert outputs == "rollout=false\n"


def test_a_noop_tick_needs_every_decision_to_find_nothing(tmp_path: Path) -> None:
    """STA-582: the no-op mark needs Deploy's, the gateway's and Terraform's own
    decisions, so an apply a pause skipped, or one that failed, keeps its job."""
    done, outputs, log = _run_deploy_step(
        tmp_path, DECIDE, "pending", LAST_RELEASE_STUB
    )
    assert done.returncode == 0, done.stderr
    assert outputs == f"commit={'a' * 40}\ndeploy=false\nnoop=true\n"
    # The gateway's own baseline: its last apply, not the last release's commit.
    assert "--since cccccccccccccccccccccccccccccccccccccccc" in log
    assert "--failed" in log and "--tick" in log
    for change in (
        {"TICK": "false"},
        {"RETRY": "1"},
        {"GATEWAY_FAILED": "a" * 40},
        {"TERRAFORM_FAILED": "a" * 40},
    ):
        _, outputs, _ = _run_deploy_step(
            tmp_path, DECIDE, "pending", LAST_RELEASE_STUB, **change
        )
        assert "noop=true" not in outputs, change


def test_deploy_takes_a_ticks_commit_from_migrate_not_from_its_title(
    tmp_path: Path,
) -> None:
    """A tick's title names main's tip, which may still be building; Deploy ships the
    commit Migrate chose, and a release's or a dispatch's from the title as before."""
    chosen = {"TICK_COMMIT": "b" * 40}
    done, outputs, log = _run_deploy_step(
        tmp_path, DECIDE, "pending", LAST_RELEASE_STUB, **chosen
    )
    assert done.returncode == 0, done.stderr
    assert outputs.startswith(f"commit={'b' * 40}\n")
    assert log.count(f"--head {'b' * 40}") == 2
    assert f"--commit {'b' * 40}" in log

    done, outputs, _ = _run_deploy_step(
        tmp_path, DECIDE, "pending", LAST_RELEASE_STUB, TICK="false", **chosen
    )
    assert done.returncode == 0, done.stderr
    assert outputs.startswith(f"commit={'a' * 40}\n")


def test_the_ticks_commit_travels_under_one_artifact_name() -> None:
    """Migrate uploads the file its preflight writes, on a tick alone, under the name
    and path Deploy downloads."""
    steps = _workflow(WORKFLOWS / "migrate-database.yml")["jobs"]["pending"]["steps"]
    (upload,) = [
        s for s in steps if s.get("with", {}).get("path", "").endswith("/tick-commit")
    ]
    assert upload["if"] == "github.event_name == 'schedule'"
    assert upload["with"]["name"] == "tick-commit"
    (choose,) = [s for s in steps if s.get("id") == "built"]
    assert '> "$RUNNER_TEMP/tick-commit"' in choose["run"]
    assert steps.index(choose) < steps.index(upload)


def test_a_tick_reads_the_failed_attempt_and_skips_only_when_it_succeeded(
    tmp_path: Path,
) -> None:
    """STA-582: on this change's checkout a tick passes the failed attempt and the flag;
    the old checkout keeps the old command so an older ship still applies its roots."""
    done, env, log = _run_deploy_step(
        tmp_path, SKIP_APPLY, "terraform", LAST_RELEASE_STUB
    )
    assert done.returncode == 0, done.stderr
    assert "--failed" in log and "--tick" in log
    assert env == "SUPERSEDED=true\n"

    done, env, log = _run_deploy_step(
        tmp_path, SKIP_APPLY, "terraform", OLDER_LAST_RELEASE_STUB
    )
    assert done.returncode == 0, done.stderr
    assert "--failed" not in log and "--tick" not in log
    assert env == "SUPERSEDED=false\n"

    # A release re-applies its commit: it must not pass the tick flag, which would skip
    # an apply that succeeded at the same commit.
    done, _, log = _run_deploy_step(
        tmp_path, SKIP_APPLY, "terraform", LAST_RELEASE_STUB, TICK="false"
    )
    assert done.returncode == 0, done.stderr
    assert "--failed" not in log and "--tick" not in log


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
    assert "last-release.sh pending-args" in check["run"]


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


@pytest.mark.parametrize(
    ("event", "paused", "expected", "deferred"),
    [
        ("workflow_run", "false", 0, True),
        ("workflow_dispatch", "false", 1, False),
        ("workflow_run", "true", 1, False),
    ],
    ids=["automatic", "manual", "paused"],
)
def test_resolve_defers_an_older_release_only_on_an_unpaused_automatic_run(
    tmp_path: Path, event: str, paused: str, expected: int, deferred: bool
) -> None:
    """Exercise the Resolve step with the schema lookup's deferral contract."""
    lookup = tmp_path / "infra/main-vm/last-release.sh"
    lookup.parent.mkdir(parents=True)
    lookup.write_text(
        "#!/usr/bin/env bash\n"
        'case "$1" in\n'
        '  payload) echo "{}" ;;\n'
        "  schema-sha)\n"
        '    echo "schema lookup: migration is still running" >&2\n'
        '    [[ "${2:-}" == "$COMMIT" ]] && exit 75\n'
        "    exit 1 ;;\n"
        "  *) exit 99 ;;\n"
        "esac\n"
    )
    lookup.chmod(0o755)
    env_file = tmp_path / "github-env"
    env_file.touch()
    (resolve,) = [
        step
        for step in _workflow()["jobs"]["apply"]["steps"]
        if step.get("name", "").startswith("Resolve the release")
    ]

    assert resolve["env"]["EVENT"] == "${{ github.event_name }}"
    assert resolve["env"]["PAUSED"] == "${{ vars.DEPLOY_PAUSED }}"

    done = subprocess.run(
        ["bash", "-c", resolve["run"]],
        cwd=tmp_path,
        env={
            **os.environ,
            "BUILT": "" if event == "workflow_dispatch" else "{}",
            "COMMIT": "a" * 40,
            "EVENT": event,
            "PAUSED": paused,
            "GITHUB_ENV": str(env_file),
            "RUNNER_TEMP": str(tmp_path),
        },
        capture_output=True,
        text=True,
    )

    assert done.returncode == expected, done.stderr
    assert "schema lookup: migration is still running" in done.stderr
    assert env_file.read_text() == ("SUPERSEDED=true\n" if deferred else "")
    assert not (tmp_path / "applied").exists()


MIGRATED = "a" * 40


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
    tmp_path: Path,
    name: str,
    payload: dict[str, str],
    metadata: list[dict[str, str]],
    schema: str = f"echo {MIGRATED} && exit 0",
) -> tuple[int, str]:
    """Run deploy.yml's step *name* on *payload* with a recording `gcloud` and `flock`
    and a schema lookup answering *schema*; its exit status and the calls it made."""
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
    (bin_dir / "flock").write_text(f'#!/bin/bash\necho "flock $*" >> {calls}\n')
    (bin_dir / "flock").chmod(0o755)
    lookup = tmp_path / "infra/main-vm/last-release.sh"
    lookup.parent.mkdir(parents=True)
    lookup.write_text(
        f'#!/usr/bin/env bash\necho "last-release $*" >> {calls}\n'
        f'[[ "$1" == schema-sha ]] && {schema}\nexit 99\n'
    )
    lookup.chmod(0o755)
    done = subprocess.run(
        ["bash", "-c", step["run"]],
        cwd=tmp_path,
        env={
            **dict(os.environ),
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "RUNNER_TEMP": str(tmp_path),
            "MAIN_VM_INSTANCE": "ge-dev-main",
            "MAIN_VM_ZONE": "us-east1-b",
            "COMMIT": MIGRATED,
            "MIGRATED_SHA": MIGRATED,
            "GE_RELEASE_STATE": str(tmp_path / "state"),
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
    assert "--arg sidecar" in step["run"]
    assert "sidecar: $sidecar" in step["run"]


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


def _step_key(step: dict) -> str:
    """A step's name, or the action it uses when it has none."""
    return step.get("name", step.get("uses", ""))


def test_the_billing_job_follows_the_schema_outside_the_release_queue() -> None:
    """STA-66: ge-billing failed its 00:30 schema gate on 2026-12-03 and 12-04, its
    repoint queued behind apply's releases long after Migrate moved the schema."""
    jobs = _workflow()["jobs"]
    billing = jobs["billing"]
    apply_steps = {_step_key(step): step for step in jobs["apply"]["steps"]}
    names = [_step_key(step) for step in billing["steps"]]

    assert billing["needs"] == ["pending", "build"]
    variables = (
        "GCP_DEPLOY_WORKLOAD_IDENTITY_PROVIDER",
        "GCP_DEPLOYER_SERVICE_ACCOUNT",
        "MAIN_VM_INSTANCE",
        "MAIN_VM_ZONE",
        "MAIN_VM_RELEASE_BUCKET",
    )
    assert (
        billing["env"]
        == jobs["apply"]["env"]
        == {
            "GH_TOKEN": "${{ github.token }}",
            "COMMIT": "${{ needs.pending.outputs.commit }}",
            "BUILT": "${{ needs.build.outputs.payload }}",
            "ROLLBACK": "${{ needs.pending.outputs.rollback }}",
            **{name: "${{ vars." + name + " }}" for name in variables},
        }
    )
    assert billing["concurrency"] == {
        "group": "billing-job-image",
        "cancel-in-progress": False,
    }
    assert names[-1] == "Point the billing job at the release"
    assert names.index("Skip a release a newer release already carries") < names.index(
        "Resolve the release (a fresh build, or a rollback's recorded digests)"
    )
    # Review note (STA-66), finding shown invalid: equality is the guard, since a
    # billing step hand-written to drift from apply's fails this line; the mutant
    # run is in the PR body.
    for step in billing["steps"]:
        assert step == apply_steps[_step_key(step)], _step_key(step)


def test_the_billing_job_holds_no_write_grant_but_the_identity_token() -> None:
    """STA-66 review: the job reads Deployments, mints an OIDC token and calls no
    Actions API; only apply opens a Deployment, so the billing job never writes one."""
    billing = _workflow()["jobs"]["billing"]

    assert billing["permissions"] == {
        "contents": "read",
        "deployments": "read",
        "id-token": "write",
    }
    assert "Open the Deployment" not in [_step_key(s) for s in billing["steps"]]


# Review note (STA-66), finding shown invalid: every deploy.yml step test shares
# this module's `_workflow`, `_repo` and `_commit`, and a split needs a support
# module for them, so it is its own change.
def _release_until_billing_repoint(
    job: str,
    repo: Path,
    built: dict[str, str],
    schema: str,
    items: list[dict[str, str]] | None = None,
    event: str = "workflow_run",
    paused: str = "false",
    decide: str = f'exec python3 {ROOT}/scripts/deploy_decide.py "$@"',
) -> tuple[subprocess.CompletedProcess, str, str]:
    """Run *job* from Resolve to the billing repoint: GITHUB_ENV passes between steps;
    steps gated on SUPERSEDED skip; returns the last step, GITHUB_ENV, gcloud calls."""
    lookup = repo / "infra/main-vm/last-release.sh"
    lookup.parent.mkdir(parents=True)
    lookup.write_text(
        f'#!/usr/bin/env bash\n[[ "$1" == schema-sha ]] && {schema}\nexit 99\n'
    )
    lookup.chmod(0o755)
    bin_dir = repo.parent / "bin"
    bin_dir.mkdir()
    calls = repo.parent / "gcloud.args"
    described = json.dumps({"metadata": {"items": items or []}})
    tools = {
        "gcloud": f"echo \"$*\" >> {calls}\necho '{described}'",
        "flock": "exit 0",
        "gh": "exit 1",
        "uv": 'case "$*" in *schema_revision*) echo head-b ;;\n'
        f"*deploy_decide.py*) shift 4; {decide} ;;\n"
        "*) exit 1 ;; esac",
    }
    for name, body in tools.items():
        (bin_dir / name).write_text(f"#!/bin/bash\n{body}\n")
        (bin_dir / name).chmod(0o755)
    env_file = repo.parent / "github-env"
    env_file.touch()
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "BUILT": json.dumps(built),
        "COMMIT": built["commit"],
        "EVENT": event,
        "PAUSED": paused,
        "GITHUB_ENV": str(env_file),
        "RUNNER_TEMP": str(repo.parent),
        "MAIN_VM_INSTANCE": "ge-dev-main",
        "MAIN_VM_ZONE": "us-east1-b",
        "GE_RELEASE_STATE": str(repo.parent / "state"),
    }
    steps = _workflow()["jobs"][job]["steps"]
    names = [_step_key(step) for step in steps]
    start = next(i for i, name in enumerate(names) if name.startswith("Resolve"))
    stop = names.index("Point the billing job at the release")
    done: subprocess.CompletedProcess[str] = subprocess.CompletedProcess([], 0)
    for step in steps[start : stop + 1]:
        written = env_file.read_text()
        env.update(dict(x.split("=", 1) for x in written.splitlines() if "=" in x))
        superseded = "SUPERSEDED=true" in written
        if superseded and "env.SUPERSEDED != 'true'" in step.get("if", ""):
            continue
        if "run" not in step:
            assert not superseded, f"{_step_key(step)} would run unguarded"
            continue
        done = subprocess.run(
            ["bash", "-c", step["run"]],
            cwd=repo,
            env=env,
            capture_output=True,
            text=True,
        )
        if done.returncode != 0:
            break
    return done, env_file.read_text(), calls.read_text() if calls.exists() else ""


@pytest.mark.parametrize("job", ["apply", "billing"])
def test_an_older_release_never_points_the_billing_job_back(
    tmp_path: Path, job: str
) -> None:
    """Order case (STA-66): B moved the job, then older A runs while B's migration is
    still running; the schema lookup defers A (exit 75), so A's image is never set."""
    (tmp_path / "repo").mkdir()
    repo = _repo(tmp_path / "repo")
    image = f"{REGISTRY}/control-plane@{DIGEST}"
    built = {"commit": "a" * 40, "alembic_head": "head-a", "billing_job": image}

    done, env, calls = _release_until_billing_repoint(job, repo, built, "exit 75")

    assert done.returncode == 0, done.stderr
    assert env == "SUPERSEDED=true\n"
    assert calls == ""


@pytest.mark.parametrize("job", ["apply", "billing"])
def test_a_release_for_an_older_head_never_points_the_billing_job(
    tmp_path: Path, job: str
) -> None:
    """Order case (STA-66): once B's migration is done, older A's head no longer matches
    the database, so the head check refuses A before its image reaches the job."""
    (tmp_path / "repo").mkdir()
    repo = _repo(tmp_path / "repo")
    migrated = _commit(repo, "services/api/migrations/versions/b.py")
    image = f"{REGISTRY}/control-plane@{DIGEST}"
    built = {"commit": "a" * 40, "alembic_head": "head-a", "billing_job": image}

    done, env, calls = _release_until_billing_repoint(
        job, repo, built, f"echo {migrated} && exit 0"
    )

    assert done.returncode != 0
    assert "the database is at head-b" in done.stderr
    assert env == "" and calls == ""


@pytest.mark.parametrize("job", ["apply", "billing"])
@pytest.mark.parametrize(
    ("event", "paused", "deferred"),
    [
        ("workflow_run", "false", True),
        ("workflow_dispatch", "false", False),
        ("workflow_run", "true", False),
    ],
    ids=["automatic", "manual", "paused"],
)
def test_a_release_behind_a_finished_newer_migration_is_skipped(
    tmp_path: Path, job: str, event: str, paused: str, deferred: bool
) -> None:
    """Migrate shares apply's queue, so newer B's migration is finished when older A
    resolves; B's own Deploy ships, and a manual or paused A still fails."""
    (tmp_path / "repo").mkdir()
    repo = _repo(tmp_path / "repo")
    older = _commit(repo, "services/api/a.py")
    migrated = _commit(repo, "services/api/migrations/versions/b.py")
    image = f"{REGISTRY}/control-plane@{DIGEST}"
    built = {"commit": older, "alembic_head": "head-a", "billing_job": image}

    done, env, calls = _release_until_billing_repoint(
        job,
        repo,
        built,
        f"echo {migrated} && exit 0",
        event=event,
        paused=paused,
    )

    assert (done.returncode == 0) == deferred, done.stderr
    assert "the database is at head-b" in done.stderr
    assert env == ("SUPERSEDED=true\n" if deferred else "") and calls == ""


@pytest.mark.parametrize("job", ["apply", "billing"])
def test_a_head_check_that_crashes_fails_the_release(tmp_path: Path, job: str) -> None:
    """Only a real head mismatch skips an older release; a broken check stays red."""
    (tmp_path / "repo").mkdir()
    repo = _repo(tmp_path / "repo")
    older = _commit(repo, "services/api/a.py")
    migrated = _commit(repo, "services/api/migrations/versions/b.py")
    image = f"{REGISTRY}/control-plane@{DIGEST}"
    built = {"commit": older, "alembic_head": "head-a", "billing_job": image}

    done, env, calls = _release_until_billing_repoint(
        job, repo, built, f"echo {migrated} && exit 0", decide="exit 1"
    )

    assert (done.returncode, env, calls) == (1, "", "")


def test_resolve_hands_the_migrated_commit_to_the_billing_repoint(
    tmp_path: Path,
) -> None:
    """Review (PR 3449): Resolve writes MIGRATED_SHA to GITHUB_ENV and the repoint reads
    it, so a release at the database's head updates the job."""
    (tmp_path / "repo").mkdir()
    repo = _repo(tmp_path / "repo")
    migrated = _commit(repo, "services/api/migrations/versions/b.py")
    image = f"{REGISTRY}/control-plane@{DIGEST}"
    built = {"commit": "a" * 40, "alembic_head": "head-b", "billing_job": image}

    done, env, calls = _release_until_billing_repoint(
        "billing", repo, built, f"echo {migrated} && exit 0", BILLING_JOB
    )

    assert done.returncode == 0, done.stderr
    assert env == f"MIGRATED_SHA={migrated}\n"
    assert f"run jobs update ge-billing --region us-east1 --image {image}" in calls


def _point_billing_job(tmp_path: Path, schema: str) -> tuple[int, list[str]]:
    """Run the billing repoint after Resolve checked `MIGRATED`, with the schema lookup
    now answering *schema*; its exit status and its calls, in order."""
    image = f"{REGISTRY}/control-plane@{DIGEST}"
    status, calls = _point_job(
        tmp_path,
        "Point the billing job at the release",
        {"control_plane": image, "billing_job": image},
        BILLING_JOB,
        schema,
    )
    return status, calls.splitlines()


def test_the_billing_image_is_written_under_the_host_lock_after_the_recheck(
    tmp_path: Path,
) -> None:
    """STA-66 review: apply and billing write from separate groups on one runner label,
    pinned above, so a host lock holds the schema recheck and the update."""
    status, calls = _point_billing_job(tmp_path, f"echo {MIGRATED} && exit 0")
    order = [call.split()[0] for call in calls]

    assert status == 0
    assert "flock 9" in calls
    assert order.index("flock") < order.index("last-release") < order.index("run")
    assert (tmp_path / "state/billing-job-image.lock").exists()


@pytest.mark.parametrize(
    ("schema", "status", "updated"),
    [
        (f"echo {MIGRATED} && exit 0", 0, True),
        (f"echo {'b' * 40} && exit 0", 0, False),
        ("exit 75", 0, False),
        ("exit 1", 1, False),
    ],
    ids=["unchanged", "newer-landed", "newer-running", "unreadable"],
)
def test_a_newer_migration_keeps_the_billing_job_on_its_image(
    tmp_path: Path, schema: str, status: int, updated: bool
) -> None:
    """STA-66 review: a migration that landed since Resolve, or is still running, has
    moved the job and must not be undone; any other lookup failure stops the step."""
    code, calls = _point_billing_job(tmp_path, schema)

    assert code == status
    assert any(call.startswith("run jobs update") for call in calls) is updated


def test_resolve_records_the_migrated_commit_after_its_head_check() -> None:
    """The billing repoint compares the database against the commit Resolve checked."""
    resolve = next(
        s
        for s in _workflow()["jobs"]["apply"]["steps"]
        if s.get("name", "").startswith("Resolve")
    )["run"]

    assert resolve.index("check-head") < resolve.index('"MIGRATED_SHA=$applied"')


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


ZERO_REPORTS = "projects/p/subscriptions/ge-dev-zero-release-reports"


# The media upload of zero.json to the release bucket, as set-zero-release.sh makes it.
UPLOAD = "/upload/storage/v1/b/ge-main-vm-release/o?uploadType=media&name=zero.json"


def _release_zero_first(
    tmp_path: Path,
    payload: dict[str, str],
    *,
    metadata: list[dict[str, str]] = ZERO_VM_METADATA,
    zero_metadata: list[dict[str, str]] | None = None,
    reported: str | None = None,
    later: str | None = None,
    timeout_seconds: str = "1",
) -> tuple[int, str, str, str]:
    """Run the forward Zero step with stubbed gcloud, curl and report waiter.
    Return the status, combined output, recorded calls and uploaded zero.json."""
    (step,) = [
        s
        for s in _workflow(WORKFLOW)["jobs"]["apply"]["steps"]
        if s.get("name") == ZERO_FIRST
    ]
    (tmp_path / "payload.json").write_text(json.dumps(payload))
    if zero_metadata is None:
        zero_metadata = [{"key": "ge-release-reports", "value": ZERO_REPORTS}]
    described = json.dumps({"metadata": {"items": metadata}})
    zero_described = json.dumps({"metadata": {"items": zero_metadata}})
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "gcloud").write_text(
        f'#!/bin/bash\necho "$*" >> {tmp_path}/gcloud.args\n'
        'case "$*" in\n'
        f"  'compute instances describe ge-dev-zero '*) echo {zero_described!r} ;;\n"
        f"  'compute instances describe '*) echo {described!r} ;;\n"
        "  'auth print-access-token') echo ya29.deployer ;;\n"
        "esac\n"
    )
    (bin_dir / "gcloud").chmod(0o755)
    # set-zero-release.sh writes zero.json with curl: keep its args, body and headers.
    (bin_dir / "curl").write_text(
        f'#!/bin/bash\necho "curl $*" >> {tmp_path}/gcloud.args\nprev=""\n'
        'for a in "$@"; do\n'
        f'  [ "$a" = @- ] && cat > {tmp_path}/gcloud.stdin\n'
        '  [ "$prev" = -H ] && [ "${a#@}" != "$a" ] \\\n'
        f'    && cat "${{a#@}}" >> {tmp_path}/headers\n'
        '  prev="$a"\n'
        "done\n"
    )
    (bin_dir / "curl").chmod(0o755)
    # The waiter's contract: print the report equal to --text, else fail.
    later_line = (
        f'reports+=("{later} attempt $(jq -r .attempt {tmp_path}/gcloud.stdin)")\n'
        if later is not None
        else ""
    )
    (bin_dir / "wait-report").write_text(
        "#!/bin/bash\n"
        f'echo "wait $* token=$GE_RELEASE_WAIT_TOKEN" >> {tmp_path}/gcloud.args\n'
        f"reports=({'' if reported is None else repr(reported)})\n"
        + later_line
        + 'for r in "${reports[@]}"; do\n'
        '  [ "$r" = "${*: -1}" ] && { echo "$r"; exit 0; }\n'
        "done\n"
        "exit 1\n"
    )
    (bin_dir / "wait-report").chmod(0o755)
    done = subprocess.run(
        ["bash", "-c", step["run"]],
        env={
            **dict(os.environ),
            **step.get("env", {}),
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "RUNNER_TEMP": str(tmp_path),
            "COMMIT": "c" * 40,
            "MAIN_VM_INSTANCE": "ge-dev-main",
            "MAIN_VM_ZONE": "us-east1-b",
            "MAIN_VM_RELEASE_BUCKET": "ge-main-vm-release",
            "GE_ZERO_RELEASE_TIMEOUT_SECONDS": timeout_seconds,
            "GE_RELEASE_WAIT": str(bin_dir / "wait-report"),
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


def test_deploys_release_steps_wait_on_the_deployers_own_report_subscription() -> None:
    """Only Deploy reads a VM's reports (release_events.tf), so both its release steps
    say so, and a hand release, which sets no reader, waits on none."""
    steps = {s.get("name"): s for s in _workflow(WORKFLOW)["jobs"]["apply"]["steps"]}

    for name in (ZERO_FIRST, "Release to the main VM and wait for its report"):
        assert steps[name].get("env", {}).get("GE_RELEASE_READER") == "deployer", name


def test_the_web_waits_until_the_zero_vm_runs_the_releases_image(
    tmp_path: Path,
) -> None:
    """The Zero VM named by the main VM's metadata reports the release's own digest."""
    image = f"{REGISTRY}/zero@{DIGEST}"
    status, out, args, body = _release_zero_first(
        tmp_path,
        {"control_plane": f"{REGISTRY}/control-plane@{DIGEST}", "zero": image},
        later=f"running {image}",
        timeout_seconds="30",
    )

    assert status == 0, out
    written = json.loads(body)
    attempt = written.pop("attempt")  # a rerun is a new attempt the agent retries
    assert attempt
    assert written == {"image": image, "commit": "c" * 40}
    assert "--max-time 30 " in args and UPLOAD in args
    assert (tmp_path / "headers").read_text() == "Authorization: Bearer ya29.deployer\n"
    # The Zero VM's own metadata names its report subscription; the token goes in env.
    assert "compute instances describe ge-dev-zero --zone us-east1-b" in args
    assert (
        f"wait {ZERO_REPORTS} --timeout 30 --text running {image} attempt {attempt} "
        "token=ya29.deployer"
    ) in args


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

    assert status != 0 and UPLOAD not in args
    assert "::error title=Zero not released::" in out


def test_a_zero_image_from_another_registry_holds_the_web(tmp_path: Path) -> None:
    """As for plugin-run, the image must sit beside the control-plane image."""
    elsewhere = "us-east1-docker.pkg.dev/someone-else/ge/zero@" + DIGEST
    status, _, args, _ = _release_zero_first(
        tmp_path,
        {"control_plane": f"{REGISTRY}/control-plane@{DIGEST}", "zero": elsewhere},
    )

    assert status != 0 and UPLOAD not in args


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

    assert status != 0 and UPLOAD not in args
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
    assert UPLOAD not in args


def test_a_zero_vm_whose_metadata_names_no_report_subscription_holds_the_web(
    tmp_path: Path,
) -> None:
    """Before Terraform sets it nothing can hear the VM, so nothing is written."""
    status, out, args, _ = _release_zero_first(
        tmp_path,
        {
            "control_plane": f"{REGISTRY}/control-plane@{DIGEST}",
            "zero": f"{REGISTRY}/zero@{DIGEST}",
        },
        zero_metadata=[],
    )

    assert status != 0 and UPLOAD not in args
    assert "names no ge-release-reports; apply Terraform" in out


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

    assert status == 0 and UPLOAD not in args


@pytest.mark.parametrize("filename", ["build-images.yml", "deploy.yml"])
def test_both_workflows_build_the_zero_image(filename: str) -> None:
    """Zero is built on merge like the other release images."""
    text = (WORKFLOWS / filename).read_text()
    images = "runtime control-plane web plugin-run"
    assert f"for image in {images}; do" in text
    assert 'build_hosted_image.py zero --image-version "sha-${COMMIT}" --reuse' in text


def test_build_checkout_can_verify_an_older_images_runner_source() -> None:
    """Build fetches the ancestry needed to accept a recorded runner source."""
    build = _workflow(WORKFLOWS / "build-images.yml")
    checkout = next(
        step
        for step in build["jobs"]["build"]["steps"]
        if step.get("uses", "").startswith("actions/checkout@")
    )
    assert checkout["with"]["fetch-depth"] == 0


def test_build_avoids_an_arrival_ordered_concurrency_group() -> None:
    """CI can finish out of commit order, so a CI-started Build never joins a shared
    queue; only the dispatches `pending` admits do (a stale one fails admission)."""
    build = _workflow(WORKFLOWS / "build-images.yml")
    assert all("concurrency" not in job for job in build["jobs"].values())
    group = build["concurrency"]["group"]
    assert group.count("build-images-dispatch") == 1
    assert group.endswith("|| format('build-images-{0}', github.run_id) }}")
    assert group.startswith("${{ github.event_name == 'workflow_dispatch' && ")
    assert build["concurrency"]["cancel-in-progress"] is False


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
        '#!/bin/bash\ncase "$4" in\n'
        f"  runtime) digest={'d' * 64};;\n"
        f"  control-plane) digest={'a' * 64};;\n"
        f"  web) digest={'b' * 64};;\n"
        f"  plugin-run) digest={'c' * 64};;\n"
        "  zero) exit 1;;\n  *) exit 2;;\nesac\n"
        'echo "$*" >> "$RUNNER_TEMP/built"\n'
        'tag="r/ge/$4:sha-$COMMIT"; provenance=""\n'
        'if [[ " $* " == *" --build-record "* ]]; then\n'
        '  tag="r/ge/$4:content-$digest"\n'
        '  provenance=\',"build_source":"\'"$COMMIT"\'"\'\n'
        "fi\n"
        'printf \'{"image":"%s","tag":"%s","commit":"%s",'
        '"ref":"r/ge/%s@sha256:%s"%s}\\n\' '
        '"$4" "$tag" "$COMMIT" "$4" "$digest" "$provenance"\n'
    )
    (bin_dir / "uv").chmod(0o755)
    return subprocess.run(
        ["bash", "-c", _image_step(path, name)],
        env={
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "RUNNER_TEMP": str(tmp_path),
            "COMMIT": "c" * 40,
            "GITHUB_RUN_ATTEMPT": "2",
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
    calls = (tmp_path / "built").read_text().splitlines()
    assert len(calls) == 4
    assert all("--reuse --build-record" in call for call in calls)
    runtime_args = calls[0].split()
    assert runtime_args[3] == "runtime"
    assert "--base-ref" not in runtime_args
    control_args = calls[1].split()
    assert control_args[3] == "control-plane"
    assert control_args[control_args.index("--base-ref") + 1] == (
        "r/ge/runtime@sha256:" + "d" * 64
    )
    plugin_args = calls[-1].split()
    assert plugin_args[3] == "plugin-run"
    assert plugin_args[plugin_args.index("--base-ref") + 1] == (
        "r/ge/runtime@sha256:" + "d" * 64
    )
    assert json.loads((tmp_path / "hosted-image-build.json").read_text()) == {
        "run_attempt": 2,
        "images": [
            {
                "image": image,
                "tag": f"r/ge/{image}:content-" + digest * 64,
                "ref": f"r/ge/{image}@sha256:" + digest * 64,
                "commit": "c" * 40,
                "build_source": "c" * 40,
            }
            for image, digest in (
                ("control-plane", "a"),
                ("plugin-run", "c"),
                ("runtime", "d"),
                ("web", "b"),
            )
        ],
    }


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


def test_resolver_read_object_treats_every_listing_error_as_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A missing object is absent; a failed listing is a read failure, not empty."""
    (resolve,) = [
        step
        for step in _workflow()["jobs"]["apply"]["steps"]
        if step.get("name") == "Resolve the Error Reporting group a merged fix names"
    ]
    script = resolve["run"]
    start = script.index("read_object() {")
    end = script.index("\n}\n", start) + len("\n}\n")
    helper = script[start:end]

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gcloud = bin_dir / "gcloud"
    gcloud.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "storage" ] && [ "$2" = "ls" ]; then\n'
        '  echo "$GCLOUD_LISTING" >&2; exit 1; fi\n'
        "exit 0\n"
    )
    gcloud.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")

    denied = subprocess.run(
        ["bash", "-c", f"{helper}\nread_object gs://bucket/object"],
        env={**os.environ, "GCLOUD_LISTING": "Permission denied"},
        capture_output=True,
        text=True,
    )
    assert denied.returncode == 1

    absent = subprocess.run(
        ["bash", "-c", f"{helper}\nread_object gs://bucket/object"],
        env={**os.environ, "GCLOUD_LISTING": "One or more URLs matched no objects."},
        capture_output=True,
        text=True,
    )
    assert absent.returncode == 0

    # A resource name containing 404 is a failed listing, not an absent object.
    named = subprocess.run(
        ["bash", "-c", f"{helper}\nread_object gs://bucket/object"],
        env={
            **os.environ,
            "GCLOUD_LISTING": "Permission denied for gs://bucket/404-report",
        },
        capture_output=True,
        text=True,
    )
    assert named.returncode == 1

    # Text that merely says "not found" (a missing command, credentials) is not absence.
    missing_command = subprocess.run(
        ["bash", "-c", f"{helper}\nread_object gs://bucket/object"],
        env={**os.environ, "GCLOUD_LISTING": "gcloud: command not found"},
        capture_output=True,
        text=True,
    )
    assert missing_command.returncode == 1


def test_the_retry_branch_copies_the_marked_checkpoint_to_the_fresh_object(
    tmp_path: Path,
) -> None:
    """A failed resolver token copies the marked checkpoint to the fresh object."""
    (resolve,) = [
        step
        for step in _workflow()["jobs"]["apply"]["steps"]
        if step.get("name") == "Resolve the Error Reporting group a merged fix names"
    ]
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "retry_network.sh").symlink_to(
        ROOT / "scripts" / "retry_network.sh"
    )
    log = tmp_path / "calls.log"
    group = "projects/p/groups/g1"

    def stub(name: str, body: str) -> None:
        """A PATH entry for *name* running *body* under sh."""
        path = bin_dir / name
        path.write_text(f"#!/bin/sh\n{body}\n")
        path.chmod(0o755)

    stub(
        "gh",
        'case "$*" in\n'
        '  *graphql*) echo \'{"editors": [], "more": false, "cursor": null}\' ;;\n'
        '  *commits*) echo \'[{"number": 1, "author": "o", "body": '
        f'"Error-Group: {group}"}}]\' ;;\n'
        "esac",
    )
    # Piped modes read all of stdin like the real script; one row per non-empty line.
    stub(
        "uv",
        f"""out=""
retry=false
for arg in "$@"; do
  if [ "$retry" = true ]; then out="$arg"; retry=false; fi
  if [ "$take_fixing" = true ]; then fixing="$arg"; take_fixing=false; fi
  case "$arg" in
    --write-checkpoint|--mark-retry) retry=true ;;
    --fixing) take_fixing=true ;;
  esac
done
case "$*" in
  *--trusted-pulls*) cat >/dev/null; echo {group} ;;
  *--write-checkpoint*) while IFS= read -r line; do
      if [ -n "$line" ]; then printf '%s\t%s\t0\n' "$line" "$fixing"; fi
    done > "$out" ;;
  *--mark-retry*) sed -i '' 's/\t0$/\t1/' "$out" 2>/dev/null ||
                  sed -i 's/\t0$/\t1/' "$out"; echo mark >> {log} ;;
esac""",
    )
    copies = tmp_path / "copies"
    copies.mkdir()
    stub("date", 'case "$1" in +%s) echo 1700000000 ;; *) echo "human time" ;; esac')
    stub(
        "gcloud",
        f"""case "$1 $2" in
  'storage ls') case "$3" in *alert-triage-commit-*) exit 0 ;; esac; echo "$3" ;;
  'storage cat') echo "" ;;
  'storage cp') cp "$3" "{copies}/$(echo "$4" | tr '/:' '__')" 2>/dev/null
                 echo "cp $4" >> {log} ;;
  'auth print-access-token') exit 1 ;;
  'config get-value') echo proj ;;
esac""",
    )
    done = subprocess.run(
        ["bash", "-c", resolve["run"]],
        cwd=tmp_path,
        env={
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "COMMIT": "abc",
            "PREVIOUS_RELEASE_LOOKUP": "failed",
            "MAIN_VM_RELEASE_BUCKET": "bucket",
            "GITHUB_REPOSITORY": "o/r",
            "GITHUB_REPOSITORY_OWNER": "o",
        },
        capture_output=True,
        text=True,
    )
    calls = log.read_text().splitlines()
    assert done.returncode == 0, done.stderr
    assert "mark" in calls
    after = calls[calls.index("mark") + 1 :]
    assert "cp gs://bucket/alert-triage-fresh.txt" in after
    fresh = copies / "gs___bucket_alert-triage-fresh.txt"
    state = copies / "gs___bucket_alert-triage-unresolved.txt"
    for uploaded in (fresh, state):
        group_name, fixing, retry = (
            uploaded.read_text().rstrip().splitlines()[-1].split("\t")
        )
        assert group_name == group and fixing == "1700000000", uploaded
        assert retry == "1", uploaded
    assert "::warning title=Error group not resolved::" in done.stdout


def test_a_paired_release_skips_each_public_rebuild_and_tag_lookup() -> None:
    """The selected payload must pass through unchanged to apply and billing."""
    jobs = _workflow()["jobs"]
    pending = jobs["pending"]
    check = next(s for s in pending["steps"] if s.get("id") == "check")
    assert check["env"]["MIGRATE_RUN"] == "${{ github.event.workflow_run.id }}"
    assert '--migrated "$MIGRATE_RUN" "$HEAD_SHA"' in check["run"]
    assert pending["outputs"]["selected"] == "${{ steps.check.outputs.selected }}"
    assert (
        jobs["build"]["outputs"]["payload"]
        == "${{ needs.pending.outputs.selected || steps.payload.outputs.payload }}"
    )
    for step in jobs["build"]["steps"]:
        assert step["if"] == "needs.pending.outputs.selected == ''"
    for name in ("apply", "billing"):
        assert jobs[name]["env"]["BUILT"] == "${{ needs.build.outputs.payload }}"


@pytest.mark.parametrize(("head", "code"), [("a1,b2", 0), ("a1", 1)])
def test_rollback_uses_paired_migration_heads_without_public_archive(
    tmp_path: Path, head: str, code: int
) -> None:
    """The public tree cannot supply the private effective head."""
    script = next(
        s["run"]
        for s in _workflow()["jobs"]["apply"]["steps"]
        if s.get("name", "").startswith("Resolve the release")
    )
    lookup = tmp_path / "infra/main-vm/last-release.sh"
    lookup.parent.mkdir(parents=True)
    lookup.write_text(
        '#!/bin/bash\n[[ "$1" == schema-sha ]] || exit 2\necho "$COMMIT:14-2:a1,b2"\n'
    )
    lookup.chmod(0o755)
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "deploy_decide.py").write_bytes(
        (ROOT / "scripts/deploy_decide.py").read_bytes()
    )
    payload = {"commit": "c" * 40, "alembic_head": head, "pair": {"release_id": "13-1"}}
    env = tmp_path / "output"
    done = subprocess.run(
        ["bash", "-c", script],
        cwd=tmp_path,
        env={
            **os.environ,
            "EVENT": "workflow_dispatch",
            "PAUSED": "true",
            "COMMIT": "c" * 40,
            "BUILT": "",
            "ROLLBACK": json.dumps(payload),
            "RUNNER_TEMP": str(tmp_path),
            "GITHUB_ENV": str(env),
        },
        capture_output=True,
        text=True,
    )
    assert done.returncode == code, done.stderr
    assert json.loads((tmp_path / "payload.json").read_text()) == payload
    assert not (tmp_path / "applied").exists()
    if code:
        assert "database is at a1,b2" in done.stderr
    else:
        assert env.read_text().strip() == "MIGRATED_SHA=" + "c" * 40 + ":14-2:a1,b2"
