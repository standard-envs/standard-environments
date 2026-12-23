"""Deploy's gateway job: when it applies, what it applies, and the release records
it reads (`last-release.sh gateway-sha` and `gateway-failed`)."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from test_deploy_workflow_script import ROOT, _commit, _git, _load, _repo, _workflow
from test_release_helpers_script import _api, _github, _last, _retire

#: The worker's retention file, which infra/litellm/gcp/call_records.tf reads.
RETENTION_FILE = "services/worker/src/ge_worker/call_record_retention.json"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A git repo with one base commit on main."""
    return _repo(tmp_path)


@pytest.fixture
def github(tmp_path: Path) -> dict[str, str]:
    """The environment that puts the fake `gh` and its releases first on PATH."""
    return _github(tmp_path)


#: `terraform show -json` of state: the two provider keys and one file version.
STATE = {
    "values": {
        "root_module": {
            "resources": [
                {
                    "address": f"google_secret_manager_secret_version.{name}",
                    "values": {"secret_data": data},
                }
                for name, data in (
                    ("openrouter_api_key", "or-key"),
                    ("cheaperinference_api_key", "ci-key"),
                    ("callbacks", "file"),
                )
            ]
        }
    }
}


def _read_keys(tmp_path: Path, state: dict) -> subprocess.CompletedProcess[str]:
    """Source the gateway job's provider-key script against *state* with a stub
    `terraform`, run from *tmp_path* to show the helper is found beside the script."""
    stub = tmp_path / "terraform"
    stub.write_text(f"#!/usr/bin/env bash\ncat <<'JSON'\n{json.dumps(state)}\nJSON\n")
    stub.chmod(0o755)
    script = (
        "set -euo pipefail\n"
        f". {ROOT / 'scripts' / 'gateway_provider_keys.sh'}\n"
        'printf "%s\\n" "$TF_VAR_openrouter_api_key"'
        ' "$TF_VAR_cheaperinference_api_key"'
    )
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "TF_ROOT": "."}
    return subprocess.run(
        ["bash", "-c", script],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )


def test_the_plan_reads_each_provider_key_from_state_and_masks_it(
    tmp_path: Path,
) -> None:
    """Review finding 2026-11-30: the keys reach Terraform as TF_VARs from the state's
    own secret versions, each masked before it is exported."""
    done = _read_keys(tmp_path, STATE)

    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines() == [
        "::add-mask::or-key",
        "::add-mask::ci-key",
        "or-key",
        "ci-key",
    ]


def test_a_state_without_a_provider_key_stops_the_plan(tmp_path: Path) -> None:
    """A key missing from state fails the step rather than planning it empty."""
    state = json.loads(json.dumps(STATE))
    state["values"]["root_module"]["resources"].pop(1)

    done = _read_keys(tmp_path, state)

    assert done.returncode != 0
    assert "ci-key" not in done.stdout


def _step(
    tmp_path: Path, step_id: str, plans: list[int], plan: dict | None = None
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    """Run the gateway job's step *step_id* from the repo root with a fake gcloud and a
    fake terraform that answers plans with *plans*, a saved plan's `show -json` with
    *plan* and the state's with STATE; returns the run and terraform's calls."""
    root = tmp_path / "root"
    root.mkdir()
    (root / "x.auto.tfvars").write_text('project_id = "proj-1"\n')
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    codes = tmp_path / "plans"
    codes.write_text("".join(f"{code}\n" for code in plans))
    (tmp_path / "plan.json").write_text(json.dumps(plan or {}))
    (tmp_path / "state.json").write_text(json.dumps(STATE))
    (bin_dir / "terraform").write_text(
        "#!/usr/bin/env bash\n"
        f'echo "$*" >> "{tmp_path}/calls"\n'
        'case "$*" in\n'
        f'  *" show -json "*) cat "{tmp_path}/plan.json" ;;\n'
        f'  *" show -json") cat "{tmp_path}/state.json" ;;\n'
        '  *" plan "*)\n'
        f'    code="$(head -n 1 "{codes}")"; sed -i.bak 1d "{codes}"\n'
        '    exit "$code" ;;\n'
        "esac\n"
    )
    (bin_dir / "gcloud").write_text("#!/usr/bin/env bash\necho token\n")
    for tool in bin_dir.iterdir():
        tool.chmod(0o755)
    job = _workflow()["jobs"]["gateway"]
    run = next(s["run"] for s in job["steps"] if s.get("id") == step_id)
    env = {
        **os.environ,
        **{k: str(v) for k, v in job["env"].items()},
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "TF_ROOT": str(root),
        "RUNNER_TEMP": str(tmp_path / "rt"),
        "GITHUB_OUTPUT": str(tmp_path / "output"),
    }
    done = subprocess.run(
        ["bash", "-c", run],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    calls = (tmp_path / "calls").read_text().splitlines()
    return done, calls


def test_the_plan_step_targets_and_admits_the_runtime_proxy(tmp_path: Path) -> None:
    """2026-12-01: Deploy only warned of runtime_proxy's unapplied image (#2479); the
    plan step now targets both services and the guard admits the facade's new image."""
    plan = _services({"actions": ["update"], "before": {}, "after": {}})

    done, calls = _step(tmp_path, "plan", [0], plan)

    assert done.returncode == 0, done.stdout + done.stderr
    assert (tmp_path / "output").read_text().splitlines() == ["apply=true"]
    planned = [call for call in calls if " plan " in call]
    assert len(planned) == 1
    assert "-target=google_cloud_run_v2_service.gateway" in planned[0]
    assert "-target=google_cloud_run_v2_service.runtime_proxy" in planned[0]
    # STA-1500: a sync job Deploy does not target never gets its new image.
    assert "-target=google_cloud_run_v2_job.catalog_sync" in planned[0]
    assert "-target=google_cloud_run_v2_job.openrouter_catalog_sync" in planned[0]


def _services(proxy: dict[str, Any], *changes: dict[str, Any]) -> dict[str, Any]:
    """A saved gateway plan's JSON (Terraform 1.16.4) with the gateway mounting its
    config file, runtime_proxy's *proxy* change, both sync jobs idle and *changes*."""
    volumes = [{"name": "config", "secret": [{"secret": "ge-litellm-poc-config"}]}]
    gateway = {"actions": ["no-op"], "after": {"template": [{"volumes": volumes}]}}
    idle = {"actions": ["no-op"], "after": {}}
    services = [
        {
            "address": f"google_cloud_run_v2_{kind}.{name}",
            "mode": "managed",
            "type": f"google_cloud_run_v2_{kind}",
            "change": change,
        }
        for kind, name, change in (
            ("service", "gateway", gateway),
            ("service", "runtime_proxy", proxy),
            ("job", "catalog_sync", idle),
            ("job", "openrouter_catalog_sync", idle),
        )
    ]
    return {"format_version": "1.2", "resource_changes": [*services, *changes]}


def test_the_plan_step_refuses_a_file_version_on_delete(tmp_path: Path) -> None:
    """The guard admits a new mounted file version on DELETE, which a later replace
    would destroy, so check-plan stops the step red first and logs no secret value."""
    version = {
        "address": "google_secret_manager_secret_version.config",
        "mode": "managed",
        "type": "google_secret_manager_secret_version",
        "change": {
            "actions": ["create"],
            "before": None,
            "after": {
                "secret": "projects/p/secrets/ge-litellm-poc-config",
                "secret_data": "config-in-clear",
                "deletion_policy": "DELETE",
            },
        },
    }
    plan = _services({"actions": ["no-op"], "after": {}}, version)

    done, _ = _step(tmp_path, "plan", [0], plan)

    output = tmp_path / "output"
    assert done.returncode != 0
    assert not output.exists() or "apply=true" not in output.read_text()
    assert "::error title=Secret version not kept::" in done.stdout
    assert "config-in-clear" not in done.stdout + done.stderr


@pytest.mark.parametrize("left", [True, False])
def test_what_the_apply_leaves_in_the_root_turns_the_job_red(
    tmp_path: Path, left: bool
) -> None:
    """2026-12-01: the whole-root plan only warned, so runtime_proxy's image sat
    unapplied; a fresh plan that still shows changes now fails as Terraform drift."""
    steps = _workflow()["jobs"]["gateway"]["steps"]
    order = [step.get("id") or step.get("name") for step in steps]
    drift = steps[order.index("drift")]

    done, calls = _step(tmp_path, "drift", [2 if left else 0])

    assert order.index("drift") > order.index("Apply the gateway plan")
    assert drift["if"] == "steps.decide.outputs.gateway == 'true'"
    assert done.returncode == (1 if left else 0), done.stdout + done.stderr
    assert ("::error title=Terraform drift::" in done.stdout) == left
    assert any("plan -input=false -no-color -detailed-exitcode" in c for c in calls)
    assert "::add-mask::or-key" in done.stdout


def test_a_gateway_change_applies_and_nothing_else_does(repo: Path) -> None:
    """Only infra/litellm/ and the retention file it reads move the gateway; an older
    merge or other change applies nothing, and a first apply always runs."""
    mod = _load()
    base = _git(repo, "rev-parse", "HEAD")
    code = _commit(repo, "services/api/src/ge_api/main.py")
    callback = _commit(repo, "infra/litellm/callbacks/ge_call_records.py")

    assert mod.gateway_decision(base, code, cwd=repo) == (
        False,
        f"nothing under infra/litellm/ changed in {base}...{code}",
    )
    assert mod.gateway_decision(base, callback, cwd=repo) == (
        True,
        f"{base}...{callback} changes infra/litellm/callbacks/ge_call_records.py",
    )
    assert mod.gateway_decision(callback, code, cwd=repo)[0] is False
    assert (ROOT / RETENTION_FILE).is_file()
    retention = _commit(repo, RETENTION_FILE)
    assert mod.gateway_decision(callback, retention, cwd=repo) == (
        True,
        f"{callback}...{retention} changes {RETENTION_FILE}",
    )
    assert mod.gateway_decision("", code, cwd=repo) == (
        True,
        "no successful gateway apply on record",
    )


def test_a_merge_older_than_a_failed_gateway_apply_is_skipped(repo: Path) -> None:
    """Review finding 2026-11-30: with A applied and C's apply failed part way, an
    older queued B (A, B, C) diffed from A and applied, rolling the gateway back."""
    mod = _load()
    applied = _git(repo, "rev-parse", "HEAD")
    older = _commit(repo, "infra/litellm/config.yaml")
    failed = _commit(repo, "infra/litellm/callbacks.py")

    assert mod.gateway_decision(applied, older, failed=failed, cwd=repo) == (
        False,
        f"the newer gateway apply attempt at {failed} already carries {older}",
    )
    assert mod.gateway_decision(applied, failed, failed=failed, cwd=repo)[0] is True


def test_a_merge_after_a_failed_gateway_apply_retries_it(repo: Path) -> None:
    """Review finding 2026-11-30: an apply of B that failed part way, then a merge
    reverting B, diffed empty from the last success and left the gateway on B."""
    mod = _load()
    base = _git(repo, "rev-parse", "HEAD")
    failed = _commit(repo, "infra/litellm/config.yaml")
    _git(repo, "revert", "--no-edit", failed)
    revert = _git(repo, "rev-parse", "HEAD")

    assert mod.gateway_decision(base, revert, cwd=repo)[0] is False
    assert mod.gateway_decision(base, revert, failed=failed, cwd=repo) == (
        True,
        f"the newest gateway apply attempt, at {failed}, did not succeed",
    )
    assert mod.gateway_decision(base, base, failed=failed, cwd=repo)[0] is False


def test_only_the_steps_that_call_github_hold_its_token() -> None:
    """Review finding 2026-11-30: Terraform and the actions it runs get no GitHub token
    and no OIDC grant; only the Deployment reads and writes hold the token."""
    job = _workflow()["jobs"]["gateway"]
    holders = {
        step.get("id") or step.get("name") or step["uses"]
        for step in job["steps"]
        if "GH_TOKEN" in (step.get("env") or {})
    }

    assert job["permissions"] == {"contents": "read", "deployments": "write"}
    assert "GH_TOKEN" not in job["env"]
    assert holders == {"decide", "Open the Deployment", "Record the outcome"}


def test_the_gateway_job_applies_only_the_plan_its_guard_admitted() -> None:
    """2026-11-30: the callback secret was 19 days behind main because no workflow
    applied infra/litellm/gcp; Deploy now applies the gateway's files and revision."""
    job = _workflow()["jobs"]["gateway"]
    steps = {
        step.get("id") or step.get("name") or step["uses"]: step
        for step in job["steps"]
    }

    # ADR-0028: after build, so an unbuilt release's failed build applies no gateway;
    # STA-582: a no-op tick skips the job, which would open a Deployment by starting.
    assert job["needs"] == ["pending", "build"]
    assert job["if"] == (
        "!cancelled() && needs.pending.result == 'success'"
        " && needs.pending.outputs.noop != 'true'"
        " && (needs.build.result == 'success' || needs.build.result == 'skipped')"
        " && github.event_name == 'workflow_run' && vars.DEPLOY_PAUSED != 'true'"
    )
    assert job["concurrency"] == {"group": "gateway-apply", "cancel-in-progress": False}
    assert "last-release.sh gateway-sha" in steps["decide"]["run"]
    assert (
        'failed="$(infra/main-vm/last-release.sh gateway-failed)"'
        in (steps["decide"]["run"])
    )
    assert '--failed "$failed"' in steps["decide"]["run"]
    assert "deploy_decide.py gateway" in steps["decide"]["run"]
    plan = steps["plan"]["run"]
    assert '"${targets[@]}"' in plan and "gateway_plan_guard.py" in plan
    assert "--pending" not in plan
    assert job["env"]["SERVICES"].split() == [
        "google_cloud_run_v2_service.gateway",
        "google_cloud_run_v2_service.runtime_proxy",
        "google_cloud_run_v2_job.catalog_sync",
        "google_cloud_run_v2_job.openrouter_catalog_sync",
    ]
    apply = steps["Apply the gateway plan"]
    assert apply["if"] == "steps.plan.outputs.apply == 'true'"
    # Review finding 2026-11-30: the step must run Terraform's apply on the saved plan.
    assert (
        apply["run"]
        .rstrip()
        .endswith(
            'terraform -chdir="$TF_ROOT" apply -input=false -no-color'
            ' "$RUNNER_TEMP/gateway.tfplan"'
        )
    )
    assert "-target" not in apply["run"] and "auto-approve" not in apply["run"]
    record = steps["Record the outcome"]
    assert 'rm -f "$RUNNER_TEMP/gateway.tfplan"' in record["run"]
    opened = steps["Open the Deployment"]["run"]
    assert 'task: "gateway-release"' in opened
    assert (
        '"&task=gateway-release"'
        in (ROOT / "infra/main-vm/last-release.sh").read_text()
    )


def _gateway_applies(tmp_path: Path, runs: list[tuple[int, str, str]]) -> None:
    """Deploy's gateway applies among the releases, newest first: (id, sha, state)."""
    repo = "repos/davidbzyk/general-environments"
    listed = json.loads(
        (tmp_path / "api" / f"{repo.replace('/', '_')}_deployments.json").read_text()
    )
    applies = [
        {"id": id_, "sha": sha, "environment": "production", "task": "gateway-release"}
        for id_, sha, _ in runs
    ]
    _api(tmp_path, f"{repo}/deployments", applies + listed)
    for id_, _, state in runs:
        _api(tmp_path, f"{repo}/deployments/{id_}/statuses", [{"state": state}])


def test_the_gateway_reads_its_own_last_successful_apply(
    github: dict[str, str], tmp_path: Path
) -> None:
    """A failed apply is skipped so its change is applied again, a retired one counts,
    and a release of the VM is never taken for a gateway apply."""
    _gateway_applies(tmp_path, [(31, "c" * 40, "failure"), (30, "d" * 40, "success")])
    _retire(tmp_path, 30)

    done = _last(github, "gateway-sha")

    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "d" * 40


def test_a_newest_gateway_apply_that_failed_is_named_for_a_retry(
    github: dict[str, str], tmp_path: Path
) -> None:
    """The newest attempt's commit when it did not succeed, so Deploy retries it."""
    _gateway_applies(tmp_path, [(31, "c" * 40, "failure"), (30, "d" * 40, "success")])

    done = _last(github, "gateway-failed")

    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "c" * 40


def test_a_newest_gateway_apply_that_succeeded_names_nothing(
    github: dict[str, str], tmp_path: Path
) -> None:
    """A retired success is a success, so there is nothing to retry."""
    _gateway_applies(tmp_path, [(31, "c" * 40, "success")])
    _retire(tmp_path, 31)

    done = _last(github, "gateway-failed")

    assert done.returncode == 0, done.stderr
    assert done.stdout == ""


def test_with_no_gateway_apply_on_record_the_answer_is_empty(
    github: dict[str, str],
) -> None:
    """An empty answer is "nothing on record", so the first run applies."""
    done = _last(github, "gateway-sha")

    assert done.returncode == 0, done.stderr
    assert done.stdout == ""


def test_a_failed_attempt_git_cannot_place_is_retried_with_the_head(repo: Path) -> None:
    """An unknown commit read as "not an ancestor" skipped
    the retry, and stopping on it instead failed every later Deploy on that record."""
    mod = _load()
    base = _git(repo, "rev-parse", "HEAD")
    head = _commit(repo, "services/api/src/ge_api/main.py")

    assert mod.gateway_decision(base, head, failed="f" * 40, cwd=repo) == (
        True,
        f"the newest gateway apply attempt, at {'f' * 40}, did not succeed",
    )


def test_an_unknown_failed_attempt_never_reapplies_a_head_older_than_the_last_success(
    repo: Path,
) -> None:
    """A queued run for a merge older than the last successful apply would roll the
    gateway back, even when the failed record names a commit git cannot place."""
    mod = _load()
    older = _commit(repo, "infra/litellm/config.yaml")
    since = _commit(repo, "infra/litellm/gcp/main.tf")

    apply, reason = mod.gateway_decision(since, older, failed="f" * 40, cwd=repo)
    retried = mod.gateway_decision(since, since, failed="f" * 40, cwd=repo)

    assert (apply, since in reason) == (False, True)
    assert retried[0] is True


def test_a_rewritten_away_failed_commit_still_in_the_checkout_is_retried(
    repo: Path,
) -> None:
    """A reused checkout keeps a force-pushed-away commit's object, so finding it is not
    placing it: off main, it orders nothing, and the head is retried."""
    mod = _load()
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "-b", "rewritten")
    failed = _commit(repo, "infra/litellm/config.yaml")
    _git(repo, "checkout", "-q", "main")
    head = _commit(repo, "services/api/src/ge_api/main.py")

    assert mod.gateway_decision(base, head, failed=failed, cwd=repo) == (
        True,
        f"the newest gateway apply attempt, at {failed}, did not succeed",
    )


def test_a_signaled_ancestry_check_stops_the_decision(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A killed `git merge-base` returns a negative status, which read as "not an
    ancestor" would order the commits wrongly and could skip a retry."""
    mod = _load()
    failed = _commit(repo, "infra/litellm/config.yaml")
    head = _commit(repo, "services/api/src/ge_api/main.py")
    run = subprocess.run

    def killed(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        """Run git, but end every ancestry check as if a signal killed it."""
        if "merge-base" in args:
            return subprocess.CompletedProcess(args, -9)
        return run(args, **kwargs)  # type: ignore[call-overload,no-any-return]

    monkeypatch.setattr(mod.subprocess, "run", killed)

    with pytest.raises(subprocess.CalledProcessError):
        mod.gateway_decision("", head, failed=failed, cwd=repo)


def test_a_head_git_cannot_place_stops_the_decision(repo: Path) -> None:
    """Only the failed record's commit may be unknown; an unknown head is an error."""
    mod = _load()
    failed = _commit(repo, "infra/litellm/config.yaml")

    with pytest.raises(subprocess.CalledProcessError):
        mod.gateway_decision("", "e" * 40, failed=failed, cwd=repo)


def test_the_gateway_job_runs_this_revisions_helpers_on_the_commits_inputs() -> None:
    """A delayed run for a commit older than the gateway job
    checked that commit out, and its tree lacked the helpers the job calls."""
    job = _workflow()["jobs"]["gateway"]
    steps = job["steps"]
    checkout = steps[0]
    inputs = next(s for s in steps if s.get("id") == "inputs")

    assert "ref" not in checkout["with"]
    assert "TF_ROOT" not in job["env"]
    assert inputs["if"] == "steps.decide.outputs.gateway == 'true'"
    assert steps.index(inputs) < next(
        i for i, s in enumerate(steps) if s.get("id") == "plan"
    )


def _gateway_registry(repo: Path, root: str) -> None:
    """Write a registry into *repo* that gives the gateway job *root*."""
    registry = repo / "infra" / "terraform-roots.toml"
    registry.parent.mkdir(parents=True, exist_ok=True)
    registry.write_text(f'[[roots]]\npath = "{root}"\njob = "gateway"\n')


def _inputs(repo: Path, tmp_path: Path, commit: str) -> subprocess.CompletedProcess:
    """Run the inputs step in *repo* for *commit*, with this revision's helpers copied
    into the working tree as the job's checkout holds it."""
    (repo / "scripts").mkdir(exist_ok=True)
    for script in ("terraform_roots.py", "deploy_decide.py"):
        shutil.copy(ROOT / "scripts" / script, repo / "scripts")
    step = next(
        s for s in _workflow()["jobs"]["gateway"]["steps"] if s.get("id") == "inputs"
    )
    temp = tmp_path / "runner"
    temp.mkdir(exist_ok=True)
    env = {
        **os.environ,
        "COMMIT": commit,
        "RUNNER_TEMP": str(temp),
        "GITHUB_ENV": str(tmp_path / "github_env"),
    }
    return subprocess.run(
        ["bash", "-c", step["run"]],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_the_inputs_step_plans_the_commits_own_gateway_tree(
    repo: Path, tmp_path: Path
) -> None:
    """Run the step itself, so Terraform plans the root the merge's own registry gives
    the gateway job, from its infra/litellm/ files and the retention file they read."""
    _gateway_registry(repo, "infra/litellm/gw")
    target = _commit(
        repo, "infra/litellm/gw/main.tf", "services/api/app.py", RETENTION_FILE
    )
    _gateway_registry(repo, "infra/litellm/gcp")
    _commit(repo, "infra/litellm/gw/main.tf", "infra/litellm/gw/later.tf")
    (repo / "infra/litellm/gw/main.tf").write_text("working tree\n")

    done = _inputs(repo, tmp_path, target)

    assert done.returncode == 0, done.stdout + done.stderr
    env = (tmp_path / "github_env").read_text().strip()
    root = Path(env.removeprefix("TF_ROOT="))
    temp = tmp_path / "runner"
    assert root == temp / "target/infra/litellm/gw"
    assert sorted(p.name for p in root.iterdir()) == ["main.tf"]
    assert (root / "main.tf").read_text() == "infra/litellm/gw/main.tf\n"
    assert (temp / "target" / RETENTION_FILE).read_text() == f"{RETENTION_FILE}\n"
    assert sorted(p.name for p in (temp / "target/services").iterdir()) == ["worker"]


def test_the_inputs_step_stops_unless_the_registry_gives_one_gateway_root(
    repo: Path, tmp_path: Path
) -> None:
    """A merge whose registry gives the gateway job no root, or two, stops red before
    Terraform runs instead of planning a root nobody named."""
    registry = repo / "infra" / "terraform-roots.toml"
    _gateway_registry(repo, "infra/litellm/gcp")
    registry.write_text(registry.read_text().replace("gateway", "terraform"))
    target = _commit(repo, "infra/litellm/gcp/main.tf")

    done = _inputs(repo, tmp_path, target)

    assert done.returncode != 0
    assert "::error title=Terraform root not deployed::" in done.stderr
    assert not (tmp_path / "github_env").exists()


def test_the_terraform_pin_comes_from_the_merge_it_plans(
    repo: Path, tmp_path: Path
) -> None:
    """A queued older merge read the workflow revision's
    newer pin, and its archived root, pinned exactly, refused that Terraform."""
    (repo / "mise.toml").write_text('[tools]\nterraform = "1.16.4"\n')
    target = _commit(repo, "infra/litellm/gcp/versions.tf")
    (repo / "mise.toml").write_text('[tools]\nterraform = "1.17.0"\n')
    _commit(repo)
    step = next(
        s
        for s in _workflow()["jobs"]["gateway"]["steps"]
        if s.get("id") == "terraform-pin"
    )
    output = tmp_path / "github_output"

    subprocess.run(
        ["bash", "-c", step["run"]],
        cwd=repo,
        env={**os.environ, "COMMIT": target, "GITHUB_OUTPUT": str(output)},
        check=True,
    )

    assert output.read_text() == "version=1.16.4\n"


GATEWAY_TF = ROOT / "infra" / "litellm" / "gcp" / "main.tf"


def test_the_socket_database_url_starts_on_the_v1_migration_resolver() -> None:
    """A drift check that main.tf keeps the v1 resolver beside its socket URL; the
    proof the flag works is a start against a socket-only Postgres (runbook)."""
    terraform = GATEWAY_TF.read_text()
    gateway = _resource(terraform, "google_cloud_run_v2_service", "gateway")
    url = _resource(terraform, "google_secret_manager_secret_version", "database_url")

    assert "@localhost/litellm?host=/cloudsql/" in url
    assert re.search(r'\bDATABASE_URL\s*=\s*"database-url"', gateway)
    assert re.search(
        r'name\s*=\s*"USE_V2_MIGRATION_RESOLVER"\s*\n\s*value\s*=\s*"false"', gateway
    )


def _resource(terraform: str, kind: str, name: str) -> str:
    """One resource block's text, from its header to its closing brace."""
    start = terraform.index(f'resource "{kind}" "{name}" {{')
    return terraform[start : terraform.index("\n}\n", start)]
