"""Exercise the sandbox host release script through local provider substitutes."""

from __future__ import annotations

import fcntl
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = "scripts/deploy_sandbox_base.sh"
PROVIDER = """
import fcntl
import json
import os
import sys
from pathlib import Path

state = Path(os.environ["PROVIDER"])
program = Path(sys.argv[0]).name
args = sys.argv[1:]
if program == "git":
    failed = state / "fetch-failed"
    if args[0] == "fetch" and not failed.exists():
        failed.touch()
        sys.exit("fatal: connection reset by peer")
    os.execv(os.environ["REAL_GIT"], ["git", *args])
elif program == "flock":
    fd = int(args[-1])
    mode = fcntl.LOCK_EX | (fcntl.LOCK_NB if os.getenv("CHECK_LOCK_BUSY") else 0)
    if "-u" in args:
        mode = fcntl.LOCK_UN
    try:
        fcntl.flock(fd, mode)
    except BlockingIOError:
        sys.exit(75)
elif program == "gcloud":
    print((state / "metadata.json").read_text())
elif program == "gh":
    route = next(arg for arg in args if arg.startswith("repos/"))
    endpoint = route.partition("?")[0]
    if "task=sandbox-base-selection" in route:
        if "per_page=1" in route and "per_page=100" not in route:
            latest = state / "latest-selection.json"
            print(latest.read_text() if latest.exists() else "{}")
        else:
            print((state / "selections.jsonl").read_text().strip())
    elif "task=sandbox-base-release" in route:
        print((state / "prior.json").read_text())
    elif endpoint.endswith("/statuses") and "-F" in args:
        identifier = endpoint.split("/")[-2]
        description = next(arg for arg in args if arg.startswith("description="))
        (state / f"status-{identifier}").write_text(description.partition("=")[2])
    elif endpoint.endswith("/statuses"):
        previous = state / f"status-{endpoint.split('/')[-2]}"
        if "select(.state" in args[-1]:
            print(previous.read_text() if previous.is_file() else "")
            sys.exit(0)
        print(json.dumps(
            {"state":"success", "description": previous.read_text()}
            if previous.is_file() else {"state":"failure"}
        ))
    elif endpoint.endswith("/deployments"):
        record = json.load(sys.stdin)
        payload = record["payload"]
        if record["task"] == "sandbox-base-selection":
            selection = {**record, "id": 12}
            (state / "latest-selection.json").write_text(json.dumps(selection))
            with (state / "selections.jsonl").open("a") as output:
                print(json.dumps(payload), file=output)
            print("12")
        else:
            assert (state / "status-11").read_text() == "reconciled"
            (state / "deployment.json").write_text(json.dumps(record))
            print("13")
    else:
        sys.exit(f"Unexpected GitHub request: {args!r}")
elif program == "uv":
    action = args[args.index("scripts.bake_sandbox_base") + 1]
    if action == "reconcile":
        prior = Path(args[args.index("--attempts-file") + 1])
        assert json.loads(prior.read_text())["attempt_id"] == "older"
        print('[{"status":"cleaned"}]')
    elif action == "fingerprint":
        assert "--check-family" in args
        print(json.dumps({"fingerprint": "a" * 64, "family_matches": False}))
    elif action == "plan-attempt":
        attempt = {"attempt_id": args[args.index("--attempt-id") + 1]}
        Path(args[args.index("--state-file") + 1]).write_text(json.dumps(attempt))
        print(json.dumps(attempt))
    elif action == "bake":
        assert "--stage-only" in args
        plan = json.loads((state / "deployment.json").read_text())
        local = Path(args[args.index("--state-file") + 1])
        assert plan["payload"]["attempt"] == json.loads(local.read_text())
        local.write_text('{"phase":"staged"}')
        if (state / "superseding.json").is_file():
            with (state / "selections.jsonl").open("a") as output:
                print((state / "superseding.json").read_text(), file=output)
        print('{"action":"staged"}')
    elif action == "promote":
        local = Path(args[args.index("--state-file") + 1])
        assert json.loads(local.read_text())["phase"] == "staged"
        lock_path = Path(os.environ["GE_RELEASE_STATE"]) / "sandbox-base-selection.lock"
        with lock_path.open("a") as competing:
            try:
                fcntl.flock(competing, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                pass
            else:
                sys.exit("promotion ran without holding the selection lock")
        (state / "family").write_text("sandbox-base-auto-test")
        print(json.dumps({
            "action": "promoted", "image": "sandbox-base-auto-test",
            "fingerprint": "a" * 64,
        }))
"""


def _git(cwd: Path, *args: str) -> str:
    """Run Git against a throwaway release checkout."""
    return subprocess.check_output(["git", *args], cwd=cwd, text=True).strip()


def _commit(cwd: Path) -> str:
    """Commit the fake checked-out dependencies."""
    _git(cwd, "init", "-qb", "main")
    _git(cwd, "add", ".")
    _git(
        cwd,
        "-c",
        "user.email=test@example.com",
        "-c",
        "user.name=Test",
        "commit",
        "-qm",
        "release inputs",
    )
    return _git(cwd, "rev-parse", "HEAD")


def _release_fixture(tmp_path: Path) -> tuple[Path, Path, dict[str, str]]:
    """Set up exact Git pins and replace the external services with local state."""
    work = tmp_path / "repo"
    work.mkdir()
    for name in (
        SCRIPT,
        "scripts/deploy_decide.py",
        "scripts/hosted_checkout.py",
        "scripts/retry_network.sh",
        "infra/main-vm/last-release.sh",
        "sandbox_image/shell.digest",
        "infra/sandboxes/kms.tf",
        "infra/sandboxes/outputs.tf",
        "infra/control-plane/dev/main_vm.tf",
    ):
        target = work / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / name, target)
    (work / ".gitignore").write_text(".hosted/\n.bake-public/\n")
    sha = _commit(work)
    _git(work, "clone", "-q", ".", ".bake-public")
    _git(work, "remote", "add", "origin", ".bake-public")
    hosted = work / ".hosted"
    (hosted / "sandbox_image").mkdir(parents=True)
    (hosted / "sandbox_image/install.sh").write_text("true\n")
    private = _commit(hosted)
    release = {
        "commit": sha,
        "pair": {
            "release_id": "50-1",
            "public": {"sha": sha},
            "private": {"sha": private},
        },
        "run_number": 24,
        "sandbox_recipe_tree": _git(hosted, "rev-parse", "HEAD:sandbox_image"),
    }
    provider = tmp_path / "provider"
    provider.mkdir()
    (provider / "selections.jsonl").write_text("")
    (provider / "prior.json").write_text(
        json.dumps(
            {
                "id": 11,
                "payload": {
                    "attempt": {"attempt_id": "older"},
                    "project": "test-sandboxes",
                    "bucket": "test-outputs",
                },
            }
        )
    )
    metadata = {
        "project": "test-sandboxes",
        "outputs-bucket": "test-outputs",
        "ssh-ca-key": "projects/test/cryptoKeyVersions/1",
        "bake-events-subscription": "projects/test/subscriptions/bakes",
        "subnetwork": "projects/test/subnetworks/vms",
        "environment": "test",
    }
    (provider / "metadata.json").write_text(
        json.dumps(
            {
                "metadata": {
                    "items": [
                        {"key": f"ge-sandbox-{key}", "value": value}
                        for key, value in metadata.items()
                    ]
                }
            }
        )
    )
    release_state = tmp_path / "release-state"
    release_state.mkdir()
    for binary in ("gh", "uv", "gcloud"):
        path = provider / binary
        path.write_text(f"#!{sys.executable}\n{PROVIDER}")
        path.chmod(0o755)
    if not shutil.which("flock"):
        shutil.copy2(provider / "uv", provider / "flock")
    return (
        work,
        provider,
        {
            "PATH": f"{provider}:{os.environ['PATH']}",
            "PROVIDER": str(provider),
            "GE_RELEASE_STATE": str(release_state),
            "BAKE_RELEASE": json.dumps(release, separators=(",", ":")),
            "INFRA_COMMIT": sha,
            "GITHUB_REPOSITORY": "owner/environments",
            "GITHUB_WORKSPACE": str(work),
            "GITHUB_OUTPUT": str(tmp_path / "output"),
            "GITHUB_ENV": str(tmp_path / "environment"),
            "GITHUB_SERVER_URL": "https://github.com",
            "GITHUB_RUN_ID": "123",
            "GITHUB_RUN_ATTEMPT": "1",
            "RUNNER_TEMP": str(tmp_path),
            "MAIN_VM_INSTANCE": "test-main",
            "MAIN_VM_ZONE": "us-east1-b",
            "GOOGLE_CLOUD_PROJECT": "test",
        },
    )


def _run(work: Path, env: dict[str, str], step: str) -> str:
    """Run the real workflow entry point with a bounded local process."""
    done = subprocess.run(
        ["bash", SCRIPT, step],
        cwd=work,
        env=env,
        text=True,
        capture_output=True,
        timeout=5,
        check=False,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    return done.stdout


@pytest.mark.parametrize("superseded", [False, True])
def test_bake_recovers_and_publishes_only_the_current_pair(
    tmp_path: Path, superseded: bool
) -> None:
    """An off-family candidate stays off-family when a newer Build is selected."""
    work, provider, env = _release_fixture(tmp_path)
    if superseded:
        release = json.loads(env["BAKE_RELEASE"])
        decision = subprocess.check_output(
            [
                "python3",
                "scripts/deploy_decide.py",
                "sandbox-base",
                "--candidate",
                env["BAKE_RELEASE"],
                "--infra",
                env["INFRA_COMMIT"],
                "--previous",
                "{}",
            ],
            cwd=work,
            text=True,
            timeout=3,
        )
        selection = {
            "commit": release["commit"],
            "pair": release["pair"],
            "run_number": release["run_number"] + 1,
            "inputs": json.loads(decision)["inputs"],
        }
        (provider / "superseding.json").write_text(json.dumps(selection))
    _run(work, env, "bake")
    assert (provider / "status-11").read_text() == "reconciled"
    assert (provider / "family").is_file() is not superseded
    result = dict(
        line.split("=", 1) for line in Path(env["GITHUB_ENV"]).read_text().splitlines()
    )
    assert result["BAKE_DEPLOYMENT"] == "13"
    assert result["BAKE_RESULT"] == ("reconciled" if superseded else "ready")


def test_bake_outcome_records_the_attempt_status(tmp_path: Path) -> None:
    """The workflow reports the outcome on the deployment opened by the bake."""
    work, provider, env = _release_fixture(tmp_path)
    outcome = {**env, "BAKE_DEPLOYMENT": "13", "BAKE_OUTCOME": "success"}
    _run(work, {**outcome, "BAKE_RESULT": "ready"}, "outcome")
    assert (provider / "status-13").read_text() == "ready"


def test_unchanged_release_does_not_arm_another_bake(tmp_path: Path) -> None:
    """A ready record with the same inputs makes the next release a no-op."""
    work, provider, env = _release_fixture(tmp_path)
    _run(work, env, "plan")
    outputs = Path(env["GITHUB_OUTPUT"])
    assert "sandbox_base=true\n" in outputs.read_text()
    selection = json.loads((provider / "selections.jsonl").read_text())
    (provider / "prior.json").write_text(json.dumps({"payload": selection, "id": 11}))
    (provider / "status-11").write_text("ready")
    outputs.unlink()
    _run(work, env, "plan")
    assert "sandbox_base=true\n" not in outputs.read_text()


def test_selection_waits_while_a_promotion_is_in_progress(tmp_path: Path) -> None:
    """A pending release can publish its selection after promotion releases the lock."""
    work, provider, env = _release_fixture(tmp_path)
    shutil.copy2(provider / "uv", provider / "flock")
    lock = Path(env["GE_RELEASE_STATE"]) / "sandbox-base-selection.lock"
    with lock.open("a") as promotion:
        fcntl.flock(promotion, fcntl.LOCK_EX)
        denied = subprocess.run(
            ["bash", SCRIPT, "plan"],
            cwd=work,
            env={**env, "CHECK_LOCK_BUSY": "true"},
            timeout=5,
            check=False,
        )
        assert denied.returncode == 75
        assert not (provider / "latest-selection.json").exists()

    _run(work, env, "plan")
    assert (provider / "latest-selection.json").is_file()


def test_preflight_skips_an_unprovisioned_subscription(tmp_path: Path) -> None:
    """Missing metadata keeps the private checkout and the bake unarmed."""
    work, provider, env = _release_fixture(tmp_path)
    (provider / "metadata.json").write_text('{"metadata": {"items":[]}}')
    result = _run(work, {**env, "BAKE_PLANNED": "true"}, "preflight")
    assert "no bake event subscription" in result
    assert not Path(env["GITHUB_OUTPUT"]).exists()


def test_missing_subscription_leaves_identical_release_unarmed(tmp_path: Path) -> None:
    """A pre-provisioning release records its wait on the selected recipe."""
    work, provider, env = _release_fixture(tmp_path)
    _run(work, env, "plan")
    output = Path(env["GITHUB_OUTPUT"])
    assert "sandbox_base=true\n" in output.read_text()
    (provider / "metadata.json").write_text('{"metadata": {"items":[]}}')
    _run(work, {**env, "BAKE_PLANNED": "true", "BAKE_SELECTION": "12"}, "preflight")
    output.unlink()
    _run(work, env, "plan")
    assert "sandbox_base=true\n" not in output.read_text()
    assert "waiting=true\n" in output.read_text()


def test_freshness_retries_a_transient_git_fetch(tmp_path: Path) -> None:
    """A transient Git error does not discard an otherwise eligible recipe."""
    work, provider, env = _release_fixture(tmp_path)
    real_git = shutil.which("git")
    assert real_git
    shutil.copy2(provider / "uv", provider / "git")
    (provider / "sleep").write_text("#!/bin/sh\nexit 0\n")
    (provider / "sleep").chmod(0o755)
    _run(work, {**env, "REAL_GIT": real_git}, "plan")
    assert (provider / "fetch-failed").is_file()
    assert "sandbox_base=true\n" in Path(env["GITHUB_OUTPUT"]).read_text()


def test_preflight_resumes_a_waiting_selection_after_provisioning(
    tmp_path: Path,
) -> None:
    """A provisioned subscription reopens the same admitted host selection."""
    work, provider, env = _release_fixture(tmp_path)
    status = provider / "status-12"
    status.write_text("waiting-for-subscription")
    _run(
        work,
        {**env, "BAKE_PLANNED": "true", "BAKE_SELECTION": "12", "BAKE_WAITING": "true"},
        "preflight",
    )
    assert "hosted_sha=" in Path(env["GITHUB_OUTPUT"]).read_text()
    assert status.read_text() == "selected"
