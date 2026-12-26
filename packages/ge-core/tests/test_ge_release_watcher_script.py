"""infra/main-vm/ge-release.sh against a fake metadata server and a fake `docker`."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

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
# `<service>-new` a scale-up started.
FAKE_DOCKER = """#!/usr/bin/env bash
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

# `ss -Hltn "sport = :<port>"` for a GE_SWAPS port: the old container's listener, plus
# one per scale-up of its service not yet matched by a stop of the old container.
FAKE_SS = """#!/usr/bin/env bash
port="${!#}" port="${port##*:}" service=""
for pair in $GE_SWAPS; do [[ "${pair#*=}" == "$port" ]] && service="${pair%%=*}"; done
ups=$(grep -c -- "--scale $service=2 $service" "$FAKE_DOCKER_LOG" 2>/dev/null || true)
stops=$(grep -cx "stop $service-old" "$FAKE_DOCKER_LOG" 2>/dev/null || true)
[[ " ${FAKE_NEVER_LISTENS:-} " == *" $service "* ]] && ups=0
for _ in $(seq 1 $((1 + ${ups:-0} - ${stops:-0}))); do
  echo "LISTEN 0 2048 127.0.0.1:$port 0.0.0.0:*"
done
"""

BUCKET = f"{PROJECT}-main-vm-release"
TOKEN = "ya29.fake-runtime-token"


@dataclass
class Vm:
    """The VM's view of GCP: the metadata server (token, guest attributes) and the
    release object in its bucket. Each write of `release` is a new generation."""

    generation: int = 0
    release: str | None = None
    health: dict[str, int] = field(default_factory=lambda: {"api": 200, "web": 200})
    status: dict[str, str] = field(default_factory=lambda: {"api": "ok", "web": "ok"})
    release_polls: int = 0
    refuse: bool = False
    omit_generation: bool = False
    reports: list[str] = field(default_factory=list)
    generations: list[str] = field(default_factory=list)
    attributes: dict[str, str] = field(
        default_factory=lambda: {
            "ge-registry-host": "us-east1-docker.pkg.dev",
            "ge-compose": "name: ge\n",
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
            state.release_polls += 1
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

        def do_PUT(self) -> None:
            if self.headers.get("Metadata-Flavor") != "Google":
                self._send(403)
                return
            key = self.path.removeprefix(
                "/computeMetadata/v1/instance/guest-attributes/"
            )
            written = {
                "ge/release": state.reports,
                "ge/release-generation": state.generations,
            }[key]
            written.append(
                self.rfile.read(int(self.headers["Content-Length"])).decode()
            )
            self._send(200)

    return Handler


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


@pytest.fixture
def watcher(tmp_path: Path) -> Iterator[Watcher]:
    """Fake metadata/storage server; BASH_ENV replaces the external sleep."""
    state = Vm()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(state))
    stop, thread = start_http_server(server)
    base = f"http://127.0.0.1:{server.server_address[1]}"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "docker").write_text(FAKE_DOCKER)
    (bin_dir / "docker").chmod(0o755)
    (bin_dir / "ss").write_text(FAKE_SS)
    (bin_dir / "ss").chmod(0o755)
    (bin_dir / "timeout").write_text(f"#!{sys.executable}\n{FAKE_TIMEOUT}")
    (bin_dir / "timeout").chmod(0o755)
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
        "GE_RELEASE_POLL_SECONDS": "0.2",
        "GE_ROOT": str(root),
        "GE_RELEASE_CONF": str(conf),
        "GE_HEALTH_TIMEOUT_SECONDS": "1",
        "GE_RELEASE_SETTLE_SECONDS": "0",
        "GE_HEALTH_CHECKS": f"api={base}/health/api web={base}/health/web",
        "FAKE_SERVICES": SERVICES,
        "GE_SWAPS": "api=18001 web=13000",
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


def _swapped(root: Path, *services: str) -> list[str]:
    """The calls that start each service's new container before removing the old one."""
    calls = []
    for service in services:
        scale = ("up", "-d", "--no-deps", "--no-recreate", "--scale", f"{service}=2")
        calls += [
            _compose(root, *scale, service),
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
    assert timeout_lines == ["foreground=False dur=1s cmd=bash"]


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
    """set-release.sh waits on ge/release-generation, not on the report text."""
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


def test_a_boot_config_without_a_bucket_polls_nothing(
    watcher: Watcher, tmp_path: Path
) -> None:
    watcher.env["GE_RELEASE_CONF"] = str(tmp_path / "absent.conf")
    watcher.state.release = json.dumps(RELEASE)

    done = watcher.once()

    assert watcher.state.release_polls == 0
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
    """Without x-goog-generation the next poll could not answer 304, and the stack
    would be pulled and restarted on every poll."""
    watcher.state.release = json.dumps(RELEASE)
    watcher.state.omit_generation = True

    done = watcher.once()

    assert watcher.docker_calls() == []
    assert watcher.state.reports == []
    assert "no x-goog-generation" in done.stderr


def test_the_loop_applies_a_release_once_while_it_is_unchanged(
    watcher: Watcher, tmp_path: Path
) -> None:
    """Each poll of an unchanged generation answers 304; the watcher must not
    pull and restart the stack again for it."""
    watcher.state.release = json.dumps(RELEASE)
    sleeps = tmp_path / "sleeps"
    sleep_env = tmp_path / "loop-unchanged-env.sh"
    sleep_env.write_text(
        f'sleep() {{\n  if [ "$1" = "$GE_RELEASE_POLL_SECONDS" ]; then\n'
        f'    echo "$1" >> "{sleeps}"\n'
        f'    if [ "$(wc -l < "{sleeps}")" -ge 3 ]; then exit 0; fi\n'
        f"  else\n"
        f"    SECONDS=$((SECONDS + 2))\n"
        f"  fi\n}}\n"
    )
    done = subprocess.run(
        ["bash", str(SCRIPT)],
        env={**watcher.env, "BASH_ENV": str(sleep_env)},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert done.returncode == 0, done.stderr

    assert _normalize_catalog_exec(watcher.docker_calls()) == [
        _compose(watcher.root, "pull"),
        *_swapped(watcher.root, "api", "web"),
        _compose(watcher.root, "up", "-d", "--remove-orphans"),
        _catalog_publish(),
        "image prune -af",
    ]
    assert watcher.state.reports == [f"{RELEASE['commit']} healthy"]
    assert watcher.state.release_polls >= 3


def test_the_loop_waits_its_poll_interval_while_no_release_is_set(
    watcher: Watcher, tmp_path: Path
) -> None:
    """With no release set, each loop iteration polls once and sleeps POLL."""
    sleeps = tmp_path / "sleeps"
    sleep_env = tmp_path / "loop-interval-env.sh"
    sleep_env.write_text(f'sleep() {{\n  echo "$1" >> "{sleeps}"\n  exit 0\n}}\n')
    done = subprocess.run(
        ["bash", str(SCRIPT)],
        env={
            **watcher.env,
            "BASH_ENV": str(sleep_env),
            "GE_RELEASE_POLL_SECONDS": "5",
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert done.returncode == 0, done.stderr

    assert watcher.state.release_polls == 1
    assert sleeps.read_text().splitlines() == ["5"]


def test_a_new_api_that_never_listens_is_removed_and_recreated_as_before(
    watcher: Watcher,
) -> None:
    """An old api that does not share its port (one started before ge_api.serve) keeps
    the new one from listening; the release drops it and the plain `up` recreates."""
    watcher.env["FAKE_NEVER_LISTENS"] = "api"
    watcher.state.release = json.dumps(RELEASE)

    done = watcher.once()

    scale = ("up", "-d", "--no-deps", "--no-recreate", "--scale", "api=2", "api")
    assert _normalize_catalog_exec(watcher.docker_calls()) == [
        _compose(watcher.root, "pull"),
        _compose(watcher.root, *scale),
        "rm -f api-new",
        *_swapped(watcher.root, "web"),
        _compose(watcher.root, "up", "-d", "--remove-orphans"),
        _catalog_publish(),
        "image prune -af",
    ]
    assert "the new api did not listen on :18001" in done.stderr
    assert watcher.state.reports == [f"{RELEASE['commit']} healthy"]


def test_a_service_with_nothing_running_is_left_to_the_plain_up(
    watcher: Watcher,
) -> None:
    """With no api or web running, nothing is swapped; the plain `up` starts them."""
    watcher.env["FAKE_RUNNING"] = "worker identity-sync"
    watcher.state.release = json.dumps(RELEASE)

    watcher.once()

    assert not any("--scale" in call for call in watcher.docker_calls())


def test_a_failing_ss_leaves_the_release_to_the_plain_up(watcher: Watcher) -> None:
    """Review (pre-push): under `set -e` a failing `ss` used to kill the watcher."""
    (Path(watcher.env["PATH"].split(":")[0]) / "ss").write_text("#!/bin/sh\nexit 1\n")
    watcher.state.release = json.dumps(RELEASE)

    watcher.once()

    assert not any("--scale" in call for call in watcher.docker_calls())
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
    assert timeout_lines == ["foreground=False dur=1s cmd=bash"]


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
