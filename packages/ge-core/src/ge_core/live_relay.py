"""Relay `.ge-live/` between a VM and the worker through a lane's object store (414).
The VM pushes step batches, meta, and a log tail; the worker replays them locally."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
from bisect import bisect_right
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import UUID

from ge_core.gcp_batch.objects import NamedObjectMissing, NamedObjectStore
from ge_core.live_trajectory import (
    TERMINAL_STATES,
    LiveStepBatch,
    LiveStreamMeta,
    append_step_batch,
    live_directory,
    live_publication_lock,
    read_latest_step_batch,
    read_meta,
    read_relay_cursor,
    read_step_records,
    read_steps,
    safe_trial_directory,
    write_meta,
    write_relay_cursor,
)

logger = logging.getLogger(__name__)

LOG_TAIL_BYTES = 256 * 1024
LOG_TAIL_NAME = "harbor.log.tail"
LIVE_DIR_NAME = ".ge-live"
_STASH_DEPTH = 6
_TRIAL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,254}")
_BATCH_NAME = re.compile(r"batches/(\d{8})\.jsonl$")
_MAX_BATCH_OBJECT_BYTES = 8 * 1024 * 1024
_MAX_META_OBJECT_BYTES = 64 * 1024
_MAX_INDEX_OBJECT_BYTES = 64 * 1024
#: Unseen batch objects one pull lists and applies; the rest wait for the next
#: poll, so a VM minting keys without end never fills the worker's memory.
# One pull's aggregate work, whatever the index or a VM's key set says (418 r4).
MAX_BATCHES_PER_PULL = 64
MAX_TRIALS_PER_PULL = 16
MAX_PULL_BYTES = 32 * 1024 * 1024
MAX_DISCOVERY_NAMES = 4096
TRIAL_INDEX_NAME = "trials.json"
PULL_POSITION_NAME = ".ge-live-relay-position.json"
# Every file `LiveRelayPull.pull` writes beside the trials; the stash moves them all.
_PULL_FILE_NAMES = frozenset({LOG_TAIL_NAME, PULL_POSITION_NAME})
_PULL_PARTIAL_NAMES = frozenset(f".{name}.partial" for name in _PULL_FILE_NAMES)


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
        self._indexed: tuple[str, ...] = ()

    async def sync(
        self,
        output_dir: Path,
        *,
        harbor_log: Path | None = None,
        scrub: Callable[[str], str] | None = None,
    ) -> int:
        """Push what changed since the last call; return how many objects went up."""
        written = 0
        live: list[str] = []
        for name in _trial_names(output_dir):
            try:
                trial = safe_trial_directory(output_dir, name)
            except ValueError:
                continue
            if not (trial / ".ge-live").is_dir():
                continue
            live.append(name)
            written += await self._sync_trial(name, trial)
        if tuple(live) != self._indexed and live:
            # The pull discovers trials from this index, not from listing the
            # whole prefix on every poll.
            await self._store.write(
                f"{self._prefix}{TRIAL_INDEX_NAME}", json.dumps(live).encode()
            )
            self._indexed = tuple(live)
            written += 1
        if harbor_log is not None:
            written += await self._sync_log(harbor_log, scrub)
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

    async def _sync_log(
        self, harbor_log: Path, scrub: Callable[[str], str] | None
    ) -> int:
        try:
            size = harbor_log.stat().st_size
            with harbor_log.open("rb") as stream:
                start = max(0, size - LOG_TAIL_BYTES)
                stream.seek(start)
                tail = stream.read(LOG_TAIL_BYTES)
        except OSError:
            return 0
        # Only whole lines leave the VM: a line cut by the window or still being
        # written could carry half a credential the scrubber cannot recognise.
        tail = complete_lines(tail, drop_first=start > 0)
        if scrub is not None:
            tail = scrub(tail.decode("utf-8", errors="replace")).encode("utf-8")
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


@dataclass
class _PullBudget:
    """What one pull may still read, shared by every trial it visits."""

    batches: int = MAX_BATCHES_PER_PULL
    data: int = MAX_PULL_BYTES

    @property
    def spent(self) -> bool:
        return self.batches <= 0 or self.data <= 0


class LiveRelayReader:
    """445: read a job's live stream straight from the store. The VM scrubs before it
    pushes, so these objects are servable as they are; nothing is mirrored to disk."""

    def __init__(self, store: NamedObjectStore, *, job_id: UUID | str, phase: str):
        self._store = store
        self._prefix = live_prefix(job_id, phase)

    async def trials(self) -> list[str]:
        """Trial names from the push's index; a full listing only before an
        index exists (a VM image from before the index wrote none)."""
        try:
            raw = await self._store.read_prefix(
                f"{self._prefix}{TRIAL_INDEX_NAME}", _MAX_INDEX_OBJECT_BYTES + 1
            )
            if len(raw) <= _MAX_INDEX_OBJECT_BYTES:
                listed = json.loads(raw)
                if isinstance(listed, list):
                    return sorted(
                        {
                            n
                            for n in listed
                            if isinstance(n, str) and _TRIAL_NAME.fullmatch(n)
                        }
                    )
        except (NamedObjectMissing, ValueError):
            pass
        found: set[str] = set()
        async for name in self._store.names(self._prefix, limit=MAX_DISCOVERY_NAMES):
            trial, separator, _ = name[len(self._prefix) :].partition("/")
            if separator and _TRIAL_NAME.fullmatch(trial):
                found.add(trial)
        return sorted(found)

    async def log_tail(self) -> bytes | None:
        """The bounded tail, never a whole oversized object (a VM's key, its bytes)."""
        name = f"{self._prefix}{LOG_TAIL_NAME}"
        try:
            tail = await self._store.read_prefix(name, LOG_TAIL_BYTES + 1)
        except NamedObjectMissing:
            return None
        if len(tail) > LOG_TAIL_BYTES:
            logger.warning(
                "live relay log tail %s exceeds %d bytes", name, LOG_TAIL_BYTES
            )
            return None
        return tail

    async def meta(self, trial: str) -> LiveStreamMeta | None:
        if not _TRIAL_NAME.fullmatch(trial):
            return None
        try:
            raw = await self._store.read_prefix(
                f"{self._prefix}{trial}/meta.json", _MAX_META_OBJECT_BYTES + 1
            )
            if len(raw) > _MAX_META_OBJECT_BYTES:
                return None
            meta = LiveStreamMeta.model_validate_json(raw)
        except (NamedObjectMissing, ValueError):
            return None
        return meta if meta.trial_name == trial else None

    async def batches(
        self, trial: str, *, after_sequence: int, limit: int = MAX_BATCHES_PER_PULL
    ) -> list[tuple[int, LiveStepBatch]]:
        """Batches past *after_sequence*, in order; stops at the first unreadable
        one, so a later batch is never delivered before an earlier one."""
        if not _TRIAL_NAME.fullmatch(trial):
            return []
        batch_prefix = f"{self._prefix}{trial}/batches/"
        ordered: list[tuple[int, str]] = []
        async for name in self._store.names(
            batch_prefix, after=f"{batch_prefix}{after_sequence:08d}.jsonl", limit=limit
        ):
            match = _BATCH_NAME.fullmatch(name[len(f"{self._prefix}{trial}/") :])
            if match is not None and int(match.group(1)) > after_sequence:
                ordered.append((int(match.group(1)), name))
        read: list[tuple[int, LiveStepBatch]] = []
        budget = MAX_PULL_BYTES
        for sequence, name in sorted(ordered):
            try:
                raw = await self._store.read_prefix(name, _MAX_BATCH_OBJECT_BYTES + 1)
                if len(raw) > _MAX_BATCH_OBJECT_BYTES:
                    raise ValueError(
                        f"batch object exceeds {_MAX_BATCH_OBJECT_BYTES} bytes"
                    )
                batch = LiveStepBatch.model_validate_json(raw)
            except (NamedObjectMissing, ValueError) as exc:
                logger.warning("live relay batch %s unreadable: %s", name, exc)
                break
            budget -= len(raw)
            read.append((sequence, batch))
            if budget <= 0:
                break
        return read

    async def steps(
        self, trial: str, *, after_sequence: int, after_step: int
    ) -> tuple[list[dict[str, Any]], int]:
        """(steps with an id past *after_step*, the sequence now reached)."""
        steps: list[dict[str, Any]] = []
        reached = after_sequence
        for sequence, batch in await self.batches(trial, after_sequence=after_sequence):
            reached = sequence
            steps.extend(
                step
                for step in batch.steps
                if isinstance(step.get("step_id"), int) and step["step_id"] > after_step
            )
        return steps, reached


class LiveRelayPull:
    """Worker side: replay pushed objects through the durable file writers."""

    def __init__(self, store: NamedObjectStore, *, job_id: UUID | str, phase: str):
        self._store = store
        self._prefix = live_prefix(job_id, phase)
        self._reader = LiveRelayReader(store, job_id=job_id, phase=phase)

    async def pull(self, output_dir: Path) -> PullReport:
        report = PullReport()
        budget = _PullBudget(batches=MAX_BATCHES_PER_PULL, data=MAX_PULL_BYTES)
        position = _read_pull_position(output_dir)
        for trial in _rotate(await self._reader.trials(), position)[
            :MAX_TRIALS_PER_PULL
        ]:
            if budget.spent:
                break
            # The rotation moves past a cut-off trial too: its cursor keeps its
            # place and it is served again next lap, so no trial starves.
            position = trial
            try:
                trial_dir = safe_trial_directory(output_dir, trial)
            except ValueError:
                continue
            report.trials.append(trial)
            applied, complete = await self._apply_batches(trial_dir, trial, budget)
            report.batches_applied += applied
            if complete:
                # Meta advertising step N lands only once every batch up to N did.
                await self._apply_meta(trial_dir, f"{self._prefix}{trial}/meta.json")
        _write_pull_position(output_dir, position)
        report.log_tail = await self._reader.log_tail()
        if report.log_tail is not None:
            _write_log_tail(output_dir, report.log_tail)
        return report

    async def _apply_batches(
        self, trial_dir: Path, trial: str, budget: _PullBudget
    ) -> tuple[int, bool]:
        """(batches applied, whether every listed batch is now applied); only the
        objects past the relay cursor are listed, so a poll costs what is new."""
        cursor = read_relay_cursor(trial_dir)
        batch_prefix = f"{self._prefix}{trial}/batches/"
        ordered: list[tuple[int, str]] = []
        listed = 0
        page = budget.batches
        async for name in self._store.names(
            batch_prefix, after=f"{batch_prefix}{cursor:08d}.jsonl", limit=page
        ):
            listed += 1
            match = _BATCH_NAME.fullmatch(name[len(f"{self._prefix}{trial}/") :])
            if match is not None:
                ordered.append((int(match.group(1)), name))
        # A full page may hide more: meta waits until a later pull drains it.
        page_drained = listed < page
        applied = 0
        for sequence, name in sorted(ordered):
            if sequence <= cursor:
                continue
            if budget.spent:
                return applied, False  # the cursor keeps the place
            budget.batches -= 1
            try:
                raw = await self._store.read_prefix(name, _MAX_BATCH_OBJECT_BYTES + 1)
                budget.data -= len(raw)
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
            trial_dir.mkdir(mode=0o700, exist_ok=True)  # only once a batch lands
            latest = read_latest_step_batch(trial_dir)
            already = latest is not None and batch.last_step_id <= latest.last_step_id
            if (
                already
                and _starts_over(batch)
                and not _sealed(trial_dir)
                and not _matches_local(trial_dir, batch)
            ):
                # A retried VM (spot preemption) reran the phase from scratch:
                # its stream restarts at step 1 and so does the mirror. A
                # cursorless replay of the same steps is not a restart.
                _restart_stream(trial_dir)
                already = False
            if not already:
                try:
                    append_step_batch(trial_dir, batch)
                except ValueError:
                    continue  # a stale or foreign batch never corrupts the file
                applied += 1
            cursor = sequence
            write_relay_cursor(trial_dir, cursor)
        return applied, page_drained

    async def _apply_meta(self, trial_dir: Path, name: str) -> None:
        try:
            raw = await self._store.read_prefix(name, _MAX_META_OBJECT_BYTES + 1)
            if len(raw) > _MAX_META_OBJECT_BYTES:
                return
            meta = LiveStreamMeta.model_validate_json(raw)
            trial_dir.mkdir(mode=0o700, exist_ok=True)
            write_meta(trial_dir, meta)  # never regresses a sealed stream
        except (NamedObjectMissing, ValueError):
            return


def _starts_over(batch: LiveStepBatch) -> bool:
    first = batch.steps[0].get("step_id") if batch.steps else None
    return type(first) is int and first == 1


def _matches_local(trial_dir: Path, batch: LiveStepBatch) -> bool:
    local = {step.get("step_id"): step for step in read_steps(trial_dir)}
    return all(local.get(step.get("step_id")) == step for step in batch.steps)


def _sealed(trial_dir: Path) -> bool:
    meta = read_meta(trial_dir)
    return meta is not None and meta.state in TERMINAL_STATES


def _restart_stream(trial_dir: Path) -> None:
    """Drop the mirrored steps and meta; the relay cursor keeps its place."""
    live = live_directory(trial_dir)
    with live_publication_lock(trial_dir):
        for name in ("steps.jsonl", "meta.json"):
            (live / name).unlink(missing_ok=True)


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


def complete_lines(data: bytes, *, drop_first: bool = False) -> bytes:
    """Whole lines only: drop an unterminated last line and, when the window
    started mid-file, the cut first line."""
    if drop_first:
        first = data.find(b"\n")
        data = data[first + 1 :] if first >= 0 else b""
    last = data.rfind(b"\n")
    return data[: last + 1] if last >= 0 else b""


def _rotate(trials: list[str], position: str) -> list[str]:
    """The sorted trials starting after the last one a pull finished with."""
    start = bisect_right(trials, position)
    return trials[start:] + trials[:start]


def _read_pull_position(output_dir: Path) -> str:
    try:
        data = (output_dir / PULL_POSITION_NAME).read_bytes()
        if len(data) > _MAX_META_OBJECT_BYTES:
            return ""
        value = json.loads(data).get("after")
        return value if isinstance(value, str) else ""
    except (OSError, ValueError, AttributeError):
        return ""


def _write_pull_position(output_dir: Path, position: str) -> None:
    """Where the next pull's trial rotation starts (418 r4)."""
    _replace_file(
        output_dir, PULL_POSITION_NAME, json.dumps({"after": position}).encode()
    )


def _write_log_tail(output_dir: Path, data: bytes) -> None:
    """The API serves this file as the streaming agent-phase log (layer 3)."""
    _replace_file(output_dir, LOG_TAIL_NAME, data)


def _replace_file(output_dir: Path, name: str, data: bytes) -> None:
    output_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    final = output_dir / name
    partial = output_dir / f".{name}.partial"
    descriptor = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(descriptor, data)
    finally:
        os.close(descriptor)
    os.replace(partial, final)


@dataclass(slots=True)
class LiveStash:
    """Live state moved out of a phase tree so an archive can replace the tree."""

    tree: Path
    into: Path
    relative: list[str] = field(default_factory=list)

    def restore(self) -> None:
        """Put the stashed state back over the archive's copy, unless the
        archive's live state reaches further: the VM finishes its stream before
        archiving, so a failed last pull must not lose those final batches."""
        for name in self.relative:
            source = self.into / name
            target = self.tree / name
            if target.is_dir() and not target.is_symlink():
                if _archive_reaches_further(source, target):
                    # The archive's fuller copy stays; only the relay cursor
                    # (the worker's own bookkeeping) comes over from the stash.
                    write_relay_cursor(target.parent, read_relay_cursor(source.parent))
                    shutil.rmtree(source, ignore_errors=True)
                    continue
                shutil.rmtree(target)
            elif target.exists() or target.is_symlink():
                target.unlink()
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(source), str(target))
        shutil.rmtree(self.into, ignore_errors=True)


def _archive_reaches_further(stashed: Path, archived: Path) -> bool:
    if archived.name != LIVE_DIR_NAME:
        return False
    mine = read_latest_step_batch(stashed.parent)
    theirs = read_latest_step_batch(archived.parent)
    if theirs is None:
        return False
    return mine is None or theirs.last_step_id > mine.last_step_id


def stash_live_state(tree: Path, *, into: Path) -> LiveStash:
    """Move every `.ge-live/` directory and pull-written file under `tree` aside;
    `_materialise` restores them after extraction."""
    stash = LiveStash(tree=tree, into=into)
    if not tree.is_dir():
        return stash
    base_depth = len(tree.resolve().parts)
    for current, directories, files in os.walk(tree):
        here = Path(current)
        if len(here.resolve().parts) - base_depth >= _STASH_DEPTH:
            directories[:] = []
            continue
        if LIVE_DIR_NAME in directories:
            directories.remove(LIVE_DIR_NAME)
            stash.relative.append(str((here / LIVE_DIR_NAME).relative_to(tree)))
        for name in files:
            if name in _PULL_FILE_NAMES:
                stash.relative.append(str((here / name).relative_to(tree)))
            elif name in _PULL_PARTIAL_NAMES:
                (here / name).unlink()  # a killed `_replace_file` left it
    for name in stash.relative:
        destination = into / name
        destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        shutil.move(str(tree / name), str(destination))
    return stash
