"""infra/zero/set-zero-release.sh against a fake `gcloud` and report waiter: the order
of its SSH calls, its write and its wait, and the login each one runs as."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from http_server_support import start_http_server, stop_http_server

SCRIPT = Path(__file__).resolve().parents[3] / "infra" / "zero" / "set-zero-release.sh"
BUCKET = "general-envs-poc-20260824-main-vm-release"
IMAGE = "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/zero@sha256:" + "a" * 64
COMMIT = "2" * 40
TOKEN = "ya29.fake-deployer-token"
REPORTS = "projects/general-envs-poc-20260824/subscriptions/ge-dev-zero-release-reports"
# Each wait on the swap lock takes up to the report deadline (600 s by default).
LOCK = "sudo flock -w 600 -E 75 /run/ge-zero-swap.lock"
STOP = f"{LOCK} systemctl stop ge-zero-release"
RESTART = f"{LOCK} systemctl restart --no-block ge-zero-release"
SSH = (
    "compute ssh ge-dev-zero --zone us-east1-b --tunnel-through-iap --quiet"
    " --ssh-flag=-oBatchMode=yes"
    " --ssh-flag=-oConnectTimeout=30"
    " --ssh-flag=-oServerAliveInterval=15"
    " --ssh-flag=-oServerAliveCountMax=4"
    " --command "
)

# Each call logs its credential overrides. `compute ssh` fails while $FAKE_VM/ssh-fails
# exists; a stop answers flock's lock-wait expiry (75) while $FAKE_VM/lock-held does.
FAKE_GCLOUD = """#!/usr/bin/env bash
set -euo pipefail
echo "$*" >>"$FAKE_VM/calls"
overrides="${CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE-unset}"
overrides+=" ${GOOGLE_APPLICATION_CREDENTIALS-unset}"
case "$*" in
  "auth print-access-token"*)
    echo "token $overrides" >>"$FAKE_VM/credentials"
    echo "$FAKE_TOKEN" ;;
  "compute instances describe "*)
    jq -n --arg v "$FAKE_REPORTS" \
      '{metadata: {items: [{key: "ge-release-reports", value: $v}]}}' ;;
  "compute ssh "*)
    echo "ssh $overrides" >>"$FAKE_VM/credentials"
    [[ ! -f "$FAKE_VM/ssh-fails" ]] || exit 1
    [[ "$*" != *"systemctl stop"* || ! -f "$FAKE_VM/lock-held" ]] || exit 75
    # One restart fails while $FAKE_VM/restart-fails-once exists.
    if [[ "$*" == *restart* && -f "$FAKE_VM/restart-fails-once" ]]; then
      rm "$FAKE_VM/restart-fails-once"
      exit 1
    fi ;;
esac
"""

# release_report_wait.py's `--text` contract: print the report once it arrives, or fail
# at once with the stream's error while $FAKE_VM/stream-ends exists. Its arguments go to
# $FAKE_VM/waits, one a line, and its token to $FAKE_VM/wait-token.
FAKE_WAIT = """#!/usr/bin/env bash
set -euo pipefail
echo wait >>"$FAKE_VM/calls"
printf '%s\\n' "$@" >"$FAKE_VM/waits"
printf '%s' "$GE_RELEASE_WAIT_TOKEN" >"$FAKE_VM/wait-token"
if [[ -f "$FAKE_VM/stream-ends" ]]; then
  echo "the report stream ended: HTTP 403" >&2
  exit 1
fi
echo "${*: -1}"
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


def _handler(vm_dir: Path) -> type[BaseHTTPRequestHandler]:
    """GCS's media upload for gs://BUCKET/zero.json alone; answers 503 while
    $FAKE_VM/cp-fails exists."""

    class Handler(BaseHTTPRequestHandler):
        """One fake bucket's upload endpoint."""

        def log_message(self, *args: object) -> None:
            """Keep the test output quiet."""

        def _send(self, status: int) -> None:
            """Answer *status* with an empty JSON body."""
            self.send_response(status)
            self.end_headers()
            self.wfile.write(b"{}")

        def do_POST(self) -> None:
            """Keep the body as zero.json when the path, name and token are right."""
            url = urlsplit(self.path)
            query = {key: values[0] for key, values in parse_qs(url.query).items()}
            body = self.rfile.read(int(self.headers["Content-Length"])).decode()
            if self.headers.get("Authorization") != f"Bearer {TOKEN}":
                self._send(401)
            elif (
                url.path != f"/upload/storage/v1/b/{BUCKET}/o"
                or query != {"uploadType": "media", "name": "zero.json"}
                or self.headers.get("Content-Type") != "application/json"
            ):
                self._send(400)
            elif (vm_dir / "cp-fails").exists():
                self._send(503)
            else:
                (vm_dir / "zero.json").write_text(body)
                with (vm_dir / "calls").open("a") as calls:
                    calls.write("upload\n")
                self._send(200)

    return Handler


@dataclass
class VM:
    """The fake Zero VM's state folder and the environment the script runs with."""

    root: Path
    env: dict[str, str]

    def sequence(self) -> list[str]:
        """The SSH commands, the landed write and the wait, in the order they ran."""
        calls = (self.root / "calls").read_text().splitlines()
        return [
            call.removeprefix(SSH) if call.startswith(SSH) else call
            for call in calls
            if call.startswith(SSH) or call in ("upload", "wait")
        ]


# `uv run --project <root> python <root>/scripts/release_report_wait.py <args>`:
# records the root and the script, then runs the fake waiter on <args>.
FAKE_UV = """#!/usr/bin/env bash
printf '%s\\n' "$3" "$5" >"$FAKE_VM/uv-args"
exec "$(dirname "$0")/wait-report" "${@:6}"
"""


@pytest.fixture
def vm(tmp_path: Path) -> Iterator[VM]:
    """Fake bucket, gcloud and report waiter for the Zero VM."""
    root = tmp_path / "vm"
    root.mkdir()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(root))
    stop, thread = start_http_server(server)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (
        ("gcloud", FAKE_GCLOUD),
        ("wait-report", FAKE_WAIT),
        ("curl", DEADLINE_CURL),
    ):
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "FAKE_VM": str(root),
        "FAKE_REPORTS": REPORTS,
        "FAKE_TOKEN": TOKEN,
        "GE_STORAGE_URL": f"http://127.0.0.1:{server.server_address[1]}",
        "REAL_CURL": str(shutil.which("curl")),
        "GE_RELEASE_WAIT": str(bin_dir / "wait-report"),
        # Deploy's run, which waits on the VM's report; a hand release unsets it.
        "GE_RELEASE_READER": "deployer",
    }
    for name in (
        "CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE",
        "GOOGLE_APPLICATION_CREDENTIALS",
    ):
        env.pop(name, None)
    yield VM(root, env)
    stop_http_server(server, stop, thread)


def _run(vm: VM) -> subprocess.CompletedProcess[str]:
    """Release IMAGE at COMMIT to ge-dev-zero."""
    return subprocess.run(
        ["bash", str(SCRIPT), "ge-dev-zero", "us-east1-b", BUCKET, IMAGE, COMMIT],
        env=vm.env,
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_the_agent_is_stopped_before_the_write_and_restarted_before_the_wait(
    vm: VM,
) -> None:
    """A container holding the VM's account can take the bucket's wake, so the agent
    stops after any swap under way and restarts after the write to read zero.json."""
    done = _run(vm)

    assert done.returncode == 0, done.stderr
    assert vm.sequence() == [STOP, "upload", RESTART, "wait"]
    written = json.loads((vm.root / "zero.json").read_text())
    assert written == {"image": IMAGE, "commit": COMMIT, "attempt": written["attempt"]}
    assert written["attempt"]


def test_deploy_waits_for_this_attempts_running_report_until_the_deadline(
    vm: VM,
) -> None:
    """A report of another image or an earlier attempt must not end Deploy's wait."""
    done = _run(vm)

    assert done.returncode == 0, done.stderr
    attempt = json.loads((vm.root / "zero.json").read_text())["attempt"]
    assert (vm.root / "waits").read_text().splitlines() == [
        REPORTS,
        "--timeout",
        "600",
        "--text",
        f"running {IMAGE} attempt {attempt}",
    ]
    assert (vm.root / "wait-token").read_text() == TOKEN


def test_a_report_stream_that_ends_fails_with_its_error_and_claims_no_deadline(
    vm: VM,
) -> None:
    """A refused grant ends the wait at once, so the run must not say it waited out
    its deadline."""
    (vm.root / "stream-ends").write_text("")

    done = _run(vm)

    assert done.returncode == 1
    attempt = json.loads((vm.root / "zero.json").read_text())["attempt"]
    want = f"running {IMAGE} attempt {attempt}"
    assert done.stderr.endswith(
        "the report stream ended: HTTP 403\n"
        f"set-zero-release: ge-dev-zero did not report {want}\n"
    ), done.stderr


def test_a_storage_write_that_stalls_ends_at_its_deadline_and_restarts_the_agent(
    vm: VM,
) -> None:
    """The agent is stopped across the write, so a stalled write must end and reach
    the exit that starts the agent again."""
    bin_dir = Path(vm.env["PATH"].split(":", 1)[0])
    (bin_dir / "curl").write_text(STALLING_CURL)
    vm.env["FAKE_STALL"] = "/upload/"

    done = subprocess.run(
        ["bash", str(SCRIPT), "ge-dev-zero", "us-east1-b", BUCKET, IMAGE, COMMIT],
        env=vm.env,
        capture_output=True,
        text=True,
        timeout=10,
    )

    assert done.returncode != 0
    assert vm.sequence() == [STOP, RESTART]


def test_a_failed_write_still_restarts_the_agent(vm: VM) -> None:
    """The agent stopped for the write must run again whatever the write did."""
    (vm.root / "cp-fails").touch()

    done = _run(vm)

    assert done.returncode != 0
    assert vm.sequence() == [STOP, RESTART]


def test_the_restart_is_queued_so_the_swap_lock_never_waits_on_zero_starting(
    vm: VM,
) -> None:
    """ge-zero-release starts After=ge-zero.service, whose start takes the swap lock, so
    a restart waited on under that lock waits on a start that waits for the lock."""
    done = _run(vm)

    assert done.returncode == 0, done.stderr
    assert vm.sequence()[2] == (f"{LOCK} systemctl restart --no-block ge-zero-release")


def test_a_failed_restart_is_tried_again_on_exit(vm: VM) -> None:
    """A stopped agent takes no wake, so a restart that failed stays owed and the exit
    runs it again."""
    (vm.root / "restart-fails-once").touch()

    done = _run(vm)

    assert done.returncode == 0, done.stderr
    assert vm.sequence() == [STOP, "upload", RESTART, "wait", RESTART]


def test_deploy_waits_on_the_subscription_the_vm_metadata_names(vm: VM) -> None:
    """Deploy (GE_RELEASE_READER=deployer) is the one reader of the VM's reports."""
    done = _run(vm)

    assert done.returncode == 0, done.stderr
    assert (vm.root / "waits").read_text().splitlines()[0] == REPORTS


def test_a_hand_release_writes_and_restarts_the_agent_and_waits_on_no_report(
    vm: VM,
) -> None:
    """Waiters sharing a subscription ack the reports each skips, and only Deploy may
    read the VM's, so a hand release reads no metadata and waits on nothing."""
    del vm.env["GE_RELEASE_READER"]

    done = _run(vm)

    assert done.returncode == 0, done.stderr
    assert vm.sequence() == [STOP, "upload", RESTART]
    assert "compute instances describe" not in (vm.root / "calls").read_text()
    attempt = json.loads((vm.root / "zero.json").read_text())["attempt"]
    assert done.stdout.strip() == (
        f"set-zero-release: wrote {IMAGE} as attempt {attempt};"
        " a hand release waits on no report"
    )


def test_a_stop_that_waits_out_the_pass_lock_writes_and_waits_without_a_restart(
    vm: VM,
) -> None:
    """A swap holding the lock past the deadline leaves the agent running, so the write
    still wakes it and no restart waits on that lock again."""
    (vm.root / "lock-held").touch()

    done = _run(vm)

    assert done.returncode == 0, done.stderr
    assert vm.sequence() == [STOP, "upload", "wait"]
    assert "a swap on ge-dev-zero held /run/ge-zero-swap.lock for 600s" in done.stderr


def test_the_default_waiter_keeps_a_checkout_path_with_a_space_whole(
    vm: VM, tmp_path: Path
) -> None:
    """Without GE_RELEASE_WAIT the script runs release_report_wait.py from its own
    checkout, whose path reaches uv as one argument however many spaces it holds."""
    checkout = tmp_path / "a b"
    copy = checkout / "infra" / "zero" / "set-zero-release.sh"
    copy.parent.mkdir(parents=True)
    copy.write_text(SCRIPT.read_text())
    bin_dir = Path(vm.env.pop("GE_RELEASE_WAIT")).parent
    (bin_dir / "uv").write_text(FAKE_UV)
    (bin_dir / "uv").chmod(0o755)

    done = subprocess.run(
        ["bash", str(copy), "ge-dev-zero", "us-east1-b", BUCKET, IMAGE, COMMIT],
        env=vm.env,
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert done.returncode == 0, done.stderr
    assert (vm.root / "uv-args").read_text().splitlines() == [
        str(checkout),
        str(checkout / "scripts" / "release_report_wait.py"),
    ]


def test_a_failed_ssh_warns_and_the_release_still_goes_through_the_wake(vm: VM) -> None:
    """Code 14 adds no refusal to a deploy: an unreachable VM falls back to the wake."""
    (vm.root / "ssh-fails").touch()

    done = _run(vm)

    assert done.returncode == 0, done.stderr
    assert vm.sequence() == [STOP, "upload", RESTART, "wait", RESTART]
    assert "could not stop ge-zero-release on ge-dev-zero" in done.stderr
    assert "could not restart ge-zero-release on ge-dev-zero" in done.stderr


def test_ssh_runs_as_the_callers_own_login_and_the_write_as_the_deployer(
    vm: VM,
) -> None:
    """Deploy sets the deployer, which has no SSH, through these two variables; the
    SSH calls drop them, and the token for the write and the waiter keeps them."""
    vm.env["CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE"] = "/runner/deployer.json"
    vm.env["GOOGLE_APPLICATION_CREDENTIALS"] = "/runner/deployer.json"

    done = _run(vm)

    assert done.returncode == 0, done.stderr
    used = (vm.root / "credentials").read_text().splitlines()
    assert sorted(used) == [
        "ssh unset unset",
        "ssh unset unset",
        "token /runner/deployer.json /runner/deployer.json",
    ]


def test_every_ssh_call_has_a_connect_deadline_and_a_keepalive(vm: VM) -> None:
    """A stalled IAP session must end, or a stop or restart holds the run with the
    agent stopped; a live lock wait still runs its whole length (Code 11)."""
    done = _run(vm)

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
    vm.env["GE_ZERO_RELEASE_TIMEOUT_SECONDS"] = value

    done = _run(vm)

    assert done.returncode == 2
    want = "GE_ZERO_RELEASE_TIMEOUT_SECONDS must be a positive whole number of seconds"
    assert want in done.stderr
    assert not (Path(vm.env["FAKE_VM"]) / "calls").exists()
