"""Exercise systemd readiness with a real local Unix datagram socket."""

import socket
import tempfile
from pathlib import Path

from ge_orchestrator import runner_main


def test_systemd_receives_ready_datagram(monkeypatch):
    """A filesystem socket receives the readiness message without a subprocess."""
    cache = Path.home() / ".cache"
    cache.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="ge-ready-", dir=cache) as directory:
        address = str(Path(directory) / "notify")
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as receiver:
            receiver.bind(address)
            receiver.settimeout(1)
            monkeypatch.setenv("NOTIFY_SOCKET", address)
            runner_main.notify_ready()
            assert receiver.recv(128) == b"READY=1"


def test_local_dev_needs_no_systemd_socket(monkeypatch):
    """The local entry point keeps working without systemd notification support."""
    monkeypatch.delenv("NOTIFY_SOCKET", raising=False)
    runner_main.notify_ready()
