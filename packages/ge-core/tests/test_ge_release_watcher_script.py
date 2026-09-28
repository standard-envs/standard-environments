"""infra/main-vm/ge-release.sh against a fake metadata server and a fake `docker`."""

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

import pytest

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

SERVICES = "cloud-sql-proxy api worker identity-sync web"

# `docker compose` as the watcher calls it: lifecycle verbs are logged, `config`
# and `ps` answer from FAKE_SERVICES / FAKE_RUNNING, FAKE_DOCKER_FAIL fails a verb.
FAKE_DOCKER = """#!/usr/bin/env bash
case " $* " in
  *" config --services "*) printf '%s\\n' $FAKE_SERVICES; exit 0 ;;
  *" ps --services --status running "*)
    printf '%s\\n' ${FAKE_RUNNING-$FAKE_SERVICES}; exit 0 ;;
esac
echo "$*" >>"$FAKE_DOCKER_LOG"
[[ -z "${FAKE_DOCKER_FAIL:-}" || " $* " != *" $FAKE_DOCKER_FAIL "* ]]
"""


@dataclass
class Metadata:
    """Instance metadata and the guest attributes the watcher writes. Only
    `ge-release` is read at release time; the rest the deployer could rewrite."""

    release: str | None = None
    health: dict[str, int] = field(default_factory=lambda: {"api": 200, "web": 200})
    status: dict[str, str] = field(default_factory=lambda: {"api": "ok", "web": "ok"})
    release_polls: int = 0
    reports: list[str] = field(default_factory=list)
    sums: list[str] = field(default_factory=list)
    attributes: dict[str, str] = field(
        default_factory=lambda: {
            "ge-registry-host": "us-east1-docker.pkg.dev",
            "ge-cloud-sql-instance": f"{PROJECT}:us-east1:ge-dev-pg",
            "ge-temporal-endpoint": "10.122.0.2:7233",
            "ge-compose": "name: ge\n",
        }
    )


def _handler(state: Metadata) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: object) -> None:
            pass

        def _send(self, status: int, body: str = "", etag: str | None = None) -> None:
            self.send_response(status)
            if etag:
                self.send_header("ETag", etag)
            self.end_headers()
            self.wfile.write(body.encode())

        def do_GET(self) -> None:
            path = self.path.split("?")[0]
            if path.startswith("/health/"):
                name = path.removeprefix("/health/")
                body = json.dumps({"status": state.status[name]}, separators=(",", ":"))
                self._send(state.health[name], body)
                return
            if self.headers.get("Metadata-Flavor") != "Google":
                self._send(403)
                return
            prefix = "/computeMetadata/v1/"
            key = path.removeprefix(prefix)
            if key == "project/project-id":
                self._send(200, PROJECT)
            elif key == "instance/attributes/ge-release":
                state.release_polls += 1
                if state.release is None:
                    self._send(404)
                    return
                etag = str(abs(hash(state.release)))
                # wait_for_change on an unchanged value holds, then answers the same.
                if f"last_etag={etag}" in self.path:
                    time.sleep(0.3)
                self._send(200, state.release, etag=etag)
            elif key.startswith("instance/attributes/"):
                value = state.attributes.get(key.removeprefix("instance/attributes/"))
                self._send(404) if value is None else self._send(200, value)
            else:
                self._send(404)

        def do_PUT(self) -> None:
            if self.headers.get("Metadata-Flavor") != "Google":
                self._send(403)
                return
            key = self.path.removeprefix(
                "/computeMetadata/v1/instance/guest-attributes/"
            )
            written = {"ge/release": state.reports, "ge/release-sum": state.sums}[key]
            written.append(
                self.rfile.read(int(self.headers["Content-Length"])).decode()
            )
            self._send(200)

    return Handler


@dataclass
class Watcher:
    state: Metadata
    root: Path
    docker_log: Path
    env: dict[str, str]

    def once(self) -> None:
        done = subprocess.run(
            ["bash", str(SCRIPT), "--once"],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert done.returncode == 0, done.stderr

    def docker_calls(self) -> list[str]:
        if not self.docker_log.exists():
            return []
        return self.docker_log.read_text().splitlines()

    def deploy_env(self, name: str = "deploy.env") -> dict[str, str]:
        lines = (self.root / name).read_text().splitlines()
        return dict(line.split("=", 1) for line in lines)


@pytest.fixture
def watcher(tmp_path: Path) -> Iterator[Watcher]:
    state = Metadata()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(state))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "docker").write_text(FAKE_DOCKER)
    (bin_dir / "docker").chmod(0o755)
    root = tmp_path / "opt-ge"
    root.mkdir()
    # What startup.sh writes at boot from Terraform's metadata.
    (root / "compose.yaml").write_text("name: ge\n")
    conf = tmp_path / "release.conf"
    conf.write_text(
        f"GE_REGISTRY={REGISTRY}\n"
        f"GE_CLOUD_SQL_INSTANCE={PROJECT}:us-east1:ge-dev-pg\n"
        "GE_TEMPORAL_ENDPOINT=10.122.0.2:7233\n"
    )
    docker_log = tmp_path / "docker.log"
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "FAKE_DOCKER_LOG": str(docker_log),
        "GE_METADATA_URL": f"{base}/computeMetadata/v1",
        "GE_ROOT": str(root),
        "GE_RELEASE_CONF": str(conf),
        "GE_HEALTH_TIMEOUT_SECONDS": "1",
        "GE_HEALTH_CHECKS": f"api={base}/health/api web={base}/health/web",
        "FAKE_SERVICES": SERVICES,
    }
    yield Watcher(state, root, docker_log, env)
    server.shutdown()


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
    }
    assert (watcher.root / "deploy.env").stat().st_mode & 0o777 == 0o600
    assert (watcher.root / "compose.yaml").read_text() == "name: ge\n"
    assert watcher.docker_calls() == [
        _compose(watcher.root, "pull"),
        _compose(watcher.root, "up", "-d", "--remove-orphans"),
    ]
    assert watcher.state.reports == [f"{RELEASE['commit']} healthy"]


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
        f"{RELEASE['commit']} refused:{image} is not a digest in {REGISTRY}"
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
    watcher.state.release = "none:2026-09-28T21:00:00Z"

    watcher.once()

    downs = [call for call in watcher.docker_calls() if call.endswith(" down")]
    assert downs == [_compose(watcher.root, "down")] * 2
    assert watcher.state.reports[-2:] == ["7777777 failed:up", "none stopped"]


def test_an_unset_release_does_nothing(watcher: Watcher) -> None:
    watcher.once()

    assert watcher.docker_calls() == []
    assert watcher.state.reports == []


def test_each_report_names_the_value_it_answers(watcher: Watcher) -> None:
    """set-release.sh waits on ge/release-sum, not on the report text."""
    watcher.state.release = json.dumps(RELEASE)
    watcher.once()
    watcher.state.release = "none"
    watcher.once()

    cksum = [
        subprocess.run(
            ["cksum"], input=value, capture_output=True, text=True, check=True
        ).stdout.split()[0]
        for value in (json.dumps(RELEASE), "none")
    ]
    assert watcher.state.sums == cksum


def test_metadata_the_deployer_can_rewrite_never_widens_a_release(
    watcher: Watcher,
) -> None:
    """Review #1: setMetadata covers every key, so a deploy token that also sets
    ge-registry-host and ge-compose must not get its registry or compose file run."""
    watcher.state.attributes["ge-registry-host"] = "evil.example"
    watcher.state.attributes["ge-compose"] = "services: {pwn: {privileged: true}}\n"
    foreign = f"evil.example/{PROJECT}/ge/control-plane@{DIGEST}"
    watcher.state.release = json.dumps({**RELEASE, "control_plane": foreign})

    watcher.once()
    watcher.state.release = json.dumps(RELEASE)
    watcher.once()

    assert watcher.state.reports == [
        f"{RELEASE['commit']} refused:control_plane is not a digest in {REGISTRY}",
        f"{RELEASE['commit']} healthy",
    ]
    assert (watcher.root / "compose.yaml").read_text() == "name: ge\n"


def test_a_missing_boot_config_fails_the_release_without_running_it(
    watcher: Watcher, tmp_path: Path
) -> None:
    watcher.env["GE_RELEASE_CONF"] = str(tmp_path / "absent.conf")
    watcher.state.release = json.dumps(RELEASE)

    watcher.once()

    assert watcher.docker_calls() == []
    assert watcher.state.reports == [f"{RELEASE['commit']} failed:config"]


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
    watcher.state.release = "none:2026-09-28T20:00:00Z"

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


def test_a_worker_that_is_not_running_fails_the_release(watcher: Watcher) -> None:
    watcher.env["FAKE_RUNNING"] = "cloud-sql-proxy api identity-sync web"
    watcher.state.release = json.dumps(RELEASE)

    watcher.once()

    assert watcher.state.reports == [f"{RELEASE['commit']} failed:worker"]


def test_a_retry_of_the_same_commit_keeps_the_release_before_it(
    watcher: Watcher,
) -> None:
    """Review #1: the rollback record must survive set-release.sh's retry."""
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
    watcher.state.release = json.dumps({**RELEASE, "retry": "2026-09-28T20:00:00Z"})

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


def test_the_loop_applies_a_release_once_while_it_is_unchanged(
    watcher: Watcher,
) -> None:
    """Each long poll on an unchanged value returns the same ETag; the watcher
    must not pull and restart the stack again for it."""
    watcher.state.release = json.dumps(RELEASE)
    loop = subprocess.Popen(
        ["bash", str(SCRIPT)],
        env=watcher.env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        time.sleep(3)
    finally:
        loop.terminate()
        loop.wait(timeout=10)

    assert watcher.docker_calls() == [
        _compose(watcher.root, "pull"),
        _compose(watcher.root, "up", "-d", "--remove-orphans"),
    ]
    assert watcher.state.reports == [f"{RELEASE['commit']} healthy"]
    assert watcher.state.release_polls >= 3


def test_the_loop_waits_between_polls_while_no_release_is_set(
    watcher: Watcher,
) -> None:
    loop = subprocess.Popen(
        ["bash", str(SCRIPT)],
        env=watcher.env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        time.sleep(2)
    finally:
        loop.terminate()
        loop.wait(timeout=10)

    assert watcher.state.release_polls == 1
