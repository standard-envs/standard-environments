"""The world's sidecar in a trial: `serve` builds one case's world from this layout, makes its authority and serves
every fake on its real names; `state` is the collect hook that has the running world write `state.json`."""

from __future__ import annotations

import argparse
import os
import signal
import sys
import threading
import urllib.request
from collections.abc import Mapping
from http.server import ThreadingHTTPServer
from pathlib import Path

from authority import certificate
from exchange import Answer, Call
from reviewer_relay import PLACEHOLDER
from reviewer_relay import serve as serve_relay
from server import Router, serve
from world import PLUGIN, World, build

#: The case folders, and the shallow copy of the one case commit, where the generator puts them in the build context.
CASES = PLUGIN / "evals" / "generator" / "cases"
SOURCE = PLUGIN.parents[2] / "case-commit.git"
#: Where the world keeps its log and state (the artifacts), and the two volumes `main` mounts read-only.
OUT, TRUST, KEYS = Path("/var/world"), Path("/var/world-trust"), Path("/var/world-keys")
#: The fakes' HTTPS port, the loopback port only the collect hook in this container can reach, and the relay's port.
PORT, CONTROL, RELAY = 443, 8099, 8098
STATE = "state.json"
# Review (headless, 2026-12-05), not changed: the host's key name is the operator's own variable, and the role
# is fixed beside the fixer's `REVIEWER_ENV`; changing it in `bundle.toml` fails the reviewer tests.
#: The host's reviewer key and the gateway's address reach this container as these env names and stay in it; `main`
#: gets the placeholder, as the file `REVIEWER_KEY_FILE` on the keys volume (STA-488).
REVIEWER_KEY_ENV, REVIEWER_GATEWAY_ENV = "GE_SUBAGENT_REVIEWER_KEY", "GE_SUBAGENT_REVIEWER_BASE_URL"
REVIEWER_KEY_FILE = "reviewer-key"


# Review finding shown invalid: this router adds no stray lines to `calls.jsonl`. Only the collect hook
# inside this container reaches loopback 8099, it sends `127.0.0.1`, and `finish.py` reads no `unknown_host` line.
class StateWriter:
    """The control listener's one answer: write what every fake holds now to `state.json`."""

    HOSTS: tuple[str, ...] = ("127.0.0.1",)

    def __init__(self, world: World, path: Path) -> None:
        """Write `world`'s state to `path` when asked."""
        self._world, self._path = world, path

    def answer(self, call: Call) -> Answer:
        """A POST to `/state` writes the file; any other request gets a 404."""
        if (call.method, call.path) != ("POST", "/state"):
            return Answer(404, {"error": "only POST /state is answered here"})
        self._world.write_state(self._path)
        return Answer(200, {"written": str(self._path)})


def _land(name: str, data: bytes, volume: Path, *, mode: int) -> None:
    """Put `data` on `volume` as the file `name`; it lands whole, by a rename inside the volume."""
    volume.mkdir(parents=True, exist_ok=True)
    landing = volume / f".{name}"
    # Created with its final mode, so no moment exists when a key is readable by group or other.
    with os.fdopen(os.open(landing, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode), "wb") as written:
        written.write(data)
    os.replace(landing, volume / name)


def _publish(made: Path, volume: Path, *, mode: int) -> None:
    """Put the one file `made` on `volume` under its own name; it lands whole, by a rename inside the volume."""
    _land(made.name, made.read_bytes(), volume, mode=mode)


def publish_reviewer_placeholder(keys: Path, env: Mapping[str, str] = os.environ) -> None:
    """Write the relay's placeholder (never the key) to `keys` as an owner-only file, unless the host set no key."""
    if env.get(REVIEWER_KEY_ENV, ""):
        _land(REVIEWER_KEY_FILE, PLACEHOLDER.encode(), keys, mode=0o600)


def reviewer_relay_servers(port: int, env: Mapping[str, str] = os.environ) -> list[ThreadingHTTPServer]:
    """Start the relay on `port`, holding the host's key and calling its gateway, only when the host set both."""
    key, gateway = env.get(REVIEWER_KEY_ENV, ""), env.get(REVIEWER_GATEWAY_ENV, "")
    # Review (headless, 2026-12-05), not changed: a key with no gateway still gets a placeholder and no relay. Compose's
    # `:?` stops that pairing before the sidecar runs, and a new refusal here is a new gate (Code rule 14).
    return [serve_relay(gateway, key, ("0.0.0.0", port))] if key and gateway else []


def start(args: argparse.Namespace) -> tuple[World, list[ThreadingHTTPServer]]:
    """Build the case's world, serve it over HTTPS, its state on loopback and the reviewer relay, then publish the
    placeholder and the job's key and, last, the authority's certificate, the file that says the world is ready."""
    args.out.mkdir(parents=True, exist_ok=True)
    world = build(CASES / args.case, args.out, SOURCE)
    # Review finding shown invalid: the leaf's key does not reach the artifacts. `/var/world` is the world's own
    # folder, and a task collects only `calls.jsonl` and `state.json` from it, by name.
    tls = args.out / "tls"
    tls.mkdir(mode=0o700, exist_ok=True)
    authority, context = certificate(tls, world.router.hosts)
    # Review finding shown invalid: a failed second listener does not leave the first serving alone. `serve` runs
    # each in a daemon thread, so the error raised here ends the process.
    servers = [
        serve(world.router, ("0.0.0.0", args.port), context),
        serve(Router(world.log, [StateWriter(world, args.out / STATE)]), ("127.0.0.1", args.control)),
        *reviewer_relay_servers(args.relay),
    ]
    args.keys.mkdir(mode=0o700, parents=True, exist_ok=True)
    args.keys.chmod(0o700)  # a volume folder that exists already keeps its own mode through mkdir
    publish_reviewer_placeholder(args.keys)  # first: start.sh waits for the job key, so it also finds this file
    _publish(world.job_key, args.keys, mode=0o600)
    _publish(authority, args.trust, mode=0o644)
    return world, servers


def _serve(args: argparse.Namespace) -> int:
    """Start the world, say where it listens, and wait for SIGTERM or SIGINT; then stop every listener."""
    try:
        world, servers = start(args)
    # Review finding shown invalid: a missing case commit is no traceback. `shallow_copy` reads git's exit
    # status and raises `ValueError`, which is refused here by name.
    except ValueError as error:
        print(f"world: {error}", file=sys.stderr)
        return 1
    hosts, (fakes, control) = len(world.router.hosts), servers[:2]
    print(f"world: {hosts} hosts served on port {fakes.server_port}, state on port {control.server_port}", flush=True)
    stopping = threading.Event()
    for name in (signal.SIGTERM, signal.SIGINT):
        signal.signal(name, lambda *_: stopping.set())
    stopping.wait()
    for server in servers:
        server.shutdown()
        server.server_close()
    return 0


def _state(args: argparse.Namespace) -> int:
    """Ask the running world to write its state; the hook's own timeout bounds the wait."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    request = urllib.request.Request(f"http://127.0.0.1:{args.control}/state", method="POST")
    try:
        with opener.open(request) as answer:
            print(answer.read().decode())
    except OSError as error:
        print(f"world: the state was not written: {type(error).__name__}: {error}", file=sys.stderr)
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    """Run `serve` or `state`; the defaults are the trial's paths and ports."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    served = commands.add_parser("serve", help="build the case's world and serve it")
    served.add_argument("--case", required=True, help="the case's folder name under evals/generator/cases/")
    served.add_argument("--port", type=int, default=PORT)
    served.add_argument("--relay", type=int, default=RELAY)
    served.add_argument("--out", type=Path, default=OUT)
    served.add_argument("--trust", type=Path, default=TRUST)
    served.add_argument("--keys", type=Path, default=KEYS)
    for command in (served, commands.add_parser("state", help="have the running world write state.json")):
        command.add_argument("--control", type=int, default=CONTROL)
    args = parser.parse_args(argv)
    return _serve(args) if args.command == "serve" else _state(args)


if __name__ == "__main__":
    sys.exit(main())
