"""infra/main-vm/set-release.sh against a fake GCS bucket and a fake `gcloud`; the
bucket plays the VM's watcher by reporting each generation it is given."""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from http_server_support import start_http_server, stop_http_server

SCRIPT = Path(__file__).resolve().parents[3] / "infra" / "main-vm" / "set-release.sh"
REGISTRY = "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge"
BUCKET = "general-envs-poc-20260824-main-vm-release"
TOKEN = "ya29.fake-deployer-token"


def _release(commit: str, digest: str) -> str:
    return json.dumps(
        {
            "commit": commit,
            "control_plane": f"{REGISTRY}/control-plane@sha256:{digest * 64}",
            "web": f"{REGISTRY}/web@sha256:{digest * 64}",
            "alembic_head": "0a0bcd627c72",
        }
    )


# `auth print-access-token` and `get-guest-attributes`; promotes pending-release on
# first generation read (paired with 2 s timeout / 1 s sleep).
FAKE_GCLOUD = """#!/usr/bin/env bash
set -euo pipefail
echo "$*" >>"$FAKE_VM/calls"
case "$1 $2" in
  "auth print-access-token") echo "$FAKE_TOKEN" ;;
  "compute instances")
    for arg in "$@"; do
      [[ "$arg" == --query-path=ge/* ]] && key="${arg#--query-path=ge/}"
    done
    out=0
    cat "$FAKE_VM/attr-$key" 2>/dev/null || out=$?
    if [[ "$key" == "release-generation" && -f "$FAKE_VM/pending-release" ]]; then
      mv -f "$FAKE_VM/pending-release" "$FAKE_VM/attr-release"
      mv -f "$FAKE_VM/pending-release-generation" "$FAKE_VM/attr-release-generation"
    fi
    exit "$out" ;;
esac
"""


@dataclass
class Bucket:
    """release.json with GCS's generation rules, as probed on 2026-09-28."""

    vm: Path
    generation: int = 0
    body: str | None = None
    next_report: str | None = None
    writes: list[str] = field(default_factory=list)

    def report(self, text: str, generation: int) -> None:
        (self.vm / "attr-release").write_text(text)
        (self.vm / "attr-release-generation").write_text(str(generation))


def _handler(bucket: Bucket) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: object) -> None:
            pass

        def _send(self, status: int, body: object = None) -> None:
            self.send_response(status)
            self.end_headers()
            if body is not None:
                self.wfile.write(json.dumps(body).encode())

        def _authorized(self) -> bool:
            if self.headers.get("Authorization") == f"Bearer {TOKEN}":
                return True
            self._send(401)
            return False

        def do_GET(self) -> None:
            url = urlsplit(self.path)
            if not self._authorized():
                return
            if (
                url.path != f"/storage/v1/b/{BUCKET}/o/release.json"
                or bucket.body is None
            ):
                self._send(404)
            else:
                self._send(200, {"generation": str(bucket.generation)})

        def do_POST(self) -> None:
            url = urlsplit(self.path)
            query = {key: values[0] for key, values in parse_qs(url.query).items()}
            if not self._authorized():
                return
            if (
                url.path != f"/upload/storage/v1/b/{BUCKET}/o"
                or query.get("uploadType") != "media"
                or query.get("name") != "release.json"
            ):
                self._send(400)
                return
            if query.get("ifGenerationMatch") != str(bucket.generation):
                self._send(412)
                return
            bucket.body = self.rfile.read(int(self.headers["Content-Length"])).decode()
            bucket.writes.append(bucket.body)
            bucket.generation += 1
            if bucket.next_report is not None:
                # Like the watcher: its report arrives on the next poll after upload.
                (bucket.vm / "pending-release").write_text(bucket.next_report)
                (bucket.vm / "pending-release-generation").write_text(
                    str(bucket.generation)
                )
            self._send(200, {"generation": str(bucket.generation)})

    return Handler


@dataclass
class VM:
    bucket: Bucket
    env: dict[str, str]

    def set_state(self, released: str | None, report: str | None) -> None:
        if released is not None:
            self.bucket.body = released
            self.bucket.generation = 1758000000000001
        if report is not None:
            self.bucket.report(report, self.bucket.generation)


@pytest.fixture
def vm(tmp_path: Path) -> Iterator[VM]:
    """Fake bucket/gcloud VM fixture; BASH_ENV replaces the external sleep."""
    root = tmp_path / "vm"
    root.mkdir()
    bucket = Bucket(root)
    server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(bucket))
    stop, thread = start_http_server(server)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "gcloud").write_text(FAKE_GCLOUD)
    (bin_dir / "gcloud").chmod(0o755)
    sleep_env = tmp_path / "sleep-env.sh"
    sleep_env.write_text("sleep() { SECONDS=$((SECONDS + 1)); }\n")
    env = {
        **os.environ,
        "BASH_ENV": str(sleep_env),
        "HOME": str(tmp_path / "home"),
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "FAKE_VM": str(root),
        "FAKE_TOKEN": TOKEN,
        "GE_STORAGE_URL": f"http://127.0.0.1:{server.server_address[1]}",
        "GE_RELEASE_TIMEOUT_SECONDS": "30",
        "GE_RELEASE_POLL_SECONDS": "0.1",
    }
    yield VM(bucket, env)
    stop_http_server(server, stop, thread)


def _run(vm: VM, release: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(SCRIPT), "ge-dev-main", "us-east1-b", BUCKET, release],
        env=vm.env,
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_a_token_file_an_interrupted_run_left_is_removed_by_the_next(vm: VM) -> None:
    """A run killed before its exit trap leaves its token file. The next run clears a
    file whose owner is gone, however new, and leaves one whose owner is still running,
    however old."""
    work_root = Path(vm.env["HOME"]) / ".cache" / "ge-ops"
    work_root.mkdir(parents=True)
    finished = subprocess.Popen(["true"])
    finished.wait()
    live, recycled = f"auth.{os.getpid()}.live", f"auth.{os.getpid()}.recycled"
    names = (
        f"auth.{finished.pid}.stale",
        f"release.{finished.pid}.stale",
        live,
        recycled,
    )
    for name in names:
        (work_root / name).write_text("Authorization: Bearer old\n")
    two_hours_ago, two_days_ago = time.time() - 7200, time.time() - 172800
    os.utime(work_root / live, (two_hours_ago, two_hours_ago))
    # A pid can be reused by an unrelated process: no run lasts a day, so age decides.
    os.utime(work_root / recycled, (two_days_ago, two_days_ago))
    vm.set_state(_release("1111111", "b"), "1111111 healthy")
    vm.bucket.next_report = "2222222 healthy"

    done = _run(vm, _release("2222222", "a"))

    assert done.returncode == 0, done.stderr
    assert [path.name for path in work_root.iterdir()] == [live]


def test_a_new_release_is_written_and_its_healthy_report_succeeds(vm: VM) -> None:
    vm.set_state(_release("1111111", "b"), "1111111 healthy")
    vm.bucket.next_report = "2222222 healthy"

    done = _run(vm, _release("2222222", "a"))

    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "2222222 healthy"
    assert vm.bucket.writes == [_release("2222222", "a")]


def test_the_first_release_is_written_only_if_none_exists(vm: VM) -> None:
    vm.bucket.next_report = "2222222 healthy"

    done = _run(vm, _release("2222222", "a"))

    assert done.returncode == 0, done.stderr
    assert vm.bucket.generation == 1


def test_a_rebuilt_commit_does_not_pass_on_the_old_healthy_report(vm: VM) -> None:
    vm.set_state(_release("2222222", "b"), "2222222 healthy")
    vm.bucket.next_report = "2222222 failed:web"

    done = _run(vm, _release("2222222", "a"))

    assert done.returncode == 1
    assert done.stdout.strip() == "2222222 failed:web"


def test_the_same_value_again_is_a_new_generation_and_waits_for_its_report(
    vm: VM,
) -> None:
    """A rewrite is how a failed release is retried: the old report, for an older
    generation, must not decide it."""
    vm.set_state(_release("2222222", "a"), "2222222 failed:web")
    vm.bucket.next_report = "2222222 healthy"

    done = _run(vm, _release("2222222", "a"))

    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "2222222 healthy"
    assert vm.bucket.writes == [_release("2222222", "a")]


def test_none_succeeds_once_the_stack_reports_stopped(vm: VM) -> None:
    vm.set_state(_release("2222222", "a"), "2222222 healthy")
    vm.bucket.next_report = "none stopped"

    done = _run(vm, "none")

    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "none stopped"
    assert vm.bucket.writes == ["none"]


def test_no_report_within_the_timeout_fails(vm: VM) -> None:
    """Exit non-zero with a timeout message when no matching generation is reported."""
    vm.env["GE_RELEASE_TIMEOUT_SECONDS"] = "2"
    vm.set_state(_release("1111111", "b"), "1111111 healthy")

    done = _run(vm, _release("2222222", "a"))

    assert done.returncode == 1
    assert "did not report 2222222" in done.stderr


def test_default_timeout_is_900_seconds(vm: VM, tmp_path: Path) -> None:
    """Wait 900 s by default when GE_RELEASE_TIMEOUT_SECONDS is unset (STA-1345)."""
    sleep_env = tmp_path / "sleep-30.sh"
    sleep_env.write_text("sleep() { SECONDS=$((SECONDS + 30)); }\n")
    vm.env["BASH_ENV"] = str(sleep_env)
    vm.env.pop("GE_RELEASE_TIMEOUT_SECONDS", None)
    vm.set_state(_release("1111111", "b"), "1111111 healthy")

    done = _run(vm, _release("2222222", "a"))

    assert done.returncode == 1
    assert "did not report 2222222 within 900s" in done.stderr


def test_a_release_written_by_someone_else_meanwhile_is_not_overwritten(
    vm: VM,
) -> None:
    """A Mac release and the nightly one can race: the write carries the generation
    it read, so the later writer is refused instead of replacing the other."""
    vm.set_state(_release("1111111", "b"), "1111111 healthy")
    vm.env["GE_STORAGE_URL"] = _racing_server(vm.bucket)

    done = _run(vm, _release("2222222", "a"))

    assert done.returncode == 1
    assert "another release was written" in done.stderr
    assert vm.bucket.writes == []


def _racing_server(bucket: Bucket) -> str:
    """The bucket, with another writer landing right after each generation read."""

    class Racing(_handler(bucket)):  # type: ignore[misc]
        def do_GET(self) -> None:
            super().do_GET()
            bucket.generation += 1

    server = ThreadingHTTPServer(("127.0.0.1", 0), Racing)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{server.server_address[1]}"


def test_a_release_that_is_not_json_or_none_is_refused_before_writing(
    vm: VM,
) -> None:
    done = _run(vm, "latest")

    assert done.returncode != 0
    assert vm.bucket.writes == []
