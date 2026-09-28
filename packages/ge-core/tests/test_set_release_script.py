"""infra/main-vm/set-release.sh against a fake `gcloud` that plays the VM's watcher."""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "infra" / "main-vm" / "set-release.sh"
REGISTRY = "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge"


def _release(commit: str, digest: str) -> str:
    return json.dumps(
        {
            "commit": commit,
            "control_plane": f"{REGISTRY}/control-plane@sha256:{digest * 64}",
            "web": f"{REGISTRY}/web@sha256:{digest * 64}",
            "alembic_head": "0a0bcd627c72",
        }
    )


# `describe --format=json`, `get-guest-attributes` and `add-metadata` as the script
# calls them. Setting metadata makes the fake watcher report `$VM/next-report`.
FAKE_GCLOUD = """#!/usr/bin/env bash
set -euo pipefail
vm="$FAKE_VM"
echo "$*" >>"$vm/calls"
case "$3" in
  describe)
    if [[ -f "$vm/metadata" ]]; then
      jq -n --rawfile v "$vm/metadata" \\
        '{metadata: {items: [{key: "ge-release", value: $v}]}}'
    else
      echo '{"metadata": {"items": []}}'
    fi ;;
  get-guest-attributes)
    for arg in "$@"; do
      [[ "$arg" == --query-path=ge/* ]] && key="${arg#--query-path=ge/}"
    done
    cat "$vm/attr-$key" 2>/dev/null || exit 1 ;;
  add-metadata)
    file="${*: -1}"; cp "${file#ge-release=}" "$vm/metadata"
    # Like the watcher: a moment later, the report, then the sum it answers.
    if [[ -f "$vm/next-report" ]]; then
      (sleep 0.5; cp "$vm/next-report" "$vm/attr-release"
       cksum <"$vm/metadata" | cut -d' ' -f1 >"$vm/attr-release-sum") >/dev/null 2>&1 &
    fi ;;
esac
"""


@dataclass
class VM:
    root: Path
    env: dict[str, str]

    def set_state(self, metadata: str | None, report: str | None) -> None:
        if metadata is not None:
            (self.root / "metadata").write_text(metadata)
        if report is not None:
            (self.root / "attr-release").write_text(report)
            sum_of = metadata if metadata is not None else ""
            (self.root / "attr-release-sum").write_text(_cksum(sum_of))

    def watcher_will_report(self, report: str) -> None:
        (self.root / "next-report").write_text(report)

    def added_metadata(self) -> bool:
        calls = (self.root / "calls").read_text().splitlines()
        return any(" add-metadata " in f" {call} " for call in calls)


def _cksum(value: str) -> str:
    done = subprocess.run(
        ["cksum"], input=value, capture_output=True, text=True, check=True
    )
    return done.stdout.split()[0]


@pytest.fixture
def vm(tmp_path: Path) -> VM:
    root = tmp_path / "vm"
    root.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "gcloud").write_text(FAKE_GCLOUD)
    (bin_dir / "gcloud").chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "FAKE_VM": str(root),
        "GE_RELEASE_TIMEOUT_SECONDS": "2",
        "GE_RELEASE_POLL_SECONDS": "0.1",
    }
    return VM(root, env)


def _run(vm: VM, release: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(SCRIPT), "ge-dev-main", "us-east1-b", release],
        env=vm.env,
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_a_new_release_is_set_and_its_healthy_report_succeeds(vm: VM) -> None:
    vm.set_state(_release("1111111", "b"), "1111111 healthy")
    vm.watcher_will_report("2222222 healthy")

    done = _run(vm, _release("2222222", "a"))

    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "2222222 healthy"
    assert (vm.root / "metadata").read_text() == _release("2222222", "a")


def test_a_rebuilt_commit_does_not_pass_on_the_old_healthy_report(vm: VM) -> None:
    vm.set_state(_release("2222222", "b"), "2222222 healthy")
    vm.watcher_will_report("2222222 failed:web")

    done = _run(vm, _release("2222222", "a"))

    assert done.returncode == 1
    assert done.stdout.strip() == "2222222 failed:web"


def test_the_same_healthy_value_again_reports_it_without_setting(vm: VM) -> None:
    vm.set_state(_release("2222222", "a"), "2222222 healthy")

    done = _run(vm, _release("2222222", "a"))

    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "2222222 healthy"
    assert not vm.added_metadata()


def test_the_same_failed_value_again_is_retried(vm: VM) -> None:
    """Review #5: an identical value is no metadata change, so the watcher would
    never run it again; the retry key makes it one and the fresh report decides."""
    vm.set_state(_release("2222222", "a"), "2222222 failed:web")
    vm.watcher_will_report("2222222 healthy")

    done = _run(vm, _release("2222222", "a"))

    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "2222222 healthy"
    retried = json.loads((vm.root / "metadata").read_text())
    assert retried.pop("retry")
    assert retried == json.loads(_release("2222222", "a"))


def test_none_succeeds_once_the_stack_reports_stopped(vm: VM) -> None:
    vm.set_state(_release("2222222", "a"), "2222222 healthy")
    vm.watcher_will_report("none stopped")

    done = _run(vm, "none")

    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "none stopped"


def test_no_report_within_the_timeout_fails(vm: VM) -> None:
    vm.set_state(_release("1111111", "b"), "1111111 healthy")

    done = _run(vm, _release("2222222", "a"))

    assert done.returncode == 1
    assert "did not report 2222222" in done.stderr


def test_a_failed_stop_is_retried_as_none_with_a_time(vm: VM) -> None:
    """Review #4: `none` is not JSON, so its retry is `none:<time>`."""
    vm.set_state("none", "none failed:down")
    vm.watcher_will_report("none stopped")

    done = _run(vm, "none")

    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "none stopped"
    assert (vm.root / "metadata").read_text().startswith("none:")
