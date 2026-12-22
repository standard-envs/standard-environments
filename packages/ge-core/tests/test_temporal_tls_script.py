"""infra/temporal/tls.sh against a fake `gcloud` whose secrets live in a temp dir."""

from __future__ import annotations

import os
import socket
import ssl
import subprocess
import threading
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "infra" / "temporal" / "tls.sh"
PREFIX = "ge-dev-temporal-tls"

# `gcloud secrets versions {list,add,access}`, `describe` and `update` as tls.sh
# calls them; each secret's etag and tls_init annotation live in FAKE_META.
FAKE_GCLOUD = """#!/usr/bin/env bash
set -euo pipefail
store="$FAKE_SECRETS" meta="$FAKE_META"
case "$2 $3" in
  "versions list") [[ -f "$store/.denied" ]] && exit 1
    [[ -f "$store/$4" ]] && echo 1 || true ;;
  "versions add") if [[ "$4" == "${FAKE_FAIL_ADD:-}" ]]; then exit 1; fi
    # A whole second init runs while this one is about to write $4.
    if [[ "$4" == "${FAKE_INTERLEAVE_AT:-}" ]]; then
      code=0
      FAKE_INTERLEAVE_AT= FAKE_RUN=second bash "$FAKE_SCRIPT" init \\
        >"$meta/second.out" 2>"$meta/second.err" || code=$?
      echo "$code" >"$meta/second.code"
    fi
    echo "${FAKE_RUN:-first} $4" >>"$meta/adds"
    if [[ "$4" == "${FAKE_FAIL_DESCRIBE_AFTER_ADD:-}" ]]; then
      touch "$meta/fail-describe"
    fi
    last="${*: -1}"; cp "${last#--data-file=}" "$store/$4" ;;
  "versions access") cat "$store/$6" ;;
  "describe "*) if [[ -e "$meta/fail-describe" ]]; then
      echo "ERROR: describe unavailable" >&2
      exit 1
    fi
    etag="$(cat "$meta/$3.etag" 2>/dev/null || echo 0)"
    printf '"%s"\\t%s\\n' "$etag" "$(cat "$meta/$3.holder" 2>/dev/null || true)"
    # Another run takes the lock right after this run read it free.
    if [[ -n "${FAKE_TAKEN_BY:-}" && ! -f "$meta/$3.holder" ]]; then
      printf '%s' "$FAKE_TAKEN_BY" >"$meta/$3.holder"
      echo $((etag + 1)) >"$meta/$3.etag"
    fi ;;
  "update "*) etag="$(cat "$meta/$3.etag" 2>/dev/null || echo 0)"
    for arg in "$@"; do
      if [[ "$arg" == --etag=* && "${arg#--etag=}" != "\\"$etag\\"" ]]; then
        echo "FAILED_PRECONDITION: etag mismatch" >&2
        exit 1
      fi
    done
    if [[ -n "${FAKE_FAIL_REMOVE:-}" ]]; then
      for arg in "$@"; do
        if [[ "$arg" == --remove-annotations=tls_init ]]; then
          echo "FAILED_PRECONDITION: injected remove failure" >&2
          exit 1
        fi
      done
    fi
    for arg in "$@"; do
      case "$arg" in
        --update-annotations=tls_init=*) value="${arg#--update-annotations=tls_init=}"
          printf '%s' "$value" >"$meta/$3.holder"; echo "$value" >>"$meta/taken" ;;
        --remove-annotations=tls_init) rm -f "$meta/$3.holder" ;;
      esac
    done
    echo $((etag + 1)) >"$meta/$3.etag" ;;
esac
"""


@pytest.fixture
def run(tmp_path: Path):
    store, meta = tmp_path / "secrets", tmp_path / "meta"
    store.mkdir()
    meta.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "gcloud").write_text(FAKE_GCLOUD)
    (bin_dir / "gcloud").chmod(0o755)
    env = {
        **os.environ,
        "HOME": str(tmp_path / "home"),
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "FAKE_SECRETS": str(store),
        "FAKE_META": str(meta),
        "FAKE_SCRIPT": str(SCRIPT),
        "PROJECT": "p",
        "TLS_SECRET_PREFIX": PREFIX,
    }

    def _raw(*args: str, **fake: str) -> subprocess.CompletedProcess[str]:
        """Run tls.sh with `args`, and `fake` added to the fake gcloud's environment."""
        return subprocess.run(
            ["bash", str(SCRIPT), *args],
            env={**env, **fake},
            capture_output=True,
            text=True,
        )

    def _run(*args: str, ok: bool = True, **fake: str) -> str:
        """Run tls.sh, check it exits as `ok` says, and return its stdout."""
        done = _raw(*args, **fake)
        assert (done.returncode == 0) is ok, done.stderr
        return done.stdout

    _run.raw = _raw  # type: ignore[attr-defined]
    _run.store = store  # type: ignore[attr-defined]
    _run.meta = meta  # type: ignore[attr-defined]
    _run.work_root = tmp_path / "home" / ".cache" / "ge-ops"  # type: ignore[attr-defined]
    _run.env = env  # type: ignore[attr-defined]
    return _run


def _client(ca: Path) -> ssl.SSLContext:
    """A client that trusts *ca* and speaks TLS 1.2 or later."""
    context = ssl.create_default_context(cafile=ca)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    return context


def _handshake(server_dir: Path, client: ssl.SSLContext) -> None:
    """Accept one connection with the server certificate, requiring a client cert."""
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(server_dir / "server.pem", server_dir / "server-key.pem")
    server.load_verify_locations(server_dir / "ca.pem")
    server.verify_mode = ssl.CERT_REQUIRED
    listener = socket.create_server(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    errors: list[BaseException] = []

    def serve() -> None:
        conn, _ = listener.accept()
        try:
            with server.wrap_socket(conn, server_side=True) as tls:
                tls.recv(1)
        except (ssl.SSLError, OSError) as error:
            errors.append(error)

    thread = threading.Thread(target=serve)
    thread.start()
    try:
        with (
            socket.create_connection(("127.0.0.1", port)) as raw,
            client.wrap_socket(raw, server_hostname="ge-temporal") as tls,
        ):
            tls.sendall(b"x")
            tls.recv(1)
    finally:
        thread.join(timeout=5)
        listener.close()
    if errors:
        raise errors[0]


def _dead_pid() -> int:
    """The pid of a process that has already exited."""
    finished = subprocess.Popen(["true"])
    finished.wait()
    return finished.pid


def test_key_material_an_interrupted_run_left_is_removed_by_the_next(run) -> None:
    """A run killed before its exit trap leaves the CA key in its work folder. The next
    run clears a folder whose owner is gone, however new, and leaves one whose owner
    is still running, however old."""
    stale = run.work_root / f"tls.{_dead_pid()}.stale"
    live = run.work_root / f"tls.{os.getpid()}.live"
    recycled = run.work_root / f"tls.{os.getpid()}.recycled"
    for folder in (stale, live, recycled):
        folder.mkdir(parents=True)
        (folder / "ca-key.pem").write_text("key")
    two_hours_ago, two_days_ago = time.time() - 7200, time.time() - 172800
    os.utime(live, (two_hours_ago, two_hours_ago))
    # A pid can be reused by an unrelated process: no run lasts a day, so age decides.
    os.utime(recycled, (two_days_ago, two_days_ago))

    run("init")

    assert [path.name for path in run.work_root.iterdir()] == [live.name]


def test_init_makes_the_ca_and_server_certificate_once(run) -> None:
    first = run("init")
    assert "CA created" in first and "server certificate created" in first
    stored = {path.name: path.read_bytes() for path in run.store.iterdir()}
    assert set(stored) == {
        f"{PREFIX}-ca-cert",
        f"{PREFIX}-ca-key",
        f"{PREFIX}-server-cert",
        f"{PREFIX}-server-key",
    }

    second = run("init")
    assert "already" in second and "created" not in second
    assert {path.name: path.read_bytes() for path in run.store.iterdir()} == stored


def test_a_minted_client_passes_mutual_tls_and_a_bare_client_does_not(
    run, tmp_path: Path
) -> None:
    run("init")
    env_lines = run("client", "worker", str(tmp_path / "client"))
    client_dir = tmp_path / "client"
    assert sorted(path.name for path in client_dir.iterdir()) == [
        "ca.pem",
        "worker-key.pem",
        "worker.pem",
    ]
    assert f"GE_TEMPORAL__TLS_CERT_FILE={client_dir.resolve()}/worker.pem" in env_lines
    server_dir = tmp_path / "server"
    server_dir.mkdir()
    for name in ("ca-cert", "server-cert", "server-key"):
        target = {"ca-cert": "ca.pem", "server-cert": "server.pem"}.get(
            name, "server-key.pem"
        )
        (server_dir / target).write_bytes((run.store / f"{PREFIX}-{name}").read_bytes())

    minted = _client(client_dir / "ca.pem")
    minted.load_cert_chain(client_dir / "worker.pem", client_dir / "worker-key.pem")
    _handshake(server_dir, minted)

    bare = _client(client_dir / "ca.pem")
    with pytest.raises((ssl.SSLError, ConnectionResetError, BrokenPipeError)):
        _handshake(server_dir, bare)


def test_a_failed_lookup_stops_init_before_it_mints_a_second_ca(run) -> None:
    (run.store / ".denied").touch()
    run("init", ok=False)
    assert [path.name for path in run.store.iterdir()] == [".denied"]


def _assert_one_issuance(store: Path) -> None:
    """Each stored key belongs to its certificate; the stored CA signed the server's."""
    for cert, key in (("ca-cert", "ca-key"), ("server-cert", "server-key")):
        ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(
            store / f"{PREFIX}-{cert}", store / f"{PREFIX}-{key}"
        )
    ca, server = store / f"{PREFIX}-ca-cert", store / f"{PREFIX}-server-cert"
    verified = subprocess.run(
        ["openssl", "verify", "-CAfile", str(ca), str(server)],
        capture_output=True,
        text=True,
    )
    assert verified.returncode == 0, verified.stdout + verified.stderr


@pytest.mark.parametrize("second_half", ["ca-cert", "server-cert"])
def test_two_inits_cannot_store_pairs_from_two_issuances(run, second_half: str) -> None:
    """A second init that runs whole while the first is between the two puts of a pair
    must write nothing, or the stored key and certificate come from two issuances."""
    run("init", FAKE_INTERLEAVE_AT=f"{PREFIX}-{second_half}")

    assert (run.meta / "second.code").read_text().strip() == "1"
    refusal = (run.meta / "second.err").read_text()
    assert (
        "another init holds" in refusal and "--remove-annotations=tls_init" in refusal
    )
    assert "second" not in (run.meta / "adds").read_text()
    _assert_one_issuance(run.store)
    assert not (run.meta / f"{PREFIX}-ca-key.holder").exists()


def test_an_init_that_loses_the_lock_race_writes_nothing(run) -> None:
    """Another run sets the lock between this run's read and its etag-checked write;
    this run writes nothing and leaves the other run's lock in place."""
    done = run.raw("init", FAKE_TAKEN_BY="other-host pid 7")

    assert done.returncode == 1
    assert "took" in done.stderr
    assert list(run.store.iterdir()) == []
    assert (run.meta / f"{PREFIX}-ca-key.holder").read_text() == "other-host pid 7"


def test_the_refused_init_prints_a_clear_command_tied_to_the_locks_etag(run) -> None:
    """A clear command from a refusal names that lock's etag, not a successor's."""
    secret = f"{PREFIX}-ca-key"
    (run.meta / f"{secret}.etag").write_text("4")
    (run.meta / f"{secret}.holder").write_text(
        "dead-host pid 3 at 2026-12-17T00:00:00Z"
    )

    refused = run.raw("init")

    assert refused.returncode == 1
    command = refused.stderr.split("clear a lock left by a run that is gone with: ", 1)[
        1
    ].splitlines()[0]
    assert "--etag=" in command
    # A successor takes the lock before the delayed clear is run: its etag differs.
    (run.meta / f"{secret}.etag").write_text("6")
    (run.meta / f"{secret}.holder").write_text("successor pid 4")
    late = subprocess.run(
        ["bash", "-c", command], env=run.env, capture_output=True, text=True
    )
    assert late.returncode != 0
    assert (run.meta / f"{secret}.holder").read_text() == "successor pid 4"
    # Run while the lock it named still stands, it clears that lock.
    (run.meta / f"{secret}.etag").write_text("4")
    (run.meta / f"{secret}.holder").write_text(
        "dead-host pid 3 at 2026-12-17T00:00:00Z"
    )
    cleared = subprocess.run(
        ["bash", "-c", command], env=run.env, capture_output=True, text=True
    )
    assert cleared.returncode == 0, cleared.stderr
    assert not (run.meta / f"{secret}.holder").exists()


def test_a_failed_unlock_prints_a_clear_command_tied_to_the_locks_etag(run) -> None:
    """A lock this run could not clear prints a clear command with that lock's etag."""
    done = run.raw("init", FAKE_FAIL_REMOVE="1")

    assert "could not clear this run's lock" in done.stderr
    command = done.stderr.split("clear it with: ", 1)[1].splitlines()[0]
    assert "--etag=" in command
    cleared = subprocess.run(
        ["bash", "-c", command], env=run.env, capture_output=True, text=True
    )
    assert cleared.returncode == 0, cleared.stderr
    assert not (run.meta / f"{PREFIX}-ca-key.holder").exists()


def test_a_failed_describe_does_not_print_a_clear_command_without_an_etag(run) -> None:
    """When describe cannot read the lock, unlock must not print an etagless clear."""
    done = run.raw("init", FAKE_FAIL_DESCRIBE_AFTER_ADD=f"{PREFIX}-server-cert")

    assert "could not clear this run's lock" in done.stderr
    assert "run init again" in done.stderr
    assert "gcloud secrets update" not in done.stderr
    assert (run.meta / f"{PREFIX}-ca-key.holder").exists()


@pytest.mark.parametrize("failing_put", [None, "server-cert"])
def test_init_clears_its_lock_however_it_ends(run, failing_put: str | None) -> None:
    """A finished run and one whose put failed each held the lock and cleared it, so
    the next init is not refused."""
    fake = {"FAKE_FAIL_ADD": f"{PREFIX}-{failing_put}"} if failing_put else {}

    first = run.raw("init", **fake)

    assert (first.returncode == 0) is (failing_put is None), first.stderr
    assert len((run.meta / "taken").read_text().splitlines()) == 1
    assert not (run.meta / f"{PREFIX}-ca-key.holder").exists()
    run("init")
    _assert_one_issuance(run.store)


def test_client_secret_puts_a_ca_signed_pair_in_secret_manager_only(
    run, tmp_path: Path
) -> None:
    """A deployed host reads its pair from Secret Manager (KTD3); the key never
    touches the operator's disk."""
    run("init")
    before = {path for path in tmp_path.rglob("*") if path.is_file()}

    out = run("client-secret", "main-worker")

    assert "main-worker" in out
    pair = run.store / f"{PREFIX}-client-main-worker"
    written = {path for path in tmp_path.rglob("*") if path.is_file()} - before
    assert written == {pair}
    # Split exactly as startup.sh does on the VM (PR 525 review: one atomic version).
    cert, key = tmp_path / "client.pem", tmp_path / "client-key.pem"
    for target, block in ((cert, "CERTIFICATE"), (key, "PRIVATE KEY")):
        target.write_bytes(
            subprocess.run(
                ["awk", f"/BEGIN {block}/,/END {block}/"],
                input=pair.read_bytes(),
                capture_output=True,
                check=True,
            ).stdout
        )

    server_dir = tmp_path / "server"
    server_dir.mkdir()
    for name, filename in (
        ("ca-cert", "ca.pem"),
        ("server-cert", "server.pem"),
        ("server-key", "server-key.pem"),
    ):
        (server_dir / filename).write_bytes(
            (run.store / f"{PREFIX}-{name}").read_bytes()
        )
    minted = _client(server_dir / "ca.pem")
    minted.load_cert_chain(cert, key)
    _handshake(server_dir, minted)


@pytest.mark.parametrize("command", ["client", "client-secret"])
@pytest.mark.parametrize("name", ["ca", "CA", "./ca", "sub/../ca"])
def test_a_client_named_ca_is_refused_before_it_can_overwrite_the_ca(
    run, tmp_path: Path, command: str, name: str
) -> None:
    """`client ca` wrote the leaf over ca.pem and `client-secret ca` over ca-key.pem;
    `CA` is the same file on a Mac, and `./ca` and `sub/../ca` anywhere."""
    run("init")
    stored = {path.name: path.read_bytes() for path in run.store.iterdir()}
    target = tmp_path / "client"
    args = [name, str(target)] if command == "client" else [name]

    done = run.raw(command, *args)

    assert done.returncode == 2
    assert "named ca" in done.stderr
    assert not target.exists()
    assert {path.name: path.read_bytes() for path in run.store.iterdir()} == stored


@pytest.mark.parametrize("name", ["cab", "ca2"])
def test_a_name_that_only_resembles_ca_still_mints_a_client(
    run, tmp_path: Path, name: str
) -> None:
    """The refusal is the exact name `ca`: `cab` and `ca2` write their own files and
    leave the CA certificate copy in the folder as the CA's."""
    run("init")
    target = tmp_path / "client"

    run("client", name, str(target))

    assert (target / f"{name}.pem").exists()
    assert (target / "ca.pem").read_bytes() == (
        run.store / f"{PREFIX}-ca-cert"
    ).read_bytes()
