"""Stdio MCP server for a shop whose orders are shipped by a background worker.

``order`` queues an order (status pending) and returns at once; a worker
thread ships each pending order a second later (monotonic time: the pinned
clock does not move within a step). ``cancel`` cancels the last order unless
it has shipped. So ``cancel``'s answer depends on whether the worker got
there first: in the original run the model's thinking time lets it; a
replay is fast enough to beat it, unless the rebuild waits for the queue to
drain. Uses psql over TCP, like pg_mcp_server.py. After every change the
pending count is written to /work/pending, which an idle wait can watch.
"""

import json
import os
import queue
import subprocess
import sys
import threading
import time

PSQL = [
    "psql",
    "-h",
    "127.0.0.1",
    "-U",
    "postgres",
    "-qAt",
    "-v",
    "ON_ERROR_STOP=1",
    "-c",
]


def sql(q):
    """Run one statement through psql and return its output."""
    return subprocess.run(
        [*PSQL, q], capture_output=True, text=True, check=True
    ).stdout.strip()


if subprocess.run(["pg_isready", "-h", "127.0.0.1", "-q"]).returncode != 0:
    sys.exit("postgres is not up: the episode's ready command waits for it")
sql("CREATE TABLE IF NOT EXISTS orders (id serial PRIMARY KEY, status text NOT NULL)")


# New orders and when they were placed (monotonic), for the worker.
placed: queue.Queue[tuple[str, float]] = queue.Queue()
reporting = threading.Lock()  # the server and the worker both report


def report_pending():
    """Write the pending count to /work/pending in one rename, so a watcher sees it
    whole."""
    with reporting:
        n = sql("SELECT count(*) FROM orders WHERE status = 'pending'")
        with open("/work/pending.tmp", "w") as f:
            f.write(n)
        os.rename("/work/pending.tmp", "/work/pending")


def worker():
    """Ship each order a second after it is placed, unless it was cancelled first."""
    while True:
        order, at = placed.get()
        time.sleep(max(0.0, at + 1 - time.monotonic()))  # the work itself
        sql(
            f"UPDATE orders SET status = 'shipped' WHERE id = {order} AND status = "
            "'pending'"
        )
        report_pending()


report_pending()
threading.Thread(target=worker, daemon=True).start()

for line in sys.stdin:
    msg = json.loads(line)
    if "id" not in msg:
        continue
    method = msg["method"]
    if method == "initialize":
        result = {
            "protocolVersion": "2025-06-18",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "shop", "version": "0"},
        }
    elif method == "tools/list":
        result = {
            "tools": [
                {
                    "name": n,
                    "description": n,
                    "inputSchema": {"type": "object", "properties": {}},
                }
                for n in ("order", "cancel")
            ]
        }
    elif method == "tools/call" and msg["params"]["name"] == "order":
        n = sql("INSERT INTO orders (status) VALUES ('pending') RETURNING id")
        placed.put((n, time.monotonic()))
        report_pending()
        result = {"content": [{"type": "text", "text": f"order {n} placed"}]}
    elif method == "tools/call":
        n = sql("SELECT id FROM orders ORDER BY id DESC LIMIT 1")
        # One conditional write, so the worker cannot ship it between a read and this.
        if not n:
            text = "no order to cancel"
        elif sql(
            f"UPDATE orders SET status = 'cancelled' WHERE id = {n} AND status = "
            "'pending' RETURNING id"
        ):
            report_pending()
            text = f"order {n} cancelled"
        else:
            status = sql(f"SELECT status FROM orders WHERE id = {n}")
            text = f"order {n} already {status}"
        result = {"content": [{"type": "text", "text": text}]}
    else:
        result = {}
    sys.stdout.write(
        json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}) + "\n"
    )
    sys.stdout.flush()
