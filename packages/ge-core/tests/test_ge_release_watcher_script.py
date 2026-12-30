"""infra/main-vm/ge-release.sh against fake metadata, GCS, Pub/Sub and `docker`."""

from __future__ import annotations

import base64
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from http_server_support import start_http_server, stop_http_server

SCRIPT = Path(__file__).resolve().parents[3] / "infra" / "main-vm" / "ge-release.sh"
PROJECT = "general-envs-poc-20260824"
REGISTRY = f"us-east1-docker.pkg.dev/{PROJECT}/ge"
DIGEST = "sha256:" + "a" * 64
OLD_DIGEST = "sha256:" + "b" * 64

# The payload the Deploy workflow records on the GitHub Deployment (KTD9).
RELEASE = {
    "commit": "6cacd949685b290f02712033d9abf5d8a7c77946",
    "control_plane": f"{REGISTRY}/control-plane@{DIGEST}",
    "web": f"{REGISTRY}/web@{DIGEST}",
    "alembic_head": "0a0bcd627c72",
}

SERVICES = "api worker identity-sync web"

# `docker compose` as the watcher calls it: lifecycle verbs are logged, `config`
# and `ps` answer from FAKE_SERVICES / FAKE_RUNNING, FAKE_DOCKER_FAIL fails a verb.
# `inspect` counts restarts: each call adds one for a service in FAKE_CRASHLOOP.
# `ps -q <service>` names its running container `<service>-old`; `ps -aq` adds the
# `<service>-new` a scale-up started. A container's start time is FAKE_STARTED.
FAKE_DOCKER = """#!/usr/bin/env bash
# `compose pull` appends whether the agent's lock is held to FAKE_LOCK_PROBE.
if [[ -n "${FAKE_LOCK_PROBE:-}" && " $* " == *" pull "* ]]; then
  lock-probe >>"$FAKE_LOCK_PROBE"
fi
stall_child() {
  python3 -c 'import os,sys,threading
print(f"CHILD_PID={os.getpid()}", file=sys.stderr, flush=True)
threading.Event().wait(30)' &
  wait
}
if [[ -n "${FAKE_SETTLED:-}" && -n "${FAKE_AFTER_SETTLE+x}" ]]; then
  FAKE_RUNNING="$FAKE_AFTER_SETTLE"
fi
case " $* " in
  " ps -q --filter "*)
    [[ -n "${FAKE_DOCKER_PS_STALL:-}" ]] && stall_child
    [[ -z "${FAKE_DOCKER_FAIL:-}" || " $* " != *" $FAKE_DOCKER_FAIL "* ]] || exit 1
    f_status="" f_proj="" f_svc="" f_oneoff="" f_anc=""
    for arg in "$@"; do
      case "$arg" in
        status=*) f_status="${arg#status=}" ;;
        label=com.docker.compose.project=*) f_proj="${arg#*=*=}" ;;
        label=com.docker.compose.service=*) f_svc="${arg#*=*=}" ;;
        label=com.docker.compose.oneoff=*) f_oneoff="${arg#*=*=}" ;;
        ancestor=*) f_anc="${arg#ancestor=}" ;;
      esac
    done
    if [[ -n "${FAKE_API_CONTAINERS+x}" ]]; then
      entries="${FAKE_API_CONTAINERS}"
    else
      selected="$(sed -n 's/^GE_CONTROL_PLANE_IMAGE=//p' "${GE_ROOT}/deploy.env" \
        2>/dev/null || true)"
      entries="api-selected|running|ge|api|False|${selected}"
    fi
    for row in ${entries}; do
      IFS='|' read -r id st proj svc oneoff img <<<"${row}"
      [[ -z "$f_status" || "$st" == "$f_status" ]] || continue
      [[ -z "$f_proj" || "$proj" == "$f_proj" ]] || continue
      [[ -z "$f_svc" || "$svc" == "$f_svc" ]] || continue
      [[ -z "$f_oneoff" || "$oneoff" == "$f_oneoff" ]] || continue
      [[ -z "$f_anc" || "$img" == "$f_anc" ]] || continue
      echo "$id"
    done
    exit 0 ;;
  " exec "*)
    echo "$*" >>"$FAKE_DOCKER_LOG"
    [[ -n "${FAKE_DOCKER_EXEC_STALL:-}" ]] && stall_child
    [[ -z "${FAKE_DOCKER_FAIL:-}" || " $* " != *" $FAKE_DOCKER_FAIL "* ]]
    exit $? ;;
  *" config --services "*) printf '%s\\n' $FAKE_SERVICES; exit 0 ;;
  *" ps --services --status running "*)
    printf '%s\\n' ${FAKE_RUNNING-$FAKE_SERVICES}; exit 0 ;;
  *" ps -q "?*)
    [[ " ${FAKE_RUNNING-$FAKE_SERVICES} " == *" ${*: -1} "* ]] && echo "${*: -1}-old"
    [[ " ${FAKE_TWO_RUNNING:-} " == *" ${*: -1} "* ]] && echo "${*: -1}-new"
    exit 0 ;;
  *" ps -aq "?*)
    service="${*: -1}"
    echo "$service-old"
    grep -q -- "--scale $service=2 $service" "$FAKE_DOCKER_LOG" 2>/dev/null \\
      && echo "$service-new"
    exit 0 ;;
  *" ps -q "*)
    [[ "${FAKE_QUERY_ERROR:-}" != "${FAKE_SETTLED:-before}-ps" ]] || exit 1
    printf '%s\\n' ${FAKE_RUNNING-$FAKE_SERVICES}; exit 0 ;;
  *" {{.State.StartedAt}} "*)
    [[ -z "${FAKE_DOCKER_FAIL:-}" || " $* " != *" $FAKE_DOCKER_FAIL "* ]] || exit 1
    [[ " $* " != *" {{.Id}} "* ]] || printf '%s ' "${*: -1}"
    echo "${FAKE_STARTED:-2026-12-17T10:00:00.000000000Z}"; exit 0 ;;
  " top "*)
    # `top <container> -o pid`: a parent and the child that holds the socket (FAKE_SS).
    case "$2" in
      api-old) pid=100 ;; api-new) pid=200 ;; web-old) pid=300 ;; *) pid=400 ;;
    esac
    [[ -z "${FAKE_DOCKER_FAIL:-}" || " $* " != *" $FAKE_DOCKER_FAIL "* ]] || exit 1
    printf '  PID\n%s\n%s\n' "$pid" "$((pid + 1))"; exit 0 ;;
  " logs "*)
    # Each server's line once it serves, except for a container in FAKE_NEVER_SERVES.
    echo "$*" >>"$FAKE_DOCKER_LOG"
    container="${*: -1}"
    echo "INFO:     Waiting for application startup."
    [[ " ${FAKE_NEVER_SERVES:-} " == *" $container "* ]] && exit 0
    case "$container" in
      api-*) echo "INFO:     Application startup complete."
        # Plain uvicorn logs it before binding: one in FAKE_UNBOUND fails after it.
        if [[ " ${FAKE_UNBOUND:-} " == *" $container "* ]]; then
          echo "ERROR:    [Errno 98] address already in use"
        # An image whose ge_api.serve predates its running line (FAKE_NO_RUNNING_LINE).
        elif [[ " ${FAKE_NO_RUNNING_LINE:-} " != *" $container "* ]]; then
          echo "INFO: Uvicorn running on http://127.0.0.1:8001 (Press CTRL+C to quit)"
        fi ;;
      web-*) echo " ✓ Ready in 312ms" ;;
    esac
    # A follow kept open after its line, as `docker logs --follow` is,
    # its pid added to FAKE_FOLLOW_HOLDS.
    [[ -z "${FAKE_FOLLOW_HOLDS:-}" ]] \\
      || { echo "$$" >>"$FAKE_FOLLOW_HOLDS"; exec sleep 30; }
    exit 0 ;;
  " inspect "*)
    service="${*: -1}" count=0
    query="${FAKE_SETTLED:-before}-inspect-$service"
    [[ "${FAKE_QUERY_ERROR:-}" != "$query" ]] || exit 1
    if [[ " ${FAKE_CRASHLOOP:-} " == *" ${service} "* ]]; then
      count=$(( $(cat "$FAKE_DOCKER_LOG.$service" 2>/dev/null || echo 0) + 1 ))
      echo "$count" >"$FAKE_DOCKER_LOG.$service"
    fi
    echo "/ge-${service}-1 ${count} running"; exit 0 ;;
esac
echo "$*" >>"$FAKE_DOCKER_LOG"
[[ -z "${FAKE_DOCKER_FAIL:-}" || " $* " != *" $FAKE_DOCKER_FAIL "* ]]
"""

# `ss -Hltnp "sport = :<port>"`: each container's child listens on its service's port
# (GE_SWAPS), except a container in FAKE_UNBOUND, which logged its line but never bound.
FAKE_SS = """#!/usr/bin/env bash
port="${*: -1}"
for row in api-old:100:18001 api-new:200:18001 web-old:300:13000 web-new:400:13000; do
  IFS=: read -r name pid listens <<<"$row"
  [[ "$listens" == "${port##*:}" && " ${FAKE_UNBOUND:-} " != *" $name "* ]] || continue
  child=$((pid + 1))
  echo "LISTEN 0 2048 127.0.0.1:$listens 0.0.0.0:* users:((\\"py\\",pid=$child,fd=3))"
done
"""

# Event-driven timeout shim (macOS + Linux): one-shot ITIMER_REAL/SIGALRM with
# blocking proc.wait() (no waitpid polling), killing the process group without -f.
FAKE_TIMEOUT = """import os, signal, subprocess, sys
args = sys.argv[1:]
foreground = False
while args and args[0].startswith("-"):
    flag = args.pop(0)
    if flag in ("-f", "--foreground"):
        foreground = True
    elif flag in ("-s", "--signal"):
        args.pop(0)
    elif flag.startswith("--signal="):
        pass
dur_raw = args.pop(0)
seconds = float(dur_raw[:-1] if dur_raw.endswith("s") else dur_raw)
override = os.environ.get("FAKE_TIMEOUT_OVERRIDE_SECONDS")
budget = float(override) if override else seconds
log_path = os.environ.get("FAKE_TIMEOUT_LOG")
if log_path:
    cmd = args[0] if args else ""
    with open(log_path, "a") as fh:
        fh.write(f"foreground={foreground} dur={dur_raw} cmd={cmd}\\n")
proc = subprocess.Popen(args, start_new_session=not foreground)
def _expire(_signum, _frame):
    raise TimeoutError()
signal.signal(signal.SIGALRM, _expire)
def _forward(signum, _frame):
    '''Forward the signal and reap the command before exiting.'''
    os.kill(proc.pid, signum) if foreground else os.killpg(proc.pid, signum)
    proc.wait()
    raise SystemExit(128 + signum)
signal.signal(signal.SIGTERM, _forward)
signal.setitimer(signal.ITIMER_REAL, budget)
try:
    rc = proc.wait()
except TimeoutError:
    if foreground:
        proc.kill()
    else:
        os.killpg(proc.pid, signal.SIGKILL)
    proc.wait()
    raise SystemExit(137)
signal.setitimer(signal.ITIMER_REAL, 0)
raise SystemExit(rc)
"""

BUCKET = f"{PROJECT}-main-vm-release"
TOKEN = "ya29.fake-runtime-token"
REPORT_TOPIC = f"projects/{PROJECT}/topics/ge-dev-main-release-reports"
CHANGES = f"projects/{PROJECT}/subscriptions/ge-dev-main-release-changes"
STARTED = "2026-12-17T10:00:00.000000000Z"


@dataclass
class Vm:
    """The VM's view of GCP: the metadata server, the release object in its bucket and
    the Pub/Sub topic and subscription. Each write of `release` is a new generation."""

    generation: int = 0
    release: str | None = None
    health: dict[str, int] = field(default_factory=lambda: {"api": 200, "web": 200})
    status: dict[str, str] = field(default_factory=lambda: {"api": "ok", "web": "ok"})
    # Per service, how many health reads answer 503 before `health` does.
    unready_reads: dict[str, int] = field(default_factory=dict)
    release_reads: int = 0
    refuse: bool = False
    omit_generation: bool = False
    reports: list[str] = field(default_factory=list)
    generations: list[str] = field(default_factory=list)
    refuse_reports: bool = False
    publish_failures: int = 0
    refuse_generation: str | None = None
    # Each pull answers the next entry's ack ids ([] is the server's empty answer),
    # then 503 once none are left.
    pulls: list[list[str]] = field(default_factory=list)
    pull_bodies: list[dict[str, object]] = field(default_factory=list)
    acks: list[list[str]] = field(default_factory=list)
    # Set, each pull records whether the agent held its lock while it waited.
    lock: Path | None = None
    lock_at_pull: list[str] = field(default_factory=list)
    attributes: dict[str, str] = field(
        default_factory=lambda: {
            "ge-registry-host": "us-east1-docker.pkg.dev",
            "ge-compose": "name: ge\n",
            "ge-release-report-topic": REPORT_TOPIC,
            "ge-release-changes": CHANGES,
        }
    )

    def __setattr__(self, name: str, value: object) -> None:
        if name == "release" and value is not None:
            object.__setattr__(self, "generation", self.generation + 1)
        object.__setattr__(self, name, value)


def _handler(state: Vm) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: object) -> None:
            pass

        def _send(
            self, status: int, body: str = "", headers: dict[str, str] | None = None
        ) -> None:
            self.send_response(status)
            for name, value in (headers or {}).items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body.encode())

        def do_GET(self) -> None:
            path, _, query = self.path.partition("?")
            if path.startswith("/health/"):
                name = path.removeprefix("/health/")
                body = json.dumps({"status": state.status[name]}, separators=(",", ":"))
                if state.unready_reads.get(name, 0) > 0:
                    state.unready_reads[name] -= 1
                    self._send(503)
                    return
                self._send(state.health[name], body)
            elif path == f"/storage/v1/b/{BUCKET}/o/release.json":
                self._release(dict(pair.split("=", 1) for pair in query.split("&")))
            elif self.headers.get("Metadata-Flavor") != "Google":
                self._send(403)
            elif path.endswith("/instance/service-accounts/default/token"):
                self._send(200, json.dumps({"access_token": TOKEN, "expires_in": 3599}))
            elif path.startswith("/computeMetadata/v1/instance/attributes/"):
                value = state.attributes.get(path.rsplit("/", 1)[1])
                self._send(404) if value is None else self._send(200, value)
            else:
                self._send(404)

        def _release(self, query: dict[str, str]) -> None:
            # As probed against GCS on 2026-09-28 (see ge-release.sh).
            state.release_reads += 1
            if state.refuse or self.headers.get("Authorization") != f"Bearer {TOKEN}":
                self._send(403)
            elif query.get("alt") != "media":
                self._send(400)
            elif state.release is None:
                self._send(404)
            elif query.get("ifGenerationNotMatch") == str(state.generation):
                self._send(304)
            else:
                generation = {"x-goog-generation": str(state.generation)}
                self._send(
                    200, state.release, {} if state.omit_generation else generation
                )

        def do_POST(self) -> None:
            """Pub/Sub's publish, pull and acknowledge, for the VM's token only."""
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.headers.get("Authorization") != f"Bearer {TOKEN}":
                self._send(403)
            elif self.path == f"/v1/{REPORT_TOPIC}:publish":
                self._publish(body["messages"])
            elif self.path == f"/v1/{CHANGES}:pull":
                state.pull_bodies.append(body)
                if state.lock is not None:
                    state.lock_at_pull.append(_lock_state(state.lock))
                if not state.pulls:
                    self._send(503)
                    return
                ids = state.pulls.pop(0)
                received = [{"ackId": ack, "message": {}} for ack in ids]
                self._send(
                    200, json.dumps({"receivedMessages": received} if ids else {})
                )
            elif self.path == f"/v1/{CHANGES}:acknowledge":
                state.acks.append(body["ackIds"])
                self._send(200, "{}")
            else:
                self._send(404)

        def _publish(self, messages: list[dict[str, Any]]) -> None:
            """Record each report; one not marked as this VM's (attribute `vm`) is
            refused, so every report the agent sends must carry it."""
            if state.publish_failures:
                state.publish_failures -= 1
                self._send(503)
                return
            if (
                state.refuse_reports
                or len(messages) > 1000
                or any(
                    m["attributes"].get("vm") != "main"
                    or m["attributes"]["generation"] == state.refuse_generation
                    for m in messages
                )
            ):
                self._send(400)
                return
            for message in messages:
                state.reports.append(base64.b64decode(message["data"]).decode())
                state.generations.append(message["attributes"]["generation"])
            self._send(200, json.dumps({"messageIds": ["1"]}))

    return Handler


# Prints `held` while another open of GE_RELEASE_LOCK holds it, else `free`.
LOCK_PROBE = """import fcntl, os
with open(os.environ["GE_RELEASE_LOCK"], "a") as lock:
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("held")
    else:
        print("free")
"""


def _lock_state(path: Path) -> str:
    """`held` while the agent holds its lock at `path`, else `free`."""
    done = subprocess.run(
        [sys.executable, "-c", LOCK_PROBE],
        env={**os.environ, "GE_RELEASE_LOCK": str(path)},
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.strip()


@dataclass
class Watcher:
    state: Vm
    root: Path
    docker_log: Path
    env: dict[str, str]

    def once(self, *, timeout: int = 60) -> subprocess.CompletedProcess[str]:
        """Capture one application, including pipes inherited by any descendants."""
        done = subprocess.run(
            ["bash", str(SCRIPT), "--once"],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        assert done.returncode == 0, done.stderr
        return done

    def docker_calls(self) -> list[str]:
        if not self.docker_log.exists():
            return []
        return self.docker_log.read_text().splitlines()

    def deploy_env(self, name: str = "deploy.env") -> dict[str, str]:
        lines = (self.root / name).read_text().splitlines()
        return dict(line.split("=", 1) for line in lines)


# Every request the agent makes carries a deadline; a call without one fails.
DEADLINE_CURL = """#!/usr/bin/env bash
[[ " $* " == *" --max-time "* ]] || { echo "curl without --max-time: $*" >&2; exit 2; }
exec "$REAL_CURL" "$@"
"""


@pytest.fixture
def watcher(tmp_path: Path) -> Iterator[Watcher]:
    """Fake metadata, storage and Pub/Sub server; BASH_ENV replaces `sleep`."""
    state = Vm()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(state))
    stop, thread = start_http_server(server)
    base = f"http://127.0.0.1:{server.server_address[1]}"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "docker").write_text(FAKE_DOCKER)
    (bin_dir / "docker").chmod(0o755)
    (bin_dir / "timeout").write_text(f"#!{sys.executable}\n{FAKE_TIMEOUT}")
    (bin_dir / "timeout").chmod(0o755)
    (bin_dir / "lock-probe").write_text(f"#!{sys.executable}\n{LOCK_PROBE}")
    (bin_dir / "lock-probe").chmod(0o755)
    (bin_dir / "curl").write_text(DEADLINE_CURL)
    (bin_dir / "curl").chmod(0o755)
    (bin_dir / "ss").write_text(FAKE_SS)
    (bin_dir / "ss").chmod(0o755)
    sleep_env = tmp_path / "sleep-env.sh"
    sleep_env.write_text(
        'sleep() { if [[ "$1" == "$GE_RELEASE_SETTLE_SECONDS" ]]; then '
        "export FAKE_SETTLED=after; fi; SECONDS=$((SECONDS + 2)); }\n"
    )
    root = tmp_path / "opt-ge"
    root.mkdir()
    # What startup.sh writes at boot from Terraform's metadata.
    (root / "compose.yaml").write_text("name: ge\n")
    conf = tmp_path / "release.conf"
    conf.write_text(
        f"GE_REGISTRY={REGISTRY}\n"
        f"GE_CLOUD_SQL_INSTANCE={PROJECT}:us-east1:ge-dev-pg\n"
        "GE_TEMPORAL_ENDPOINT=10.122.0.2:7233\n"
        f"GE_RELEASE_BUCKET={BUCKET}\n"
        f"GE_PLUGIN_RUN_PROJECT={PROJECT}\n"
        f"GE_PLUGIN_RUN_SERVICE_ACCOUNT=ge-dev-plugin-run@{PROJECT}.iam.gserviceaccount.com\n"
        "GE_PLUGIN_RUN_JOB=ge-plugin-run\n"
        "GE_PLUGIN_RUN_REGION=us-east1\n"
    )
    docker_log = tmp_path / "docker.log"
    timeout_log = tmp_path / "timeout.log"
    env = {
        **os.environ,
        "BASH_ENV": str(sleep_env),
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "FAKE_DOCKER_LOG": str(docker_log),
        "FAKE_TIMEOUT_LOG": str(timeout_log),
        "GE_METADATA_URL": f"{base}/computeMetadata/v1",
        "GE_STORAGE_URL": base,
        "GE_PUBSUB_URL": base,
        "GE_ROOT": str(root),
        "GE_RELEASE_CONF": str(conf),
        "GE_RELEASE_LOCK": str(tmp_path / "ge-release.lock"),
        "GE_HEALTH_TIMEOUT_SECONDS": "1",
        "GE_RELEASE_SETTLE_SECONDS": "0",
        "GE_HEALTH_CHECKS": f"api={base}/health/api web={base}/health/web",
        "FAKE_SERVICES": SERVICES,
        "GE_SWAPS": "api=18001 web=13000",
        "REAL_CURL": str(shutil.which("curl")),
    }
    yield Watcher(state, root, docker_log, env)
    stop_http_server(server, stop, thread)


def _compose(root: Path, *args: str) -> str:
    return " ".join(
        [
            "compose",
            "-f",
            f"{root}/compose.yaml",
            "--env-file",
            f"{root}/deploy.env",
            *args,
        ]
    )


def _follow(container: str) -> str:
    """The wait on a container's log since it started, for its ready line."""
    return f"logs --follow --since {STARTED} {container}"


def _swapped(root: Path, *services: str) -> list[str]:
    """The calls that start each service's new container, wait for its ready line,
    and only then remove the old one."""
    calls = []
    for service in services:
        scale = ("up", "-d", "--no-deps", "--no-recreate", "--scale", f"{service}=2")
        calls += [
            _compose(root, *scale, service),
            _follow(f"{service}-new"),
            f"stop {service}-old",
            f"rm {service}-old",
        ]
    return calls


_IN_CONTAINER_CMD = (
    'left=$(($1 - $(date +%s))); [ "$left" -gt 0 ] || exit 124; '
    '[ "$left" -le "$2" ] || left="$2"; '
    'exec timeout --foreground --signal=KILL "${left}s" '
    "python -m ge_api.services.harness_catalog"
)


def _normalize_catalog_exec(calls: list[str]) -> list[str]:
    """Replace the dynamic unix-epoch deadline in `docker exec` catalog calls."""
    pattern = re.compile(
        r"^(exec \S+ sh -c " + re.escape(_IN_CONTAINER_CMD) + r" sh )(\d+)( \d+)$"
    )
    return [pattern.sub(r"\1<DEADLINE>\3", call) for call in calls]


def _catalog_publish(target: str = "api-selected", timeout: str = "1") -> str:
    """The normalized `docker exec` call targeting the selected API container ID."""
    return f"exec {target} sh -c {_IN_CONTAINER_CMD} sh <DEADLINE> {timeout}"


def test_a_valid_release_writes_deploy_env_then_pulls_and_starts(
    watcher: Watcher,
) -> None:
    watcher.state.release = json.dumps(RELEASE)

    watcher.once()

    assert watcher.deploy_env() == {
        "GE_RELEASE_COMMIT": RELEASE["commit"],
        "GE_CONTROL_PLANE_IMAGE": RELEASE["control_plane"],
        "GE_WEB_IMAGE": RELEASE["web"],
        "GE_CLOUD_SQL_INSTANCE": f"{PROJECT}:us-east1:ge-dev-pg",
        "GE_TEMPORAL_ENDPOINT": "10.122.0.2:7233",
        "GE_PLUGIN_RUN_PROJECT": PROJECT,
        "GE_PLUGIN_RUN_SERVICE_ACCOUNT": (
            f"ge-dev-plugin-run@{PROJECT}.iam.gserviceaccount.com"
        ),
        "GE_PLUGIN_RUN_JOB": "ge-plugin-run",
        "GE_PLUGIN_RUN_REGION": "us-east1",
    }
    assert (watcher.root / "deploy.env").stat().st_mode & 0o777 == 0o600
    assert (watcher.root / "compose.yaml").read_text() == "name: ge\n"
    assert _normalize_catalog_exec(watcher.docker_calls()) == [
        _compose(watcher.root, "pull"),
        *_swapped(watcher.root, "api", "web"),
        _compose(watcher.root, "up", "-d", "--remove-orphans"),
        _catalog_publish(),
        "image prune -af",
    ]
    assert watcher.state.reports == [f"{RELEASE['commit']} healthy"]
    timeout_lines = Path(watcher.env["FAKE_TIMEOUT_LOG"]).read_text().splitlines()
    assert [line for line in timeout_lines if line.endswith("cmd=bash")] == [
        "foreground=False dur=1s cmd=bash"
    ]
    # Each log wait is bounded by the health timeout, never `timeout 0` (no limit).
    assert [line for line in timeout_lines if line.endswith("cmd=docker")] == [
        "foreground=False dur=1 cmd=docker"
    ] * 2


@pytest.mark.parametrize(
    ("image", "ref"),
    [
        ("control_plane", f"{REGISTRY}/control-plane:latest"),
        ("web", f"us-east1-docker.pkg.dev/someone-else/ge/web@{DIGEST}"),
        ("web", f"docker.io/library/web@{DIGEST}"),
    ],
)
def test_a_tag_or_a_foreign_registry_is_refused_with_the_reason(
    watcher: Watcher, image: str, ref: str
) -> None:
    watcher.state.release = json.dumps({**RELEASE, image: ref})

    watcher.once()

    assert watcher.docker_calls() == []
    assert not (watcher.root / "deploy.env").exists()
    assert watcher.state.reports == [
        f"{RELEASE['commit']} refused:{image} is not a digest in "
        f"{REGISTRY}/{image.replace('_', '-')}"
    ]


def test_a_release_without_a_commit_sha_is_refused(watcher: Watcher) -> None:
    watcher.state.release = json.dumps({**RELEASE, "commit": "main; rm -rf /"})

    watcher.once()

    assert watcher.docker_calls() == []
    assert watcher.state.reports == ["unknown refused:commit is not a git sha"]


def test_a_failing_web_health_reports_it_and_keeps_the_previous_release(
    watcher: Watcher,
) -> None:
    old = {
        **RELEASE,
        "commit": "1111111",
        "control_plane": f"{REGISTRY}/control-plane@{OLD_DIGEST}",
        "web": f"{REGISTRY}/web@{OLD_DIGEST}",
    }
    watcher.state.release = json.dumps(old)
    watcher.once()
    watcher.state.release = json.dumps(RELEASE)
    watcher.state.health["web"] = 500

    watcher.once()

    assert watcher.state.reports == [
        "1111111 healthy",
        f"{RELEASE['commit']} failed:web",
    ]
    previous = watcher.deploy_env("deploy.env.previous")
    assert previous["GE_CONTROL_PLANE_IMAGE"] == old["control_plane"]
    assert previous["GE_WEB_IMAGE"] == old["web"]


def test_a_release_applies_without_the_plugin_run_settings(watcher: Watcher) -> None:
    """Review (PR 854): the plugin-run settings are optional; a deployment without
    them still releases, with empty entries that make plugin runs fail saying so."""
    conf = Path(watcher.env["GE_RELEASE_CONF"])
    lines = conf.read_text().splitlines()
    conf.write_text(
        "\n".join([line for line in lines if not line.startswith("GE_PLUGIN_RUN_")])
        + "\n"
    )
    watcher.state.release = json.dumps(RELEASE)

    watcher.once()

    assert watcher.state.reports == [f"{RELEASE['commit']} healthy"]
    written = watcher.deploy_env()
    assert written["GE_PLUGIN_RUN_PROJECT"] == ""
    assert written["GE_PLUGIN_RUN_SERVICE_ACCOUNT"] == ""
    assert written["GE_PLUGIN_RUN_JOB"] == written["GE_PLUGIN_RUN_REGION"] == ""


def test_sandbox_settings_in_release_conf_pass_only_nonempty_keys(
    watcher: Watcher,
) -> None:
    """Only non-empty GE_SANDBOX_* keys reach deploy.env, both subscriptions too."""
    conf = Path(watcher.env["GE_RELEASE_CONF"])
    conf.write_text(
        conf.read_text()
        + "GE_SEARCH_V2_BUILD_PROJECT=project-id\n"
        + "GE_SEARCH_V2_BUILD_JOB=ge-search-v2-build\n"
        + "GE_SEARCH_V2_BUILD_REGION=us-east1\n"
        + "GE_SANDBOX_PROJECT=sandboxes-test\n"
        + "GE_SANDBOX_ENVIRONMENT=poc\n"
        + "GE_SANDBOX_GATEWAY_DOMAIN=\n"
        + "GE_SANDBOX_EVENTS_SUBSCRIPTION=projects/p/subscriptions/events\n"
        + "GE_SANDBOX_BUILD_LOGS_SUBSCRIPTION=projects/p/subscriptions/logs\n"
    )
    watcher.state.release = json.dumps(RELEASE)

    watcher.once()

    assert watcher.state.reports == [f"{RELEASE['commit']} healthy"]
    written = watcher.deploy_env()
    assert written["GE_SEARCH_V2_BUILD_PROJECT"] == "project-id"
    assert written["GE_SEARCH_V2_BUILD_JOB"] == "ge-search-v2-build"
    assert written["GE_SEARCH_V2_BUILD_REGION"] == "us-east1"
    assert written["GE_SANDBOX_PROJECT"] == "sandboxes-test"
    assert written["GE_SANDBOX_ENVIRONMENT"] == "poc"
    assert "GE_SANDBOX_GATEWAY_DOMAIN" not in written
    assert (
        written["GE_SANDBOX_EVENTS_SUBSCRIPTION"] == "projects/p/subscriptions/events"
    )
    assert (
        written["GE_SANDBOX_BUILD_LOGS_SUBSCRIPTION"] == "projects/p/subscriptions/logs"
    )


def test_reapplying_the_same_release_with_new_config_keeps_the_rollback_target(
    watcher: Watcher,
) -> None:
    """Review (plugin-run settings): a boot rerun re-applies the running release with
    new release.conf values; deploy.env.previous must still name the release before."""
    old = {
        **RELEASE,
        "commit": "1111111",
        "control_plane": f"{REGISTRY}/control-plane@{OLD_DIGEST}",
        "web": f"{REGISTRY}/web@{OLD_DIGEST}",
    }
    watcher.state.release = json.dumps(old)
    watcher.once()
    watcher.state.release = json.dumps(RELEASE)
    watcher.once()
    conf = Path(watcher.env["GE_RELEASE_CONF"])
    lines = conf.read_text().splitlines()
    lines = [line for line in lines if not line.startswith("GE_PLUGIN_RUN_SERVICE")]
    conf.write_text("\n".join([*lines, "GE_PLUGIN_RUN_SERVICE_ACCOUNT=rotated@x", ""]))

    watcher.once()

    assert watcher.deploy_env()["GE_PLUGIN_RUN_SERVICE_ACCOUNT"] == "rotated@x"
    assert watcher.deploy_env("deploy.env.previous")["GE_RELEASE_COMMIT"] == "1111111"


def test_none_takes_down_a_release_that_failed_after_a_stop(watcher: Watcher) -> None:
    """PR 525 review: after `none`, a release that fails at `up` can leave
    containers running, so the next `none` must still run `compose down`."""
    watcher.state.release = json.dumps(RELEASE)
    watcher.once()
    watcher.state.release = "none"
    watcher.once()
    watcher.env["FAKE_DOCKER_FAIL"] = "up"
    watcher.state.release = json.dumps({**RELEASE, "commit": "7777777"})
    watcher.once()
    del watcher.env["FAKE_DOCKER_FAIL"]
    watcher.state.release = "none"

    watcher.once()

    downs = [call for call in watcher.docker_calls() if call.endswith(" down")]
    assert downs == [_compose(watcher.root, "down")] * 2
    assert watcher.state.reports[-2:] == ["7777777 failed:up", "none stopped"]


def test_an_unset_release_does_nothing(watcher: Watcher) -> None:
    watcher.once()

    assert watcher.docker_calls() == []
    assert watcher.state.reports == []


def test_a_release_sidecar_digest_is_written_for_the_launch_path(
    watcher: Watcher,
) -> None:
    """The payload's sidecar digest reaches deploy.env exactly as recorded."""
    sidecar = f"{REGISTRY}/harbor-egress-sidecar@{DIGEST}"
    watcher.state.release = json.dumps({**RELEASE, "sidecar": sidecar})

    watcher.once()

    assert watcher.deploy_env()["GE_GCPBATCH__EGRESS_SIDECAR_IMAGE"] == sidecar


def test_a_legacy_payload_after_a_sidecar_payload_removes_the_key(
    watcher: Watcher,
) -> None:
    """A rollback to an older payload must not retain the newer sidecar digest."""
    sidecar = f"{REGISTRY}/harbor-egress-sidecar@{DIGEST}"
    watcher.state.release = json.dumps({**RELEASE, "sidecar": sidecar})
    watcher.once()
    watcher.state.release = json.dumps(RELEASE)
    watcher.once()

    assert "GE_GCPBATCH__EGRESS_SIDECAR_IMAGE" not in watcher.deploy_env()


def test_a_sidecar_outside_the_registry_is_refused(watcher: Watcher) -> None:
    """A payload cannot point the launch path at another registry."""
    watcher.state.release = json.dumps(
        {**RELEASE, "sidecar": f"evil.example/ge/harbor-egress-sidecar@{DIGEST}"}
    )

    watcher.once()

    assert watcher.state.reports == [
        f"{RELEASE['commit']} refused:sidecar is not a digest in "
        f"{REGISTRY}/harbor-egress-sidecar"
    ]


def test_each_report_names_the_generation_it_answers(watcher: Watcher) -> None:
    """set-release.sh waits on the report's generation attribute, not on its text."""
    watcher.state.release = json.dumps(RELEASE)
    watcher.once()
    watcher.state.release = json.dumps(RELEASE)
    watcher.once()

    assert watcher.state.generations == ["1", "2"]
    assert watcher.state.reports == [f"{RELEASE['commit']} healthy"] * 2


def test_instance_metadata_never_widens_a_release(watcher: Watcher) -> None:
    """A release reads only its bucket object and the boot config: a registry host
    or compose file in instance metadata is never what runs."""
    watcher.state.attributes["ge-registry-host"] = "evil.example"
    watcher.state.attributes["ge-compose"] = "services: {pwn: {privileged: true}}\n"
    foreign = f"evil.example/{PROJECT}/ge/control-plane@{DIGEST}"
    watcher.state.release = json.dumps({**RELEASE, "control_plane": foreign})

    watcher.once()
    watcher.state.release = json.dumps(RELEASE)
    watcher.once()

    assert watcher.state.reports == [
        f"{RELEASE['commit']} refused:control_plane is not a digest in "
        f"{REGISTRY}/control-plane",
        f"{RELEASE['commit']} healthy",
    ]
    assert (watcher.root / "compose.yaml").read_text() == "name: ge\n"


def test_a_boot_config_without_a_bucket_reads_nothing(
    watcher: Watcher, tmp_path: Path
) -> None:
    """The pass needs a configured bucket before it can read the release."""
    watcher.env["GE_RELEASE_CONF"] = str(tmp_path / "absent.conf")
    watcher.state.release = json.dumps(RELEASE)

    done = watcher.once()

    assert watcher.state.release_reads == 0
    assert watcher.docker_calls() == []
    assert watcher.state.reports == []
    assert "GE_RELEASE_BUCKET" in done.stderr


def test_a_boot_config_missing_a_trusted_value_fails_the_release(
    watcher: Watcher, tmp_path: Path
) -> None:
    conf = tmp_path / "partial.conf"
    conf.write_text(f"GE_RELEASE_BUCKET={BUCKET}\n")
    watcher.env["GE_RELEASE_CONF"] = str(conf)
    watcher.state.release = json.dumps(RELEASE)

    watcher.once()

    assert watcher.docker_calls() == []
    assert watcher.state.reports == [f"{RELEASE['commit']} failed:config"]


def test_an_unreadable_bucket_leaves_the_running_release_alone(
    watcher: Watcher,
) -> None:
    watcher.state.release = json.dumps(RELEASE)
    watcher.once()
    watcher.state.release = json.dumps({**RELEASE, "commit": "7777777"})
    watcher.state.refuse = True

    done = watcher.once()

    assert watcher.state.reports == [f"{RELEASE['commit']} healthy"]
    assert watcher.deploy_env()["GE_RELEASE_COMMIT"] == RELEASE["commit"]
    assert "HTTP 403" in done.stderr


@pytest.mark.parametrize("verb", ["pull", "up"])
def test_a_failed_pull_or_up_is_reported_and_not_recorded_as_applied(
    watcher: Watcher, verb: str
) -> None:
    watcher.env["FAKE_DOCKER_FAIL"] = verb
    watcher.state.release = json.dumps(RELEASE)

    watcher.once()

    assert watcher.state.reports == [f"{RELEASE['commit']} failed:{verb}"]
    assert not (watcher.root / "release.applied").exists()


def test_a_failed_stop_is_reported_and_its_retry_stops(watcher: Watcher) -> None:
    watcher.state.release = json.dumps(RELEASE)
    watcher.once()
    watcher.env["FAKE_DOCKER_FAIL"] = "down"
    watcher.state.release = "none"
    watcher.once()
    del watcher.env["FAKE_DOCKER_FAIL"]
    watcher.state.release = "none"

    watcher.once()

    assert watcher.state.reports[1:] == ["none failed:down", "none stopped"]
    downs = [call for call in watcher.docker_calls() if call.endswith(" down")]
    assert len(downs) == 2


def test_a_degraded_api_readiness_fails_the_release(watcher: Watcher) -> None:
    """Review #3: /health/ready answers 200 with "degraded" when Postgres or
    object storage is unreachable; that is not a healthy release."""
    watcher.state.status["api"] = "degraded"
    watcher.state.release = json.dumps(RELEASE)

    watcher.once()

    assert watcher.state.reports == [f"{RELEASE['commit']} failed:api"]


def test_a_worker_that_restarts_after_up_fails_the_release(watcher: Watcher) -> None:
    """Review of layer 3: a worker that exits at startup is restarted by compose, so
    one `ps` snapshot can see it running; its restart count gives it away."""
    watcher.env["FAKE_CRASHLOOP"] = "worker"
    watcher.state.release = json.dumps(RELEASE)

    watcher.once()

    assert watcher.state.reports == [f"{RELEASE['commit']} failed:worker"]
    assert "image prune -af" not in watcher.docker_calls()


def test_an_image_from_another_repository_in_the_registry_is_refused(
    watcher: Watcher,
) -> None:
    """Review of layer 3: whoever writes release.json must not run a benchmark or
    gateway image from the same registry with the control plane's env and identity."""
    watcher.state.release = json.dumps(
        {**RELEASE, "control_plane": f"{REGISTRY}/images@{DIGEST}"}
    )

    watcher.once()

    assert watcher.docker_calls() == []
    assert watcher.state.reports == [
        f"{RELEASE['commit']} refused:control_plane is not a digest in "
        f"{REGISTRY}/control-plane"
    ]


def test_worker_lost_during_settle_fails_release(watcher: Watcher) -> None:
    """A stopped worker vanishes from Compose ps even with healthy HTTP peers."""
    watcher.env["FAKE_AFTER_SETTLE"] = "api identity-sync web"
    watcher.state.release = json.dumps(RELEASE)

    watcher.once()

    assert watcher.state.reports == [f"{RELEASE['commit']} failed:worker"]
    assert "image prune -af" not in watcher.docker_calls()


@pytest.mark.parametrize("phase", ["before", "after"])
@pytest.mark.parametrize("query", ["ps", "inspect-worker"])
def test_incomplete_snapshot_fails_release(
    watcher: Watcher, phase: str, query: str
) -> None:
    """A failed list or intermediate inspect cannot prove worker stability."""
    watcher.env["FAKE_QUERY_ERROR"] = f"{phase}-{query}"
    watcher.state.release = json.dumps(RELEASE)

    watcher.once()

    assert watcher.state.reports == [f"{RELEASE['commit']} failed:compose"]
    assert "image prune -af" not in watcher.docker_calls()


@pytest.mark.parametrize("verb", ["pull", "up"])
def test_failed_candidate_cannot_become_rollback_target(
    watcher: Watcher, verb: str
) -> None:
    """A failed attempt must not displace the last started release."""
    watcher.state.release = json.dumps(RELEASE)
    watcher.once()
    watcher.env["FAKE_DOCKER_FAIL"] = verb
    watcher.state.release = json.dumps({**RELEASE, "commit": "2222222"})
    watcher.once()
    assert watcher.state.reports[-1] == f"2222222 failed:{verb}"
    del watcher.env["FAKE_DOCKER_FAIL"]
    watcher.state.release = json.dumps({**RELEASE, "commit": "3333333"})

    watcher.once()

    assert watcher.state.reports[-1] == "3333333 healthy"
    assert (
        watcher.deploy_env("deploy.env.previous")["GE_RELEASE_COMMIT"]
        == RELEASE["commit"]
    )


def test_a_worker_that_is_not_running_fails_the_release(watcher: Watcher) -> None:
    watcher.env["FAKE_RUNNING"] = "api identity-sync web"
    watcher.state.release = json.dumps(RELEASE)

    watcher.once()

    assert watcher.state.reports == [f"{RELEASE['commit']} failed:worker"]


def test_a_retry_of_the_same_commit_keeps_the_release_before_it(
    watcher: Watcher,
) -> None:
    """Review #1: the rollback record must survive a rewrite of the same release."""
    old = {
        **RELEASE,
        "commit": "1111111",
        "control_plane": f"{REGISTRY}/control-plane@{OLD_DIGEST}",
        "web": f"{REGISTRY}/web@{OLD_DIGEST}",
    }
    watcher.state.release = json.dumps(old)
    watcher.once()
    watcher.state.status["web"] = "down"
    watcher.state.release = json.dumps(RELEASE)
    watcher.once()
    watcher.state.release = json.dumps(RELEASE)

    watcher.once()

    assert watcher.deploy_env("deploy.env.previous")["GE_WEB_IMAGE"] == old["web"]


def test_a_rebuilt_commit_keeps_the_healthy_build_it_replaces(
    watcher: Watcher,
) -> None:
    """PR 525 review: same commit, new digests is a new release, not a retry."""
    watcher.state.release = json.dumps(RELEASE)
    watcher.once()
    rebuilt_digest = "sha256:" + "c" * 64
    watcher.state.status["web"] = "down"
    watcher.state.release = json.dumps(
        {**RELEASE, "web": f"{REGISTRY}/web@{rebuilt_digest}"}
    )

    watcher.once()

    assert watcher.deploy_env("deploy.env.previous")["GE_WEB_IMAGE"] == RELEASE["web"]


def test_an_answer_without_a_generation_is_not_applied(watcher: Watcher) -> None:
    """Without x-goog-generation the next read could not answer 304, and the stack
    would be pulled and restarted on every wake."""
    watcher.state.release = json.dumps(RELEASE)
    watcher.state.omit_generation = True

    done = watcher.once()

    assert watcher.docker_calls() == []
    assert watcher.state.reports == []
    assert "no x-goog-generation" in done.stderr


def _loop(watcher: Watcher, tmp_path: Path, stop_after: int) -> list[str]:
    """Run the agent's loop until its `stop_after`-th sleep; returns their seconds."""
    sleeps = tmp_path / "sleeps"
    sleep_env = tmp_path / "loop-env.sh"
    sleep_env.write_text(
        f'sleep() {{\n  if [ "$1" = "$GE_RELEASE_RETRY_SECONDS" ]; then\n'
        f'    [ -z "${{FAKE_LOCK_PROBE:-}}" ] || lock-probe >> "$FAKE_LOCK_PROBE"\n'
        f'    echo "$1" >> "{sleeps}"\n'
        f'    if [ "$(wc -l < "{sleeps}")" -ge {stop_after} ]; then exit 0; fi\n'
        f"  else\n"
        f"    SECONDS=$((SECONDS + 2))\n"
        f"  fi\n}}\n"
    )
    done = subprocess.run(
        ["bash", str(SCRIPT)],
        env={
            **watcher.env,
            "BASH_ENV": str(sleep_env),
            "GE_RELEASE_RETRY_SECONDS": "7",
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert done.returncode == 0, done.stderr
    return sleeps.read_text().splitlines()


def test_a_pass_holds_the_lock_set_release_takes_to_stop_the_agent(
    watcher: Watcher,
) -> None:
    """set-release.sh stops this agent under GE_RELEASE_LOCK, so a stop waits for the
    apply under way instead of cutting a swap short."""
    probe = watcher.root.parent / "lock-probe.log"
    watcher.env["FAKE_LOCK_PROBE"] = str(probe)
    watcher.state.release = json.dumps(RELEASE)

    watcher.once()

    assert probe.read_text().splitlines() == ["held"]


def test_the_lock_is_free_while_the_agent_waits_for_a_wake_or_a_retry(
    watcher: Watcher, tmp_path: Path
) -> None:
    """The lock covers a pass only, so a stop never waits on an idle agent."""
    probe = tmp_path / "lock-probe.log"
    watcher.env["FAKE_LOCK_PROBE"] = str(probe)
    watcher.state.lock = Path(watcher.env["GE_RELEASE_LOCK"])
    watcher.state.pulls = [["wake-1"]]

    sleeps = _loop(watcher, tmp_path, stop_after=1)

    assert watcher.state.release_reads == 2
    assert watcher.state.lock_at_pull == ["free", "free"]
    assert sleeps == ["7"]
    assert probe.read_text().splitlines() == ["free"]


def test_the_loop_applies_at_start_then_reads_once_per_notification_batch(
    watcher: Watcher, tmp_path: Path
) -> None:
    """Each batch wakes one read. A 304 leaves the running stack alone."""
    watcher.state.release = json.dumps(RELEASE)
    watcher.state.pulls = [["wake-1"], ["wake-2", "wake-3"]]

    sleeps = _loop(watcher, tmp_path, stop_after=1)

    assert _normalize_catalog_exec(watcher.docker_calls()) == [
        _compose(watcher.root, "pull"),
        *_swapped(watcher.root, "api", "web"),
        _compose(watcher.root, "up", "-d", "--remove-orphans"),
        _catalog_publish(),
        "image prune -af",
    ]
    assert watcher.state.reports == [f"{RELEASE['commit']} healthy"]
    assert watcher.state.acks == [["wake-1"], ["wake-2", "wake-3"]]
    assert watcher.state.release_reads == 3
    # The third pull found nothing left and failed; only that failure waited.
    assert len(watcher.state.pull_bodies) == 3
    assert sleeps == ["7"]


def test_the_loop_reads_the_release_only_when_woken(
    watcher: Watcher, tmp_path: Path
) -> None:
    """A pull the server ends with no message is asked again at once, with no read of
    release.json and no timer between pulls."""
    watcher.state.pulls = [[], [], []]

    sleeps = _loop(watcher, tmp_path, stop_after=1)

    assert watcher.state.release_reads == 1
    assert watcher.state.acks == []
    assert watcher.state.pull_bodies == [{"maxMessages": 1000}] * 4
    assert sleeps == ["7"]


# The first pull runs out its deadline (curl's 28) and logs it; later calls go on.
TIMED_OUT_PULL_CURL = """#!/usr/bin/env bash
if [[ "$*" == *":pull"* && ! -f "$FAKE_PULL_TIMED_OUT" ]]; then
  echo "$*" >"$FAKE_PULL_TIMED_OUT"
  exit 28
fi
exec "$REAL_CURL" "$@"
"""


def test_a_pull_that_runs_out_its_deadline_is_asked_again_at_once(
    watcher: Watcher, tmp_path: Path
) -> None:
    """A held pull its deadline ended is an empty answer, so the wake still lands with
    no retry wait, while a stalled connection can no longer hold the agent forever."""
    bin_dir = Path(watcher.env["PATH"].split(":", 1)[0])
    (bin_dir / "curl").write_text(TIMED_OUT_PULL_CURL)
    (bin_dir / "curl").chmod(0o755)
    timed_out = tmp_path / "pull-timed-out"
    watcher.env["FAKE_PULL_TIMED_OUT"] = str(timed_out)
    watcher.state.pulls = [["wake-1"]]

    sleeps = _loop(watcher, tmp_path, stop_after=1)

    assert " --max-time 120 " in f" {timed_out.read_text()} "
    assert watcher.state.release_reads == 2
    assert watcher.state.acks == [["wake-1"]]
    # Only the pull the server failed (503, none left) waited.
    assert sleeps == ["7"]


def test_a_failed_read_is_made_again_after_the_retry_wait_without_a_wake(
    watcher: Watcher, tmp_path: Path
) -> None:
    """A read that failed (403 here) waits the retry interval and reads again, so a
    write announced while it failed is not lost."""
    watcher.state.release = json.dumps(RELEASE)
    watcher.state.refuse = True

    sleeps = _loop(watcher, tmp_path, stop_after=2)

    assert watcher.state.release_reads == 2
    assert watcher.state.pull_bodies == []
    assert sleeps == ["7", "7"]


def _released(watcher: Watcher, tmp_path: Path) -> None:
    """A release is set, so the start pass reads 200 and applies it."""
    watcher.state.release = json.dumps(RELEASE)


def _released_unhealthy(watcher: Watcher, tmp_path: Path) -> None:
    """A release whose web never answers ok: applied and reported failed."""
    watcher.state.release = json.dumps(RELEASE)
    watcher.state.health["web"] = 500


def _released_unreported(watcher: Watcher, tmp_path: Path) -> None:
    """A release applied healthy whose report Pub/Sub refuses."""
    watcher.state.release = json.dumps(RELEASE)
    watcher.state.refuse_reports = True


def _released_then_woken(watcher: Watcher, tmp_path: Path) -> None:
    """A release, then one wake whose read finds it unchanged (304)."""
    watcher.state.release = json.dumps(RELEASE)
    watcher.state.pulls = [["wake-1"]]


def _refused(watcher: Watcher, tmp_path: Path) -> None:
    """The bucket answers 403."""
    watcher.state.release = json.dumps(RELEASE)
    watcher.state.refuse = True


def _no_generation(watcher: Watcher, tmp_path: Path) -> None:
    """A 200 without x-goog-generation."""
    watcher.state.release = json.dumps(RELEASE)
    watcher.state.omit_generation = True


def _no_bucket(watcher: Watcher, tmp_path: Path) -> None:
    """A release.conf that names no bucket."""
    conf = tmp_path / "no-bucket.conf"
    text = Path(watcher.env["GE_RELEASE_CONF"]).read_text()
    conf.write_text(text.replace(f"GE_RELEASE_BUCKET={BUCKET}\n", ""))
    watcher.env["GE_RELEASE_CONF"] = str(conf)


@pytest.mark.parametrize(
    ("setup", "pulls_before_the_wait"),
    [
        (lambda w, p: None, 1),
        (_released, 1),
        (_released_unhealthy, 1),
        (_released_unreported, 0),
        (_released_then_woken, 2),
        (_refused, 0),
        (_no_generation, 0),
        (_no_bucket, 0),
    ],
    ids=[
        "404",
        "200 applied",
        "200 reported failed",
        "200 applied, report not published",
        "304",
        "403",
        "no generation",
        "no bucket",
    ],
)
def test_a_pass_runs_again_unless_its_read_finished(
    watcher: Watcher, tmp_path: Path, setup, pulls_before_the_wait: int
) -> None:
    """A finished read (200 applied or reported failed, 304, 404) with no report kept
    pulls next; any other waits the retry interval. A pull past the queue gets 503."""
    setup(watcher, tmp_path)

    sleeps = _loop(watcher, tmp_path, stop_after=1)

    assert len(watcher.state.pull_bodies) == pulls_before_the_wait
    assert sleeps == ["7"]


def test_a_vm_without_its_subscription_waits_the_retry_interval(
    watcher: Watcher, tmp_path: Path
) -> None:
    """Before Terraform names the subscription, the agent says so and waits."""
    del watcher.state.attributes["ge-release-changes"]

    sleeps = _loop(watcher, tmp_path, stop_after=1)

    assert watcher.state.release_reads == 1
    assert sleeps == ["7"]


def _unchanged(watcher: Watcher, tmp_path: Path) -> None:
    """A restart with release.conf and compose.yaml unchanged, as Deploy makes."""


def _new_compose(watcher: Watcher, tmp_path: Path) -> None:
    """The runtime install wrote a changed compose.yaml before its restart."""
    (watcher.root / "compose.yaml").write_text("name: ge\n# changed\n")


def _new_conf(watcher: Watcher, tmp_path: Path) -> None:
    """release.conf names another plugin-run region."""
    conf = Path(watcher.env["GE_RELEASE_CONF"])
    conf.write_text(conf.read_text().replace("REGION=us-east1", "REGION=us-central1"))


@pytest.mark.parametrize("service", ["control-plane", "web"])
def test_env_rotation_invalidates_the_healthy_generation_under_lock(
    watcher: Watcher, tmp_path: Path, service: str
) -> None:
    """Run the operator's env rotation locally and observe the pass lock at restart."""
    runbook = SCRIPT.parents[2] / "okf/runbooks/main-vm.md"
    section = runbook.read_text().split("Rewrite the control-plane env file", 1)[1]
    ssh = shlex.split(section.split("```", 2)[1])
    remote = shlex.split(ssh[ssh.index("--command") + 1])
    assert remote[:3] == ["sudo", "bash", "-c"]
    block = remote[3].replace("/etc/ge/", "./").replace("/run/", "./")
    block = block.replace("/opt/ge/", "./opt-ge/").replace("control-plane", service)
    functions, entry, _ = SCRIPT.read_text().rpartition('\nmain "$@"')
    assert entry
    stubs = """
generation=42
remember_healthy
resumed_generation
gcloud() { echo GE_SETTING=rotated; }
mv() { lock-probe; command mv "$@"; }
systemctl() { echo "$* $(lock-probe) $(resumed_generation)"; }
if ! command -v flock >/dev/null; then
  flock() { python3 -c 'import fcntl; fcntl.flock(9, fcntl.LOCK_EX)' 9<&9; }
fi
"""
    done = subprocess.run(
        ["bash", "-c", functions + stubs + block],
        cwd=tmp_path,
        env=watcher.env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert (tmp_path / f"{service}.env").read_text() == "GE_SETTING=rotated\n"
    assert done.stdout.splitlines() == [
        "42",
        "held",
        "restart --no-block ge-release held 0",
    ]


def _boot(watcher: Watcher, tmp_path: Path) -> None:
    """startup.sh's block that stops ge-release before a boot, run on this root."""
    text = (SCRIPT.parent / "startup.sh").read_text()
    start = "# Failed provisioning leaves releases stopped"
    block = start + text.split(start, 1)[1].split("\nif ! command -v docker", 1)[0]
    block = block.replace("/opt/ge/", f"{watcher.root}/").replace(
        "/run/", f"{tmp_path}/"
    )
    done = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", "systemctl() { :; }\n" + block],
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stderr


@pytest.mark.parametrize(
    ("between", "applied_again"),
    [(_unchanged, False), (_new_compose, True), (_new_conf, True), (_boot, True)],
    ids=["unchanged", "compose.yaml changed", "release.conf changed", "boot"],
)
def test_a_restart_applies_the_running_release_again_only_when_its_inputs_changed(
    watcher: Watcher, tmp_path: Path, between, applied_again: bool
) -> None:
    """A restart can resume a healthy generation while its saved inputs match."""
    watcher.state.release = json.dumps(RELEASE)
    watcher.once()
    between(watcher, tmp_path)

    watcher.once()

    times = 2 if applied_again else 1
    pulls = [call for call in watcher.docker_calls() if call.endswith(" pull")]
    assert pulls == [_compose(watcher.root, "pull")] * times
    assert watcher.state.reports == [f"{RELEASE['commit']} healthy"] * times


def test_a_restart_applies_a_release_whose_last_apply_failed_again(
    watcher: Watcher,
) -> None:
    """Only a healthy apply is recorded, so a restart still retries a failed one."""
    watcher.state.release = json.dumps(RELEASE)
    watcher.state.health["web"] = 500
    watcher.once()
    watcher.state.health["web"] = 200

    watcher.once()

    assert watcher.state.reports == [
        f"{RELEASE['commit']} failed:web",
        f"{RELEASE['commit']} healthy",
    ]


def test_a_report_that_cannot_be_published_is_logged_and_the_release_stands(
    watcher: Watcher,
) -> None:
    """The report is the deployer's answer; failing to send it leaves the release."""
    watcher.state.refuse_reports = True
    watcher.state.release = json.dumps(RELEASE)

    done = watcher.once()

    assert f"could not publish the report to {REPORT_TOPIC}" in done.stderr
    assert "image prune -af" in watcher.docker_calls()


def test_a_report_that_did_not_publish_is_sent_once_by_a_later_pass(
    watcher: Watcher,
) -> None:
    """The report is kept until Pub/Sub takes it, across a failed resend and Deploy's
    restart, so set-release.sh still gets its answer, once, with no second apply."""
    watcher.state.release = json.dumps(RELEASE)
    watcher.state.refuse_reports = True
    watcher.once()
    watcher.once()
    watcher.state.refuse_reports = False

    watcher.once()
    watcher.once()

    assert watcher.state.reports == [f"{RELEASE['commit']} healthy"]
    assert watcher.state.generations == ["1"]
    pulls = [call for call in watcher.docker_calls() if call.endswith(" pull")]
    assert pulls == [_compose(watcher.root, "pull")]


def test_a_kept_report_is_still_sent_after_a_newer_generations_report(
    watcher: Watcher,
) -> None:
    """Review (PR 4210): a newer generation's report is kept beside one a failed send
    left, so the Deploy waiting on the older generation still gets its answer."""
    watcher.state.refuse_reports = True
    watcher.state.release = json.dumps(RELEASE)
    watcher.once()
    watcher.state.release = json.dumps({**RELEASE, "commit": "7777777"})
    watcher.once()
    watcher.state.refuse_reports = False

    watcher.once()

    assert watcher.state.generations == ["1", "2"]
    assert watcher.state.reports == [
        f"{RELEASE['commit']} healthy",
        "7777777 healthy",
    ]


def test_restart_replays_only_unsent_batches(watcher: Watcher) -> None:
    """A refusal after a full Pub/Sub request leaves that suffix for the next pass."""
    generations = [str(1730000000000000 + n) for n in range(1001)]
    data = base64.b64encode(f"{RELEASE['commit']} healthy".encode()).decode()
    owed = watcher.root / "release.owed"
    with owed.open("w") as queue:
        for generation in generations:
            message = {
                "data": data,
                "attributes": {"vm": "main", "generation": generation},
            }
            print(
                json.dumps({"messages": [message]}, separators=(",", ":")), file=queue
            )
    watcher.state.refuse_generation = generations[-1]

    watcher.once()
    assert watcher.state.generations == generations[:-1]
    assert owed.exists()

    watcher.state.refuse_generation = None
    watcher.once()
    assert watcher.state.generations == generations
    assert not owed.exists()


def test_main_report_without_gnu_base64(watcher: Watcher, tmp_path: Path) -> None:
    """The agent must preserve report text on a host without GNU base64."""
    tool = tmp_path / "bin" / "base64"
    tool.write_text("#!/bin/sh\nexit 2\n")
    tool.chmod(0o755)
    watcher.state.release = "none"

    watcher.once()

    assert watcher.state.reports == ["none stopped"]


def test_a_kept_line_cut_short_is_skipped_and_the_whole_ones_are_sent(
    watcher: Watcher,
) -> None:
    """A keep that failed part way leaves a cut line, whose report went out once then,
    so a later pass sends the whole lines and drops the file."""
    kept = {
        "messages": [
            {
                "data": base64.b64encode(b"1111111 healthy").decode(),
                "attributes": {"vm": "main", "generation": "4"},
            }
        ]
    }
    owed = watcher.root / "release.owed"
    owed.write_text(json.dumps(kept) + '\n{"messages":[{"da')

    watcher.once()

    assert watcher.state.reports == ["1111111 healthy"]
    assert watcher.state.generations == ["4"]
    assert not owed.exists()


@pytest.mark.skipif(not Path("/dev/full").exists(), reason="Linux's /dev/full")
def test_a_report_that_cannot_be_kept_is_still_sent(watcher: Watcher) -> None:
    """A keep that fails (a full disk) leaves nothing for a later pass to resend, so the
    report goes out from the message it built."""
    (watcher.root / "release.owed").symlink_to("/dev/full")
    watcher.state.release = json.dumps(RELEASE)

    done = watcher.once()

    assert "could not keep the report" in done.stderr
    assert watcher.state.reports == [f"{RELEASE['commit']} healthy"]


def test_restart_cannot_resume_a_generation_with_a_report_only_in_memory(
    watcher: Watcher,
) -> None:
    """A restart must reread the release if its healthy report would be lost."""
    watcher.env.update(GE_SWAPS=" ", GE_HEALTH_TIMEOUT_SECONDS="0")
    (watcher.root / "release.owed").mkdir()
    functions, entry, _ = SCRIPT.read_text().rpartition('\nmain "$@"')
    assert entry
    run = """
docker() { return 0; }
healthy_within() { return 0; }
publish() { return 1; }
generation=42
apply "$1"
resumed_generation
"""
    done = subprocess.run(
        ["bash", "-c", functions + run, "bash", json.dumps(RELEASE)],
        env=watcher.env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "could not keep the report" in done.stderr
    assert done.stdout.splitlines() == [f"ge-release: {RELEASE['commit']} healthy", "0"]


@pytest.mark.skipif(not Path("/dev/full").exists(), reason="Linux's /dev/full")
def test_failed_append_and_publish_retry_without_another_apply(
    watcher: Watcher, tmp_path: Path
) -> None:
    """A report survives two refused sends and reaches Deploy without another pull."""
    watcher.env.update(
        GE_SWAPS=" ", GE_HEALTH_TIMEOUT_SECONDS="0", FAKE_SERVICES="api web"
    )
    (watcher.root / "release.owed").symlink_to("/dev/full")
    watcher.state.release = json.dumps(RELEASE)
    watcher.state.publish_failures = 2

    assert _loop(watcher, tmp_path, stop_after=3) == ["7", "7", "7"]

    assert watcher.state.reports == [f"{RELEASE['commit']} healthy"]
    assert watcher.state.generations == ["1"]
    assert len(watcher.state.pull_bodies) == 1
    assert watcher.docker_calls().count(_compose(watcher.root, "pull")) == 1


# A stalled endpoint: a call naming FAKE_STALL never answers unless --max-time ends it.
STALLING_CURL = """#!/usr/bin/env bash
if [[ "$*" == *"$FAKE_STALL"* ]]; then
  [[ " $* " != *" --max-time "* ]] || exit 28
  exec sleep 30
fi
exec "$REAL_CURL" "$@"
"""


@pytest.mark.parametrize(
    ("stalled", "logged"),
    [
        ("/attributes/ge-release-report-topic", "could not publish the report to"),
        ("/service-accounts/default/token", "no access token from the metadata server"),
        (":publish", f"could not publish the report to {REPORT_TOPIC}"),
        ("/o/release.json", "release.json answered HTTP 000"),
    ],
)
def test_a_request_that_stalls_under_the_lock_ends_at_its_deadline(
    watcher: Watcher, stalled: str, logged: str
) -> None:
    """set-release.sh waits on the pass lock to stop the agent, so no request a pass
    makes under it may wait without end."""
    bin_dir = Path(watcher.env["PATH"].split(":", 1)[0])
    (bin_dir / "curl").write_text(STALLING_CURL)
    (bin_dir / "curl").chmod(0o755)
    watcher.env["REAL_CURL"] = str(shutil.which("curl"))
    watcher.env["FAKE_STALL"] = stalled
    watcher.state.release = json.dumps(RELEASE)

    done = watcher.once(timeout=10)

    assert logged in done.stderr


def test_a_running_service_that_answers_is_ready_without_reading_its_log(
    watcher: Watcher,
) -> None:
    """After a failed scale-up the plain `up` keeps api and web running, whose logs
    may have dropped their ready lines; each answers, so it is ready."""
    watcher.env["FAKE_NEVER_SERVES"] = "api-old web-old"
    watcher.env["FAKE_DOCKER_FAIL"] = "--scale"
    watcher.state.release = json.dumps(RELEASE)

    watcher.once()

    assert watcher.state.reports == [f"{RELEASE['commit']} healthy"]
    assert _follow("api-old") not in watcher.docker_calls()
    assert _follow("web-old") not in watcher.docker_calls()


def test_a_lone_rollback_api_recovers_without_a_running_line(watcher: Watcher) -> None:
    """An older image supplies no marker even after its HTTP endpoint comes up."""
    watcher.env["FAKE_NO_RUNNING_LINE"] = "api-old api-new"
    watcher.env.update(
        GE_SWAPS="api=18001", GE_HEALTH_TIMEOUT_SECONDS="10", FAKE_SERVICES="api web"
    )
    watcher.state.unready_reads["api"] = 1
    watcher.state.release = json.dumps(RELEASE)

    watcher.once()

    assert "rm -f api-new" in watcher.docker_calls()
    assert "stop api-old" not in watcher.docker_calls()
    assert _follow("api-old") not in watcher.docker_calls()
    assert watcher.state.reports == [f"{RELEASE['commit']} healthy"]


def test_multiple_api_containers_must_each_log_readiness(
    watcher: Watcher,
) -> None:
    """Require both running lines before retrying a failed HTTP check."""
    watcher.env["FAKE_TWO_RUNNING"] = "api"
    watcher.env.update(
        GE_SWAPS="api=18001", GE_HEALTH_TIMEOUT_SECONDS="10", FAKE_SERVICES="api web"
    )
    watcher.state.unready_reads["api"] = 1
    watcher.state.release = json.dumps(RELEASE)

    watcher.once()

    assert _follow("api-old") in watcher.docker_calls()
    assert _follow("api-new") in watcher.docker_calls()
    assert _follow("web-old") not in watcher.docker_calls()
    assert watcher.state.reports == [f"{RELEASE['commit']} healthy"]


def test_a_new_api_that_never_serves_is_removed_and_recreated_as_before(
    watcher: Watcher,
) -> None:
    """An old api that does not share its port (one started before ge_api.serve) keeps
    the new one from binding, so it exits before its ready line and `up` replaces it."""
    watcher.env["FAKE_NEVER_SERVES"] = "api-new"
    watcher.state.release = json.dumps(RELEASE)

    done = watcher.once()

    scale = ("up", "-d", "--no-deps", "--no-recreate", "--scale", "api=2", "api")
    assert _normalize_catalog_exec(watcher.docker_calls()) == [
        _compose(watcher.root, "pull"),
        _compose(watcher.root, *scale),
        _follow("api-new"),
        "rm -f api-new",
        *_swapped(watcher.root, "web"),
        _compose(watcher.root, "up", "-d", "--remove-orphans"),
        _catalog_publish(),
        "image prune -af",
    ]
    assert "the new api did not serve :18001; recreating it instead" in done.stderr
    assert watcher.state.reports == [f"{RELEASE['commit']} healthy"]


def test_a_rollback_api_that_logs_startup_but_cannot_bind_keeps_the_old_one(
    watcher: Watcher,
) -> None:
    """Review (PR 4210): plain uvicorn (a rollback) logs its startup line before it
    binds, so one the old api keeps off the port fails after it; the old one stays."""
    watcher.env["FAKE_UNBOUND"] = "api-new"
    watcher.state.release = json.dumps(RELEASE)

    done = watcher.once()

    scale = ("up", "-d", "--no-deps", "--no-recreate", "--scale", "api=2", "api")
    assert _normalize_catalog_exec(watcher.docker_calls()) == [
        _compose(watcher.root, "pull"),
        _compose(watcher.root, *scale),
        _follow("api-new"),
        "rm -f api-new",
        *_swapped(watcher.root, "web"),
        _compose(watcher.root, "up", "-d", "--remove-orphans"),
        _catalog_publish(),
        "image prune -af",
    ]
    assert "the new api did not serve :18001; recreating it instead" in done.stderr


@pytest.mark.parametrize(
    ("variable", "value"),
    [("FAKE_NO_RUNNING_LINE", "api-new"), ("FAKE_DOCKER_FAIL", "top api-new")],
)
def test_a_new_api_without_its_running_line_or_pids_keeps_the_old_one(
    watcher: Watcher, variable: str, value: str
) -> None:
    """Review (PR 4210): only uvicorn's running line follows the listen on both paths,
    and binds() needs the new container's pids, so either missing keeps the old api."""
    watcher.env[variable] = value
    watcher.state.release = json.dumps(RELEASE)

    done = watcher.once()

    scale = ("up", "-d", "--no-deps", "--no-recreate", "--scale", "api=2", "api")
    assert _normalize_catalog_exec(watcher.docker_calls())[:4] == [
        _compose(watcher.root, "pull"),
        _compose(watcher.root, *scale),
        _follow("api-new"),
        "rm -f api-new",
    ]
    assert "stop api-old" not in watcher.docker_calls()
    assert "rm api-old" not in watcher.docker_calls()
    assert "the new api did not serve :18001; recreating it instead" in done.stderr


def test_a_log_follower_still_open_after_its_ready_line_is_stopped(
    watcher: Watcher, tmp_path: Path
) -> None:
    """A follow still open after the ready line is stopped by the agent."""
    followers = tmp_path / "followers"
    watcher.env["FAKE_FOLLOW_HOLDS"] = str(followers)
    watcher.state.release = json.dumps(RELEASE)

    watcher.once()

    pids = [int(pid) for pid in followers.read_text().split()]
    assert pids
    assert [pid for pid in pids if Path(f"/proc/{pid}").exists()] == []


def test_a_running_api_that_neither_answers_nor_logs_it_serves_fails_the_release(
    watcher: Watcher,
) -> None:
    """A lone API that stays unready through its deadline fails the release."""
    watcher.env["FAKE_NEVER_SERVES"] = "api-old"
    watcher.state.health["api"] = 503
    watcher.state.release = json.dumps(RELEASE)

    watcher.once()

    assert watcher.state.reports == [f"{RELEASE['commit']} failed:api"]


def test_a_service_with_nothing_running_is_left_to_the_plain_up(
    watcher: Watcher,
) -> None:
    """With no api or web running, nothing is swapped; the plain `up` starts them."""
    watcher.env["FAKE_RUNNING"] = "worker identity-sync"
    watcher.state.release = json.dumps(RELEASE)

    watcher.once()

    assert not any("--scale" in call for call in watcher.docker_calls())


def test_a_failing_inspect_leaves_the_release_to_the_plain_up(watcher: Watcher) -> None:
    """Review (pre-push): under `set -e` a failed readiness read must not kill it."""
    watcher.env["FAKE_DOCKER_FAIL"] = "api-new"
    watcher.state.release = json.dumps(RELEASE)

    watcher.once()

    calls = watcher.docker_calls()
    assert "rm -f api-new" in calls
    assert "stop api-old" not in calls
    assert watcher.state.reports == [f"{RELEASE['commit']} healthy"]


def test_two_running_containers_skip_the_swap(watcher: Watcher) -> None:
    """Review (PR 1427): a cut-short swap leaves two; stopping both drops the api."""
    watcher.env["FAKE_TWO_RUNNING"] = "api"
    watcher.state.release = json.dumps(RELEASE)

    watcher.once()

    calls = watcher.docker_calls()
    assert not any("--scale api=2" in call for call in calls)
    assert not any(call.startswith(("stop api", "rm api")) for call in calls)
    assert watcher.state.reports == [f"{RELEASE['commit']} healthy"]


def test_a_failed_catalog_publish_warns_without_failing_deployment(
    watcher: Watcher,
) -> None:
    """Catalog publication is non-gating: a failure warns and still reports healthy."""
    watcher.env["FAKE_DOCKER_FAIL"] = "ge_api.services.harness_catalog"
    watcher.state.release = json.dumps(RELEASE)

    done = watcher.once()

    assert (
        "harness catalog update failed; keeping last committed catalog" in done.stderr
    )
    assert watcher.state.reports == [f"{RELEASE['commit']} healthy"]
    assert _catalog_publish() in _normalize_catalog_exec(watcher.docker_calls())
    assert watcher.docker_calls().count("image prune -af") == 1


def test_catalog_publish_runs_after_health_and_before_reporting_healthy(
    watcher: Watcher,
) -> None:
    """Publication waits for a healthy release and finishes before reporting healthy."""
    bin_dir = Path(watcher.env["PATH"].split(":")[0])
    (bin_dir / "docker").write_text(
        FAKE_DOCKER.replace(
            'echo "$*" >>"$FAKE_DOCKER_LOG"\n',
            'echo "$*" >>"$FAKE_DOCKER_LOG"\n'
            '[[ " $* " == *" ge_api.services.harness_catalog "* ]] '
            '&& echo "catalog-published-marker"\n',
        )
    )
    watcher.state.release = json.dumps(RELEASE)

    done = watcher.once()

    lines = done.stdout.splitlines()
    assert lines.index("catalog-published-marker") < lines.index(
        f"ge-release: {RELEASE['commit']} healthy"
    )


def test_unhealthy_release_skips_catalog_publish(watcher: Watcher) -> None:
    """A release that fails health checks never publishes its catalog."""
    watcher.state.status["api"] = "degraded"
    watcher.state.release = json.dumps(RELEASE)

    watcher.once()

    assert watcher.state.reports == [f"{RELEASE['commit']} failed:api"]
    assert not any("harness_catalog" in call for call in watcher.docker_calls())


def test_an_intentional_rollback_publishes_the_selected_rollback_image(
    watcher: Watcher, tmp_path: Path
) -> None:
    """Rolling back publishes the catalog from the rolled-back control-plane image."""
    images_seen = tmp_path / "catalog-images.log"
    bin_dir = Path(watcher.env["PATH"].split(":")[0])
    (bin_dir / "docker").write_text(
        FAKE_DOCKER.replace(
            'echo "$*" >>"$FAKE_DOCKER_LOG"\n',
            'echo "$*" >>"$FAKE_DOCKER_LOG"\n'
            'if [[ " $* " == *" ge_api.services.harness_catalog "* ]]; then\n'
            f'  grep ^GE_CONTROL_PLANE_IMAGE= "{watcher.root}/deploy.env" '
            f'>>"{images_seen}"\n'
            "fi\n",
        )
    )
    old = {
        **RELEASE,
        "commit": "1111111",
        "control_plane": f"{REGISTRY}/control-plane@{OLD_DIGEST}",
        "web": f"{REGISTRY}/web@{OLD_DIGEST}",
    }
    watcher.state.release = json.dumps(RELEASE)
    watcher.once()
    watcher.state.release = json.dumps(old)
    watcher.once()

    assert images_seen.read_text().splitlines() == [
        f"GE_CONTROL_PLANE_IMAGE={RELEASE['control_plane']}",
        f"GE_CONTROL_PLANE_IMAGE={old['control_plane']}",
    ]
    assert watcher.state.reports == [f"{RELEASE['commit']} healthy", "1111111 healthy"]


def test_a_later_release_applies_normally_after_a_failed_catalog_publish(
    watcher: Watcher,
) -> None:
    """A timed-out or failed catalog step warns, reports healthy, prunes, and does
    not block a subsequent release generation."""
    watcher.env["FAKE_DOCKER_FAIL"] = "ge_api.services.harness_catalog"
    watcher.state.release = json.dumps(RELEASE)
    first = watcher.once()
    assert (
        "harness catalog update failed; keeping last committed catalog" in first.stderr
    )
    prunes_after_first = watcher.docker_calls().count("image prune -af")
    assert prunes_after_first == 1

    del watcher.env["FAKE_DOCKER_FAIL"]
    next_release = {**RELEASE, "commit": "2222222"}
    watcher.state.release = json.dumps(next_release)
    second = watcher.once()

    assert "harness catalog update failed" not in second.stderr
    assert watcher.docker_calls().count("image prune -af") == prunes_after_first + 1
    assert watcher.state.reports == [
        f"{RELEASE['commit']} healthy",
        "2222222 healthy",
    ]


@pytest.mark.parametrize("bad_timeout", ["0", "-5"])
def test_non_positive_health_timeout_skips_catalog_publish_with_warning(
    watcher: Watcher, bad_timeout: str
) -> None:
    """A zero or non-positive HEALTH_TIMEOUT would disable timeout; skip with a
    warning without failing deployment or launching an unbounded publisher."""
    watcher.env["GE_HEALTH_TIMEOUT_SECONDS"] = bad_timeout
    watcher.state.release = json.dumps(RELEASE)

    done = watcher.once()

    assert (
        f"skipping harness catalog update: HEALTH_TIMEOUT ({bad_timeout})"
        in done.stderr
    )
    assert not any("harness_catalog" in call for call in watcher.docker_calls())
    assert watcher.state.reports == [f"{RELEASE['commit']} healthy"]
    assert watcher.docker_calls().count("image prune -af") == 1


def test_two_slot_overlap_targets_only_selected_image_container(
    watcher: Watcher,
) -> None:
    """When swap leaves an older api container alongside the new one, exec targets
    only the container ID running the selected control_plane image."""
    old_image = f"{REGISTRY}/control-plane@{OLD_DIGEST}"
    watcher.env["FAKE_API_CONTAINERS"] = " ".join(
        [
            f"api-old|running|ge|api|False|{old_image}",
            f"api-new|running|ge|api|False|{RELEASE['control_plane']}",
        ]
    )
    watcher.state.release = json.dumps(RELEASE)

    done = watcher.once()

    assert "no unique running api container" not in done.stderr
    calls = _normalize_catalog_exec(watcher.docker_calls())
    assert _catalog_publish(target="api-new") in calls
    assert not any("api-old sh -c" in call for call in calls)
    assert watcher.state.reports == [f"{RELEASE['commit']} healthy"]


def test_container_selection_enforces_status_project_service_oneoff_and_ancestor(
    watcher: Watcher,
) -> None:
    """Selection excludes exited, other-project, non-api, oneoff, and stale-image
    containers, targeting only the one matching all five filters."""
    img = RELEASE["control_plane"]
    old_img = f"{REGISTRY}/control-plane@{OLD_DIGEST}"
    watcher.env["FAKE_API_CONTAINERS"] = " ".join(
        [
            f"api-exited|exited|ge|api|False|{img}",
            f"api-other-proj|running|other|api|False|{img}",
            f"worker-same-img|running|ge|worker|False|{img}",
            f"api-oneoff|running|ge|api|True|{img}",
            f"api-stale|running|ge|api|False|{old_img}",
            f"api-match|running|ge|api|False|{img}",
        ]
    )
    watcher.state.release = json.dumps(RELEASE)

    done = watcher.once()

    assert "no unique running api container" not in done.stderr
    calls = _normalize_catalog_exec(watcher.docker_calls())
    assert _catalog_publish(target="api-match") in calls
    for rejected in (
        "api-exited",
        "api-other-proj",
        "worker-same-img",
        "api-oneoff",
        "api-stale",
    ):
        assert not any(f"exec {rejected} " in call for call in calls)


@pytest.mark.parametrize(
    "containers",
    [
        f"api-old|running|ge|api|False|{REGISTRY}/control-plane@{OLD_DIGEST}",
        " ".join(
            [
                f"api-1|running|ge|api|False|{RELEASE['control_plane']}",
                f"api-2|running|ge|api|False|{RELEASE['control_plane']}",
            ]
        ),
        f"api-oneoff|running|ge|api|True|{RELEASE['control_plane']}",
        f"worker-only|running|ge|worker|False|{RELEASE['control_plane']}",
        f"other-proj|running|other|api|False|{RELEASE['control_plane']}",
        "",
    ],
)
def test_missing_stale_or_ambiguous_api_containers_skip_exec_with_warning(
    watcher: Watcher, containers: str
) -> None:
    """With zero or multiple matching running api containers, warn and skip without
    guessing a slot or invoking a wrong image."""
    watcher.env["FAKE_API_CONTAINERS"] = containers
    watcher.state.release = json.dumps(RELEASE)

    done = watcher.once()

    assert "no unique running api container for selected image" in done.stderr
    assert not any(call.startswith("exec ") for call in watcher.docker_calls())
    assert watcher.state.reports == [f"{RELEASE['commit']} healthy"]
    assert watcher.docker_calls().count("image prune -af") == 1


@pytest.mark.parametrize(
    "stall_env", ["FAKE_DOCKER_PS_STALL", "FAKE_DOCKER_EXEC_STALL"]
)
def test_host_timeout_kills_process_group_and_child_holding_stderr(
    watcher: Watcher, stall_env: str
) -> None:
    """Host timeout runs without --foreground so a stalled selection or exec plus
    any spawned child inheriting stderr are killed together within HEALTH_TIMEOUT."""
    watcher.env[stall_env] = "1"
    watcher.env["FAKE_TIMEOUT_OVERRIDE_SECONDS"] = "0.25"
    watcher.state.release = json.dumps(RELEASE)

    # A survivor holds stderr open for 30 s. A killed orphan can still have a PID.
    done = watcher.once(timeout=10)

    assert (
        "harness catalog update failed; keeping last committed catalog" in done.stderr
    )
    match = re.search(r"CHILD_PID=(\d+)", done.stderr)
    assert match, f"expected child pid marker in stderr: {done.stderr!r}"
    assert watcher.state.reports == [f"{RELEASE['commit']} healthy"]
    assert watcher.docker_calls().count("image prune -af") == 1
    timeout_lines = Path(watcher.env["FAKE_TIMEOUT_LOG"]).read_text().splitlines()
    assert [line for line in timeout_lines if line.endswith("cmd=bash")] == [
        "foreground=False dur=1s cmd=bash"
    ]


@pytest.mark.parametrize("offset", [0, -5])
def test_in_container_shared_expiry_exits_124_without_launching_python_when_expired(
    tmp_path: Path, offset: int
) -> None:
    """Zero or negative remaining time exits 124 before python ever launches."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    marker = tmp_path / "python-ran"
    (bin_dir / "python").write_text(f"#!/bin/sh\ntouch {marker}\n")
    (bin_dir / "python").chmod(0o755)
    deadline = int(time.time()) + offset

    done = subprocess.run(
        ["sh", "-c", _IN_CONTAINER_CMD, "sh", str(deadline), "120"],
        env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )

    assert done.returncode == 124
    assert not marker.exists()


def test_in_container_shared_expiry_caps_remaining_to_budget_on_clock_step(
    tmp_path: Path,
) -> None:
    """If wall clock steps backward, remaining seconds are capped at HEALTH_TIMEOUT."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    logged = tmp_path / "timeout-args"
    (bin_dir / "timeout").write_text(f"#!/bin/sh\nprintf '%s\\n' \"$@\" > {logged}\n")
    (bin_dir / "timeout").chmod(0o755)
    far_future = int(time.time()) + 9999

    done = subprocess.run(
        ["sh", "-c", _IN_CONTAINER_CMD, "sh", str(far_future), "15"],
        env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )

    assert done.returncode == 0
    assert logged.read_text().splitlines() == [
        "--foreground",
        "--signal=KILL",
        "15s",
        "python",
        "-m",
        "ge_api.services.harness_catalog",
    ]
