"""MCP proxy for stdio servers.

The harness launches this instead of the MCP server, one proxy per server and
one recording file per proxy::

    python -m resumable_evals.mcp_proxy --recording ep/fs.jsonl -- fs-server --root
    /work

Every message is passed through unchanged except ``tools/call``, which is
executed one at a time in arrival order (in the original run too, so the
order that was recorded is the order the environment saw).

There is no mode flag. While the recording still has tool calls left the
proxy is rebuilding: each call must equal the next recorded request (else it
is refused before reaching the server) and its result must match the
recorded result. Once the recording is exhausted the proxy is live and
appends each call, fsynced, before the reply reaches the harness.

On divergence the harness gets a JSON-RPC error for that call, details are
written to ``<recording>.diverged.json``, the server is stopped and the proxy
exits with status 3. See docs/DESIGN.md.

The orchestrator runs it on the host, behind a :class:`McpListener`: the
harness inside the environment launches ``relay.py``, which connects to the
listener, and the real server is started inside the environment with
``docker exec``. The recording never enters the environment.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import queue
import socket
import subprocess
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any, BinaryIO

from .rebuild import Diverged, RebuildCursor
from .recording import Recording

DIVERGED_EXIT = 3


def tool_request(params: Any) -> Any:
    """What identifies a tool call: its params minus ``_meta`` (progress tokens and
    other per-session ids); params that are not an object (or none), as sent."""
    if not isinstance(params, dict):  # null or missing too: the server answers it
        return params
    return {k: v for k, v in params.items() if k != "_meta"}


def tool_response(msg: dict[str, Any]) -> dict[str, Any]:
    """What a tool call's reply is checked on: its result or error."""
    return {k: msg[k] for k in ("result", "error") if k in msg}


def _parse(line: bytes) -> dict[str, Any] | None:
    """A JSON-RPC message as a dict, or None if the line is not one."""
    try:
        msg = json.loads(line)
    except ValueError:
        return None
    return msg if isinstance(msg, dict) else None


class StdioProxy:
    """Proxies one stdio MCP server: records tool calls, or replays and checks them."""

    def __init__(
        self,
        recording: Recording,
        server_cmd: list[str],
        client_in: BinaryIO,
        client_out: BinaryIO,
        env: dict[str, str] | None = None,
        cwd: str | None = None,
        on_diverge: Callable[[], None] | None = None,
        step: Callable[[], int] | None = None,
    ):
        """Start the server; ``client_in`` and ``client_out`` are the harness's side.
        ``step`` gives the agent step a call belongs to; without it, calls count."""
        self.recording = recording
        self.on_diverge = on_diverge  # called once a divergence is saved
        self.step = step
        self.cursor = RebuildCursor(recording)
        self.client_in = client_in
        self.client_out = client_out
        self.server = subprocess.Popen(
            server_cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env, cwd=cwd
        )
        assert self.server.stdin is not None and self.server.stdout is not None
        self._server_in, self._server_out = self.server.stdin, self.server.stdout
        self.diverged: Diverged | None = None
        self._tool_count = len(recording.of_kind("tool"))
        self._calls: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self._inflight: dict[str, Any] | None = None
        self._done = threading.Event()
        self._stop = threading.Event()
        self._client_lock = threading.Lock()
        self._server_lock = threading.Lock()
        self._record_lock = threading.RLock()  # held while a reply is recorded
        self._closed = False  # set by close(): nothing is recorded after it

    @property
    def diverged_path(self) -> Path:
        """Where a divergence report for this recording is saved."""
        return self.recording.path.with_name(
            self.recording.path.name + ".diverged.json"
        )

    def run(self) -> int:
        """Relay until the client closes or a divergence; return the server's exit
        code."""
        for target in (self._pump_client, self._pump_server, self._dispatch):
            threading.Thread(target=target, daemon=True).start()
        self._stop.wait()
        if self.server.poll() is None:
            self._close_server_stdin()
            exited = threading.Event()  # set by a blocking wait, not by re-checking

            def reap() -> None:
                """Wait for the server to exit."""
                self.server.wait()
                exited.set()

            threading.Thread(target=reap, daemon=True).start()
            if not exited.wait(10):
                self.server.kill()
                self.server.wait()
        if self.diverged:
            return DIVERGED_EXIT
        return self.server.returncode or 0

    # -- plumbing ---------------------------------------------------------

    def _to_client(self, data: bytes | dict[str, Any]) -> None:
        """Send a line or message to the harness, ignoring a client already gone."""
        if isinstance(data, dict):
            data = json.dumps(data, separators=(",", ":")).encode() + b"\n"
        with self._client_lock:
            try:
                self.client_out.write(data)
                self.client_out.flush()
            except OSError:
                # client gone (harness killed); a reply already recorded is the step the
                # design may lose
                pass

    def _to_server(self, data: bytes | dict[str, Any]) -> None:
        """Send a line or message to the server, ignoring a server already gone."""
        if isinstance(data, dict):
            data = json.dumps(data, separators=(",", ":")).encode() + b"\n"
        with self._server_lock:
            try:
                self._server_in.write(data)
                self._server_in.flush()
            except (BrokenPipeError, ValueError):
                pass  # server gone; _pump_server sees EOF and stops

    def _close_server_stdin(self) -> None:
        """Close the server's stdin so it sees the client finish."""
        with self._server_lock, contextlib.suppress(OSError):
            self._server_in.close()

    def _pump_client(self) -> None:
        """Queue the client's tool calls and pass its other messages straight on."""
        try:
            for line in self.client_in:
                msg = _parse(line)
                if (
                    msg is not None
                    and msg.get("method") == "tools/call"
                    and "id" in msg
                ):
                    self._calls.put(msg)
                else:
                    self._to_server(line)
        except OSError:
            # the client's connection was reset (the harness was killed): same as it
            # closing
            pass
        self._calls.put(
            None
        )  # client closed: finish queued calls, then close the server

    def _pump_server(self) -> None:
        """Pass the server's messages to the client, finishing the call in flight."""
        # No frame-size cap: Code rule 12 needs a dated incident for one, rule 14 the
        # principal's yes for a new refusal; oversized lines are left to their decision.
        for line in self._server_out:
            msg = _parse(line)
            call = self._inflight
            if (
                call is not None
                and msg is not None
                and "method" not in msg
                and msg.get("id") == call["id"]
                and ("result" in msg or "error" in msg)
            ):
                self._finish_call(call, msg, line)
                self._inflight = None
                self._done.set()
            else:
                # Review, shown invalid: a reply with the wrong ID leaves the client
                # waiting on the same call too, so it hangs as without the proxy, and
                # --attempt-timeout ends it; a deadline here would be a second one.
                self._to_client(line)
        self._done.set()
        self._stop.set()

    # -- tool calls -------------------------------------------------------

    def _dispatch(self) -> None:
        """Send queued tool calls one at a time, in order, each checked against the
        recording."""
        while (call := self._calls.get()) is not None:
            try:
                self.cursor.expect_tool(tool_request(call.get("params")))
            except Diverged as d:
                self._diverge(call, d)
                return
            self._done.clear()
            self._inflight = call
            self._to_server(call)
            self._done.wait()
            if self.diverged or self._stop.is_set():
                return
        self._close_server_stdin()

    def _finish_call(
        self, call: dict[str, Any], reply: dict[str, Any], line: bytes
    ) -> None:
        """Record a live tool result, or check a replayed one, then answer the
        client."""
        with self._record_lock:
            if self._closed:
                return
            request = tool_request(call.get("params"))
            response = tool_response(reply)
            if self.cursor.next_tool_call() is not None:
                try:
                    self.cursor.check_tool(request, response)
                except Diverged as d:
                    self._diverge(call, d, response)
                    return
            else:
                step = self.step() if self.step else self._tool_count
                self.recording.append(step, "tool", request, response)
                self._tool_count += 1
            self._to_client(line)

    def close(self) -> None:
        """Record nothing more, even from a server whose child outlived it."""
        with self._record_lock:
            self._closed = True

    def _diverge(self, call: dict[str, Any], d: Diverged, response: Any = None) -> None:
        """Save the divergence report, fail the call and stop the proxy."""
        with self._record_lock:
            if not self._closed:
                self._save_divergence(call, d, response)

    def _save_divergence(
        self, call: dict[str, Any], d: Diverged, response: Any
    ) -> None:
        """Write the divergence report, answer the call with it and stop the proxy."""
        self.diverged = d
        report = {
            "seq": d.event.seq,
            "step": d.event.step,
            "recorded_request": d.event.request,
            "recorded_response": d.event.response,
            "request": tool_request(call.get("params")),
            "response": response,
            "detail": str(d.mismatch),
        }
        with self.diverged_path.open("w") as f:
            json.dump(report, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        print(f"resumable-evals: rebuild {d}", file=sys.stderr)
        self._to_client(
            {
                "jsonrpc": "2.0",
                "id": call["id"],
                "error": {"code": -32000, "message": f"resumable-evals: rebuild {d}"},
            }
        )
        if self.on_diverge:  # after the error: the wake stops the harness
            self.on_diverge()
        self.server.terminate()
        self._stop.set()


class McpListener:
    """One MCP server's proxy, on the host, for one attempt.

    Listens on ``bind`` (a free port: :attr:`port`); the first connection,
    from ``relay.py`` in the environment, gets a :class:`StdioProxy` on
    ``recording_path`` with the server started by ``server`` (argv, process
    env, cwd: a command that runs it inside the environment). A second
    connection is refused and counted in :attr:`refused`: its proxy would
    start the recording over from the first call.
    """

    def __init__(
        self,
        recording_path: Path,
        server: tuple[list[str], dict[str, str], str | None],
        bind: str,
        on_diverge: Callable[[], None] | None = None,
        step: Callable[[], int] | None = None,
    ):
        """Listen on ``bind`` for the relay; the server starts once it connects."""
        self.recording_path = recording_path
        self.on_diverge = on_diverge
        self.step = step
        self.server = server
        self.sock = socket.create_server((bind, 0))
        self.port: int = self.sock.getsockname()[1]
        self.refused = 0
        self.proxy: StdioProxy | None = None
        self._conn: socket.socket | None = None
        self._serving: threading.Thread | None = None
        self._lock = threading.Lock()  # a connection registers, or stop() wins
        self._stopped = False
        self._accepting = threading.Thread(target=self._accept, daemon=True)
        self._accepting.start()

    def _accept(self) -> None:
        """Serve the first connection; refuse later ones, which would be a second
        client."""
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return  # stopped
            with self._lock:
                if self._stopped:
                    conn.close()
                    return
                if self.proxy is not None:
                    self.refused += 1
                    conn.close()
                    continue
                argv, env, cwd = self.server
                try:
                    proxy = StdioProxy(
                        Recording(self.recording_path),
                        argv,
                        conn.makefile("rb"),
                        conn.makefile("wb"),
                        env,
                        cwd,
                        self.on_diverge,
                        self.step,
                    )
                except OSError as e:  # the server would not start: the client sees EOF
                    print(f"resumable-evals: MCP server {argv}: {e}", file=sys.stderr)
                    with contextlib.suppress(OSError):
                        conn.shutdown(socket.SHUT_RDWR)
                    conn.close()
                    continue
                self._conn, self.proxy = conn, proxy
                self._serving = threading.Thread(target=self._serve, daemon=True)
                self._serving.start()

    def _serve(self) -> None:
        """Run the proxy for the connection, closing it when the proxy ends."""
        assert self.proxy is not None and self._conn is not None
        try:
            self.proxy.run()
        finally:
            # The proxy's makefile() streams keep the socket open past close(), so
            # shut it down: the client sees EOF when the server has exited.
            with contextlib.suppress(OSError):
                self._conn.shutdown(socket.SHUT_RDWR)
            self._conn.close()

    def stop(self) -> None:
        """Close the connection and wait for the proxy, so the recording is final."""
        with self._lock:
            self._stopped = True  # no connection registers after this
        # close() does not wake a blocked accept() on Linux; a connection of our own
        # does, and the accept loop then sees it is stopped.
        with contextlib.suppress(OSError):
            socket.create_connection(self.sock.getsockname()[:2]).close()
        self._accepting.join()
        self.sock.close()
        if self._conn is not None:
            with contextlib.suppress(OSError):
                self._conn.shutdown(socket.SHUT_RDWR)  # the proxy sees the client go
        if self._serving is not None:
            self._serving.join(15)
            if self._serving.is_alive() and self.proxy is not None:
                self.proxy.server.kill()
                self._serving.join(15)
        if self.proxy is not None:  # a server's child may still hold its output open
            self.proxy.close()


def main(argv: list[str] | None = None) -> int:
    """Proxy the server given after ``--`` on this process's stdin and stdout."""
    parser = argparse.ArgumentParser(
        prog="python -m resumable_evals.mcp_proxy", description=__doc__.splitlines()[0]
    )
    parser.add_argument(
        "--recording", required=True, type=Path, help="JSONL recording for this server"
    )
    parser.add_argument(
        "server", nargs=argparse.REMAINDER, help="-- server command and arguments"
    )
    args = parser.parse_args(argv)
    cmd = args.server[1:] if args.server[:1] == ["--"] else args.server
    if not cmd:
        parser.error("missing server command after --")
    proxy = StdioProxy(
        Recording(args.recording), cmd, sys.stdin.buffer, sys.stdout.buffer
    )
    return proxy.run()


if __name__ == "__main__":
    sys.exit(main())
