"""scripts/sync_vm_startup.sh and Deploy's main and Zero startup-sync steps."""

from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
SYNC = ROOT / "scripts" / "sync_vm_startup.sh"
WORKFLOW = ROOT / ".github" / "workflows" / "deploy.yml"

HASH_A = "a" * 64
HASH_B = "b" * 64


def _run_sync(
    tmp_path: Path,
    *,
    target: str = "zero",
    main_metadata: list[dict[str, str]],
    zero_metadata: list[dict[str, str]],
    initial_applied: str | None = None,
    post_ssh_applied: str | None = None,
    read_error: str | None = None,
    ssh_exit: int = 0,
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    """Run sync_vm_startup.sh with a stub gcloud and return the result and calls."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    state = tmp_path / "state"
    state.mkdir()
    if initial_applied is not None:
        (state / "applied").write_text(initial_applied)
    if post_ssh_applied is not None:
        (state / "post_applied").write_text(post_ssh_applied)
    if read_error is not None:
        (state / "read_error").write_text(read_error)
    (state / "main.json").write_text(json.dumps({"metadata": {"items": main_metadata}}))
    (state / "zero.json").write_text(json.dumps({"metadata": {"items": zero_metadata}}))
    gcloud = bin_dir / "gcloud"
    gcloud.write_text(
        "#!/usr/bin/env bash\n"
        f'echo "$*" >> "{state}/calls"\n'
        'case "$1 $2 $3" in\n'
        '  "compute instances describe")\n'
        '    if [ "$4" = "ge-dev-main" ]; then\n'
        f'      cat "{state}/main.json"\n'
        "    else\n"
        f'      cat "{state}/zero.json"\n'
        "    fi ;;\n"
        '  "compute instances get-guest-attributes")\n'
        f'    if [ -f "{state}/read_error" ]; then\n'
        f'      cat "{state}/read_error" >&2; exit 1\n'
        f'    elif [ -f "{state}/applied" ]; then\n'
        f'      cat "{state}/applied"\n'
        "    else\n"
        "      echo \"ERROR: The resource 'ge/startup-hash' was not found\" >&2\n"
        "      exit 1\n"
        "    fi ;;\n"
        '  "compute ssh"*)\n'
        f"    if [ {ssh_exit} -ne 0 ]; then\n"
        f'      echo "ssh failed" >&2; exit {ssh_exit}\n'
        "    fi\n"
        f'    if [ -f "{state}/post_applied" ]; then\n'
        f'      cp "{state}/post_applied" "{state}/applied"\n'
        "    fi ;;\n"
        '  *) echo "unexpected gcloud call: $*" >&2; exit 99 ;;\n'
        "esac\n"
    )
    gcloud.chmod(gcloud.stat().st_mode | stat.S_IEXEC)
    done = subprocess.run(
        [
            "bash",
            str(SYNC),
            *(["--main"] if target == "main" else []),
            "ge-dev-main",
            "us-east1-b",
            "proj-1",
        ],
        env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        check=False,
    )
    calls = (
        (state / "calls").read_text().splitlines() if (state / "calls").exists() else []
    )
    return done, calls


def test_matching_startup_hash_skips_ssh(tmp_path: Path) -> None:
    """When ge/startup-hash matches ge-startup-hash, no IAP SSH runs."""
    done, calls = _run_sync(
        tmp_path,
        main_metadata=[
            {"key": "ge-zero-instance", "value": "ge-dev-zero"},
            {"key": "ge-zero-zone", "value": "us-east1-b"},
        ],
        zero_metadata=[{"key": "ge-startup-hash", "value": HASH_A}],
        initial_applied=HASH_A,
    )

    assert done.returncode == 0, done.stdout + done.stderr
    assert not any(call.startswith("compute ssh ") for call in calls)


def test_matching_main_startup_hash_skips_ssh(tmp_path: Path) -> None:
    """The main VM's matching boot hash needs no IAP startup rerun."""
    done, calls = _run_sync(
        tmp_path,
        target="main",
        main_metadata=[{"key": "ge-startup-hash", "value": HASH_A}],
        zero_metadata=[],
        initial_applied=HASH_A,
    )

    assert done.returncode == 0, done.stdout + done.stderr
    assert not any(call.startswith("compute ssh ") for call in calls)


@pytest.mark.parametrize("initial", [None, HASH_A], ids=["first-rollout", "changed"])
def test_mismatched_main_hash_reruns_main_startup_and_verifies(
    tmp_path: Path, initial: str | None
) -> None:
    """A missing or stale main guest hash reruns startup once and checks its report."""
    done, calls = _run_sync(
        tmp_path,
        target="main",
        main_metadata=[{"key": "ge-startup-hash", "value": HASH_B}],
        zero_metadata=[],
        initial_applied=initial,
        post_ssh_applied=HASH_B,
    )

    assert done.returncode == 0, done.stdout + done.stderr
    ssh_calls = [call for call in calls if call.startswith("compute ssh ")]
    assert len(ssh_calls) == 1
    assert "ge-dev-main" in ssh_calls[0]
    assert "--zone us-east1-b" in ssh_calls[0]
    assert "--project proj-1" in ssh_calls[0]
    assert "--tunnel-through-iap" in ssh_calls[0]
    assert "sudo google_metadata_script_runner startup" in ssh_calls[0]


def test_failed_main_startup_leaves_the_hash_mismatch_visible(
    tmp_path: Path,
) -> None:
    """A startup runner that does not stamp the requested hash fails the sync."""
    done, calls = _run_sync(
        tmp_path,
        target="main",
        main_metadata=[{"key": "ge-startup-hash", "value": HASH_B}],
        zero_metadata=[],
        initial_applied=HASH_A,
        post_ssh_applied=HASH_A,
    )

    assert done.returncode == 1
    assert any(call.startswith("compute ssh ") for call in calls)
    assert "::error title=Main startup not synced::" in done.stdout


def test_missing_or_invalid_main_startup_hash_fails_without_ssh(
    tmp_path: Path,
) -> None:
    """The main VM must expose a SHA-256 boot hash before startup can be skipped."""
    done, calls = _run_sync(
        tmp_path,
        target="main",
        main_metadata=[{"key": "ge-startup-hash", "value": "not-a-hash"}],
        zero_metadata=[],
    )

    assert done.returncode == 1
    assert not any(call.startswith("compute ssh ") for call in calls)
    assert "::error title=Main startup not synced::" in done.stdout


def test_main_guest_attribute_read_error_fails_without_ssh(tmp_path: Path) -> None:
    """A transient main guest-attribute error must not force an unverified restart."""
    done, calls = _run_sync(
        tmp_path,
        target="main",
        main_metadata=[{"key": "ge-startup-hash", "value": HASH_A}],
        zero_metadata=[],
        read_error="ERROR: (gcloud) HTTPError 503: Service Unavailable",
    )

    assert done.returncode == 1
    assert not any(call.startswith("compute ssh ") for call in calls)
    assert "::error title=Main startup not synced::" in done.stdout


@pytest.mark.parametrize("initial", [None, HASH_A], ids=["first-rollout", "changed"])
def test_mismatched_startup_hash_reruns_startup_over_iap_and_verifies(
    tmp_path: Path, initial: str | None
) -> None:
    """An absent or stale ge/startup-hash reruns startup over IAP SSH and verifies."""
    done, calls = _run_sync(
        tmp_path,
        main_metadata=[
            {"key": "ge-zero-instance", "value": "ge-dev-zero"},
            {"key": "ge-zero-zone", "value": "us-east1-b"},
        ],
        zero_metadata=[{"key": "ge-startup-hash", "value": HASH_B}],
        initial_applied=initial,
        post_ssh_applied=HASH_B,
    )

    assert done.returncode == 0, done.stdout + done.stderr
    ssh_calls = [call for call in calls if call.startswith("compute ssh ")]
    assert len(ssh_calls) == 1
    ssh = ssh_calls[0]
    assert "ge-dev-zero" in ssh
    assert "--zone us-east1-b" in ssh
    assert "--project proj-1" in ssh
    assert "--tunnel-through-iap" in ssh
    assert "--quiet" in ssh
    assert "--ssh-flag=-oBatchMode=yes" in ssh
    assert "sudo google_metadata_script_runner startup" in ssh


def test_startup_runner_exiting_zero_without_updating_hash_fails(
    tmp_path: Path,
) -> None:
    """metadata_script_runner exits 0 on failure; an unchanged hash fails the sync."""
    done, calls = _run_sync(
        tmp_path,
        main_metadata=[
            {"key": "ge-zero-instance", "value": "ge-dev-zero"},
            {"key": "ge-zero-zone", "value": "us-east1-b"},
        ],
        zero_metadata=[{"key": "ge-startup-hash", "value": HASH_B}],
        initial_applied=HASH_A,
        post_ssh_applied=HASH_A,
    )

    assert done.returncode == 1
    assert any(call.startswith("compute ssh ") for call in calls)
    assert "::error title=Zero startup not synced::" in done.stdout


def test_failed_ssh_fails_the_sync(tmp_path: Path) -> None:
    """An SSH failure exits non-zero with a workflow error annotation."""
    done, _ = _run_sync(
        tmp_path,
        main_metadata=[
            {"key": "ge-zero-instance", "value": "ge-dev-zero"},
            {"key": "ge-zero-zone", "value": "us-east1-b"},
        ],
        zero_metadata=[{"key": "ge-startup-hash", "value": HASH_B}],
        initial_applied=HASH_A,
        ssh_exit=255,
    )

    assert done.returncode == 1
    assert "::error title=Zero startup not synced::" in done.stdout


def test_failed_main_ssh_fails_the_sync(tmp_path: Path) -> None:
    """An IAP failure on the main VM is reported with main-specific context."""
    done, _ = _run_sync(
        tmp_path,
        target="main",
        main_metadata=[{"key": "ge-startup-hash", "value": HASH_B}],
        zero_metadata=[],
        initial_applied=HASH_A,
        ssh_exit=255,
    )

    assert done.returncode == 1
    assert "::error title=Main startup not synced::" in done.stdout


@pytest.mark.parametrize(
    "main_metadata",
    [
        [
            {"key": "ge-zero-instance", "value": ""},
            {"key": "ge-zero-zone", "value": ""},
        ],
        [{"key": "ge-zero-instance"}, {"key": "ge-zero-zone"}],
    ],
    ids=["empty-value", "missing-value"],
)
def test_zero_disabled_skips_sync(
    tmp_path: Path, main_metadata: list[dict[str, str]]
) -> None:
    """With ge-zero-instance empty, sync skips without describing Zero or SSHing."""
    done, calls = _run_sync(tmp_path, main_metadata=main_metadata, zero_metadata=[])

    assert done.returncode == 0, done.stdout + done.stderr
    assert len(calls) == 1
    assert "ge-dev-main" in calls[0]


def test_missing_or_invalid_startup_hash_metadata_fails(tmp_path: Path) -> None:
    """A Zero VM without a valid sha256 ge-startup-hash refuses to skip silently."""
    done, calls = _run_sync(
        tmp_path,
        main_metadata=[
            {"key": "ge-zero-instance", "value": "ge-dev-zero"},
            {"key": "ge-zero-zone", "value": "us-east1-b"},
        ],
        zero_metadata=[{"key": "ge-startup-hash", "value": "not-a-hash"}],
    )

    assert done.returncode == 1
    assert not any(call.startswith("compute ssh ") for call in calls)
    assert "::error title=Zero startup not synced::" in done.stdout


def test_transient_guest_attribute_read_error_fails_without_ssh(
    tmp_path: Path,
) -> None:
    """A non-404 guest-attribute read failure stops without forcing an SSH rerun."""
    done, calls = _run_sync(
        tmp_path,
        main_metadata=[
            {"key": "ge-zero-instance", "value": "ge-dev-zero"},
            {"key": "ge-zero-zone", "value": "us-east1-b"},
        ],
        zero_metadata=[{"key": "ge-startup-hash", "value": HASH_A}],
        read_error="ERROR: (gcloud) HTTPError 503: Service Unavailable",
    )

    assert done.returncode == 1
    assert not any(call.startswith("compute ssh ") for call in calls)
    assert "::error title=Zero startup not synced::" in done.stdout


def test_deploy_terraform_job_syncs_zero_startup_after_apply() -> None:
    """Deploy's terraform job runs sync_vm_startup.sh after applying Terraform roots."""
    tf = yaml.safe_load(WORKFLOW.read_text())["jobs"]["terraform"]
    names = [step.get("name", "") for step in tf["steps"]]
    apply_idx = names.index("Plan, apply and re-plan each root")
    sync_idx = names.index("Sync the Zero VM startup script when its metadata changed")
    record_idx = names.index("Record the outcome")

    assert apply_idx < sync_idx < record_idx
    sync_step = tf["steps"][sync_idx]
    assert sync_step["if"] == "env.SUPERSEDED != 'true'"
    assert "scripts/sync_vm_startup.sh" in sync_step["run"]
    assert tf["env"]["MAIN_VM_INSTANCE"] == "${{ vars.MAIN_VM_INSTANCE }}"
    assert tf["env"]["MAIN_VM_ZONE"] == "${{ vars.MAIN_VM_ZONE }}"


def test_main_startup_sync_runs_inside_apply_before_release() -> None:
    """The main sync is serialized with production releases, ahead of release writes."""
    jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]
    apply = jobs["apply"]
    assert apply["concurrency"]["group"] == "production-deploy"
    terraform = jobs["terraform"]
    assert terraform["concurrency"] == apply["concurrency"]
    names = [step.get("name", "") for step in apply["steps"]]
    open_idx = names.index("Open the Deployment")
    sync_idx = names.index("Sync the main VM startup script when its metadata changed")
    release_idx = names.index("Release to the main VM and wait for its report")
    auth_idx = next(
        i
        for i, step in enumerate(apply["steps"])
        if step.get("uses", "").startswith("google-github-actions/auth@")
    )

    assert open_idx < sync_idx < auth_idx < release_idx
    sync_step = apply["steps"][sync_idx]
    assert sync_step["if"] == "env.SUPERSEDED != 'true'"
    assert "scripts/sync_vm_startup.sh --main" in sync_step["run"]

    terraform_names = [step.get("name", "") for step in terraform["steps"]]
    assert (
        "Sync the Zero VM startup script when its metadata changed" in terraform_names
    )
    assert (
        "Sync the main VM startup script when its metadata changed"
        not in terraform_names
    )
