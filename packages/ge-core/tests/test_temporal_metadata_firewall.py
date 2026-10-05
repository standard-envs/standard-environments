"""Exercise Temporal metadata isolation in a fresh Linux network namespace."""

from __future__ import annotations

import json
import os
import select
import shutil
import socket
import subprocess
import sys
import threading
from pathlib import Path

import pytest

FIREWALL = Path(__file__).resolve().parents[3] / "infra/temporal/tailnet.nft"
TEMPORAL_UID, PROXY_UID, SIGNER_UID = 61001, 61002, 61003
ADDRESSES = ("169.254.169.254", "fd20:ce::254")
PORTS = (80, 443, 53)


def _probe_uid(uid: int, address: str, port: int) -> bool:
    """Open a real HTTP or DNS-over-TCP socket after dropping to the selected UID."""
    read_fd, write_fd = os.pipe()
    child = os.fork()
    if child == 0:
        os.close(read_fd)
        os.setgroups([])
        os.setgid(uid)
        os.setuid(uid)
        try:
            family = socket.AF_INET6 if ":" in address else socket.AF_INET
            with socket.socket(family, socket.SOCK_STREAM) as connection:
                connection.settimeout(1)
                connection.connect((address, port))
                dns = b"\x12\x34\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00"
                dns += b"\x08metadata\x06google\x08internal\x00\x00\x01\x00\x01"
                request = (
                    len(dns).to_bytes(2, "big") + dns
                    if port == 53
                    else (
                        b"GET /computeMetadata/v1/instance/service-accounts/"
                        b"default/token "
                        b"HTTP/1.0\r\nMetadata-Flavor: Google\r\n\r\n"
                    )
                )
                connection.sendall(request)
                response = b""
                while block := connection.recv(2048):
                    response += block
                allowed = (
                    response[2:4] == b"\x12\x34"
                    if port == 53
                    else response.endswith(b"metadata-ok")
                )
        except OSError:
            allowed = False
        os.write(write_fd, b"1" if allowed else b"0")
        os.close(write_fd)
        os._exit(0)
    os.close(write_fd)
    allowed = os.read(read_fd, 1) == b"1"
    os.close(read_fd)
    _, status = os.waitpid(child, 0)
    assert status == 0
    return allowed


def _serve_metadata(listeners: list[socket.socket], stop: threading.Event) -> None:
    """Serve HTTP metadata responses and DNS-over-TCP replies on both families."""
    while not stop.is_set():
        readable, _, _ = select.select(listeners, [], [], 0.1)
        for listener in readable:
            connection, _ = listener.accept()
            with connection:
                connection.settimeout(2)
                request = connection.recv(2048)
                if listener.getsockname()[1] == 53:
                    response = request[:4] + b"\x81\x83" + request[6:]
                else:
                    response = b"HTTP/1.0 200 OK\r\n\r\nmetadata-ok"
                connection.sendall(response)


def _namespace_probe(policy: Path, parent_namespace: str) -> dict[str, bool]:
    """Load the actual policy only after verifying a distinct network namespace."""
    assert os.readlink("/proc/self/ns/net") != parent_namespace
    subprocess.run(["ip", "link", "set", "lo", "up"], check=True)
    subprocess.run(["ip", "addr", "add", ADDRESSES[0] + "/32", "dev", "lo"], check=True)
    subprocess.run(
        ["ip", "-6", "addr", "add", ADDRESSES[1] + "/128", "dev", "lo", "nodad"],
        check=True,
    )
    listeners = []
    for address in ADDRESSES:
        for port in PORTS:
            family = socket.AF_INET6 if ":" in address else socket.AF_INET
            listener = socket.socket(family, socket.SOCK_STREAM)
            listener.bind((address, port))
            listener.listen()
            listeners.append(listener)
    stop = threading.Event()
    server = threading.Thread(target=_serve_metadata, args=(listeners, stop))
    server.start()
    try:
        for address in ADDRESSES:
            for port in PORTS:
                assert _probe_uid(TEMPORAL_UID, address, port), (address, port)
        subprocess.run(["nft", "-f", str(policy)], check=True)
        return {
            f"{uid}:{address}:{port}": _probe_uid(uid, address, port)
            for uid in (TEMPORAL_UID, PROXY_UID, SIGNER_UID)
            for address in ADDRESSES
            for port in PORTS
        }
    finally:
        stop.set()
        server.join(timeout=3)
        for listener in listeners:
            listener.close()


@pytest.mark.skipif(
    sys.platform != "linux"
    or os.geteuid() != 0
    or any(shutil.which(tool) is None for tool in ("unshare", "ip", "nft")),
    reason="requires Linux root, unshare, ip and nft in an isolated network namespace",
)
def test_temporal_http_is_blocked_while_proxy_signer_and_dns_work(tmp_path) -> None:
    """Real IPv4/IPv6 probes deny Temporal tokens and preserve proxy, signer and DNS."""
    policy = tmp_path / "tailnet.nft"
    policy.write_text(
        FIREWALL.read_text().replace('skuid "temporal"', f"skuid {TEMPORAL_UID}")
    )
    result = subprocess.run(
        [
            "unshare",
            "--net",
            "--fork",
            sys.executable,
            str(Path(__file__)),
            str(policy),
            os.readlink("/proc/self/ns/net"),
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    observed = json.loads(result.stdout)
    for uid in (TEMPORAL_UID, PROXY_UID, SIGNER_UID):
        for address in ADDRESSES:
            for port in PORTS:
                assert observed[f"{uid}:{address}:{port}"] is (
                    uid != TEMPORAL_UID or port == 53
                ), (uid, address, port, observed)


if __name__ == "__main__":
    print(json.dumps(_namespace_probe(Path(sys.argv[1]), sys.argv[2])))
