"""Environments: where an episode's harness, tools and MCP servers run.

An environment is started fresh from its base for every attempt; the rebuild
relies on that. Its :attr:`~Environment.clock` exists before it starts, so
the first pin is in place when its own services boot; ``start`` takes the
variables those services need (pinned clock, seeds) and returns a
:class:`Runtime`: how to run commands inside the environment and the paths
and host names things have as seen from inside it.

- :class:`DockerEnvironment` (the real one): a new container from the base
  image per attempt. The harness and the MCP servers run inside it via
  ``docker exec``. Nothing of the episode directory is mounted: the
  recordings stay on the host, where the proxies run, so the agent can
  neither read them (an earlier attempt's transcript included) nor change
  them. The harness reaches the proxies at ``host.docker.internal``: the
  model proxy over HTTP, each MCP proxy through a small relay copied into
  the container (see ``relay.py``). The pinned clock file lives in the
  container itself, and the container is created with the clock variables,
  so the image's services (Postgres) run on it.
- :class:`DirEnvironment`: a fresh copy of a directory, for local work and
  tests without Docker.
"""

from __future__ import annotations

import io
import os
import shutil
import subprocess
import sys
import tarfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from .clock import Clock

CONTAINER_CLOCK = "/run/resumable-evals/clock"
CONTAINER_RANDOM = "/run/resumable-evals/random"

Command = tuple[
    list[str], dict[str, str], str | None
]  # argv, host process env, host cwd


@dataclass
class Runtime:
    """How to reach a started environment: its paths, Python, commands and files."""

    workdir: str  # harness working directory, as seen inside
    model_host: str  # host name of the proxies, as seen inside
    python: list[str]  # runs Python inside
    command: Callable[
        [list[str], dict[str, str]], Command
    ]  # run argv inside with these env vars
    put: Callable[
        [str, str], str
    ]  # put a file (name, content) inside for the harness; returns its path inside


class Environment(Protocol):
    """What the orchestrator needs of an environment: a fresh start per attempt."""

    proxy_bind: (
        str  # address the model proxy listens on so the environment can reach it
    )
    platform: str  # OS inside: "linux", "darwin"
    clock: (
        Clock  # the environment's pinned clock; pins before start take effect at boot
    )
    # where the randomness shim keeps its counters, as seen inside; empty at every start
    random_dir: str

    def start(self, boot_env: dict[str, str]) -> Runtime:
        """Tear down any previous instance and bring up a fresh one from the base.

        ``boot_env`` is set for everything in the environment, its own
        services included.
        """
        ...

    def stop(self) -> None:
        """Tear down. Not called after a completed attempt: the final state stays up
        for grading."""
        ...

    def kill(self) -> None:
        """Make the environment fail abruptly (fault injection)."""
        ...

    def alive(self) -> bool:
        """Whether the environment is still up."""
        ...


@dataclass
class DirEnvironment:
    """A fresh copy of ``base`` at the same path on every start.

    The path must not change between attempts: it appears in tool results
    (file paths, ``pwd``), which the rebuild compares.
    """

    base: Path
    workdir: Path
    proxy_bind: str = "127.0.0.1"
    platform: str = sys.platform
    clock: Clock = field(init=False)
    random_dir: str = field(init=False)

    def __post_init__(self) -> None:
        """Place the clock, randomness and run files beside the working directory."""
        # Absolute, as the harness runs in the working directory and reads these paths.
        self.base, self.workdir = (
            Path(self.base).absolute(),
            Path(self.workdir).absolute(),
        )
        self.clock = Clock(self.workdir.with_name(self.workdir.name + ".clock"))
        self.random_dir = str(self.workdir.with_name(self.workdir.name + ".random"))
        self._files = self.workdir.with_name(self.workdir.name + ".run")

    def start(self, boot_env: dict[str, str]) -> Runtime:
        """Copy ``base`` afresh to the working directory and return its runtime."""
        for d in (self.workdir, Path(self.random_dir), self._files):
            if d.exists():
                shutil.rmtree(d)
        shutil.copytree(self.base, self.workdir, symlinks=True)
        Path(self.random_dir).mkdir(mode=0o777)
        self._files.mkdir()
        workdir = str(self.workdir)

        def put(name: str, content: str) -> str:
            """Write ``content`` to the run files beside the working directory;
            return its path."""
            (self._files / name).write_text(content)
            return str(self._files / name)

        return Runtime(
            workdir=workdir,
            model_host="127.0.0.1",
            python=[sys.executable],
            command=lambda argv, env: (argv, dict(os.environ) | env, workdir),
            put=put,
        )

    def stop(self) -> None:
        """Nothing to stop: the next start replaces the directory."""
        pass  # the next start replaces it

    def kill(self) -> None:
        """Nothing to kill: the orchestrator kills the harness itself."""
        # nothing to kill: a directory cannot crash; the orchestrator kills the harness
        pass

    def alive(self) -> bool:
        """Whether the working directory still exists."""
        return self.workdir.exists()


@dataclass
class DockerEnvironment:
    """A new container from ``image`` per attempt.

    The image's own command must keep the container up (start its services, then wait);
    the harness is run with ``docker exec``. Python 3.8+ (3.9+ for settling, whose
    waiter uses pidfds) must be on the image's PATH as ``python``, for the MCP relay.

    Nothing may carry state from one attempt to the next, or the rebuild
    would start from a dirty environment: containers are removed with their
    anonymous volumes (the Postgres image keeps its data in one), volumes
    listed in ``volumes`` are recreated empty per attempt, and ``run_args``
    may not mount a named volume or a writable host directory.

    On Linux, ``proxy_bind`` must be an address the container can reach,
    such as the bridge gateway (172.17.0.1); not 0.0.0.0, which would offer
    the proxy, and the credentials it adds, to the whole network.
    """

    image: str
    name: str
    workdir: str = "/work"
    run_args: list[str] = field(
        default_factory=list
    )  # e.g. --network, --memory, read-only mounts
    volumes: dict[str, str] = field(
        default_factory=dict
    )  # name -> path inside; recreated empty every attempt
    proxy_bind: str = "127.0.0.1"
    python: str = "python"
    platform: str = "linux"
    clock: Clock = field(init=False)
    random_dir: str = CONTAINER_RANDOM

    def __post_init__(self) -> None:
        """Refuse mounts that outlive the container, and set up its clock."""
        check_mounts(self.run_args)
        self.clock = Clock(CONTAINER_CLOCK, self._write_clock)
        self._staged_clock: str | None = None
        self._running = False

    def start(self, boot_env: dict[str, str]) -> Runtime:
        """Create and start a new container from the image; return its runtime."""
        self.stop()
        env_flags = [x for k, v in boot_env.items() for x in ("-e", f"{k}={v}")]
        _docker(
            "create",
            "--name",
            self.name,
            "--add-host",
            "host.docker.internal:host-gateway",
            *(
                x
                for key, path in self.volumes.items()
                for x in ("-v", f"{self._volume(key)}:{path}")
            ),
            *env_flags,
            *self.run_args,
            self.image,
        )
        # In place before the image's command starts its services: the clock,
        # and the randomness shim's counter directory, writable by every user
        # (Postgres runs as its own).
        staged = {"clock": self._staged_clock} if self._staged_clock is not None else {}
        try:
            _docker(
                "cp",
                "-",
                f"{self.name}:{os.path.dirname(os.path.dirname(CONTAINER_CLOCK))}/",
                input=_tar(
                    os.path.basename(os.path.dirname(CONTAINER_CLOCK)),
                    staged,
                    {os.path.basename(CONTAINER_RANDOM): 0o777},
                ),
            )
            _docker("start", self.name)  # returns once the container's process runs
            self._running = True
            if not self.alive():  # it exited already
                raise RuntimeError(
                    f"container {self.name} did not start: "
                    f"{_docker('logs', self.name, check=False)}"
                )
        except BaseException:  # leave no container or volumes behind a failed start
            self.stop()
            raise

        def command(argv: list[str], env: dict[str, str]) -> Command:
            """``docker exec`` of ``argv`` in the working directory with ``env``."""
            flags = [x for k, v in env.items() for x in ("-e", f"{k}={v}")]
            return (
                ["docker", "exec", "-i", "-w", self.workdir, *flags, self.name, *argv],
                dict(os.environ),
                None,
            )

        def put(name: str, content: str) -> str:
            """Copy ``content`` into the container; return its path inside."""
            path = f"{os.path.dirname(CONTAINER_CLOCK)}/{name}"
            _docker(
                "exec",
                "-i",
                "-u",
                "0",
                self.name,
                "sh",
                "-c",
                f"cat > {path}",
                input=content,
            )
            return path

        return Runtime(
            workdir=self.workdir,
            model_host="host.docker.internal",
            python=[self.python],
            command=command,
            put=put,
        )

    def _write_clock(self, text: str) -> None:
        # Written inside the container (atomic rename on its own filesystem);
        # see clock.py for why not through the bind mount. Before start, staged.
        """Write the clock inside the running container, or stage it before start."""
        self._staged_clock = text
        if not self._running:
            return
        d = os.path.dirname(CONTAINER_CLOCK)
        try:
            _docker(
                "exec",
                "-i",
                "-u",
                "0",  # the staged directory is root's, whatever the image's USER
                self.name,
                "sh",
                "-c",
                f"mkdir -p {d} && cat > {CONTAINER_CLOCK}.tmp && mv "
                f"{CONTAINER_CLOCK}.tmp {CONTAINER_CLOCK}",
                input=text,
            )
        except RuntimeError:
            if self.alive():
                # a running container whose clock cannot be pinned would drift unnoticed
                # until a divergence
                raise

    def _volume(self, key: str) -> str:
        """The Docker volume name for ``key`` in this environment."""
        return f"{self.name}-{key}"

    def stop(self) -> None:
        """Remove the container, its anonymous volumes and its listed volumes."""
        _docker(
            "rm", "-f", "-v", self.name, check=False
        )  # -v: its anonymous volumes too
        for key in self.volumes:
            _docker("volume", "rm", "-f", self._volume(key), check=False)
        self._running = False

    def kill(self) -> None:
        """Kill the container, as a host failure would."""
        _docker("kill", self.name, check=False)

    def alive(self) -> bool:
        """Whether the container is running."""
        return (
            _docker(
                "inspect", "-f", "{{.State.Running}}", self.name, check=False
            ).strip()
            == "true"
        )

    def exec(self, *argv: str) -> str:
        """Run a command in the container (for grading or inspecting the final
        state)."""
        return _docker("exec", "-w", self.workdir, self.name, *argv)


def check_mounts(run_args: list[str]) -> None:
    """Refuse ``docker run`` mounts that would keep state across attempts.

    A named volume or a writable host directory outlives the container, so a
    rebuild would start with the previous attempt's database or files. Use
    ``volumes`` for named volumes (recreated per attempt) and mount host
    directories read-only.
    """
    specs: list[tuple[str, str]] = []
    it = iter(run_args)
    for a in it:
        if a in ("-v", "--volume", "--mount"):
            specs.append((a, next(it, "")))
        elif a.startswith(("--volume=", "--mount=")):
            flag, _, value = a.partition("=")
            specs.append((flag, value))
        elif a.startswith("-") and not a.startswith("--"):
            # Docker's short flags: -v=SPEC, -vSPEC, or after boolean ones (-dv SPEC)
            short = a[1:].lstrip("dtiP")
            if short.startswith("v"):
                value = short[1:].removeprefix("=")
                specs.append(("-v", value or next(it, "")))
    for flag, spec in specs:
        if flag == "--mount":
            opts = dict(kv.partition("=")[::2] for kv in spec.split(","))
            kind = opts.get("type", "volume")
            source = opts.get("source") or opts.get("src")
            # Docker reads readonly=false and ro=0 as writable; a bare key is true.
            readonly = any(
                opts.get(key, "false").lower() in ("", "true", "1")
                for key in ("readonly", "ro")
            )
            if kind == "volume" and source:
                raise ValueError(
                    f"--mount {spec}: named volume outlives the container; use "
                    "DockerEnvironment.volumes"
                )
            if kind == "bind" and not readonly:
                raise ValueError(
                    f"--mount {spec}: writable host directory outlives the container; "
                    "add readonly"
                )
        else:
            parts = spec.split(":")
            if len(parts) == 1:
                continue  # anonymous volume: removed with the container
            source, flags = parts[0], parts[2].split(",") if len(parts) > 2 else []
            if source.startswith(("/", ".", "~")):
                if "ro" not in flags:
                    raise ValueError(
                        f"-v {spec}: writable host directory outlives the container; "
                        "mount it :ro"
                    )
            else:
                raise ValueError(
                    f"-v {spec}: named volume outlives the container; use "
                    "DockerEnvironment.volumes"
                )


def _docker(*args: str, check: bool = True, input: str | bytes | None = None) -> str:
    """Run a ``docker`` command and return its output, raising on failure if
    ``check``."""
    data = input.encode() if isinstance(input, str) else input
    p = subprocess.run(["docker", *args], capture_output=True, input=data)
    if check and p.returncode != 0:
        err = p.stderr.decode(errors="replace").strip()
        raise RuntimeError(f"docker {args[0]} failed: {err}")
    return p.stdout.decode(errors="replace")


def _tar(top: str, files: dict[str, str], dirs: dict[str, int]) -> bytes:
    """A tar of directory ``top`` holding ``files`` and ``dirs`` (name to mode), for
    ``docker cp -``, so staging needs no folder on the host."""
    out = io.BytesIO()
    now = time.time()
    with tarfile.open(fileobj=out, mode="w") as tar:

        def add(name: str, mode: int, data: bytes | None = None) -> None:
            """Add a directory, or a file when ``data`` is given, owned by root."""
            info = tarfile.TarInfo(name)
            info.mode, info.mtime = mode, now
            if data is None:
                info.type = tarfile.DIRTYPE
            else:
                info.size = len(data)
            tar.addfile(info, io.BytesIO(data) if data is not None else None)

        add(top, 0o755)
        for name, text in files.items():
            add(f"{top}/{name}", 0o644, text.encode())
        for name, mode in dirs.items():
            add(f"{top}/{name}", mode)
    return out.getvalue()
