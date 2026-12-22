"""Live-relay pipe pumping and publication lifecycle for a plugin role process."""

from __future__ import annotations

import asyncio
import codecs
import contextlib
import json
import logging
import os
import shutil
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Protocol
from uuid import UUID

from ge_cli_core.native_projection_registry import agent_log_name
from ge_core.gcp_batch.objects import NamedObjectStore
from ge_core.live.vm import VmLivePublication
from ge_core.live_relay import plugin_live_prefix

logger = logging.getLogger(__name__)

#: One-shot pipe drain deadline after a role process exits (guards leaked FDs).
PIPE_DRAIN_SECONDS = 5.0


class StreamMasker(Protocol):
    """Stateful boundary-aware masker for streaming text."""

    def feed(self, piece: str, material: Sequence[str]) -> str:
        """Accept *piece* and return whatever masked prefix is safe to emit."""
        ...

    def flush(self, material: Sequence[str]) -> str:
        """Mask and emit any remaining buffered text at end of stream."""
        ...


def open_private(path: Path) -> IO[bytes]:
    """Open *path* for writing with mode 0600, so live tailers always accept it."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    return os.fdopen(fd, "wb")


def prepare_role_live(
    work: Path, *, role: str, agent: str, model: str
) -> tuple[Path, Path, Path]:
    """Create a 0700 live-relay tree holding `<role>` stdout and `<role>.stderr`."""
    import tempfile

    live_root = Path(tempfile.mkdtemp(prefix="ge-plugin-live-", dir=work))
    try:
        live_stdout = _prepare_live_channel(live_root, role, agent, model)
        live_stderr = _prepare_live_channel(
            live_root, f"{role}.stderr", "stderr", model
        )
    except Exception:
        shutil.rmtree(live_root, ignore_errors=True)
        raise
    return live_root, live_stdout, live_stderr


def _prepare_live_channel(root: Path, channel: str, agent: str, model: str) -> Path:
    """Create one live-relay dir and its 0600 `config.json`; return its log path."""
    trial = root / channel
    (trial / "agent").mkdir(mode=0o700, parents=True)
    config = json.dumps({"agent": {"name": agent, "model_name": model}}).encode()
    with open_private(trial / "config.json") as stream:
        stream.write(config)
    return trial / "agent" / agent_log_name(agent)


@contextlib.asynccontextmanager
async def spawn_with_pipes(
    launch: Sequence[str],
) -> AsyncIterator[
    tuple[asyncio.subprocess.Process, asyncio.StreamReader, asyncio.StreamReader]
]:
    """Run *launch* with OS stdout/stderr pipes so `process.wait()` observes child exit
    independently of any descendant keeping pipe descriptors open."""
    loop = asyncio.get_running_loop()
    r_out, w_out = os.pipe()
    r_err = w_err = -1
    f_out: IO[bytes] | None = None
    f_err: IO[bytes] | None = None
    t_out: asyncio.ReadTransport | None = None
    t_err: asyncio.ReadTransport | None = None
    try:
        r_err, w_err = os.pipe()
        f_out = os.fdopen(r_out, "rb")
        r_out = -1
        f_err = os.fdopen(r_err, "rb")
        r_err = -1
        out_reader = asyncio.StreamReader()
        err_reader = asyncio.StreamReader()
        t_out, _ = await loop.connect_read_pipe(
            lambda: asyncio.StreamReaderProtocol(out_reader), f_out
        )
        f_out = None
        t_err, _ = await loop.connect_read_pipe(
            lambda: asyncio.StreamReaderProtocol(err_reader), f_err
        )
        f_err = None
        try:
            process = await asyncio.create_subprocess_exec(
                *launch, stdout=w_out, stderr=w_err
            )
        finally:
            os.close(w_out)
            w_out = -1
            os.close(w_err)
            w_err = -1
        yield process, out_reader, err_reader
    finally:
        for fd in (r_out, w_out, r_err, w_err):
            if fd >= 0:
                os.close(fd)
        for handle in (f_out, f_err):
            if handle is not None:
                handle.close()
        for transport in (t_out, t_err):
            if transport is not None:
                transport.close()


async def pump_stream(
    stream: asyncio.StreamReader | None,
    raw_target: IO[bytes],
    live_target: IO[bytes],
    changed: asyncio.Event,
    material: Callable[[], Sequence[str]],
    make_buffer: Callable[[], StreamMasker],
) -> None:
    """Copy *stream* raw to *raw_target* and boundary-masked to *live_target*, waking
    live publication; on write errors keep draining so the child never deadlocks."""
    if stream is None:
        return
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    buffer = make_buffer()
    raw_broken = False
    live_broken = False

    def _write_live(masked: str) -> None:
        """Write a masked UTF-8 chunk to *live_target* and wake live publication."""
        nonlocal live_broken
        if live_broken or not masked:
            return
        try:
            live_target.write(masked.encode("utf-8"))
            live_target.flush()
            changed.set()
        except OSError as exc:
            live_broken = True
            logger.warning("live log write failed: %s", type(exc).__name__)

    try:
        while chunk := await stream.read(65536):
            if not raw_broken:
                try:
                    raw_target.write(chunk)
                    raw_target.flush()
                except OSError as exc:
                    raw_broken = True
                    logger.warning("role log write failed: %s", type(exc).__name__)
            if not live_broken:
                decoded = decoder.decode(chunk)
                if decoded:
                    _write_live(buffer.feed(decoded, material()))
    finally:
        if not live_broken:
            current = material()
            tail = decoder.decode(b"", final=True)
            if tail:
                _write_live(buffer.feed(tail, current))
            _write_live(buffer.flush(current))


async def _wait_for_exit(process: asyncio.subprocess.Process, timeout: float) -> int:
    """Wait up to *timeout* seconds for *process* to exit and return its code."""
    return await asyncio.wait_for(process.wait(), timeout)


async def _wait_role(
    process: asyncio.subprocess.Process,
    timeout: float,
    stop: Callable[[asyncio.subprocess.Process], Awaitable[None]],
) -> tuple[int, bool]:
    """Wait for *process* up to *timeout*, stopping it on timeout or cancellation."""
    try:
        return await _wait_for_exit(process, timeout), False
    except TimeoutError:
        # Stopped, not returned: a refresh it made still goes back to the caller.
        # Review (PR 827), edge case: an agent outliving this kill writes only
        # what it could before; rotated_signin judges the file, no report is
        # read on this path, and the container exits once the result is out.
        await stop(process)
        return -1, True
    except BaseException:
        await stop(process)
        raise


async def drain_pumps(pumps: Sequence[asyncio.Task[None]]) -> None:
    """Wait briefly for pipe readers to finish after process exit, then cancel."""
    if not pumps:
        return
    try:
        await asyncio.wait_for(asyncio.gather(*pumps), timeout=PIPE_DRAIN_SECONDS)
    except (TimeoutError, asyncio.CancelledError):
        for pump in pumps:
            pump.cancel()
        await asyncio.gather(*pumps, return_exceptions=True)
        raise


@dataclass(frozen=True)
class RoleLiveConfig:
    """Optional live-relay configuration for one plugin role subprocess."""

    store: NamedObjectStore
    work: Path
    analysis_id: UUID
    role: str
    agent: str
    model: str
    material: Callable[[], Sequence[str]]
    scrub: Callable[[str], str]
    make_buffer: Callable[[], StreamMasker]


async def run_role_process(
    launch: Sequence[str],
    *,
    stdout_path: Path,
    stderr_path: Path,
    timeout: float,
    stop: Callable[[asyncio.subprocess.Process], Awaitable[None]],
    live: RoleLiveConfig | None = None,
) -> tuple[int, bool]:
    """Run one role subprocess, streaming boundary-masked output to the live relay
    when *live* is provided; returns `(exit_code, timed_out)`."""
    live_root: Path | None = None
    publication: VmLivePublication | None = None
    live_stop = asyncio.Event()
    live_changed = asyncio.Event()
    live_task: asyncio.Task[None] | None = None
    live_stdout: Path | None = None
    live_stderr: Path | None = None
    if live is not None:
        try:
            live_root, live_stdout, live_stderr = prepare_role_live(
                live.work, role=live.role, agent=live.agent, model=live.model
            )
            publication = VmLivePublication(
                live.store,
                job_id=live.analysis_id,
                phase="plugin",
                output_dir=live_root,
                harbor_log=None,
                scrub=live.scrub,
                poll_seconds=1.0,
                prefix=plugin_live_prefix(live.analysis_id),
                create_only=True,
            )
        except Exception as exc:
            logger.warning("live publication setup failed: %s", type(exc).__name__)
            if live_root is not None:
                shutil.rmtree(live_root, ignore_errors=True)
                live_root = None
            publication = None
            live_stdout = live_stderr = None
    try:
        with (
            open_private(stdout_path) as stdout,
            open_private(stderr_path) as stderr,
            contextlib.ExitStack() as live_files,
        ):
            if publication is not None:
                assert (
                    live is not None
                    and live_stdout is not None
                    and live_stderr is not None
                )
                live_out = live_files.enter_context(open_private(live_stdout))
                live_err = live_files.enter_context(open_private(live_stderr))
                live_task = asyncio.create_task(
                    publication.run(live_stop, changed=live_changed)
                )
                async with spawn_with_pipes(launch) as (
                    process,
                    out_stream,
                    err_stream,
                ):
                    pumps = [
                        asyncio.create_task(
                            pump_stream(
                                out_stream,
                                stdout,
                                live_out,
                                live_changed,
                                live.material,
                                live.make_buffer,
                            )
                        ),
                        asyncio.create_task(
                            pump_stream(
                                err_stream,
                                stderr,
                                live_err,
                                live_changed,
                                live.material,
                                live.make_buffer,
                            )
                        ),
                    ]
                    try:
                        exit_code, timed_out = await _wait_role(process, timeout, stop)
                    except BaseException:
                        try:
                            await drain_pumps(pumps)
                        except TimeoutError:
                            logger.warning(
                                "role %s pipe drain timed out during cancellation",
                                live.role,
                            )
                        raise
                    try:
                        await drain_pumps(pumps)
                    except TimeoutError:
                        logger.warning("role %s pipe drain timed out", live.role)
            else:
                process = await asyncio.create_subprocess_exec(
                    *launch, stdout=stdout, stderr=stderr
                )
                exit_code, timed_out = await _wait_role(process, timeout, stop)
    finally:
        if publication is not None and live_task is not None:
            live_stop.set()
            try:
                try:
                    await asyncio.shield(live_task)
                except asyncio.CancelledError:
                    await live_task
                    raise
            finally:
                await publication.finish()
        if live_root is not None:
            shutil.rmtree(live_root, ignore_errors=True)
    return exit_code, timed_out
