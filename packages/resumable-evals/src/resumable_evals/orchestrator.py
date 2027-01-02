"""Orchestrator: run an episode, and rebuild and resume it when it fails.

Each attempt starts a fresh environment (see ``environments``), a model
proxy on the episode's recording, and the unmodified harness inside the
environment. The harness is pointed at the model proxy with
``ANTHROPIC_BASE_URL`` and at its MCP servers through a generated MCP config
(``{mcp_config}`` in the harness command) that runs a relay to each server's
MCP proxy. Both proxies run here, on the host, and so do the recordings:
nothing of the episode directory enters the environment, so the agent can
neither read an earlier attempt's transcript nor change what a rebuild is
checked against. Determinism controls (pinned clock,
seeds, and pinned randomness with ``random_lib``) apply to every attempt,
the original included. The seed is kept in ``episode.json``, so a resume
cannot change it.

An attempt ends in one of these ways:

- **completed**: the harness exited 0. Done.
- **failed**: the harness or the environment crashed, the harness exited
  non-zero, or the attempt ran past ``attempt_timeout`` (a hang). The next
  attempt rebuilds: same recordings, fresh environment; the proxies replay
  and check up to where the failure happened, then go live.
- **auth_failed**: the model API rejected the credential. The episode stops;
  rebuilding cannot fix that.
- **timed_out**: the episode used up ``timeout``, its live working time
  (see ``model_proxy``: replay is not charged, and a resumed attempt carries
  on from the time the episode had already used). The episode ends there,
  as an uninterrupted one would.
- **diverged**: a proxy found a re-executed result that does not match the
  recording. The harness is stopped. With ``rerun_on_divergence`` the
  recordings are moved to ``diverged-<attempt>/`` and the episode reruns
  from scratch; otherwise the episode ends as diverged.

After a completed attempt the environment is left up, so the final state
can be graded; the caller tears it down.

``episode.json`` in the episode directory records every attempt, the step
each one resumed from, and whether the final result is a resumed one, so
resumed episodes can be filtered or compared.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import shlex
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .environments import DirEnvironment, DockerEnvironment, Environment, Runtime
from .mcp_proxy import McpListener
from .model_proxy import ModelProxy
from .recording import Recording, make_dirs, sync_dir

# Lists /proc inside the environment as [pid, command line]: every process but itself,
# the MCP relays and the waiter (ours, and a relay's port differs every attempt).
# Zombies and kernel threads have none. Ports in rewritten titles (a Postgres backend's
# "127.0.0.1(54321)" or "::1(54321)") differ between runs and are masked; only there.
WAITER = "evals-waiter.py"  # its file name inside the environment
PORT = r"((?:\d{1,3}\.){3}\d{1,3}|[0-9a-fA-F]*:[0-9a-fA-F]*:[0-9a-fA-F:]*)\(\d+\)"
LIST_FAILED = "<process list failed>"
# The shim's error log, read only as a regular file: anyone in the environment can
# replace it with a link (to /dev/zero, say) or a FIFO.
READ_ERRORS = """import os, stat, sys
fd = os.open(sys.argv[1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
if not stat.S_ISREG(os.fstat(fd).st_mode):
    sys.exit(1)
sys.stdout.write(os.fdopen(fd, errors="replace").read())
"""
# Observers (listings, waits, idle checks, probes) run more often in a replay, so they
# take no pinned random counter: an empty seed makes the shim pass through.
UNPINNED = {"RESUMABLE_EVALS_SEED": ""}
PROCESS_LIST = (
    f"WAITER = {WAITER!r}\nPORT = {PORT!r}\n"
    + r"""
import json, os, re
out = []
for pid in os.listdir("/proc"):
    if not pid.isdigit() or int(pid) == os.getpid():
        continue
    try:
        cmd = open(f"/proc/{pid}/cmdline", "rb").read()
    except OSError:
        continue
    cmd = cmd.replace(b"\0", b" ").decode(errors="replace").strip()
    if cmd and "mcp-relay.py" not in cmd and WAITER not in cmd:
        out.append([int(pid), re.sub(PORT, r"\1(N)", cmd)])
print(json.dumps(out))
"""
)


@dataclass
class Episode:
    """One eval episode: its recordings, environment and harness, run until it ends."""

    dir: Path
    harness: list[str]
    environment: Environment
    mcp_servers: dict[str, list[str]] = field(
        default_factory=dict
    )  # name -> argv inside the environment
    state_probes: dict[str, list[str]] = field(
        default_factory=dict
    )  # name -> argv inside; output checked every step
    upstream: str = "https://api.anthropic.com"
    upstream_headers: dict[str, str] = field(
        default_factory=dict
    )  # auth the proxy adds; never enters the environment
    env: dict[str, str] = field(default_factory=dict)
    faketime_lib: str | None = None
    random_lib: str | None = (
        None  # randomness shim (librandpin.so) to preload; see shim/randpin.c
    )
    # argv inside, run once: blocks until the services are up (exit 0), so the boot
    # (Postgres) finishes under the start pin in every attempt instead of racing the
    # first steps
    ready: list[str] | None = None
    ready_timeout: float = 120
    # Docker only: hold each replayed reply until background jobs that had finished by
    # then in the original run have finished again, waiting at most this long (see
    # model_proxy.py); None: off
    settle_timeout: float | None = None
    # argv inside; exits 0 when no background work (queued jobs) is pending: recorded
    # with each reply, and a rebuild waits for it where the original run was idle (see
    # model_proxy.py)
    idle: list[str] | None = None
    # argv inside, run once by a rebuild where the original run was idle: blocks until
    # idle (exit 0); without it the rebuild checks ``idle`` once and notes ``not_idle``
    # instead of waiting
    idle_wait: list[str] | None = None
    clock_mode: str = "frozen"  # or "advancing"; see clock.py
    seed: int = 0
    max_attempts: int = 4
    timeout: float | None = (
        # the episode's live working time, across attempts; see the module docstring
        None
    )
    attempt_timeout: float | None = (
        None  # wall time per attempt, replay included: a hang; the attempt is retried
    )
    rerun_on_divergence: bool = True
    fault_after_steps: int | None = (
        # testing only: fail the first attempt once this many model steps are recorded
        None
    )
    fault: str = (
        "harness"  # what fails: "harness" (killed) or "environment" (container killed)
    )

    @property
    def meta_path(self) -> Path:
        """The episode's ``episode.json``."""
        return self.dir / "episode.json"

    def run(self) -> dict[str, Any]:
        """Run attempts until one completes or the episode ends; return
        ``episode.json``."""
        if self.settle_timeout is not None and not isinstance(
            self.environment, DockerEnvironment
        ):
            raise ValueError(
                "settling lists the environment's processes; only a container has its "
                "own"
            )
        if self.random_lib and self.environment.platform == "darwin":
            raise ValueError(
                "the randomness shim is an ELF preload library; it cannot run on macOS"
            )
        make_dirs(self.dir)
        meta = self._load()
        if meta.setdefault("seed", self.seed) != self.seed:
            # A rebuild with another seed would draw other random values and diverge for
            # no reason.
            raise ValueError(
                f"episode was recorded with seed {meta['seed']}, not {self.seed}"
            )
        self._save(meta)  # seed and start time are settled before anything is recorded
        if meta["status"] != "running":  # a final result stands; its environment too
            return meta
        n = len(meta["attempts"])
        if (self.dir / f"diverged-{n}").is_dir():  # a crash cut this archive short
            self._archive(n)
            meta["attempts"].append(
                {
                    "attempt": n,
                    "outcome": "diverged",
                    "resumed_from_step": None,
                    "detail": "archive interrupted by a crash; finished on restart",
                }
            )
            meta["started"] = time.time()
            self._tag(meta)
            self._save(meta)
        for _ in range(self.max_attempts - len(meta["attempts"])):
            attempt = self._attempt(len(meta["attempts"]), meta["started"])
            meta["attempts"].append(attempt)
            if attempt["outcome"] == "completed":
                meta["status"] = "completed"
            elif attempt["outcome"] in ("auth_failed", "timed_out"):
                meta["status"] = attempt["outcome"]
            elif attempt["outcome"] == "diverged":
                if self.rerun_on_divergence:
                    self._archive(attempt["attempt"])
                    meta["started"] = (
                        time.time()
                    )  # a rerun from scratch is a new original run
                else:
                    meta["status"] = "diverged"
            self._tag(meta)
            self._save(meta)
            if meta["status"] != "running":
                break
        else:
            if meta["status"] == "running":
                meta["status"] = "failed"
                self._save(meta)
        return meta

    # -- one attempt ------------------------------------------------------

    def _attempt(self, n: int, started: float) -> dict[str, Any]:
        """Run one attempt in a fresh environment; return its record for
        ``episode.json``."""
        recording = Recording(self.dir / "model.jsonl")
        recorded = len(recording.of_kind("model"))
        clock = self.environment.clock
        clock.mode = self.clock_mode
        clock.pin(
            started
        )  # boot and harness start-up see the same time in every attempt
        boot_env = clock.env(
            [self.faketime_lib, self.random_lib], self.environment.platform
        ) | {
            "PYTHONHASHSEED": str(self.seed % 2**32),  # Python takes 0 to 2**32 - 1
            "RESUMABLE_EVALS_SEED": str(self.seed),
        }
        if self.random_lib:
            boot_env["RESUMABLE_EVALS_RANDOM_DIR"] = self.environment.random_dir
        try:
            rt = self.environment.start(boot_env)
        except (RuntimeError, OSError) as e:  # a crash in boot: retried like one later
            return _unstarted(n, recorded, f"environment did not start: {e}")
        # Setup after the start: a failure tears down what exists, then counts as a
        # failed attempt if it is one the environment or host can cause.
        undo: list[Callable[[], object]] = []
        try:
            wait_env = (
                boot_env
                | {  # only the blocking waits see the waiter, never the harness
                    "RESUMABLE_EVALS_WAITER": rt.put(
                        WAITER, (Path(__file__).parent / "waiter.py").read_text()
                    )
                }
            )
            if self.ready and not self._wait_ready(rt, wait_env):
                self.environment.stop()
                late = f"environment not ready after {self.ready_timeout}s"
                return _unstarted(n, recorded, late)
            if self.random_lib:
                self._end_boot(rt)
            proxy = ModelProxy(recording, self.upstream, clock, self.upstream_headers)
            undo.append(proxy.close)
            if self.timeout and proxy.live_base is None:
                raise ValueError(
                    "the recording has no live working time (recorded before it was "
                    "kept); resume it without --timeout, or rerun the episode"
                )
            if self.state_probes:
                proxy.state_probe = lambda: self._probe(rt, boot_env)
            if self.settle_timeout is not None:  # 0: neither processes nor idle wait
                proxy.settle_timeout = self.settle_timeout
            if self.settle_timeout:
                proxy.processes = lambda: self._processes(rt)
                proxy.wait_exits = lambda extra, timeout: self._wait_exits(
                    rt, wait_env, extra, timeout
                )
            if self.idle:
                proxy.idle = lambda: self._idle(rt, boot_env)
            # Review, shown invalid: --idle-wait without --idle has nothing recorded to
            # wait for, so it does nothing; refusing it would be a new run refusal (Code
            # rule 14).
            if self.idle_wait:
                proxy.idle_wait = lambda timeout: self._idle_wait(rt, wait_env, timeout)
            wake = (
                threading.Event()
            )  # an attempt's loop re-checks only when this is set
            proxy.on_diverge = proxy.on_live = wake.set
            httpd = proxy.serve(self.environment.proxy_bind)
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            undo.append(httpd.server_close)
            undo.append(httpd.shutdown)  # runs first: serving has started

            # A tool call comes from the model reply recorded last, so it is that step.
            listeners: dict[str, McpListener] = {}

            def stop_listeners() -> None:
                """Stop every MCP listener started so far."""
                for lst in listeners.values():
                    lst.stop()

            undo.append(stop_listeners)
            self._start_mcp(
                rt,
                boot_env | self.env,
                wake.set,
                lambda: max(proxy.steps - 1, 0),
                listeners,
            )
            subst = {
                "workdir": rt.workdir,
                "mcp_config": self._put_mcp_config(rt, listeners),
            }
            # The proxy's URL goes last: an --env value for it would route around the
            # recording.
            env = (
                boot_env
                | self.env
                | {
                    "ANTHROPIC_BASE_URL": f"http://{rt.model_host}:{httpd.server_address[1]}"
                }
            )
            argv, host_env, cwd = rt.command(
                [_expand(a, subst) for a in self.harness], env
            )
            record: dict[str, Any] = {
                "attempt": n,
                "started": time.time(),
                "resumed_from_step": recorded or None,
            }
            # Clocks and the fault hook are set before the harness can make a request.
            proxy.start_live_clock()
            deadline = (
                time.monotonic() + self.attempt_timeout
                if self.attempt_timeout is not None
                else None
            )
            reason: str | None = None
            proc: subprocess.Popen | None = None
            if (after := self.fault_after_steps) is not None and n == 0:

                def fault(steps: int) -> None:
                    """Fail the attempt once ``after`` model steps are recorded."""
                    nonlocal reason
                    if steps >= after and reason is None:
                        reason = f"fault injected ({self.fault}) after step {steps}"
                        if self.fault == "environment":
                            self.environment.kill()
                        if proc is not None:
                            _kill(proc)

                proxy.on_record = fault

            proc = subprocess.Popen(
                argv,
                cwd=cwd,
                env=host_env,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
            )
        except BaseException as e:
            for step in reversed(undo):
                with contextlib.suppress(Exception):
                    step()
            self.environment.stop()
            if isinstance(e, (RuntimeError, OSError)):
                return _unstarted(n, recorded, f"attempt setup failed: {e}")
            raise

        def reap() -> None:
            """Wake the attempt's loop when the harness exits."""
            proc.wait()
            wake.set()

        threading.Thread(target=reap, daemon=True).start()
        timed_out = False
        while (
            True
        ):  # woken by the harness exiting, a divergence or the live clock starting
            wake.clear()
            if proc.poll() is not None:
                break
            if self._divergence_reports():
                reason = reason or "diverged"
                break
            waits = []
            if self.timeout is not None and proxy.is_live:
                if (left := self.timeout - proxy.live_time()) <= 0:
                    timed_out = reason is None
                    reason = (
                        reason or f"episode used its {self.timeout}s of working time"
                    )
                    break
                waits.append(left)
            if deadline:
                if (left := deadline - time.monotonic()) <= 0:
                    reason = reason or f"attempt timeout after {self.attempt_timeout}s"
                    break
                waits.append(left)
            # polling-allowed: blocking Episode._attempt events set wake; one deadline
            wake.wait(min(waits) if waits else None)
        _kill(proc)  # the harness, if a check above ended it, and stray children
        proc.wait()
        for listener in listeners.values():
            listener.stop()  # recordings final before anything reads them
        httpd.shutdown()
        httpd.server_close()
        proxy.close()  # a model request still in flight records nothing now

        reports = self._divergence_reports()
        record |= {
            "ended": time.time(),
            "exit_code": proc.returncode,
            "model_steps": proxy.steps,
            "live_time": round(proxy.live_time(), 3),
        }
        if proxy.settle_timeouts:
            record["settle_timeouts"] = proxy.settle_timeouts
        if proxy.forwarded:
            record["model_api_passed_through"] = sorted(proxy.forwarded)
        if proxy.refused:
            record["model_api_refused"] = sorted(proxy.refused)
        refused = {name: lst.refused for name, lst in listeners.items() if lst.refused}
        if refused:
            record["mcp_connections_refused"] = refused
        if self.random_lib:
            fallbacks = self._random_fallbacks(rt)
            if fallbacks:
                record["random_fallbacks"] = fallbacks
        if reports:
            record |= {
                "outcome": "diverged",
                "reason": "rebuild diverged",
                "divergence": reports,
            }
        elif reason is None and proc.returncode == 0:
            record |= {"outcome": "completed", "reason": None}
        elif timed_out:
            record |= {"outcome": "timed_out", "reason": reason}
        elif proxy.auth_failed and reason is None:
            # Rebuilding cannot fix a credential; stop rather than retry.
            record |= {
                "outcome": "auth_failed",
                "reason": f"model API rejected the credential ({proxy.auth_failed})",
            }
        else:
            if reason is None:
                reason = (
                    "environment died"
                    if not self.environment.alive()
                    else f"harness exited {proc.returncode}"
                )
            record |= {"outcome": "failed", "reason": reason}
        if record["outcome"] != "completed":
            self.environment.stop()
        return record

    def _probe(self, rt: Runtime, env: dict[str, str]) -> dict[str, Any]:
        """Run every state probe inside the environment. Each output is kept whole
        for divergence reports; the comparison uses exit status and hash."""
        out: dict[str, Any] = {}
        for name, argv in self.state_probes.items():
            cmd, host_env, cwd = rt.command(
                [_expand(a, {"workdir": rt.workdir}) for a in argv], env | UNPINNED
            )
            try:
                p = subprocess.run(
                    cmd,
                    env=host_env,
                    cwd=cwd,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    timeout=120,
                )
                result = {
                    "exit": p.returncode,
                    "sha256": hashlib.sha256(p.stdout).hexdigest(),
                }
                result["output"] = p.stdout.decode(errors="replace")
            except subprocess.TimeoutExpired:
                result = {"exit": None, "sha256": None, "output": "probe timed out"}
            out[name] = result
        return out

    def _wait_ready(self, rt: Runtime, env: dict[str, str]) -> bool:
        """Run the blocking ready command once; True if it exits 0 within the ready
        timeout."""
        return self._run_blocking(rt, env, self.ready or [], self.ready_timeout)

    def _run_blocking(
        self, rt: Runtime, env: dict[str, str], argv: list[str], timeout: float
    ) -> bool:
        """Run a command that blocks until what it waits for happens, telling it its
        timeout."""
        env = env | {"RESUMABLE_EVALS_TIMEOUT": f"{max(timeout, 0):.3f}"}
        cmd, host_env, cwd = rt.command(argv, env)
        try:
            p = subprocess.run(
                cmd,
                env=host_env,
                cwd=cwd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=timeout
                + 10,  # one-shot backstop: the command is told its own timeout
            )
        except subprocess.TimeoutExpired:
            return False
        return p.returncode == 0

    def _wait_exits(
        self, rt: Runtime, env: dict[str, str], extra: dict[str, int], timeout: float
    ) -> bool:
        """Wait, with the waiter's pidfd events, until ``extra[cmd]`` processes of
        each cmd exit."""
        running: dict[str, list[int]] = {}
        table = self._process_table(rt)
        if table == [
            (0, LIST_FAILED)
        ]:  # nothing to wait on: fail, never re-list at once
            return False
        for pid, cmd in table:
            running.setdefault(cmd, []).append(pid)
        groups = [
            f"{need}:{','.join(map(str, running.get(cmd, [])))}"
            for cmd, need in extra.items()
        ]
        waiter = env["RESUMABLE_EVALS_WAITER"]
        argv = [*rt.python, waiter, "pids", f"{max(timeout, 0):.3f}", *groups]
        return self._run_blocking(
            rt, {"RESUMABLE_EVALS_WAITER": waiter} | UNPINNED, argv, timeout
        )

    def _idle_wait(self, rt: Runtime, env: dict[str, str], timeout: float) -> bool:
        """Run the blocking idle wait; True if it exits 0 within ``timeout``."""
        return self._run_blocking(rt, env | UNPINNED, self.idle_wait or [], timeout)

    def _idle(self, rt: Runtime, env: dict[str, str]) -> bool:
        """Whether the idle check passes in the environment."""
        cmd, host_env, cwd = rt.command(self.idle or [], env | UNPINNED)
        try:
            return (
                subprocess.run(
                    cmd,
                    env=host_env,
                    cwd=cwd,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    timeout=60,
                ).returncode
                == 0
            )
        except subprocess.TimeoutExpired:
            return False

    def _processes(self, rt: Runtime) -> list[str]:
        """Command lines of the processes running in the environment, sorted."""
        return sorted(cmd for _, cmd in self._process_table(rt))

    def _process_table(self, rt: Runtime) -> list[tuple[int, str]]:
        """``(pid, command line)`` of each process running in the environment."""
        cmd, host_env, cwd = rt.command([*rt.python, "-c", PROCESS_LIST], UNPINNED)
        p = subprocess.run(
            cmd,
            env=host_env,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
        )
        if p.returncode != 0:
            return [(0, LIST_FAILED)]
        return [(pid, cmd) for pid, cmd in json.loads(p.stdout)]

    def _end_boot(self, rt: Runtime) -> None:
        """Tell the randomness shim the harness is starting: draws from here on
        count apart from the boot's, whose number varies (see shim/randpin.c)."""
        cmd, host_env, cwd = rt.command(
            ["touch", f"{self.environment.random_dir}/harness-started"], {}
        )
        subprocess.run(
            cmd,
            env=host_env,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=True,
        )

    def _random_fallbacks(self, rt: Runtime) -> list[str]:
        """Processes the randomness shim could not pin (they drew real randomness).

        Read from inside the environment, so lost with it if it died.
        """
        # No byte limit: Code rule 12 needs a dated incident for one; a regular file the
        # agent made large is left to the principal's decision (PR 5311).
        path = f"{self.environment.random_dir}/errors"
        cmd, host_env, cwd = rt.command([*rt.python, "-c", READ_ERRORS, path], UNPINNED)
        try:
            p = subprocess.run(
                cmd,
                env=host_env,
                cwd=cwd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=60,  # one-shot deadline, as for the idle check
            )
        except subprocess.TimeoutExpired:
            return ["<random diagnostics unreadable: timed out>"]
        return p.stdout.splitlines() if p.returncode == 0 else []

    def _start_mcp(
        self,
        rt: Runtime,
        env: dict[str, str],
        on_diverge: Callable[[], None],
        step: Callable[[], int],
        listeners: dict[str, McpListener],
    ) -> None:
        """Add to ``listeners`` an MCP proxy per server, here on the host, waiting
        for the harness's relay; those made before a failure stay listed."""
        for name, argv in self.mcp_servers.items():
            listeners[name] = McpListener(
                self.dir / f"mcp-{name}.jsonl",
                rt.command([_expand(a, {"workdir": rt.workdir}) for a in argv], env),
                self.environment.proxy_bind,
                on_diverge,
                step,
            )

    def _put_mcp_config(self, rt: Runtime, listeners: dict[str, McpListener]) -> str:
        """Put the relay and the harness's MCP config in the environment; return the
        config's path inside."""
        relay = rt.put("mcp-relay.py", (Path(__file__).parent / "relay.py").read_text())
        servers = {
            name: {
                "command": rt.python[0],
                "args": [*rt.python[1:], relay, rt.model_host, str(listener.port)],
            }
            for name, listener in listeners.items()
        }
        return rt.put("mcp.json", json.dumps({"mcpServers": servers}, indent=2))

    def _divergence_reports(self) -> list[dict[str, Any]]:
        """The divergence reports the proxies saved in this attempt."""
        out = []
        for p in sorted(self.dir.glob("*.diverged.json")):
            try:
                out.append(
                    {"recording": p.name.removesuffix(".diverged.json")}
                    | json.loads(p.read_text())
                )
            except ValueError:
                out.append(
                    {
                        "recording": p.name.removesuffix(".diverged.json"),
                        "detail": "report unreadable",
                    }
                )
        return out

    def _archive(self, n: int) -> None:
        """Move a diverged run's recordings to ``diverged-<n>/``."""
        dest = self.dir / f"diverged-{n}"
        make_dirs(dest)  # exists when a crash interrupted this archive
        for p in [*self.dir.glob("*.jsonl"), *self.dir.glob("*.diverged.json")]:
            p.rename(dest / p.name)
        sync_dir(dest)  # the moves survive a crash in both directories
        sync_dir(self.dir)

    # -- episode.json -----------------------------------------------------

    def _load(self) -> dict[str, Any]:
        """``episode.json`` as saved, or a new one; a saved result stands when no
        attempt is left to change it."""
        if self.meta_path.exists():
            meta = json.loads(self.meta_path.read_text())
            # only an unfinished or out-of-attempts run resumes; the rest are final
            resumable = meta["status"] in ("running", "failed")
            if resumable and len(meta["attempts"]) < self.max_attempts:
                meta["status"] = "running"
            return meta
        return {"status": "running", "started": time.time(), "attempts": []}

    def _tag(self, meta: dict[str, Any]) -> None:
        # The run that counts is everything after the last divergence (which restarted
        # it from scratch).
        """Mark whether the result counts as resumed, and from which steps."""
        attempts = meta["attempts"]
        last_divergence = max(
            (i for i, a in enumerate(attempts) if a["outcome"] == "diverged"),
            default=-1,
        )
        current = attempts[last_divergence + 1 :]
        meta["resumed"] = any(a["resumed_from_step"] is not None for a in current)
        meta["resumed_from_steps"] = [
            a["resumed_from_step"]
            for a in current
            if a["resumed_from_step"] is not None
        ]
        # Only when an attempt actually ran after a divergence.
        meta["reran_after_divergence"] = any(
            a["outcome"] == "diverged" for a in attempts[:-1]
        )

    def _save(self, meta: dict[str, Any]) -> None:
        """Write ``episode.json`` so a crash leaves the old or the new file whole."""
        tmp = self.meta_path.with_suffix(".tmp")
        with tmp.open("w") as f:
            f.write(json.dumps(meta, indent=2))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.meta_path)
        sync_dir(self.dir)  # the rename itself survives a crash


def api_key_headers(key: str) -> dict[str, str]:
    """Upstream auth headers for an API key."""
    return {"x-api-key": key}


def oauth_headers(token: str) -> dict[str, str]:
    """Upstream auth headers for a Claude OAuth token."""
    return {"Authorization": f"Bearer {token}", "anthropic-beta": "oauth-2025-04-20"}


def _unstarted(n: int, recorded: int, reason: str) -> dict[str, Any]:
    """The record of an attempt whose environment never got to run the harness."""
    now = time.time()
    return {
        "attempt": n,
        "started": now,
        "resumed_from_step": recorded or None,
        "ended": now,
        "exit_code": None,
        "model_steps": recorded,
        "outcome": "failed",
        "reason": reason,
    }


def _kill(proc: subprocess.Popen) -> None:
    """Kill the process's whole group, if it is still there."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGKILL)


def _expand(arg: str, values: dict[str, str]) -> str:
    """``arg`` with each ``{name}`` in ``values`` replaced; other braces (shell, awk,
    JSON) pass through as written."""
    for name, value in values.items():
        arg = arg.replace("{" + name + "}", value)
    return arg


def main(argv: list[str] | None = None) -> int:
    """The ``resumable-evals`` command line."""
    parser = argparse.ArgumentParser(
        prog="resumable-evals", description=__doc__.splitlines()[0]
    )
    parser.add_argument(
        "--episode",
        required=True,
        type=Path,
        help="episode directory (recordings, episode.json)",
    )
    parser.add_argument("--image", help="Docker image: a fresh container per attempt")
    parser.add_argument(
        "--name", help="container name (default: from the episode directory's path)"
    )
    parser.add_argument(
        "--docker-arg",
        action="append",
        default=[],
        help="extra `docker run` argument (repeat)",
    )
    parser.add_argument(
        "--volume",
        action="append",
        default=[],
        metavar="NAME=PATH",
        help="volume mounted at PATH, recreated empty every attempt (repeat)",
    )
    parser.add_argument(
        "--proxy-bind",
        default="127.0.0.1",
        help="model proxy address the container can reach",
    )
    parser.add_argument(
        "--base",
        type=Path,
        help="without --image: base directory, copied fresh per attempt",
    )
    parser.add_argument(
        "--workdir",
        help="harness working directory (inside the container with --image)",
    )
    parser.add_argument(
        "--mcp",
        action="append",
        default=[],
        metavar="NAME=COMMAND",
        help="MCP server to proxy; {workdir} expands",
    )
    parser.add_argument(
        "--state-probe",
        action="append",
        default=[],
        metavar="NAME=COMMAND",
        help="command run inside the environment every step; its output must replay "
        "(repeat)",
    )
    parser.add_argument("--upstream", default="https://api.anthropic.com")
    parser.add_argument(
        "--api-key-env",
        help="host env var holding an Anthropic API key the proxy adds upstream",
    )
    parser.add_argument(
        "--oauth-token-env",
        help="host env var holding a Claude OAuth token the proxy adds upstream",
    )
    parser.add_argument(
        "--faketime-lib",
        help="libfaketime library to preload into the harness and everything it starts",
    )
    parser.add_argument(
        "--ready",
        metavar="COMMAND",
        help="command run once inside the environment before the harness starts: "
        "blocks until the "
        "services are up and exits 0 (RESUMABLE_EVALS_WAITER and "
        "RESUMABLE_EVALS_TIMEOUT are set)",
    )
    parser.add_argument("--ready-timeout", type=float, default=120)
    parser.add_argument(
        "--settle-timeout",
        type=float,
        default=30,
        help="with --image: seconds a replayed reply waits for background jobs to "
        "finish as they had "
        "in the original run (0: don't wait)",
    )
    parser.add_argument(
        "--idle",
        metavar="COMMAND",
        help="command run inside the environment that succeeds when no background work "
        "is pending; "
        "recorded with each reply",
    )
    parser.add_argument(
        "--idle-wait",
        metavar="COMMAND",
        help="command a rebuild runs once inside the environment where the original "
        "run was idle: "
        "blocks until idle and exits 0 (RESUMABLE_EVALS_WAITER and "
        "RESUMABLE_EVALS_TIMEOUT are set); needs --idle",
    )
    parser.add_argument(
        "--random-lib",
        help="randomness shim (librandpin.so) to preload into everything in the "
        "environment",
    )
    parser.add_argument(
        "--env",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="environment variable for the harness (repeat)",
    )
    parser.add_argument(
        "--clock",
        choices=["frozen", "advancing"],
        default="frozen",
        help="pinned clock mode (see clock.py)",
    )
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--max-attempts", type=int, default=4)
    parser.add_argument(
        "--timeout",
        type=float,
        help="the episode's live working time in seconds, across attempts (replay is "
        "not charged); "
        "using it up ends the episode as timed_out",
    )
    parser.add_argument(
        "--attempt-timeout",
        type=float,
        help="wall time per attempt in seconds, replay included; past it the attempt "
        "is a hang and is retried",
    )
    parser.add_argument("--no-rerun-on-divergence", action="store_true")
    parser.add_argument(
        "--fault-after-steps",
        type=int,
        help="testing: fail the first attempt after N model steps",
    )
    parser.add_argument(
        "--fault", choices=["harness", "environment"], default="harness"
    )
    parser.add_argument(
        "harness",
        nargs=argparse.REMAINDER,
        help="-- harness command; {mcp_config}, {workdir} expand",
    )
    args = parser.parse_args(argv)
    cmd = args.harness[1:] if args.harness[:1] == ["--"] else args.harness
    if not cmd:
        parser.error("missing harness command after --")
    servers = {}
    for spec in args.mcp:
        name, _, command = spec.partition("=")
        servers[name] = shlex.split(command)
    probes = {}
    for spec in args.state_probe:
        name, _, command = spec.partition("=")
        probes[name] = ["sh", "-c", command]
    if args.image:
        # hash the full path: each start removes its name, so alike episodes must differ
        where = args.episode.resolve()
        tag = hashlib.sha256(str(where).encode()).hexdigest()[:8]
        name = args.name or f"resumable-{where.name}-{tag}"
        volumes = dict(v.partition("=")[::2] for v in args.volume)
        environment: Environment = DockerEnvironment(
            args.image,
            name,
            workdir=args.workdir or "/work",
            run_args=args.docker_arg,
            volumes=volumes,
            proxy_bind=args.proxy_bind,
        )
    elif args.base and args.workdir:
        environment = DirEnvironment(args.base, Path(args.workdir))
    else:
        parser.error("give --image, or --base and --workdir")
    headers = {}
    # pop: read once, then gone from this process's environment, so nothing it starts
    # inherits the credential
    if args.api_key_env:
        headers = api_key_headers(os.environ.pop(args.api_key_env))
        if args.oauth_token_env:  # unused, yet not left for the harness to inherit
            os.environ.pop(args.oauth_token_env, None)
    elif args.oauth_token_env:
        headers = oauth_headers(os.environ.pop(args.oauth_token_env))
    episode = Episode(
        dir=args.episode,
        harness=cmd,
        environment=environment,
        mcp_servers=servers,
        state_probes=probes,
        upstream=args.upstream,
        env=dict(kv.partition("=")[::2] for kv in args.env),
        upstream_headers=headers,
        faketime_lib=args.faketime_lib,
        random_lib=args.random_lib,
        ready=["sh", "-c", args.ready] if args.ready else None,
        ready_timeout=args.ready_timeout,
        settle_timeout=args.settle_timeout if args.image else None,
        idle=["sh", "-c", args.idle] if args.idle else None,
        idle_wait=["sh", "-c", args.idle_wait] if args.idle_wait else None,
        clock_mode=args.clock,
        seed=args.seed,
        max_attempts=args.max_attempts,
        timeout=args.timeout,
        attempt_timeout=args.attempt_timeout,
        rerun_on_divergence=not args.no_rerun_on_divergence,
        fault_after_steps=args.fault_after_steps,
        fault=args.fault,
    )
    meta = episode.run()
    print(
        json.dumps(
            {
                k: meta[k]
                for k in (
                    "status",
                    "resumed",
                    "resumed_from_steps",
                    "reran_after_divergence",
                )
                if k in meta
            }
        )
    )
    return 0 if meta["status"] == "completed" else 1


if __name__ == "__main__":
    sys.exit(main())
