"""infra/main-vm/set-release.sh against a fake GCS bucket, `gcloud` and report waiter;
the bucket plays the VM's agent by reporting each generation it is given."""

from __future__ import annotations

import json
import os
import shutil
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
REPORTS = "projects/general-envs-poc-20260824/subscriptions/ge-dev-main-release-reports"


def _release(commit: str, digest: str) -> str:
    return json.dumps(
        {
            "commit": commit,
            "control_plane": f"{REGISTRY}/control-plane@sha256:{digest * 64}",
            "web": f"{REGISTRY}/web@sha256:{digest * 64}",
            "alembic_head": "0a0bcd627c72",
        }
    )


# The token, the VM's metadata ($FAKE_VM/reports names its report subscription) and SSH,
# failing while $FAKE_VM/ssh-fails exists; token and SSH calls log their overrides.
# A stop answers flock's lock-wait expiry (75) while $FAKE_VM/lock-held exists.
FAKE_GCLOUD = """#!/usr/bin/env bash
set -euo pipefail
echo "$*" >>"$FAKE_VM/calls"
overrides="${CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE-unset}"
overrides+=" ${GOOGLE_APPLICATION_CREDENTIALS-unset}"
case "$*" in
  "auth print-access-token"*)
    echo "token $overrides" >>"$FAKE_VM/credentials"
    echo "$FAKE_TOKEN" ;;
  "compute ssh "*)
    echo "ssh $overrides" >>"$FAKE_VM/credentials"
    [[ ! -f "$FAKE_VM/ssh-fails" ]] || exit 1
    [[ "$*" != *"systemctl stop"* || ! -f "$FAKE_VM/lock-held" ]] || exit 75
    # One restart fails while $FAKE_VM/restart-fails-once exists.
    if [[ "$*" == *restart* && -f "$FAKE_VM/restart-fails-once" ]]; then
      rm "$FAKE_VM/restart-fails-once"
      exit 1
    fi ;;
  "compute instances describe "*)
    items='[{"key": "ge-release-bucket", "value": "b"}]'
    if [[ -f "$FAKE_VM/reports" ]]; then
      items="$(jq -c --arg v "$(cat "$FAKE_VM/reports")" \\
        '. + [{key: "ge-release-reports", value: $v}]' <<<"$items")"
    fi
    jq -n --argjson items "$items" '{name: "ge-dev-main", metadata: {items: $items}}' ;;
esac
"""

# release_report_wait.py's contract: the report for `--generation`, or exit 1 by the
# deadline. Reports live in $FAKE_VM/report-<generation>; each call is recorded.
FAKE_WAIT = """#!/usr/bin/env bash
set -euo pipefail
echo wait >>"$FAKE_VM/calls"
printf '%s\\n' "$*" >>"$FAKE_VM/waits"
printf '%s' "$GE_RELEASE_WAIT_TOKEN" >"$FAKE_VM/wait-token"
generation="${*: -1}"
cat "$FAKE_VM/report-$generation" 2>/dev/null || {
  echo "no report within $3s" >&2
  exit 1
}
"""

# `uv run --project <root> python <root>/scripts/release_report_wait.py <args>`:
# records the root and the script, then runs the fake waiter on <args>.
FAKE_UV = """#!/usr/bin/env bash
printf '%s\\n' "$3" "$5" >"$FAKE_VM/uv-args"
exec "$(dirname "$0")/wait-report" "${@:6}"
"""


# Every storage request carries a deadline; one without fails the run.
DEADLINE_CURL = """#!/usr/bin/env bash
[[ " $* " == *" --max-time "* ]] || { echo "curl without --max-time: $*" >&2; exit 2; }
exec "$REAL_CURL" "$@"
"""

# A call naming $FAKE_STALL never answers, so only its deadline ends it (curl's 28).
STALLING_CURL = """#!/usr/bin/env bash
if [[ "$*" == *"$FAKE_STALL"* ]]; then
  [[ " $* " != *" --max-time "* ]] || exit 28
  exec sleep 30
fi
exec "$REAL_CURL" "$@"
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
        (self.vm / f"report-{generation}").write_text(text)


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
            with (bucket.vm / "calls").open("a") as calls:
                calls.write("upload\n")
            bucket.generation += 1
            if bucket.next_report is not None:
                # Like the agent: the write wakes it, and it reports this generation.
                bucket.report(bucket.next_report, bucket.generation)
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
    """Fake bucket, gcloud and report waiter for one VM."""
    root = tmp_path / "vm"
    root.mkdir()
    bucket = Bucket(root)
    server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(bucket))
    stop, thread = start_http_server(server)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "gcloud").write_text(FAKE_GCLOUD)
    (bin_dir / "gcloud").chmod(0o755)
    (bin_dir / "wait-report").write_text(FAKE_WAIT)
    (bin_dir / "wait-report").chmod(0o755)
    (bin_dir / "curl").write_text(DEADLINE_CURL)
    (bin_dir / "curl").chmod(0o755)
    (root / "reports").write_text(REPORTS)
    env = {
        **os.environ,
        "HOME": str(tmp_path / "home"),
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "FAKE_VM": str(root),
        "FAKE_TOKEN": TOKEN,
        "GE_STORAGE_URL": f"http://127.0.0.1:{server.server_address[1]}",
        "GE_RELEASE_TIMEOUT_SECONDS": "30",
        "GE_RELEASE_WAIT": str(bin_dir / "wait-report"),
        "REAL_CURL": str(shutil.which("curl")),
        # Deploy's run, which waits on the VM's report; a hand release unsets it.
        "GE_RELEASE_READER": "deployer",
    }
    yield VM(bucket, env)
    stop_http_server(server, stop, thread)


def _run(vm: VM, release: str, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(SCRIPT), "ge-dev-main", "us-east1-b", BUCKET, release],
        env=vm.env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


# Each wait on the pass lock takes up to the script's report deadline (30 s here).
STOP = "sudo flock -w 30 -E 75 /run/ge-release.lock systemctl stop ge-release"
RESTART = "sudo flock -w 30 -E 75 /run/ge-release.lock systemctl restart ge-release"
SSH = (
    "compute ssh ge-dev-main --zone us-east1-b --tunnel-through-iap --quiet"
    " --ssh-flag=-oBatchMode=yes"
    " --ssh-flag=-oConnectTimeout=30"
    " --ssh-flag=-oServerAliveInterval=15"
    " --ssh-flag=-oServerAliveCountMax=4"
    " --command "
)


def _sequence(vm: VM) -> list[str]:
    """The SSH commands, the landed write and the wait, in the order they ran."""
    calls = (Path(vm.env["FAKE_VM"]) / "calls").read_text().splitlines()
    return [
        call.removeprefix(SSH) if call.startswith(SSH) else call
        for call in calls
        if call.startswith(SSH) or call in ("upload", "wait")
    ]


def test_the_agent_is_stopped_before_the_write_and_restarted_before_the_wait(
    vm: VM,
) -> None:
    """A container holding the VM's account can take the bucket's wake, so the agent
    is stopped before the write and restarted after it to read release.json itself."""
    vm.set_state(_release("1111111", "b"), "1111111 healthy")
    vm.bucket.next_report = "2222222 healthy"

    done = _run(vm, _release("2222222", "a"))

    assert done.returncode == 0, done.stderr
    assert _sequence(vm) == [STOP, "upload", RESTART, "wait"]


def test_a_refused_write_still_restarts_the_agent(vm: VM) -> None:
    """The agent stopped for the write must run again whatever the write answered."""
    vm.set_state(_release("1111111", "b"), "1111111 healthy")
    vm.env["GE_STORAGE_URL"] = _racing_server(vm.bucket)

    done = _run(vm, _release("2222222", "a"))

    assert done.returncode == 1
    assert "another release was written" in done.stderr
    assert _sequence(vm) == [STOP, RESTART]


def test_a_failed_restart_is_tried_again_on_exit(vm: VM) -> None:
    """A stopped agent takes no wake, so a restart that failed stays owed and the exit
    runs it again."""
    (Path(vm.env["FAKE_VM"]) / "restart-fails-once").touch()
    vm.set_state(_release("1111111", "b"), "1111111 healthy")
    vm.bucket.next_report = "2222222 healthy"

    done = _run(vm, _release("2222222", "a"))

    assert done.returncode == 0, done.stderr
    assert _sequence(vm) == [STOP, "upload", RESTART, "wait", RESTART]


def test_deploy_waits_on_the_subscription_the_vm_metadata_names(vm: VM) -> None:
    """Deploy (GE_RELEASE_READER=deployer) is the one reader of the VM's reports."""
    vm.set_state(_release("1111111", "b"), "1111111 healthy")
    vm.bucket.next_report = "2222222 healthy"

    done = _run(vm, _release("2222222", "a"))

    assert done.returncode == 0, done.stderr
    waits = (Path(vm.env["FAKE_VM"]) / "waits").read_text().splitlines()
    assert waits == [f"{REPORTS} --timeout 30 --generation {vm.bucket.generation}"]


def test_a_hand_release_writes_and_restarts_the_agent_and_waits_on_no_report(
    vm: VM,
) -> None:
    """Waiters sharing a subscription ack the reports each skips, and only Deploy may
    read the VM's, so a hand release reads no metadata and waits on nothing."""
    del vm.env["GE_RELEASE_READER"]
    (Path(vm.env["FAKE_VM"]) / "reports").unlink()
    vm.set_state(_release("1111111", "b"), "1111111 healthy")

    done = _run(vm, _release("2222222", "a"))

    assert done.returncode == 0, done.stderr
    assert _sequence(vm) == [STOP, "upload", RESTART]
    assert done.stdout.strip() == (
        f"set-release: wrote 2222222 as generation {vm.bucket.generation};"
        " a hand release waits on no report"
    )


def test_a_storage_request_that_stalls_ends_at_its_deadline_and_restarts_the_agent(
    vm: VM,
) -> None:
    """The agent is stopped across the write, so a stalled write must end and reach
    the exit that starts the agent again."""
    bin_dir = Path(vm.env["PATH"].split(":", 1)[0])
    (bin_dir / "curl").write_text(STALLING_CURL)
    vm.env["FAKE_STALL"] = "/upload/"
    vm.set_state(_release("1111111", "b"), "1111111 healthy")

    done = _run(vm, _release("2222222", "a"), timeout=10)

    assert done.returncode != 0
    assert _sequence(vm) == [STOP, RESTART]


def test_a_stop_that_waits_out_the_pass_lock_writes_and_waits_without_a_restart(
    vm: VM,
) -> None:
    """A pass holding the lock past the deadline leaves the agent running, so the write
    still wakes it and no restart waits on that lock again."""
    (Path(vm.env["FAKE_VM"]) / "lock-held").touch()
    vm.set_state(_release("1111111", "b"), "1111111 healthy")
    vm.bucket.next_report = "2222222 healthy"

    done = _run(vm, _release("2222222", "a"))

    assert done.returncode == 0, done.stderr
    assert _sequence(vm) == [STOP, "upload", "wait"]
    assert "a pass on ge-dev-main held /run/ge-release.lock for 30s" in done.stderr


def test_the_default_waiter_keeps_a_checkout_path_with_a_space_whole(
    vm: VM, tmp_path: Path
) -> None:
    """Without GE_RELEASE_WAIT the script runs release_report_wait.py from its own
    checkout, whose path reaches uv as one argument however many spaces it holds."""
    checkout = tmp_path / "a b"
    copy = checkout / "infra" / "main-vm" / "set-release.sh"
    copy.parent.mkdir(parents=True)
    copy.write_text(SCRIPT.read_text())
    bin_dir = Path(vm.env.pop("GE_RELEASE_WAIT")).parent
    (bin_dir / "uv").write_text(FAKE_UV)
    (bin_dir / "uv").chmod(0o755)
    vm.set_state(_release("1111111", "b"), "1111111 healthy")
    vm.bucket.next_report = "2222222 healthy"

    done = subprocess.run(
        [
            "bash",
            str(copy),
            "ge-dev-main",
            "us-east1-b",
            BUCKET,
            _release("2222222", "a"),
        ],
        env=vm.env,
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert done.returncode == 0, done.stderr
    assert (Path(vm.env["FAKE_VM"]) / "uv-args").read_text().splitlines() == [
        str(checkout),
        str(checkout / "scripts" / "release_report_wait.py"),
    ]


def test_a_failed_ssh_warns_and_the_release_still_goes_through_the_wake(vm: VM) -> None:
    """Code 14 adds no refusal to a deploy: an unreachable VM falls back to the wake."""
    (Path(vm.env["FAKE_VM"]) / "ssh-fails").touch()
    vm.set_state(_release("1111111", "b"), "1111111 healthy")
    vm.bucket.next_report = "2222222 healthy"

    done = _run(vm, _release("2222222", "a"))

    assert done.returncode == 0, done.stderr
    assert _sequence(vm) == [STOP, "upload", RESTART, "wait", RESTART]
    assert "could not stop ge-release on ge-dev-main" in done.stderr
    assert "could not restart ge-release on ge-dev-main" in done.stderr


def test_ssh_runs_as_the_callers_own_login_and_the_write_as_the_deployer(
    vm: VM,
) -> None:
    """In Deploy the deployer, which has no SSH, is set through these two variables
    (deploy.yml); the SSH calls drop them and the token for the write keeps them."""
    vm.env["CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE"] = "/runner/deployer.json"
    vm.env["GOOGLE_APPLICATION_CREDENTIALS"] = "/runner/deployer.json"
    vm.set_state(_release("1111111", "b"), "1111111 healthy")
    vm.bucket.next_report = "2222222 healthy"

    done = _run(vm, _release("2222222", "a"))

    assert done.returncode == 0, done.stderr
    used = (Path(vm.env["FAKE_VM"]) / "credentials").read_text().splitlines()
    assert sorted(used) == [
        "ssh unset unset",
        "ssh unset unset",
        "token /runner/deployer.json /runner/deployer.json",
    ]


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
    waits = (Path(vm.env["FAKE_VM"]) / "waits").read_text().splitlines()
    assert waits == [f"{REPORTS} --timeout 30 --generation {vm.bucket.generation}"]
    # The token reaches the waiter in its environment, never its argv.
    assert (Path(vm.env["FAKE_VM"]) / "wait-token").read_text() == TOKEN


def test_the_default_wait_outlasts_an_apply_and_its_stop_graces(vm: VM) -> None:
    """600 s ran out on Deploys 49952728899 and 50040086441 (2026-12-17)."""
    del vm.env["GE_RELEASE_TIMEOUT_SECONDS"]
    vm.set_state(_release("1111111", "b"), "1111111 healthy")
    vm.bucket.next_report = "2222222 healthy"

    done = _run(vm, _release("2222222", "a"))

    assert done.returncode == 0, done.stderr
    waits = (Path(vm.env["FAKE_VM"]) / "waits").read_text().splitlines()
    assert waits == [f"{REPORTS} --timeout 900 --generation {vm.bucket.generation}"]


def test_a_vm_whose_metadata_names_no_report_subscription_writes_nothing(
    vm: VM,
) -> None:
    """Before Terraform sets the subscription there is nowhere to hear the VM, so the
    release is not written."""
    (Path(vm.env["FAKE_VM"]) / "reports").unlink()
    vm.bucket.next_report = "2222222 healthy"

    done = _run(vm, _release("2222222", "a"))

    assert done.returncode == 1
    assert "names no ge-release-reports; apply Terraform" in done.stderr
    assert vm.bucket.writes == []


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
    assert (
        "no report within 2s\nset-release: ge-dev-main did not report 2222222\n"
        in done.stderr
    )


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


def test_every_ssh_call_has_a_connect_deadline_and_a_keepalive(vm: VM) -> None:
    """A stalled IAP session must end, or a stop or restart holds the run with the
    agent stopped; a live lock wait still runs its whole length (Code 11)."""
    vm.set_state(_release("1111111", "b"), "1111111 healthy")
    vm.bucket.next_report = "2222222 healthy"
    done = _run(vm, _release("2222222", "a"))

    assert done.returncode == 0, done.stderr
    calls = (Path(vm.env["FAKE_VM"]) / "calls").read_text().splitlines()
    ssh = [call for call in calls if call.startswith("compute ssh ")]
    assert len(ssh) == 2
    assert all(call.startswith(SSH) for call in ssh), ssh


@pytest.mark.parametrize("value", ["30; id", "0", "1e3", "30 -E 0"])
def test_a_timeout_that_is_not_whole_seconds_is_refused_before_any_call(
    vm: VM, value: str
) -> None:
    """Review (PR 4210): the VM's shell parses TIMEOUT inside the SSH command, so
    anything but a whole number of seconds stops the script before it calls gcloud."""
    vm.env["GE_RELEASE_TIMEOUT_SECONDS"] = value

    done = _run(vm, _release("2222222", "a"))

    assert done.returncode == 2
    want = "GE_RELEASE_TIMEOUT_SECONDS must be a positive whole number of seconds"
    assert want in done.stderr
    assert not (Path(vm.env["FAKE_VM"]) / "calls").exists()
