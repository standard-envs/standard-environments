"""Relay `.ge-live/` between a VM and the worker through a lane's object store (414).
The VM pushes step batches, meta, and a log tail; the worker replays them locally."""

from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from uuid import UUID

from ge_core.gcp_batch.objects import NamedObjectMissing, NamedObjectStore
from ge_core.live_trajectory import (
    LiveStepBatch,
    LiveStreamMeta,
    append_step_batch,
    read_latest_step_batch,
    read_meta,
    read_relay_cursor,
    read_step_records,
    safe_trial_directory,
    write_meta,
    write_relay_cursor,
)

logger = logging.getLogger(__name__)

LOG_TAIL_BYTES = 256 * 1024
_TRIAL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,254}")
_BATCH_NAME = re.compile(r"batches/(\d{8})\.jsonl$")
_MAX_BATCH_OBJECT_BYTES = 8 * 1024 * 1024
_MAX_META_OBJECT_BYTES = 64 * 1024


def live_prefix(job_id: UUID | str, phase: str) -> str:
    return f"jobs/{UUID(str(job_id))}/{phase}/live/"


@dataclass(slots=True)
class _TrialPushState:
    offset: int = 0
    sequence: int = 0
    meta_digest: str | None = None
    resumed: bool = False  # the sequence continues from what the store holds


class LiveRelayPush:
    """VM side: mirror every change under `output_dir/<trial>/.ge-live/`."""

    def __init__(self, store: NamedObjectStore, *, job_id: UUID | str, phase: str):
        self._store = store
        self._prefix = live_prefix(job_id, phase)
        self._trials: dict[str, _TrialPushState] = {}
        self._log_digest: str | None = None

    async def sync(self, output_dir: Path, *, harbor_log: Path | None = None) -> int:
        """Push what changed since the last call; return how many objects went up."""
        written = 0
        for name in _trial_names(output_dir):
            try:
                trial = safe_trial_directory(output_dir, name)
            except ValueError:
                continue
            if not (trial / ".ge-live").is_dir():
                continue
            written += await self._sync_trial(name, trial)
        if harbor_log is not None:
            written += await self._sync_log(harbor_log)
        return written

    async def _sync_trial(self, name: str, trial: Path) -> int:
        state = self._trials.setdefault(name, _TrialPushState())
        if not state.resumed:
            # A retried VM pushes over what the first one left: continue, never
            # overwrite (a spot preemption retries the same task, gcp_batch/client).
            state.sequence = await self._highest_sequence(name)
            state.resumed = True
        written = 0
        records, offset = read_step_records(trial, after_offset=state.offset)
        for record in records:  # the sequence never restarts, even on a rewrite
            state.sequence += 1
            await self._store.write(
                f"{self._prefix}{name}/batches/{state.sequence:08d}.jsonl", record
            )
            written += 1
        state.offset = offset
        meta = read_meta(trial)
        if meta is not None:
            payload = meta.model_dump_json(
                exclude={"authoritative_trajectory"}
            ).encode()
            digest = hashlib.sha256(payload).hexdigest()
            if digest != state.meta_digest:
                await self._store.write(f"{self._prefix}{name}/meta.json", payload)
                state.meta_digest = digest
                written += 1
        return written

    async def _highest_sequence(self, name: str) -> int:
        highest = 0
        prefix = f"{self._prefix}{name}/batches/"
        async for object_name in self._store.names(prefix):
            match = _BATCH_NAME.fullmatch(object_name[len(f"{self._prefix}{name}/") :])
            if match is not None:
                highest = max(highest, int(match.group(1)))
        return highest

    async def _sync_log(self, harbor_log: Path) -> int:
        try:
            size = harbor_log.stat().st_size
            with harbor_log.open("rb") as stream:
                stream.seek(max(0, size - LOG_TAIL_BYTES))
                tail = stream.read(LOG_TAIL_BYTES)
        except OSError:
            return 0
        digest = hashlib.sha256(tail).hexdigest()
        if digest == self._log_digest:
            return 0
        await self._store.write(f"{self._prefix}harbor.log.tail", tail)
        self._log_digest = digest
        return 1


@dataclass(slots=True)
class PullReport:
    trials: list[str] = field(default_factory=list)
    batches_applied: int = 0
    log_tail: bytes | None = None


class LiveRelayPull:
    """Worker side: replay pushed objects through the durable file writers."""

    def __init__(self, store: NamedObjectStore, *, job_id: UUID | str, phase: str):
        self._store = store
        self._prefix = live_prefix(job_id, phase)

    async def pull(self, output_dir: Path) -> PullReport:
        report = PullReport()
        batches: dict[str, list[tuple[int, str]]] = {}
        metas: dict[str, str] = {}
        log_name: str | None = None
        async for name in self._store.names(self._prefix):
            relative = name[len(self._prefix) :]
            if relative == "harbor.log.tail":
                log_name = name
                continue
            trial, separator, rest = relative.partition("/")
            if not separator or not _TRIAL_NAME.fullmatch(trial):
                continue
            match = _BATCH_NAME.fullmatch(rest)
            if match is not None:
                batches.setdefault(trial, []).append((int(match.group(1)), name))
            elif rest == "meta.json":
                metas[trial] = name
        for trial in sorted(set(batches) | set(metas)):
            try:
                trial_dir = safe_trial_directory(output_dir, trial)
            except ValueError:
                continue
            trial_dir.mkdir(mode=0o700, exist_ok=True)
            report.trials.append(trial)
            applied, complete = await self._apply_batches(
                trial_dir, sorted(batches.get(trial, []))
            )
            report.batches_applied += applied
            if trial in metas and complete:
                # Meta advertising step N lands only once every batch up to N did.
                await self._apply_meta(trial_dir, metas[trial])
        if log_name is not None:
            try:
                report.log_tail = await self._store.read(log_name)
            except NamedObjectMissing:
                report.log_tail = None
        return report

    async def _apply_batches(
        self, trial_dir: Path, ordered: list[tuple[int, str]]
    ) -> tuple[int, bool]:
        """(batches applied, whether every listed batch is now applied)."""
        cursor = read_relay_cursor(trial_dir)
        applied = 0
        for sequence, name in ordered:
            if sequence <= cursor:
                continue
            try:
                raw = await self._store.read(name)
                if len(raw) > _MAX_BATCH_OBJECT_BYTES:
                    raise ValueError(
                        f"batch object exceeds {_MAX_BATCH_OBJECT_BYTES} bytes"
                    )
                batch = LiveStepBatch.model_validate_json(raw)
            except (NamedObjectMissing, ValueError) as exc:
                # Never advance past a batch that did not apply: it is retried
                # on the next pull, and a later batch is never applied before it.
                logger.warning("live relay batch %s unreadable: %s", name, exc)
                return applied, False
            latest = read_latest_step_batch(trial_dir)
            already = latest is not None and batch.last_step_id <= latest.last_step_id
            if not already:
                try:
                    append_step_batch(trial_dir, batch)
                except ValueError:
                    continue  # a stale or foreign batch never corrupts the file
                applied += 1
            cursor = sequence
            write_relay_cursor(trial_dir, cursor)
        return applied, True

    async def _apply_meta(self, trial_dir: Path, name: str) -> None:
        try:
            raw = await self._store.read(name)
            if len(raw) > _MAX_META_OBJECT_BYTES:
                return
            meta = LiveStreamMeta.model_validate_json(raw)
            write_meta(trial_dir, meta)  # never regresses a sealed stream
        except (NamedObjectMissing, ValueError):
            return


def _trial_names(output_dir: Path) -> list[str]:
    try:
        entries = sorted(
            entry.name
            for entry in output_dir.iterdir()
            if entry.is_dir() and not entry.is_symlink()
        )
    except OSError:
        return []
    return [name for name in entries if _TRIAL_NAME.fullmatch(name)]
