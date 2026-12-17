"""Tests for images/web/reuse-port.cjs SO_REUSEPORT and SIGTERM/SIGINT draining."""

from __future__ import annotations

import signal
import socket
import subprocess
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
REUSE_PORT = ROOT / "images" / "web" / "reuse-port.cjs"


def _free_port() -> int:
    """Return an unused loopback TCP port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _start_node_server(
    script: str, *args: str
) -> tuple[subprocess.Popen[str], int, list[str]]:
    """Start Node with reuse-port.cjs preloaded and return (proc, port, lines)."""
    proc = subprocess.Popen(
        ["node", "--require", str(REUSE_PORT), "-e", script, *args],
        cwd=ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert proc.stdout is not None
    lines: list[str] = []
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        line = proc.stdout.readline()
        if line:
            lines.append(line.rstrip("\n"))
        if line.startswith("READY "):
            return proc, int(line.split()[1]), lines
        if proc.poll() is not None:
            out, err = proc.communicate()
            raise AssertionError(
                f"node exited early rc={proc.returncode}: {lines} {out} {err}"
            )
    proc.kill()
    out, err = proc.communicate()
    raise AssertionError(f"node server never printed READY: {lines} {out} {err}")


def _read_until(sock: socket.socket, marker: bytes, timeout: float = 2.0) -> bytes:
    """Read from *sock* until *marker* appears."""
    sock.settimeout(timeout)
    buf = b""
    while marker not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            break
        buf += chunk
    return buf


def _read_eof(sock: socket.socket, timeout: float = 1.5) -> bytes:
    """Read remaining bytes from *sock* until TCP FIN/EOF."""
    sock.settimeout(timeout)
    chunks: list[bytes] = []
    while True:
        chunk = sock.recv(4096)
        if not chunk:
            return b"".join(chunks)
        chunks.append(chunk)


def test_reuse_port_shares_a_port_between_two_servers() -> None:
    """Two Node HTTP servers preloading reuse-port.cjs bind the same loopback port."""
    script = (
        'const http = require("node:http");\n'
        "const port = Number(process.argv[1]);\n"
        'const srv = http.createServer((_req, res) => res.end("ok"));\n'
        'srv.listen(port, "127.0.0.1", () => console.log("READY " + port));\n'
    )
    port = _free_port()
    first, _, _ = _start_node_server(script, str(port))
    second, _, _ = _start_node_server(script, str(port))
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=2.0) as client:
            client.sendall(
                b"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n"
            )
            body = _read_eof(client)
        assert b"HTTP/1.1 200 OK" in body
        assert body.endswith(b"ok")
    finally:
        for proc in (first, second):
            proc.kill()
            proc.wait(timeout=2.0)


def test_sigterm_listener_runs_before_listening_cleanup_and_drains_fast() -> None:
    """Preload runs before listening cleanup, drops idle sockets, and drains SSE."""
    script = (
        'const http = require("node:http");\n'
        "let sseRes = null;\n"
        "const srv = http.createServer((req, res) => {\n"
        '  if (req.url === "/sse") {\n'
        '    res.writeHead(200, { "content-type": "text/event-stream" });\n'
        '    res.write("event: ready\\ndata: []\\n\\n");\n'
        "    sseRes = res;\n"
        "    return;\n"
        "  }\n"
        '  res.end("ok");\n'
        "});\n"
        "const sockets = [];\n"
        'srv.on("connection", (s) => sockets.push(s));\n'
        'srv.on("listening", () => {\n'
        "  function nextCleanup() {\n"
        "    const closed = sockets.filter((s) => s.destroyed).length;\n"
        '    console.log("CLEANUP " + closed);\n'
        "    srv.close(() => process.exit(143));\n"
        "  }\n"
        '  process.on("SIGTERM", nextCleanup);\n'
        '  const idx = process.listeners("SIGTERM").indexOf(nextCleanup);\n'
        '  console.log("ORDER " + idx);\n'
        '  process.on("SIGTERM", () => {\n'
        "    if (sseRes) setTimeout(() => sseRes.end(), 10);\n"
        "  });\n"
        '  console.log("READY " + srv.address().port);\n'
        "});\n"
        'srv.listen(0, "127.0.0.1");\n'
    )
    proc, port, pre_lines = _start_node_server(script)
    pre_zero = socket.create_connection(("127.0.0.1", port), timeout=2.0)
    pre_partial = socket.create_connection(("127.0.0.1", port), timeout=2.0)
    pre_partial.sendall(b"GET /health HTTP/1.1\r\nHost: 127.0.0.1\r\n")
    sse_sock = socket.create_connection(("127.0.0.1", port), timeout=2.0)
    try:
        sse_sock.sendall(
            b"GET /sse HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: keep-alive\r\n\r\n"
        )
        head = _read_until(sse_sock, b"event: ready\ndata: []\n\n")
        assert b"event: ready\ndata: []\n\n" in head
        proc.send_signal(signal.SIGTERM)
        try:
            rc = proc.wait(timeout=1.5)
        except subprocess.TimeoutExpired as exc:
            proc.kill()
            out, err = proc.communicate()
            raise AssertionError(
                f"SIGTERM timed out after 1.5s; stdout={out!r} stderr={err!r}"
            ) from exc
        out, err = proc.communicate()
        assert rc == 143, (out, err)
        tail = _read_eof(sse_sock, timeout=1.0)
        assert b"0\r\n\r\n" in tail
        all_lines = pre_lines + out.splitlines()
        order_line = next(line for line in all_lines if line.startswith("ORDER "))
        cleanup_line = next(line for line in all_lines if line.startswith("CLEANUP "))
        assert int(order_line.split()[1]) > 0
        assert int(cleanup_line.split(" ", 1)[1]) == 2
    finally:
        pre_zero.close()
        pre_partial.close()
        sse_sock.close()


def test_sigterm_drains_inflight_response_then_closes_keepalive_socket() -> None:
    """In-flight response finishes on SIGTERM and its keep-alive socket closes."""
    script = (
        'const http = require("node:http");\n'
        "const srv = http.createServer((_req, res) => {\n"
        '  process.once("SIGTERM", () => setTimeout(() => res.end("done"), 30));\n'
        "});\n"
        'srv.on("listening", () => {\n'
        '  process.on("SIGTERM", () => srv.close(() => process.exit(143)));\n'
        '  console.log("READY " + srv.address().port);\n'
        "});\n"
        'srv.listen(0, "127.0.0.1");\n'
    )
    proc, port, _ = _start_node_server(script)
    sock = socket.create_connection(("127.0.0.1", port), timeout=2.0)
    try:
        sock.sendall(
            b"GET /work HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: keep-alive\r\n\r\n"
        )
        time.sleep(0.05)
        proc.send_signal(signal.SIGTERM)
        try:
            rc = proc.wait(timeout=1.5)
        except subprocess.TimeoutExpired as exc:
            proc.kill()
            proc.communicate()
            raise AssertionError(
                "keep-alive socket kept server open past 1.5s"
            ) from exc
        assert rc == 143
        raw = _read_eof(sock, timeout=1.0)
        assert b"Connection: close" in raw or b"connection: close" in raw
        assert raw.endswith(b"done")
    finally:
        sock.close()


def test_sigint_closes_preconnected_socket_and_exits_130() -> None:
    """SIGINT also destroys 0-byte preconnected sockets before Next cleanup waits."""
    script = (
        'const http = require("node:http");\n'
        'const srv = http.createServer((_req, res) => res.end("ok"));\n'
        'srv.on("listening", () => {\n'
        "  function nextCleanup() { srv.close(() => process.exit(130)); }\n"
        '  process.on("SIGINT", nextCleanup);\n'
        '  console.log("ORDER " + process.listeners("SIGINT").indexOf(nextCleanup));\n'
        '  console.log("READY " + srv.address().port);\n'
        "});\n"
        'srv.listen(0, "127.0.0.1");\n'
    )
    proc, port, pre_lines = _start_node_server(script)
    sock = socket.create_connection(("127.0.0.1", port), timeout=2.0)
    try:
        time.sleep(0.05)
        proc.send_signal(signal.SIGINT)
        try:
            rc = proc.wait(timeout=1.5)
        except subprocess.TimeoutExpired as exc:
            proc.kill()
            proc.communicate()
            raise AssertionError("SIGINT timed out past 1.5s") from exc
        out, _ = proc.communicate()
        assert rc == 130
        all_lines = pre_lines + out.splitlines()
        order_line = next(line for line in all_lines if line.startswith("ORDER "))
        assert int(order_line.split()[1]) > 0
    finally:
        sock.close()
