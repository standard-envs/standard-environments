"""Bounded descriptor-relative discovery and publication of live trials."""

from __future__ import annotations

import json
import logging
import os
import stat
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID

from ge_cli_core.scrubber import scrub as shape_scrub
from ge_core.live.publisher import LiveTrialPublisher
from ge_core.live.task_log import read_task_live_log
from ge_core.live_trajectory import (
    LiveStreamMeta,
    LiveStreamState,
    make_stream_ref,
)

logger = logging.getLogger(__name__)

MAX_TRIALS = 256
MAX_OUTPUT_ENTRIES = 4096
MAX_CONFIG_BYTES = 128 * 1024


class TrialDiscoveryError(ValueError):
    """A Harbor output tree cannot be discovered within the safe contract."""


class TrialConfigError(ValueError):
    """A candidate trial has an unsafe or invalid configuration."""


@dataclass(frozen=True, slots=True)
class _TrialCandidate:
    path: Path
    agent_name: str | None
    model_name: str | None
    publish_when_unavailable: bool = True
    #: 446: `task.path` from the validated config; where `instruction.md` lives.
    task_dir: Path | None = None


class TrialWatcher:
    """Find safe Harbor trials and isolate each preview publication failure."""

    def __init__(self, *, publisher: LiveTrialPublisher | None = None) -> None:
        self._publisher = publisher or LiveTrialPublisher()
        self._tracked_by_output: dict[Path, set[Path]] = {}

    @property
    def active_tail_count(self) -> int:
        return self._publisher.active_tail_count

    def retire_job(self, output_dir: Path) -> None:
        """Release every speculative tail owned by one completed job."""
        output_dir = Path(os.path.abspath(output_dir))
        for trial in self._tracked_by_output.pop(output_dir, set()):
            self._publisher.release(trial)

    def watch_job(
        self,
        output_dir: Path,
        *,
        job_id: UUID | str,
        scrub: Callable[[str], str] = shape_scrub,
        drain: bool = False,
        raise_on_error: bool = False,
        final: bool = False,
    ) -> list[LiveStreamMeta]:
        """Publish trials, optionally draining input and reporting isolated failures;
        *final* says the agent phase ended, so held agent lines are folded."""
        output_dir = Path(os.path.abspath(output_dir))
        previously_tracked = self._tracked_by_output.get(output_dir, set())
        try:
            candidates = _discover_trials(output_dir, job_id=job_id)
        except TrialDiscoveryError as exc:
            if (
                raise_on_error
                and isinstance(exc.__cause__, OSError)
                and not isinstance(exc.__cause__, FileNotFoundError)
            ):
                raise
            for trial in previously_tracked:
                self._publisher.evict(trial)
            self._tracked_by_output.pop(output_dir, None)
            if not output_dir.exists():
                # Harbor has not created it yet; the next tick looks again.
                logger.debug("live trial discovery: %s not created yet", output_dir)
            else:
                logger.warning("live trial discovery failed safely", exc_info=True)
            return []

        currently_tracked = {candidate.path for candidate in candidates}
        for trial in previously_tracked - currently_tracked:
            self._publisher.evict(trial)
        if currently_tracked:
            self._tracked_by_output[output_dir] = currently_tracked
        else:
            self._tracked_by_output.pop(output_dir, None)

        results: list[LiveStreamMeta] = []
        failures = 0
        for candidate in candidates:
            if candidate.agent_name is None:
                try:
                    meta = self._publisher.publish_degraded(
                        candidate.path,
                        job_id=job_id,
                        agent_name="unknown",
                        detail="trial configuration is unavailable",
                        scrub=scrub,
                        publish_if_empty=candidate.publish_when_unavailable,
                    )
                except Exception:  # noqa: BLE001 -- telemetry cannot sink a job
                    failures += 1
                    logger.warning(
                        "degraded live trial metadata could not be published",
                        exc_info=True,
                    )
                    continue
                if meta is not None:
                    results.append(meta)
                continue
            try:
                publish = self._publisher.drain if drain else self._publisher.publish
                meta = publish(
                    candidate.path,
                    job_id=job_id,
                    agent_name=candidate.agent_name,
                    model_name=candidate.model_name,
                    scrub=scrub,
                    task_dir=candidate.task_dir,
                    final=final,
                )
            except Exception:  # noqa: BLE001 -- isolate one untrusted trial
                failures += 1
                logger.warning("live trial publication failed safely", exc_info=True)
                continue
            results.append(meta)
        if failures and raise_on_error:
            raise RuntimeError(f"Live publication failed for {failures} trial(s)")
        return results

    def reconcile_job(
        self,
        output_dir: Path,
        *,
        job_id: UUID | str,
        trial_ids: Mapping[str, UUID],
        state: LiveStreamState,
        scrub: Callable[[str], str] = shape_scrub,
        prepare_terminal: Callable[[Path], None] | None = None,
    ) -> list[LiveStreamMeta]:
        """Seal every discovered preview with its authoritative terminal data."""
        output_dir = Path(os.path.abspath(output_dir))
        previously_tracked = self._tracked_by_output.pop(output_dir, set())
        try:
            candidates = _discover_trials(output_dir, job_id=job_id)
        except TrialDiscoveryError:
            for trial in previously_tracked:
                self._publisher.evict(trial)
            if not output_dir.exists():
                logger.warning(
                    "terminal live trial output unavailable for job %s", job_id
                )
            else:
                logger.warning(
                    "terminal live trial discovery failed for job %s", job_id
                )
            return []

        discovered = {candidate.path for candidate in candidates}
        for trial in previously_tracked - discovered:
            self._publisher.evict(trial)

        results: list[LiveStreamMeta] = []
        for candidate in candidates:
            if candidate.agent_name is not None:
                try:
                    self._publisher.drain(
                        candidate.path,
                        job_id=job_id,
                        agent_name=candidate.agent_name,
                        model_name=candidate.model_name,
                        scrub=scrub,
                        task_dir=candidate.task_dir,
                        final=True,
                    )
                except Exception:  # noqa: BLE001 -- terminal sealing still proceeds
                    logger.warning(
                        "final live trial drain failed safely", exc_info=True
                    )
            if prepare_terminal is not None:
                try:
                    prepare_terminal(candidate.path)
                except Exception:  # noqa: BLE001 -- terminal sealing still proceeds
                    logger.warning(
                        "terminal live trial preparation failed safely", exc_info=True
                    )
            try:
                results.append(
                    self._publisher.publish_terminal(
                        candidate.path,
                        job_id=job_id,
                        state=state,
                        trial_id=trial_ids.get(candidate.path.name),
                        scrub=scrub,
                    )
                )
            except Exception:  # noqa: BLE001 -- isolate one untrusted trial
                logger.warning(
                    "terminal live trial publication failed safely", exc_info=True
                )
        return results


def _discover_trials(output_dir: Path, *, job_id: UUID | str) -> list[_TrialCandidate]:
    _require_descriptor_features()
    directory_flags = (
        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    )
    try:
        output_fd = os.open(output_dir, directory_flags)
    except OSError as exc:
        raise TrialDiscoveryError("output directory is unavailable") from exc
    try:
        _validate_output_directory(os.fstat(output_fd))
        names: list[str] = []
        entry_count = 0
        with os.scandir(output_fd) as entries:
            for entry in entries:
                entry_count += 1
                if entry_count > MAX_OUTPUT_ENTRIES:
                    raise TrialDiscoveryError("output entry limit exceeded")
                if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                    continue
                try:
                    make_stream_ref(job_id, entry.name)
                except (TypeError, ValueError):
                    continue
                names.append(entry.name)
                if len(names) > MAX_TRIALS:
                    raise TrialDiscoveryError("trial count limit exceeded")
        candidates: list[_TrialCandidate] = []
        for name in sorted(names):
            candidate = _read_candidate(
                output_dir,
                output_fd,
                name,
                directory_flags=directory_flags,
            )
            if candidate is not None:
                candidates.append(candidate)
        return candidates
    except TrialDiscoveryError:
        raise
    except OSError as exc:
        raise TrialDiscoveryError("output directory changed during discovery") from exc
    finally:
        os.close(output_fd)


def _read_candidate(
    output_dir: Path,
    output_fd: int,
    name: str,
    *,
    directory_flags: int,
) -> _TrialCandidate | None:
    try:
        trial_fd = os.open(name, directory_flags, dir_fd=output_fd)
    except OSError:
        return None
    try:
        _validate_trial_directory(os.fstat(trial_fd))
        try:
            config = _read_config(trial_fd)
        except FileNotFoundError:
            return _TrialCandidate(output_dir / name, None, None, False)
        except (OSError, TrialConfigError):
            return _TrialCandidate(output_dir / name, None, None)
    except (OSError, TrialDiscoveryError):
        return None
    finally:
        os.close(trial_fd)

    agent = config.get("agent")
    if not isinstance(agent, dict):
        return _TrialCandidate(output_dir / name, None, None)
    model_name = agent.get("model_name")
    if model_name is not None and not isinstance(model_name, str):
        return _TrialCandidate(output_dir / name, None, None)
    task = config.get("task")
    task_path = task.get("path") if isinstance(task, dict) else None
    task_dir = _absolute_task_dir(task_path)
    agent_name = agent.get("name")
    if isinstance(agent_name, str):
        return _TrialCandidate(
            output_dir / name,
            agent_name,
            model_name,
            task_dir=task_dir,
        )
    if (
        agent_name is None
        and _is_import_path(agent.get("import_path"))
        and read_task_live_log(task_dir) is not None
    ):
        # Reuse the unavailable-agent sentinel without broadcasting import_path.
        return _TrialCandidate(
            output_dir / name,
            "unknown",
            model_name,
            task_dir=task_dir,
        )
    return _TrialCandidate(output_dir / name, None, None)


def _is_import_path(value: Any) -> bool:
    """Check Harbor's `module:Class` syntax without importing the target."""
    if not isinstance(value, str):
        return False
    module_name, separator, class_name = value.partition(":")
    return (
        separator == ":"
        and all(part.isidentifier() for part in module_name.split("."))
        and class_name.isidentifier()
    )


def _absolute_task_dir(task_path: Any) -> Path | None:
    """446: our runner records an absolute `task.path`; a relative one (an imported
    CLI run) is relative to Harbor's cwd, never this process's, so it names nothing."""
    if not isinstance(task_path, str) or not task_path:
        return None
    path = Path(task_path)
    return path if path.is_absolute() else None


def _read_config(trial_fd: int) -> dict[str, Any]:
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)
    descriptor = os.open("config.json", flags, dir_fd=trial_fd)
    try:
        before = os.fstat(descriptor)
        _validate_config_file(before)
        payload = _read_exact(descriptor, before.st_size)
        after = os.fstat(descriptor)
        if _file_snapshot(after) != _file_snapshot(before):
            raise TrialConfigError("trial configuration changed while read")
    finally:
        os.close(descriptor)
    try:
        config = json.loads(payload)
    except (ValueError, RecursionError) as exc:
        raise TrialConfigError("trial configuration is invalid") from exc
    if not isinstance(config, dict):
        raise TrialConfigError("trial configuration is invalid")
    return config


def _read_exact(descriptor: int, size: int) -> bytes:
    payload = bytearray()
    while len(payload) < size:
        chunk = os.read(descriptor, size - len(payload))
        if not chunk:
            raise TrialConfigError("trial configuration was truncated")
        payload.extend(chunk)
    if os.read(descriptor, 1):
        raise TrialConfigError("trial configuration grew while read")
    return bytes(payload)


def _validate_output_directory(value: os.stat_result) -> None:
    if (
        not stat.S_ISDIR(value.st_mode)
        or value.st_uid != os.geteuid()
        or stat.S_IMODE(value.st_mode) & 0o022
    ):
        raise TrialDiscoveryError("unsafe live trial directory")


def _validate_trial_directory(value: os.stat_result) -> None:
    # Harbor deliberately chmods mounted trial directories to 0777. The strict
    # parent dirfd anchors the entry; config authority comes from its separately
    # validated, descriptor-relative regular file rather than directory mode.
    if not stat.S_ISDIR(value.st_mode) or value.st_uid != os.geteuid():
        raise TrialDiscoveryError("unsafe live trial directory")


def _validate_config_file(value: os.stat_result) -> None:
    if (
        not stat.S_ISREG(value.st_mode)
        or value.st_uid != os.geteuid()
        or value.st_nlink != 1
        or stat.S_IMODE(value.st_mode) & 0o022
        or value.st_size < 0
        or value.st_size > MAX_CONFIG_BYTES
    ):
        raise TrialConfigError("unsafe trial configuration")


def _file_snapshot(value: os.stat_result) -> tuple[int, ...]:
    return (
        value.st_dev,
        value.st_ino,
        value.st_uid,
        value.st_mode,
        value.st_nlink,
        value.st_size,
        value.st_mtime_ns,
        value.st_ctime_ns,
    )


def _require_descriptor_features() -> None:
    if (
        not hasattr(os, "O_DIRECTORY")
        or not hasattr(os, "O_NOFOLLOW")
        or not hasattr(os, "O_NONBLOCK")
        or os.open not in os.supports_dir_fd
        or os.scandir not in os.supports_fd
    ):
        raise TrialDiscoveryError("descriptor-relative trial discovery unavailable")
