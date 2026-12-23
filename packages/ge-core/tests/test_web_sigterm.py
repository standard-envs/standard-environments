"""Tests for images/web/reuse-port.cjs SO_REUSEPORT and SIGTERM/SIGINT draining."""

from __future__ import annotations

import os
import selectors
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
REUSE_PORT = ROOT / "images" / "web" / "reuse-port.cjs"
WITHOUT_REUSE_PORT = Path(__file__).parent / "fixtures/listen-without-reuse-port.cjs"
# Node has no reusePort on macOS, so only there the option is dropped first.
PRELOADS = [WITHOUT_REUSE_PORT] if sys.platform == "darwin" else []


def _node() -> list[str]:
    """Return the Node command that preloads reuse-port.cjs."""
    paths = (*PRELOADS, REUSE_PORT)
    return ["node", *(arg for path in paths for arg in ("--require", str(path)))]


def _free_port() -> int:
    """Return an unused loopback TCP port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_for_line(
    proc: subprocess.Popen[str], prefix: str, timeout: float = 5.0
) -> list[str]:
    """Read lines from *proc* stdout until *prefix* arrives within *timeout*."""
    assert proc.stdout is not None
    fd = proc.stdout.fileno()
    lines: list[str] = []
    buf = ""
    selector = selectors.DefaultSelector()
    selector.register(fd, selectors.EVENT_READ)
    deadline = time.monotonic() + timeout
    os.set_blocking(fd, False)
    try:
        while True:
            while "\n" in buf:
                line, buf = buf.split("\n", 1)
                text = line.rstrip("\r")
                lines.append(text)
                if text.startswith(prefix):
                    return lines
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not selector.select(remaining):
                break
            while True:
                try:
                    chunk = os.read(fd, 4096)
                except BlockingIOError:
                    break
                if not chunk:
                    if proc.poll() is not None:
                        _, err = proc.communicate()
                        msg = (
                            f"node exited early rc={proc.returncode}:"
                            f" {lines} {buf} {err}"
                        )
                        raise AssertionError(msg)
                    break
                buf += chunk.decode("utf-8", errors="replace")
    finally:
        os.set_blocking(fd, True)
        selector.close()
    proc.kill()
    out, err = proc.communicate()
    raise AssertionError(f"node never printed {prefix!r}: {lines} {buf} {out} {err}")


def _start_node_server(
    script: str, *args: str
) -> tuple[subprocess.Popen[str], int, list[str]]:
    """Start Node with reuse-port.cjs preloaded and return (proc, port, lines)."""
    proc = subprocess.Popen(
        [*_node(), "-e", script, *args],
        cwd=ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    lines = _wait_for_line(proc, "READY ")
    ready = next(line for line in lines if line.startswith("READY "))
    return proc, int(ready.split()[1]), lines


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


@pytest.mark.skipif(sys.platform == "darwin", reason="Node has no reusePort on macOS")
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


def test_sigterm_listener_runs_before_listening_cleanup_and_closes_socket() -> None:
    """Preload runs before Next cleanup, drops idle sockets, and closes post-SSE."""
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
        "  // Models api-transport.ts closing proxied SSE streams on SIGTERM.\n"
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
        '  console.log("REQ");\n'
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
        _wait_for_line(proc, "REQ")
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
        assert raw.endswith(b"done")
    finally:
        sock.close()


def test_sigint_closes_preconnected_socket_and_exits_130() -> None:
    """SIGINT also destroys 0-byte preconnected sockets before Next cleanup waits."""
    script = (
        'const http = require("node:http");\n'
        'const srv = http.createServer((_req, res) => res.end("ok"));\n'
        'srv.on("connection", () => console.log("CONN"));\n'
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
        _wait_for_line(proc, "CONN")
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


def test_sigterm_exits_when_alone_before_listening_or_after_relisten() -> None:
    """Alone handler exits 143 before listening and after server close/re-listen."""
    pre_listen = (
        'const http = require("node:http");\n'
        'const srv = http.createServer((_req, res) => res.end("ok"));\n'
        'srv.listen(0, "127.0.0.1");\n'
        'process.emit("SIGTERM");\n'
    )
    res_pre = subprocess.run(
        [*_node(), "-e", pre_listen],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=1.5,
        check=False,
    )
    assert res_pre.returncode == 143

    relisten = (
        'const http = require("node:http");\n'
        'const srv = http.createServer((_req, res) => res.end("ok"));\n'
        'srv.listen(0, "127.0.0.1", () => {\n'
        "  srv.close(() => {\n"
        '    srv.listen(0, "127.0.0.1", () => {\n'
        '      console.log("READY " + srv.address().port);\n'
        "    });\n"
        "  });\n"
        "});\n"
    )
    proc, port, _ = _start_node_server(relisten)
    sock = socket.create_connection(("127.0.0.1", port), timeout=2.0)
    try:
        proc.send_signal(signal.SIGTERM)
        rc = proc.wait(timeout=1.5)
        assert rc == 143
    finally:
        sock.close()
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_sigterm_closes_unhandled_and_handled_upgrade_sockets() -> None:
    """SIGTERM exits promptly whether an Upgrade request is unhandled or left open."""
    unhandled = (
        'const http = require("node:http");\n'
        'const srv = http.createServer((_req, res) => res.end("ok"));\n'
        'srv.on("listening", () => {\n'
        '  process.on("SIGTERM", () => srv.close(() => process.exit(143)));\n'
        '  console.log("READY " + srv.address().port);\n'
        "});\n"
        'srv.listen(0, "127.0.0.1");\n'
    )
    proc_u, port_u, _ = _start_node_server(unhandled)
    sock_u = socket.create_connection(("127.0.0.1", port_u), timeout=2.0)
    try:
        sock_u.sendall(
            b"GET /ws HTTP/1.1\r\nHost: 127.0.0.1\r\n"
            b"Connection: Upgrade\r\nUpgrade: websocket\r\n\r\n"
        )
        assert _read_until(sock_u, b"ok").endswith(b"ok")
        proc_u.send_signal(signal.SIGTERM)
        assert proc_u.wait(timeout=1.5) == 143
        assert _read_eof(sock_u, timeout=1.0) == b""
    finally:
        sock_u.close()
        if proc_u.poll() is None:
            proc_u.kill()
            proc_u.wait()

    handled = (
        'const http = require("node:http");\n'
        'const srv = http.createServer((_req, res) => res.end("ok"));\n'
        'srv.on("upgrade", (_req, sock) => {\n'
        '  sock.write("HTTP/1.1 101 Switching Protocols\\r\\n\\r\\n");\n'
        "});\n"
        'srv.on("listening", () => {\n'
        '  process.on("SIGTERM", () => srv.close(() => process.exit(143)));\n'
        '  console.log("READY " + srv.address().port);\n'
        "});\n"
        'srv.listen(0, "127.0.0.1");\n'
    )
    proc_h, port_h, _ = _start_node_server(handled)
    sock_h = socket.create_connection(("127.0.0.1", port_h), timeout=2.0)
    try:
        sock_h.sendall(
            b"GET /ws HTTP/1.1\r\nHost: 127.0.0.1\r\n"
            b"Connection: Upgrade\r\nUpgrade: websocket\r\n\r\n"
        )
        head = _read_until(sock_h, b"\r\n\r\n")
        assert b"101 Switching Protocols" in head
        proc_h.send_signal(signal.SIGTERM)
        assert proc_h.wait(timeout=1.5) == 143
    finally:
        sock_h.close()
        if proc_h.poll() is None:
            proc_h.kill()
            proc_h.wait()


def test_close_relisten_keeps_single_listeners_and_clears_shutdown_state() -> None:
    """Re-listening keeps one listener set and clears shutdown state."""
    script = (
        'const http = require("node:http");\n'
        'const srv = http.createServer((_req, res) => res.end("ok"));\n'
        'process.on("SIGTERM", () => {});\n'
        'srv.listen(0, "127.0.0.1", () => {\n'
        '  const c1 = srv.listenerCount("connection");\n'
        '  const r1 = srv.listenerCount("request");\n'
        '  process.emit("SIGTERM");\n'
        "  srv.close(() => {\n"
        '    srv.listen(0, "127.0.0.1", () => {\n'
        '      const c2 = srv.listenerCount("connection");\n'
        '      const r2 = srv.listenerCount("request");\n'
        '      const u2 = srv.listenerCount("upgrade");\n'
        '      console.log("COUNTS " + JSON.stringify({\n'
        "        firstCounts: [c1, r1], secondCounts: [c2, r2], upgrade: u2,\n"
        "      }));\n"
        '      console.log("READY " + srv.address().port);\n'
        "    });\n"
        "  });\n"
        "});\n"
    )
    proc, port, pre_lines = _start_node_server(script)
    try:
        counts_line = next(line for line in pre_lines if line.startswith("COUNTS "))
        assert (
            counts_line
            == 'COUNTS {"firstCounts":[2,2],"secondCounts":[2,2],"upgrade":0}'
        )
        with socket.create_connection(("127.0.0.1", port), timeout=2.0) as sock:
            sock.sendall(
                b"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n"
            )
            raw = _read_eof(sock)
        assert raw.endswith(b"ok")
    finally:
        proc.kill()
        proc.wait()


def test_wait_for_line_handles_buffered_lines_from_single_write() -> None:
    """_wait_for_line reads lines already buffered from a single pipe write."""
    proc = subprocess.Popen(
        [
            "node",
            "-e",
            'process.stdout.write("ORDER 1\\nREADY 1234\\n"); '
            "setTimeout(() => {}, 2000);",
        ],
        cwd=ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        lines = _wait_for_line(proc, "READY ", timeout=1.0)
        assert lines == ["ORDER 1", "READY 1234"]
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_sigterm_drains_pipelined_responses_before_closing_socket() -> None:
    """Pipelined HTTP/1.1 requests on one socket all finish before close on SIGTERM."""
    script = (
        'const http = require("node:http");\n'
        "const pending = [];\n"
        "const srv = http.createServer((req, res) => {\n"
        "  pending.push([req.url, res]);\n"
        '  if (pending.length === 2) console.log("BOTH");\n'
        "});\n"
        'process.on("SIGTERM", () => {\n'
        "  setTimeout(() => {\n"
        '    for (const [url, res] of pending) res.end("body:" + url + "\\n");\n'
        "  }, 20);\n"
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
            b"GET /first HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n"
            b"GET /second HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n"
        )
        _wait_for_line(proc, "BOTH")
        proc.send_signal(signal.SIGTERM)
        assert proc.wait(timeout=1.5) == 143
        raw = _read_eof(sock, timeout=1.0)
        assert b"body:/first\n" in raw
        assert raw.endswith(b"body:/second\n")
    finally:
        sock.close()
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_sigterm_logs_socket_classes_and_close() -> None:
    """SIGTERM logs idle, active and upgraded counts, then the close elapsed."""
    script = (
        'const http = require("node:http");\n'
        "let held = null;\n"
        "const srv = http.createServer((req, res) => {\n"
        '  if (req.url === "/hold") { held = res; console.log("HELD"); return; }\n'
        '  res.end("ok");\n'
        "});\n"
        'srv.on("upgrade", () => console.log("UP"));\n'
        'srv.on("listening", () => {\n'
        '  process.on("SIGTERM", () => {\n'
        '    setTimeout(() => { if (held) held.end("late"); }, 30);\n'
        "    srv.close(() => process.exit(143));\n"
        "  });\n"
        '  console.log("READY " + srv.address().port);\n'
        "});\n"
        'srv.listen(0, "127.0.0.1");\n'
    )
    proc, port, _ = _start_node_server(script)
    idle = socket.create_connection(("127.0.0.1", port), timeout=2.0)
    hold = socket.create_connection(("127.0.0.1", port), timeout=2.0)
    upgraded = socket.create_connection(("127.0.0.1", port), timeout=2.0)
    try:
        idle.sendall(b"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
        _read_until(idle, b"ok")
        hold.sendall(b"GET /hold HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
        _wait_for_line(proc, "HELD")
        upgraded.sendall(
            b"GET /ws HTTP/1.1\r\nHost: 127.0.0.1\r\n"
            b"Connection: Upgrade\r\nUpgrade: websocket\r\n\r\n"
        )
        _wait_for_line(proc, "UP")
        proc.send_signal(signal.SIGTERM)
        lines = _wait_for_line(proc, "ge-web sigterm closed", timeout=2.0)
        summary = next(
            line for line in lines if line.startswith("ge-web sigterm idle=")
        )
        assert summary.startswith("ge-web sigterm idle=1 active=1 upgraded=1 handles=")
        assert "Socket:" in summary
        closed = next(
            line for line in lines if line.startswith("ge-web sigterm closed ms=")
        )
        assert lines.index(summary) < lines.index(closed)
        assert proc.wait(timeout=2.0) == 143
    finally:
        idle.close()
        hold.close()
        upgraded.close()
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_sigterm_logs_oldest_active_request_path_without_query_and_age() -> None:
    """SIGTERM logs oldest active path and age when active, omits when idle."""
    active_script = (
        'const http = require("node:http");\n'
        "let now = 1000;\n"
        "Date.now = () => now;\n"
        "const held = [];\n"
        "const srv = http.createServer((_req, res) => {\n"
        "  held.push(res);\n"
        "  if (held.length === 1) {\n"
        '    setImmediate(() => { now = 1250; console.log("FIRST"); });\n'
        "  }\n"
        "  if (held.length === 2) {\n"
        "    setImmediate(() => {\n"
        "      now = 2500;\n"
        '      console.log("ACTIVE " + JSON.stringify(held.map((r) => r.geActive)));\n'
        "    });\n"
        "  }\n"
        "});\n"
        'srv.on("listening", () => {\n'
        '  process.on("SIGTERM", () => {\n'
        '    setTimeout(() => { for (const res of held) res.end("ok"); }, 20);\n'
        "    srv.close(() => process.exit(143));\n"
        "  });\n"
        '  console.log("READY " + srv.address().port);\n'
        "});\n"
        'srv.listen(0, "127.0.0.1");\n'
    )
    proc, port, _ = _start_node_server(active_script)
    older = socket.create_connection(("127.0.0.1", port), timeout=2.0)
    newer = socket.create_connection(("127.0.0.1", port), timeout=2.0)
    try:
        older.sendall(
            b"GET /api/ge/custom-benchmarks/"
            b"123e4567-e89b-12d3-a456-426614174000/leaderboard?x=1&token=secret "
            b"HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n"
        )
        _wait_for_line(proc, "FIRST")
        newer.sendall(
            b"GET /api/ge/runs/AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE/"
            b"items/123e4567-e89b-12d3-a456-426614174001?run=2 "
            b"HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n"
        )
        active_lines = _wait_for_line(proc, "ACTIVE ")
        active_line = next(line for line in active_lines if line.startswith("ACTIVE "))
        assert active_line == (
            'ACTIVE [{"path":"/api/ge/custom-benchmarks/:id/leaderboard",'
            '"startedAt":1000},'
            '{"path":"/api/ge/runs/:id/items/:id","startedAt":1250}]'
        )
        proc.send_signal(signal.SIGTERM)
        lines = _wait_for_line(proc, "ge-web sigterm closed", timeout=2.0)
        summary = next(
            line for line in lines if line.startswith("ge-web sigterm idle=")
        )
        assert "active=2" in summary
        assert summary.endswith(
            " active_oldest_ms=1500"
            " active_path=/api/ge/custom-benchmarks/:id/leaderboard"
        )
        assert "123e4567-e89b-12d3-a456-426614174000" not in summary
        assert "secret" not in summary
        assert "?" not in summary
        assert proc.wait(timeout=2.0) == 143
    finally:
        older.close()
        newer.close()
        if proc.poll() is None:
            proc.kill()
            proc.wait()

    idle_script = (
        'const http = require("node:http");\n'
        'const srv = http.createServer((_req, res) => res.end("ok"));\n'
        'srv.on("listening", () => {\n'
        '  process.on("SIGTERM", () => srv.close(() => process.exit(143)));\n'
        '  console.log("READY " + srv.address().port);\n'
        "});\n"
        'srv.listen(0, "127.0.0.1");\n'
    )
    idle_proc, idle_port, _ = _start_node_server(idle_script)
    idle_sock = socket.create_connection(("127.0.0.1", idle_port), timeout=2.0)
    try:
        idle_sock.sendall(b"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
        _read_until(idle_sock, b"ok")
        idle_proc.send_signal(signal.SIGTERM)
        idle_lines = _wait_for_line(idle_proc, "ge-web sigterm closed", timeout=2.0)
        idle_summary = next(
            line for line in idle_lines if line.startswith("ge-web sigterm idle=")
        )
        assert idle_summary.startswith(
            "ge-web sigterm idle=1 active=0 upgraded=0 handles="
        )
        assert "active_oldest_ms=" not in idle_summary
        assert "active_path=" not in idle_summary
        assert idle_proc.wait(timeout=2.0) == 143
    finally:
        idle_sock.close()
        if idle_proc.poll() is None:
            idle_proc.kill()
            idle_proc.wait()


def test_sigterm_normalizes_non_uuid_ids_and_tokens_while_keeping_static_routes() -> (
    None
):
    """SIGTERM masks WorkOS IDs, numbers, keys, hex, and tokens while keeping v1."""
    script = (
        'const http = require("node:http");\n'
        "const held = [];\n"
        "const srv = http.createServer((_req, res) => {\n"
        "  held.push(res);\n"
        "  if (held.length === 5) {\n"
        "    setImmediate(() => {\n"
        "      const paths = held.map((r) => r.geActive.path);\n"
        '      console.log("PATHS " + JSON.stringify(paths));\n'
        "    });\n"
        "  }\n"
        "});\n"
        'srv.on("listening", () => {\n'
        '  process.on("SIGTERM", () => {\n'
        '    setTimeout(() => { for (const res of held) res.end("ok"); }, 10);\n'
        "    srv.close(() => process.exit(143));\n"
        "  });\n"
        '  console.log("READY " + srv.address().port);\n'
        "});\n"
        'srv.listen(0, "127.0.0.1");\n'
    )
    proc, port, _ = _start_node_server(script)
    socks = [
        socket.create_connection(("127.0.0.1", port), timeout=2.0) for _ in range(5)
    ]
    try:
        paths = [
            b"/api/ge/people/user_01EHWNC0FCBHZ3BJ7EGKYXK0E6/role",
            b"/api/ge/uploads/123e4567-e89b-12d3-a456-426614174000/files/42",
            b"/api/ge/settings/api-keys/ge-sk-abcdefabcdef",
            b"/api/ge/bundles/abcdef0123456789abcdef0123456789",
            b"/api/cli-proxy/123e4567-e89b-12d3-a456-426614174000/v1/messages",
        ]
        for sock, path in zip(socks, paths, strict=True):
            sock.sendall(b"GET " + path + b" HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
        lines = _wait_for_line(proc, "PATHS ")
        paths_line = next(line for line in lines if line.startswith("PATHS "))
        assert paths_line == (
            'PATHS ["/api/ge/people/:id/role",'
            '"/api/ge/uploads/:id/files/:id",'
            '"/api/ge/settings/api-keys/:id",'
            '"/api/ge/bundles/:id",'
            '"/api/cli-proxy/:id/v1/messages"]'
        )
        proc.send_signal(signal.SIGTERM)
        term_lines = _wait_for_line(proc, "ge-web sigterm closed", timeout=2.0)
        summary = next(
            line for line in term_lines if line.startswith("ge-web sigterm idle=")
        )
        assert "active_path=/api/ge/people/:id/role" in summary
        assert "user_01EHWNC0FCBHZ3BJ7EGKYXK0E6" not in summary
        assert proc.wait(timeout=2.0) == 143
    finally:
        for sock in socks:
            sock.close()
        if proc.poll() is None:
            proc.kill()
            proc.wait()
