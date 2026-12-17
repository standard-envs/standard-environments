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

# `gcloud secrets versions {list,add,access}` as tls.sh calls them.
FAKE_GCLOUD = """#!/usr/bin/env bash
set -euo pipefail
store="$FAKE_SECRETS"
case "$3" in
  list) [[ -f "$store/.denied" ]] && exit 1
    [[ -f "$store/$4" ]] && echo 1 || true ;;
  add) last="${*: -1}"; cp "${last#--data-file=}" "$store/$4" ;;
  access) cat "$store/$6" ;;
esac
"""


@pytest.fixture
def run(tmp_path: Path):
    store = tmp_path / "secrets"
    store.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "gcloud").write_text(FAKE_GCLOUD)
    (bin_dir / "gcloud").chmod(0o755)
    env = {
        **os.environ,
        "HOME": str(tmp_path / "home"),
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "FAKE_SECRETS": str(store),
        "PROJECT": "p",
        "TLS_SECRET_PREFIX": PREFIX,
    }

    def _raw(*args: str) -> subprocess.CompletedProcess[str]:
        """Run tls.sh with `args` and return the finished process."""
        return subprocess.run(
            ["bash", str(SCRIPT), *args], env=env, capture_output=True, text=True
        )

    def _run(*args: str, ok: bool = True) -> str:
        """Run tls.sh, check it exits as `ok` says, and return its stdout."""
        done = _raw(*args)
        assert (done.returncode == 0) is ok, done.stderr
        return done.stdout

    _run.raw = _raw  # type: ignore[attr-defined]
    _run.store = store  # type: ignore[attr-defined]
    _run.work_root = tmp_path / "home" / ".cache" / "ge-ops"  # type: ignore[attr-defined]
    return _run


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

    minted = ssl.create_default_context(cafile=client_dir / "ca.pem")
    minted.load_cert_chain(client_dir / "worker.pem", client_dir / "worker-key.pem")
    _handshake(server_dir, minted)

    bare = ssl.create_default_context(cafile=client_dir / "ca.pem")
    with pytest.raises((ssl.SSLError, ConnectionResetError, BrokenPipeError)):
        _handshake(server_dir, bare)


def test_a_failed_lookup_stops_init_before_it_mints_a_second_ca(run) -> None:
    (run.store / ".denied").touch()
    run("init", ok=False)
    assert [path.name for path in run.store.iterdir()] == [".denied"]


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
    for name, target in (
        ("ca-cert", "ca.pem"),
        ("server-cert", "server.pem"),
        ("server-key", "server-key.pem"),
    ):
        (server_dir / target).write_bytes((run.store / f"{PREFIX}-{name}").read_bytes())
    minted = ssl.create_default_context(cafile=server_dir / "ca.pem")
    minted.load_cert_chain(cert, key)
    _handshake(server_dir, minted)


@pytest.mark.parametrize("command", ["client", "client-secret"])
@pytest.mark.parametrize("name", ["ca", "CA", "./ca", "sub/../ca"])
def test_a_client_named_ca_is_refused_before_it_can_overwrite_the_ca(
    run, tmp_path: Path, command: str, name: str
) -> None:
    """`client ca <dir>` wrote the leaf over <dir>/ca.pem, so the trust anchor and the
    client certificate were one file; `client-secret ca` overwrote ca-key.pem and
    then failed. `CA` is the same file on a Mac's filesystem, and so are `./ca` and
    `sub/../ca` anywhere."""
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
