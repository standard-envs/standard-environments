"""The live relay: a VM pushes its `.ge-live/` files to a lane's object prefix (414)
and a reader streams them from there (445); no worker mirror sits between."""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator
from pathlib import Path
from urllib.parse import unquote
from uuid import uuid4

import pytest

from ge_core.gcp_batch.objects import LocalNamedObjectStore, NamedObjectMissing
from ge_core.live_relay import (
    _BATCH_NAME,
    LOG_TAIL_BYTES,
    LOG_TAIL_NAME,
    MAX_BATCHES_PER_READ,
    MAX_DISCOVERY_NAMES,
    MAX_READ_BYTES,
    TRIAL_INDEX_NAME,
    LiveRelayPush,
    LiveRelayReader,
    boundary_object_name,
    job_notice,
    live_prefix,
    relay_notice,
    relay_subject,
    workflow_prefix,
)
from ge_core.live_trajectory import (
    LiveStepBatch,
    LiveStreamMeta,
    LiveStreamState,
    LiveTailCursor,
    append_step_batch,
    make_stream_ref,
    read_meta,
    read_steps,
    write_meta,
)

JOB_ID = uuid4()
PHASE = "agent"


def _cursor(offset: int) -> LiveTailCursor:
    return LiveTailCursor(
        source="agent/claude-code.txt",
        device=1,
        inode=2,
        offset=offset,
        checkpoint_sha256=f"sha256:{'a' * 64}",
        event_count=offset,
    )


def _batch_bytes(step_id: int) -> bytes:
    """One batch as `append_step_batch` writes it: the bytes the push copies."""
    return (
        LiveStepBatch(
            stream_ref=make_stream_ref(JOB_ID, "task__trial"),
            cursor=_cursor(step_id * 100),
            steps=[
                {
                    "step_id": step_id,
                    "timestamp": None,
                    "source": "agent",
                    "message": f"step {step_id}",
                }
            ],
            last_step_id=step_id,
        ).model_dump_json()
        + "\n"
    ).encode()


def _publish_step(
    trial: Path,
    step_id: int,
    *,
    state=LiveStreamState.RUNNING,
    message: str | None = None,
) -> None:
    stream_ref = make_stream_ref(JOB_ID, trial.name)
    append_step_batch(
        trial,
        LiveStepBatch(
            stream_ref=stream_ref,
            cursor=_cursor(step_id * 100),
            steps=[
                {
                    "step_id": step_id,
                    "timestamp": None,
                    "source": "agent",
                    "message": message or f"step {step_id}",
                }
            ],
            last_step_id=step_id,
            model_name="claude-haiku-4-5-20251001",
        ),
    )
    write_meta(
        trial,
        LiveStreamMeta(
            stream_ref=stream_ref,
            trial_name=trial.name,
            agent_name="claude-code",
            model_name="claude-haiku-4-5-20251001",
            state=state,
            last_step_id=step_id,
            live_tier="incremental",
        ),
    )


def _trial(root: Path, name: str = "task__trial") -> Path:
    trial = root / name
    (trial / "agent").mkdir(parents=True)
    return trial


class _CountingStore(LocalNamedObjectStore):
    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.writes: list[str] = []

    async def write(self, name: str, data: bytes) -> None:
        self.writes.append(name)
        await super().write(name, data)


async def _read_all(reader: LiveRelayReader, trial: str = "task__trial") -> list[int]:
    steps, _ = await reader.steps(trial, after_sequence=0, after_step=0)
    return [step["step_id"] for step in steps]


async def test_push_then_read_reproduces_the_stream(tmp_path: Path) -> None:
    """Rewritten for 445 (was push-then-pull): the reader, not a worker mirror, is
    the other end of the relay."""
    source_out = tmp_path / "vm" / "jobs" / str(JOB_ID)
    trial = _trial(source_out)
    _publish_step(trial, 1)
    _publish_step(trial, 2)
    store = _CountingStore(tmp_path / "bucket")
    push = LiveRelayPush(store, job_id=JOB_ID, phase=PHASE)

    assert await push.sync(source_out) == 4  # two batches, the meta, the trial index
    prefix = live_prefix(JOB_ID, PHASE)
    assert prefix == f"jobs/{JOB_ID}/agent/live/"
    assert [n async for n in store.names(prefix)] == [
        f"{prefix}task__trial/batches/00000001.jsonl",
        f"{prefix}task__trial/batches/00000002.jsonl",
        f"{prefix}task__trial/meta.json",
        f"{prefix}trials.json",
    ]
    # Nothing changed: nothing is re-uploaded.
    assert await push.sync(source_out) == 0

    reader = LiveRelayReader(store, job_id=JOB_ID, phase=PHASE)
    steps, sequence = await reader.steps("task__trial", after_sequence=0, after_step=0)
    assert steps == read_steps(trial) and sequence == 2
    assert await reader.meta("task__trial") == read_meta(trial)
    # Reading again from where it stopped finds nothing new.
    assert await reader.steps("task__trial", after_sequence=2, after_step=2) == ([], 2)

    # A third step on the VM lands as one more object and one more step.
    _publish_step(trial, 3)
    assert await push.sync(source_out) == 2  # the batch and the changed meta
    later, sequence = await reader.steps("task__trial", after_sequence=2, after_step=2)
    assert [s["step_id"] for s in later] == [3] and sequence == 3
    assert (await reader.meta("task__trial")).last_step_id == 3


async def test_a_batch_past_the_old_8_mib_object_bound_reads_whole(
    tmp_path: Path,
) -> None:
    """A batch is a slice of the live stream file, so one 9 MiB message crosses the
    relay whole; the object bound is the stream budget, not 8 MiB."""
    source_out = tmp_path / "vm" / "jobs" / str(JOB_ID)
    trial = _trial(source_out)
    message = "x" * (9 * 1024 * 1024)
    _publish_step(trial, 1, message=message)
    store = _CountingStore(tmp_path / "bucket")
    await LiveRelayPush(store, job_id=JOB_ID, phase=PHASE).sync(source_out)

    reader = LiveRelayReader(store, job_id=JOB_ID, phase=PHASE)
    steps, sequence = await reader.steps("task__trial", after_sequence=0, after_step=0)
    assert [s["message"] for s in steps] == [message] and sequence == 1


async def test_push_ships_a_bounded_log_tail_only_when_it_changes(
    tmp_path: Path,
) -> None:
    source_out = tmp_path / "vm" / "jobs" / str(JOB_ID)
    source_out.mkdir(parents=True)
    harbor_log = tmp_path / "vm" / "harbor.log"
    harbor_log.write_text(("x" * 99 + "\n") * 3_000 + "END\n")
    store = _CountingStore(tmp_path / "bucket")
    push = LiveRelayPush(store, job_id=JOB_ID, phase=PHASE)

    assert await push.sync(source_out, harbor_log=harbor_log) == 1
    tail = await store.read(f"{live_prefix(JOB_ID, PHASE)}harbor.log.tail")
    assert 256 * 1024 - 100 <= len(tail) <= 256 * 1024  # whole lines of the window
    assert tail.endswith(b"END\n")
    assert await push.sync(source_out, harbor_log=harbor_log) == 0
    with harbor_log.open("a") as stream:
        stream.write("more\n")
    assert await push.sync(source_out, harbor_log=harbor_log) == 1
    read = await LiveRelayReader(store, job_id=JOB_ID, phase=PHASE).log_tail()
    assert read is not None and read.endswith(b"END\nmore\n")


async def test_push_skips_trials_without_live_files_and_foreign_names(
    tmp_path: Path,
) -> None:
    source_out = tmp_path / "vm" / "jobs" / str(JOB_ID)
    _trial(source_out, "no-live-yet")
    (source_out / "not a trial name!").mkdir(parents=True)
    store = _CountingStore(tmp_path / "bucket")
    assert await LiveRelayPush(store, job_id=JOB_ID, phase=PHASE).sync(source_out) == 0
    assert store.writes == []


async def test_reader_ignores_objects_that_are_not_valid_batches(
    tmp_path: Path,
) -> None:
    store = LocalNamedObjectStore(tmp_path / "bucket")
    prefix = live_prefix(JOB_ID, PHASE)
    await store.write(f"{prefix}task__trial/batches/00000001.jsonl", b"not json\n")
    await store.write(
        f"{prefix}task__trial/meta.json", json.dumps({"bogus": 1}).encode()
    )
    reader = LiveRelayReader(store, job_id=JOB_ID, phase=PHASE)
    assert await reader.steps("task__trial", after_sequence=0, after_step=0) == ([], 0)
    assert await reader.meta("task__trial") is None


async def test_reader_stops_at_an_unreadable_batch_and_retries_it_next_time(
    tmp_path: Path, caplog
) -> None:
    """A bad batch followed by a good one must not advance the cursor past it."""
    source_out = tmp_path / "vm" / "jobs" / str(JOB_ID)
    trial = _trial(source_out)
    _publish_step(trial, 1)
    _publish_step(trial, 2)
    store = LocalNamedObjectStore(tmp_path / "bucket")
    await LiveRelayPush(store, job_id=JOB_ID, phase=PHASE).sync(source_out)
    prefix = live_prefix(JOB_ID, PHASE)
    first = f"{prefix}task__trial/batches/00000001.jsonl"
    good = await store.read(first)
    await store.write(first, b"not json\n")

    reader = LiveRelayReader(store, job_id=JOB_ID, phase=PHASE)
    with caplog.at_level("WARNING", logger="ge_core.live_relay"):
        held = await reader.steps("task__trial", after_sequence=0, after_step=0)
    assert held == ([], 0)  # step 2 is never delivered before step 1
    assert any("00000001.jsonl unreadable" in r.message for r in caplog.records)

    # The object is readable on the next poll: both batches arrive, in order.
    await store.write(first, good)
    assert await _read_all(reader) == [1, 2]


async def test_push_keeps_its_sequence_when_the_steps_file_is_rewritten(
    tmp_path: Path,
) -> None:
    source_out = tmp_path / "vm" / "jobs" / str(JOB_ID)
    trial = _trial(source_out)
    _publish_step(trial, 1)
    _publish_step(trial, 2)
    store = LocalNamedObjectStore(tmp_path / "bucket")
    push = LiveRelayPush(store, job_id=JOB_ID, phase=PHASE)
    await push.sync(source_out)

    # The file is rewritten shorter, holding only a newer record.
    _publish_step(trial, 3)
    steps_file = trial / ".ge-live" / "steps.jsonl"
    steps_file.write_bytes(steps_file.read_bytes().splitlines(keepends=True)[-1])
    await push.sync(source_out)
    prefix = live_prefix(JOB_ID, PHASE)
    names = [n async for n in store.names(f"{prefix}task__trial/batches/")]
    assert names[-1] == f"{prefix}task__trial/batches/00000003.jsonl"
    reader = LiveRelayReader(store, job_id=JOB_ID, phase=PHASE)
    assert await _read_all(reader) == [1, 2, 3]


async def test_push_resumes_the_sequence_a_previous_process_left_in_the_store(
    tmp_path: Path,
) -> None:
    """A retried VM (spot preemption) starts a fresh push over a fresh job dir;
    it must continue the sequence, never overwrite what the first VM pushed."""
    first_out = tmp_path / "vm1" / "jobs" / str(JOB_ID)
    trial = _trial(first_out)
    _publish_step(trial, 1)
    _publish_step(trial, 2)
    store = LocalNamedObjectStore(tmp_path / "bucket")
    await LiveRelayPush(store, job_id=JOB_ID, phase=PHASE).sync(first_out)
    prefix = live_prefix(JOB_ID, PHASE)
    first = await store.read(f"{prefix}task__trial/batches/00000001.jsonl")
    second = await store.read(f"{prefix}task__trial/batches/00000002.jsonl")

    retry_out = tmp_path / "vm2" / "jobs" / str(JOB_ID)
    retried = _trial(retry_out)
    _publish_step(retried, 1)  # the retried phase starts its stream over
    await LiveRelayPush(store, job_id=JOB_ID, phase=PHASE).sync(retry_out)
    names = [n async for n in store.names(f"{prefix}task__trial/batches/")]
    # 450: sequence 3 is the boundary object the fresh push wrote first.
    assert names[-1] == f"{prefix}task__trial/batches/00000004.jsonl"
    assert await store.read(f"{prefix}task__trial/batches/00000001.jsonl") == first
    assert await store.read(f"{prefix}task__trial/batches/00000002.jsonl") == second
    boundary = LiveStepBatch.model_validate_json(
        await store.read(f"{prefix}task__trial/batches/00000003.restart.jsonl")
    )
    assert boundary.restart is True and boundary.steps == []


async def test_push_scrubs_the_log_tail_and_drops_partial_lines(tmp_path: Path) -> None:
    """The relay prefix must hold no credential material (414 acceptance): the
    tail is scrubbed with the VM's scrubber, and a line cut by the tail window
    or still being written (a half-written key) is not pushed at all."""
    secret = "sk-live-0123456789abcdefghijklmnopqrstuv"
    source_out = tmp_path / "vm" / "jobs" / str(JOB_ID)
    _trial(source_out)
    harbor_log = tmp_path / "vm" / "harbor.log"
    filler = ("x" * 99 + "\n") * (LOG_TAIL_BYTES // 100 + 2)  # the window cuts a line
    harbor_log.write_text(f"{filler}auth {secret} ok\nkey {secret[:12]}")
    store = LocalNamedObjectStore(tmp_path / "bucket")

    await LiveRelayPush(store, job_id=JOB_ID, phase=PHASE).sync(
        source_out,
        harbor_log=harbor_log,
        scrub=lambda text: text.replace(secret, "[redacted]"),
    )

    tail = await store.read(f"{live_prefix(JOB_ID, PHASE)}harbor.log.tail")
    text = tail.decode()
    assert secret not in text and secret[:12] not in text
    assert "auth [redacted] ok\n" in text
    assert text.startswith("x" * 99 + "\n")  # the cut first line is dropped
    assert text.endswith("\n")


class _ListingStore(LocalNamedObjectStore):
    """Records every listing and bounded read the reader asks for."""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.listings: list[tuple[str, str, int | None]] = []
        self.bounded_reads: list[tuple[str, int]] = []
        self.reads: list[str] = []

    async def names(
        self, prefix: str, *, after: str = "", limit: int | None = None
    ) -> AsyncIterator[str]:
        self.listings.append((prefix, after, limit))
        async for name in super().names(prefix, after=after, limit=limit):
            yield name

    async def read(self, name: str) -> bytes:
        self.reads.append(name)
        return await super().read(name)

    async def read_prefix(self, name: str, max_bytes: int) -> bytes:
        self.bounded_reads.append((name, max_bytes))
        return await super().read_prefix(name, max_bytes)


async def test_reader_refuses_an_oversized_log_tail_without_downloading_it(
    tmp_path: Path,
) -> None:
    """A VM that puts a huge object at the tail's key must not make the shared
    API read it whole on every request (Codex P1, 418 r2)."""
    store = _ListingStore(tmp_path / "bucket")
    prefix = live_prefix(JOB_ID, PHASE)
    await store.write(f"{prefix}{LOG_TAIL_NAME}", b"x" * (LOG_TAIL_BYTES * 4))

    tail = await LiveRelayReader(store, job_id=JOB_ID, phase=PHASE).log_tail()

    assert tail is None
    assert f"{prefix}{LOG_TAIL_NAME}" not in store.reads
    assert store.bounded_reads == [(f"{prefix}{LOG_TAIL_NAME}", LOG_TAIL_BYTES + 1)]


async def test_reader_lists_only_the_objects_after_its_cursor(tmp_path: Path) -> None:
    """Work per read must follow what is new, not the whole history: each read
    lists the trial's batches past its sequence cursor (Codex security, 418 r2)."""
    source_out = tmp_path / "vm" / "jobs" / str(JOB_ID)
    trial = _trial(source_out)
    _publish_step(trial, 1)
    _publish_step(trial, 2)
    store = _ListingStore(tmp_path / "bucket")
    push = LiveRelayPush(store, job_id=JOB_ID, phase=PHASE)
    await push.sync(source_out)
    reader = LiveRelayReader(store, job_id=JOB_ID, phase=PHASE)
    _, sequence = await reader.steps("task__trial", after_sequence=0, after_step=0)
    _publish_step(trial, 3)
    await push.sync(source_out)
    store.listings.clear()

    steps, _ = await reader.steps("task__trial", after_sequence=sequence, after_step=2)

    prefix = live_prefix(JOB_ID, PHASE)
    assert store.listings == [
        (
            f"{prefix}task__trial/batches/",
            f"{prefix}task__trial/batches/00000002.jsonl",
            MAX_BATCHES_PER_READ,
        )
    ]
    assert [s["step_id"] for s in steps] == [3]


async def test_reader_never_splices_a_retried_vms_stream_onto_the_first(
    tmp_path: Path,
) -> None:
    """A Spot retry reruns the phase from scratch: its steps restart at 1 while
    the push continues the object sequence; a fresh read shows the retry's
    execution only, never two spliced (Codex, 418 r2)."""
    first_out = tmp_path / "vm1" / "jobs" / str(JOB_ID)
    trial = _trial(first_out)
    for step in (1, 2, 3):
        _publish_step(trial, step)
    store = LocalNamedObjectStore(tmp_path / "bucket")
    await LiveRelayPush(store, job_id=JOB_ID, phase=PHASE).sync(first_out)
    reader = LiveRelayReader(store, job_id=JOB_ID, phase=PHASE)
    assert await _read_all(reader) == [1, 2, 3]

    retry_out = tmp_path / "vm2" / "jobs" / str(JOB_ID)
    retried = _trial(retry_out)
    _publish_step(retried, 1, message="retry step 1")  # a different execution
    retry_push = LiveRelayPush(store, job_id=JOB_ID, phase=PHASE)
    await retry_push.sync(retry_out)
    steps, _ = await reader.steps("task__trial", after_sequence=0, after_step=0)
    assert [(s["step_id"], s["message"]) for s in steps] == [(1, "retry step 1")]

    _publish_step(retried, 2, message="retry step 2")
    await retry_push.sync(retry_out)
    assert await _read_all(reader) == [1, 2]
    meta = await reader.meta("task__trial")
    assert meta is not None and meta.last_step_id == 2


async def test_a_viewer_already_past_the_retrys_steps_is_told_to_start_over(
    tmp_path: Path,
) -> None:
    """448: a viewer at step 3 used to see nothing of a retry until it passed 3;
    the reader now reports the restart and returns the retry from its step 1."""
    first_out = tmp_path / "vm1" / "jobs" / str(JOB_ID)
    trial = _trial(first_out)
    for step in (1, 2, 3):
        _publish_step(trial, step)
    store = LocalNamedObjectStore(tmp_path / "bucket")
    await LiveRelayPush(store, job_id=JOB_ID, phase=PHASE).sync(first_out)
    reader = LiveRelayReader(store, job_id=JOB_ID, phase=PHASE)
    seen, sequence = await reader.steps("task__trial", after_sequence=0, after_step=0)
    assert [s["step_id"] for s in seen] == [1, 2, 3]
    assert reader.restarted is False  # a stream's own first batch is not a restart

    retry_out = tmp_path / "vm2" / "jobs" / str(JOB_ID)
    retried = _trial(retry_out)
    for step in (1, 2):
        _publish_step(retried, step, message=f"retry step {step}")
    retry_push = LiveRelayPush(store, job_id=JOB_ID, phase=PHASE)  # one per VM
    await retry_push.sync(retry_out)

    steps, reached = await reader.steps(
        "task__trial", after_sequence=sequence, after_step=3
    )
    assert reader.restarted is True
    assert [(s["step_id"], s["message"]) for s in steps] == [
        (1, "retry step 1"),
        (2, "retry step 2"),
    ]

    _publish_step(retried, 3, message="retry step 3")
    await retry_push.sync(retry_out)
    steps, _ = await reader.steps("task__trial", after_sequence=reached, after_step=2)
    assert reader.restarted is False
    assert [s["step_id"] for s in steps] == [3]


def _publish_meta_only(trial: Path) -> None:
    """450: a replacement VM that dies before its first step still gets fresh
    meta out -- `last_step_id: 0`, no `steps.jsonl` record behind it."""
    write_meta(
        trial,
        LiveStreamMeta(
            stream_ref=make_stream_ref(JOB_ID, trial.name),
            trial_name=trial.name,
            agent_name="claude-code",
            state=LiveStreamState.RUNNING,
            last_step_id=0,
            live_tier="incremental",
        ),
    )


async def test_a_dead_retry_resets_a_mid_stream_viewer_to_an_empty_preview(
    tmp_path: Path,
) -> None:
    """450: a retry that dies before a step writes no step-1 batch; the boundary
    object still resets a mid-stream viewer to nothing, not the dead steps."""
    first_out = tmp_path / "vm1" / "jobs" / str(JOB_ID)
    trial = _trial(first_out)
    for step in (1, 2, 3):
        _publish_step(trial, step)
    store = LocalNamedObjectStore(tmp_path / "bucket")
    await LiveRelayPush(store, job_id=JOB_ID, phase=PHASE).sync(first_out)
    reader = LiveRelayReader(store, job_id=JOB_ID, phase=PHASE)
    seen, sequence = await reader.steps("task__trial", after_sequence=0, after_step=0)
    assert [s["step_id"] for s in seen] == [1, 2, 3]

    retry_out = tmp_path / "vm2" / "jobs" / str(JOB_ID)
    retried = _trial(retry_out)
    _publish_meta_only(retried)
    await LiveRelayPush(store, job_id=JOB_ID, phase=PHASE).sync(retry_out)

    steps, reached = await reader.steps(
        "task__trial", after_sequence=sequence, after_step=3
    )

    assert reader.restarted is True
    assert steps == []
    assert reached == sequence + 1  # the boundary object, nothing past it


async def test_a_new_viewer_of_a_dead_retry_gets_no_old_steps(tmp_path: Path) -> None:
    """450: a viewer who never saw the dead execution must not get its steps
    either -- the boundary clears what came before it in the same read."""
    first_out = tmp_path / "vm1" / "jobs" / str(JOB_ID)
    trial = _trial(first_out)
    for step in (1, 2, 3):
        _publish_step(trial, step)
    store = LocalNamedObjectStore(tmp_path / "bucket")
    await LiveRelayPush(store, job_id=JOB_ID, phase=PHASE).sync(first_out)

    retry_out = tmp_path / "vm2" / "jobs" / str(JOB_ID)
    retried = _trial(retry_out)
    _publish_meta_only(retried)
    await LiveRelayPush(store, job_id=JOB_ID, phase=PHASE).sync(retry_out)

    reader = LiveRelayReader(store, job_id=JOB_ID, phase=PHASE)
    steps, _ = await reader.steps("task__trial", after_sequence=0, after_step=0)

    assert steps == []


async def test_a_boundary_past_the_first_page_still_hides_the_dead_steps(
    tmp_path: Path,
) -> None:
    """PR 464 review r1: a boundary after a long dead execution sat past the
    first page, and that page's stale steps were served before the reset."""
    first_out = tmp_path / "vm1" / "jobs" / str(JOB_ID)
    trial = _trial(first_out)
    dead = MAX_BATCHES_PER_READ + 6
    for step in range(1, dead + 1):
        _publish_step(trial, step)
    store = LocalNamedObjectStore(tmp_path / "bucket")
    await LiveRelayPush(store, job_id=JOB_ID, phase=PHASE).sync(first_out)
    retry_out = tmp_path / "vm2" / "jobs" / str(JOB_ID)
    _publish_meta_only(_trial(retry_out))
    await LiveRelayPush(store, job_id=JOB_ID, phase=PHASE).sync(retry_out)

    reader = LiveRelayReader(store, job_id=JOB_ID, phase=PHASE)
    fresh, reached = await reader.steps("task__trial", after_sequence=0, after_step=0)
    returning, _ = await reader.steps("task__trial", after_sequence=3, after_step=3)

    assert fresh == []
    assert reached == dead + 1  # the boundary itself
    assert (returning, reader.restarted) == ([], True)


async def test_a_reconnecting_viewer_past_a_full_page_still_gets_reset(
    tmp_path: Path,
) -> None:
    """PR 464 review r2: a reconnect carries its step cursor with sequence 0; the
    skip past a full page lost that steps were seen, so no reset went out."""
    first_out = tmp_path / "vm1" / "jobs" / str(JOB_ID)
    trial = _trial(first_out)
    dead = MAX_BATCHES_PER_READ + 16
    for step in range(1, dead + 1):
        _publish_step(trial, step)
    store = LocalNamedObjectStore(tmp_path / "bucket")
    await LiveRelayPush(store, job_id=JOB_ID, phase=PHASE).sync(first_out)
    retry_out = tmp_path / "vm2" / "jobs" / str(JOB_ID)
    retried = _trial(retry_out)
    _publish_step(retried, 1)
    _publish_step(retried, 2)
    await LiveRelayPush(store, job_id=JOB_ID, phase=PHASE).sync(retry_out)

    reader = LiveRelayReader(store, job_id=JOB_ID, phase=PHASE)
    steps, _ = await reader.steps("task__trial", after_sequence=0, after_step=dead)

    assert reader.restarted is True
    assert [s["step_id"] for s in steps] == [1, 2]


async def test_a_full_page_that_starts_unreadable_stalls_instead_of_raising(
    tmp_path: Path,
) -> None:
    """PR 464 review r2: `batches` stops at the first unreadable object and can
    return nothing from a full listing; the boundary lookup indexed that."""
    source_out = tmp_path / "vm" / "jobs" / str(JOB_ID)
    trial = _trial(source_out)
    for step in range(1, MAX_BATCHES_PER_READ + 2):
        _publish_step(trial, step)
    store = LocalNamedObjectStore(tmp_path / "bucket")
    await LiveRelayPush(store, job_id=JOB_ID, phase=PHASE).sync(source_out)
    prefix = live_prefix(JOB_ID, PHASE)
    await store.write(f"{prefix}task__trial/batches/00000001.jsonl", b"{not json")

    reader = LiveRelayReader(store, job_id=JOB_ID, phase=PHASE)
    steps, reached = await reader.steps("task__trial", after_sequence=0, after_step=0)

    assert (steps, reached) == ([], 0)
    assert reader.stalled_at == "00000001.jsonl"


class _MemoryNamedObjectStore:
    """In-memory `NamedObjectStore` matching `LocalNamedObjectStore` ordering across
    `prefix`, `after`, and `limit` for fast `live_relay.py` cap tests."""

    def __init__(self) -> None:
        """Start an empty in-memory object map."""
        self._objects: dict[str, bytes] = {}

    async def read(self, name: str) -> bytes:
        """Return full object bytes or raise `NamedObjectMissing`."""
        try:
            return self._objects[name]
        except KeyError as exc:
            raise NamedObjectMissing(name) from exc

    async def read_prefix(self, name: str, max_bytes: int) -> bytes:
        """Return at most *max_bytes* of the stored object."""
        return (await self.read(name))[:max_bytes]

    async def write(self, name: str, data: bytes) -> None:
        """Store *data* under *name*."""
        self._objects[name] = data

    async def exists(self, name: str) -> bool:
        """Whether *name* exists in the store."""
        return name in self._objects

    async def names(
        self, prefix: str, *, after: str = "", limit: int | None = None
    ) -> AsyncIterator[str]:
        """Yield sorted keys under *prefix* after *after*, bounded by *limit*."""
        for yielded, name in enumerate(
            sorted(k for k in self._objects if k.startswith(prefix) and k > after)
        ):
            if limit is not None and yielded >= limit:
                return
            yield name

    async def delete_prefix(self, prefix: str) -> int:
        """Delete every object under *prefix* and return the deleted count."""
        keys = [k for k in self._objects if k.startswith(prefix)]
        for key in keys:
            del self._objects[key]
        return len(keys)


async def test_a_boundary_past_the_name_listing_cap_is_still_found(
    tmp_path: Path,
) -> None:
    """PR 464 review r3: `live_relay.MAX_DISCOVERY_NAMES` caps discovery at 4,096
    names, so a boundary past that cap must still be found via `restart.json`."""
    store = _MemoryNamedObjectStore()
    prefix = live_prefix(JOB_ID, PHASE)
    dead = 4_200
    for step in range(1, dead + 1):  # the bytes the push copies from steps.jsonl
        await store.write(
            f"{prefix}task__trial/batches/{step:08d}.jsonl",
            _batch_bytes(step),
        )
    retry_out = tmp_path / "vm2" / "jobs" / str(JOB_ID)
    _publish_meta_only(_trial(retry_out))
    await LiveRelayPush(store, job_id=JOB_ID, phase=PHASE).sync(retry_out)

    reader = LiveRelayReader(store, job_id=JOB_ID, phase=PHASE)
    fresh, reached = await reader.steps("task__trial", after_sequence=0, after_step=0)

    assert (fresh, reached) == ([], dead + 1)


async def test_a_stray_object_named_like_a_boundary_is_ignored(tmp_path: Path) -> None:
    """PR 464 review r3: `batches/junk.restart.jsonl` made discovery raise."""
    source_out = tmp_path / "vm" / "jobs" / str(JOB_ID)
    trial = _trial(source_out)
    for step in range(1, MAX_BATCHES_PER_READ + 2):
        _publish_step(trial, step)
    store = LocalNamedObjectStore(tmp_path / "bucket")
    await LiveRelayPush(store, job_id=JOB_ID, phase=PHASE).sync(source_out)
    prefix = live_prefix(JOB_ID, PHASE)
    await store.write(f"{prefix}task__trial/batches/junk.restart.jsonl", b"{}")
    await store.write(f"{prefix}task__trial/restart.json", b"not a pointer")

    reader = LiveRelayReader(store, job_id=JOB_ID, phase=PHASE)
    steps, reached = await reader.steps("task__trial", after_sequence=0, after_step=0)

    assert len(steps) == MAX_BATCHES_PER_READ and reached == MAX_BATCHES_PER_READ


class _BoundaryWriteFails(LocalNamedObjectStore):
    """The VM dies between the two boundary writes: the boundary object is lost."""

    async def write(self, name: str, data: bytes) -> None:
        if name.endswith(".restart.jsonl"):
            raise OSError("connection reset")
        await super().write(name, data)


async def test_a_pointer_written_first_survives_a_lost_boundary_object(
    tmp_path: Path,
) -> None:
    """PR 464 review r4: the boundary went up before the pointer, so a VM dying
    between the two left no pointer and a long dead execution leaked a page."""
    first_out = tmp_path / "vm1" / "jobs" / str(JOB_ID)
    trial = _trial(first_out)
    dead = MAX_BATCHES_PER_READ + 6
    for step in range(1, dead + 1):
        _publish_step(trial, step)
    store = _BoundaryWriteFails(tmp_path / "bucket")
    await LiveRelayPush(store, job_id=JOB_ID, phase=PHASE).sync(first_out)
    retry_out = tmp_path / "vm2" / "jobs" / str(JOB_ID)
    _publish_meta_only(_trial(retry_out))
    with pytest.raises(OSError):
        await LiveRelayPush(store, job_id=JOB_ID, phase=PHASE).sync(retry_out)

    reader = LiveRelayReader(store, job_id=JOB_ID, phase=PHASE)
    fresh, _ = await reader.steps("task__trial", after_sequence=0, after_step=0)
    returning, _ = await reader.steps("task__trial", after_sequence=3, after_step=3)

    assert fresh == []
    assert (returning, reader.restarted) == ([], True)


async def test_a_stray_name_in_a_full_page_does_not_hide_the_boundary(
    tmp_path: Path,
) -> None:
    """PR 464 review r4: a full listing with one non-batch name counted as 63
    batches, so the page was not "full" and the pointer was never read."""
    first_out = tmp_path / "vm1" / "jobs" / str(JOB_ID)
    trial = _trial(first_out)
    dead = MAX_BATCHES_PER_READ + 6
    for step in range(1, dead + 1):
        _publish_step(trial, step)
    store = LocalNamedObjectStore(tmp_path / "bucket")
    prefix = live_prefix(JOB_ID, PHASE)
    await store.write(f"{prefix}task__trial/batches/00000000.tmp", b"")
    await LiveRelayPush(store, job_id=JOB_ID, phase=PHASE).sync(first_out)
    retry_out = tmp_path / "vm2" / "jobs" / str(JOB_ID)
    _publish_meta_only(_trial(retry_out))
    await LiveRelayPush(store, job_id=JOB_ID, phase=PHASE).sync(retry_out)

    reader = LiveRelayReader(store, job_id=JOB_ID, phase=PHASE)
    fresh, reached = await reader.steps("task__trial", after_sequence=0, after_step=0)

    assert (fresh, reached) == ([], dead + 1)


def test_a_boundary_object_is_invisible_to_a_reader_one_release_behind() -> None:
    """PR 464 review P1: the pre-450 reader matched `batches/NNNNNNNN.jsonl` only
    and forbade unknown keys, so a boundary it could see would stall it for good."""
    before_450 = re.compile(r"batches/(\d{8})\.jsonl$")

    assert before_450.search(boundary_object_name(7)) is None
    assert before_450.search("batches/00000007.jsonl") is not None
    assert _BATCH_NAME.search(boundary_object_name(7)).group(1) == "00000007"


async def test_a_healthy_stream_never_resets_though_meta_lags_its_batch(
    tmp_path: Path,
) -> None:
    """450: the push writes a batch before meta.json, so meta routinely lags a
    batch; only a boundary object marks a restart, never that lag."""
    source_out = tmp_path / "vm" / "jobs" / str(JOB_ID)
    trial = _trial(source_out)
    store = LocalNamedObjectStore(tmp_path / "bucket")
    push = LiveRelayPush(store, job_id=JOB_ID, phase=PHASE)
    _publish_step(trial, 1)
    await push.sync(source_out)
    reader = LiveRelayReader(store, job_id=JOB_ID, phase=PHASE)
    steps, sequence = await reader.steps("task__trial", after_sequence=0, after_step=0)
    assert [s["step_id"] for s in steps] == [1]

    # The batch for step 2 reaches the store; leave meta.json at last_step_id 1
    # by writing the batch object directly, as a real push's own order would.
    prefix = live_prefix(JOB_ID, PHASE)
    await store.write(
        f"{prefix}task__trial/batches/00000002.jsonl",
        LiveStepBatch(
            cursor=_cursor(200),
            steps=[
                {
                    "step_id": 2,
                    "timestamp": None,
                    "source": "agent",
                    "message": "step 2",
                }
            ],
            last_step_id=2,
        )
        .model_dump_json()
        .encode(),
    )

    steps, sequence = await reader.steps(
        "task__trial", after_sequence=sequence, after_step=1
    )

    assert [s["step_id"] for s in steps] == [2]
    assert reader.restarted is False
    meta = await reader.meta("task__trial")
    assert meta is not None and meta.last_step_id == 1  # still lagging the batch


async def test_reader_takes_a_capped_page_of_unseen_batches_and_keeps_its_place(
    tmp_path: Path,
) -> None:
    """A VM that mints keys without end must not make the API buffer them all:
    one read lists a bounded page and returns the sequence it reached, and the
    next read continues from there (Codex P1, 418 r3)."""
    source_out = tmp_path / "vm" / "jobs" / str(JOB_ID)
    trial = _trial(source_out)
    total = MAX_BATCHES_PER_READ + 5
    for step in range(1, total + 1):
        _publish_step(trial, step)
    store = _ListingStore(tmp_path / "bucket")
    await LiveRelayPush(store, job_id=JOB_ID, phase=PHASE).sync(source_out)
    reader = LiveRelayReader(store, job_id=JOB_ID, phase=PHASE)
    store.listings.clear()

    first, reached = await reader.steps("task__trial", after_sequence=0, after_step=0)

    assert len(first) == MAX_BATCHES_PER_READ and reached == MAX_BATCHES_PER_READ
    assert all(limit == MAX_BATCHES_PER_READ for _, _, limit in store.listings)

    second, reached = await reader.steps(
        "task__trial", after_sequence=reached, after_step=first[-1]["step_id"]
    )

    assert [s["step_id"] for s in first + second] == list(range(1, total + 1))
    assert reached == total


async def test_reader_stops_at_its_byte_budget_and_resumes_next_time(
    tmp_path: Path, monkeypatch
) -> None:
    """Sixty-four batches of eight megabytes is still half a gigabyte: a read
    also stops at a byte budget and its sequence keeps the place (Codex P1,
    418 r4)."""
    import ge_core.live_relay as relay

    source_out = tmp_path / "vm" / "jobs" / str(JOB_ID)
    trial = _trial(source_out)
    for step in range(1, 6):
        _publish_step(trial, step, message="m" * 400)
    store = _ListingStore(tmp_path / "bucket")
    await LiveRelayPush(store, job_id=JOB_ID, phase=PHASE).sync(source_out)
    one = len(
        await store.read(
            f"{live_prefix(JOB_ID, PHASE)}task__trial/batches/00000001.jsonl"
        )
    )
    assert one > 400
    monkeypatch.setattr(relay, "MAX_READ_BYTES", one * 2 - 1)
    reader = LiveRelayReader(store, job_id=JOB_ID, phase=PHASE)

    seen: list[int] = []
    sequence = 0
    pages = []
    for _ in range(3):
        steps, sequence = await reader.steps(
            "task__trial", after_sequence=sequence, after_step=seen[-1] if seen else 0
        )
        pages.append(len(steps))
        seen.extend(step["step_id"] for step in steps)

    assert pages == [2, 2, 1] and seen == [1, 2, 3, 4, 5]
    assert MAX_READ_BYTES >= MAX_BATCHES_PER_READ * 64 * 1024


async def test_reader_bounds_the_discovery_listing_when_the_index_is_missing(
    tmp_path: Path,
) -> None:
    """Without an index the reader still never lists a prefix without end
    (Codex P1, 418 r4)."""
    source_out = tmp_path / "vm" / "jobs" / str(JOB_ID)
    _publish_step(_trial(source_out), 1)
    store = _ListingStore(tmp_path / "bucket")
    await LiveRelayPush(store, job_id=JOB_ID, phase=PHASE).sync(source_out)
    prefix = live_prefix(JOB_ID, PHASE)
    (tmp_path / "bucket" / prefix / TRIAL_INDEX_NAME).unlink()
    store.listings.clear()

    trials = await LiveRelayReader(store, job_id=JOB_ID, phase=PHASE).trials()

    assert trials == ["task__trial"]
    assert store.listings == [(prefix, "", MAX_DISCOVERY_NAMES)]


async def test_reader_streams_a_trial_from_the_store_without_touching_a_disk(
    tmp_path: Path,
) -> None:
    """445: the VM already put the scrubbed stream in the bucket; a reader lists the
    batches after its cursor and reads them, and nothing is mirrored to files."""
    source_out = tmp_path / "vm" / "jobs" / str(JOB_ID)
    trial = _trial(source_out)
    harbor_log = tmp_path / "vm" / "harbor.log"
    harbor_log.write_text("harbor started\n")
    store = LocalNamedObjectStore(tmp_path / "bucket")
    push = LiveRelayPush(store, job_id=JOB_ID, phase=PHASE)
    _publish_step(trial, 1)
    _publish_step(trial, 2)
    await push.sync(source_out, harbor_log=harbor_log)
    reader = LiveRelayReader(store, job_id=JOB_ID, phase=PHASE)
    assert await reader.trials() == ["task__trial"]
    meta = await reader.meta("task__trial")
    assert meta is not None and meta.last_step_id == 2
    steps, sequence = await reader.steps("task__trial", after_sequence=0, after_step=0)
    assert [step["step_id"] for step in steps] == [1, 2]
    assert await reader.log_tail() == b"harbor started\n"

    _publish_step(trial, 3)
    await push.sync(source_out, harbor_log=harbor_log)
    later, newest = await reader.steps(
        "task__trial", after_sequence=sequence, after_step=2
    )
    assert [step["step_id"] for step in later] == [3] and newest > sequence
    # A reconnect that lost its sequence but kept `Last-Event-ID` sees no repeats.
    replay, _ = await reader.steps("task__trial", after_sequence=0, after_step=2)
    assert [step["step_id"] for step in replay] == [3]
    assert await reader.meta("no__such") is None

    # Nothing was mirrored: every file is the VM's own or an object in the bucket.
    after = sorted(p for p in tmp_path.rglob("*") if p.is_file())
    assert all({"vm", "bucket"} & set(p.relative_to(tmp_path).parts[:1]) for p in after)


async def test_reader_says_when_an_unreadable_batch_is_holding_the_stream(
    tmp_path: Path,
) -> None:
    """Review finding 4 (445): a read that stops at an unreadable batch looked exactly
    like a quiet VM; the reader now names it, and clears it once the batch reads."""
    source_out = tmp_path / "vm" / "jobs" / str(JOB_ID)
    trial = _trial(source_out)
    _publish_step(trial, 1)
    _publish_step(trial, 2)
    store = LocalNamedObjectStore(tmp_path / "bucket")
    await LiveRelayPush(store, job_id=JOB_ID, phase=PHASE).sync(source_out)
    second = f"{live_prefix(JOB_ID, PHASE)}task__trial/batches/00000002.jsonl"
    good = await store.read(second)
    await store.write(second, b"not json\n")
    reader = LiveRelayReader(store, job_id=JOB_ID, phase=PHASE)

    steps, reached = await reader.steps("task__trial", after_sequence=0, after_step=0)

    assert [s["step_id"] for s in steps] == [1] and reached == 1
    assert reader.stalled_at == "00000002.jsonl"

    await store.write(second, good)
    steps, reached = await reader.steps("task__trial", after_sequence=1, after_step=1)
    assert [s["step_id"] for s in steps] == [2] and reader.stalled_at is None


async def test_every_name_the_writer_produces_maps_to_one_subject(
    tmp_path: Path,
) -> None:
    """The names a push really writes (two trials, a retried VM's boundary and
    pointer) are the ones `relay_notice` accepts; the job-level index and log name
    the job's pages instead, each its own subject (START-SH-LIVELOG)."""
    first_out = tmp_path / "vm1" / "jobs" / str(JOB_ID)
    for name in ("task__trial", "other__trial"):
        trial = _trial(first_out, name)
        _publish_step(trial, 1)
        _publish_step(trial, 2)
    store = LocalNamedObjectStore(tmp_path / "bucket")
    (first_out / "harbor.log").write_text("log line\n")
    await LiveRelayPush(store, job_id=JOB_ID, phase=PHASE).sync(
        first_out, harbor_log=first_out / "harbor.log"
    )
    retry_out = tmp_path / "vm2" / "jobs" / str(JOB_ID)
    _publish_step(_trial(retry_out), 1)  # a retried VM writes a boundary and a pointer
    await LiveRelayPush(store, job_id=JOB_ID, phase=PHASE).sync(retry_out)

    names = [n async for n in store.names(f"jobs/{JOB_ID}/")]
    relayed = {n: relay_notice(n) for n in names}
    for name, notice in relayed.items():
        if "/task__trial/" in name or "/other__trial/" in name:
            trial = "task__trial" if "/task__trial/" in name else "other__trial"
            assert notice == (JOB_ID, trial), name
            assert job_notice(name) is None, name
        else:  # trials.json and harbor.log.tail are job-level, not a trial's
            assert notice is None, name
    assert {n: job_notice(n) for n in names if relayed[n] is None} == {
        f"{live_prefix(JOB_ID, PHASE)}{TRIAL_INDEX_NAME}": f"job:{JOB_ID}",
        f"{live_prefix(JOB_ID, PHASE)}{LOG_TAIL_NAME}": f"job_log:{JOB_ID}",
    }
    kinds = {n.rsplit("/", 1)[-1] for n in names if relayed[n] is not None}
    assert {"meta.json", "restart.json", "00000001.jsonl"} <= kinds
    assert any(n.endswith(".restart.jsonl") for n in names), (
        "the retry wrote a boundary"
    )
    assert relay_subject(JOB_ID, "task__trial") == f"live_relay:{JOB_ID}:task__trial"

    prefix = live_prefix(JOB_ID, PHASE)
    for foreign in (
        f"jobs/{JOB_ID}/grader/live/task__trial/meta.json",  # not the agent phase
        f"{prefix}task__trial/000001.jsonl",  # no batches/ segment
        f"{prefix}task__trial/batches/1.jsonl",  # not eight digits
        f"{prefix}bad name!/meta.json",
        f"jobs/{str(JOB_ID).upper()}/agent/live/task__trial/meta.json",
        "jobs/not-a-uuid/agent/live/task__trial/meta.json",
        f"sha256/{'a' * 64}",
        f"jobs/{JOB_ID}/agent/manifest.json",
        f"jobs/{JOB_ID}/grader/live/{LOG_TAIL_NAME}",
        f"{prefix}task__trial/{LOG_TAIL_NAME}",
        f"jobs/not-a-uuid/agent/live/{TRIAL_INDEX_NAME}",
    ):
        assert relay_notice(foreign) is None, foreign
        assert job_notice(foreign) is None, foreign


class _CreateOnlyStore(LocalNamedObjectStore):
    """A store matching `roles/storage.objectCreator`: refuses any overwrite."""

    async def write(self, name: str, data: bytes) -> None:
        """Create *name*, failing if an object already exists there."""
        if await self.exists(name):
            raise PermissionError(f"objectCreator cannot overwrite {name}")
        await super().write(name, data)


async def test_create_only_plugin_prefix_streams_without_overwrites(
    tmp_path: Path,
) -> None:
    """Plugin runs push append-only batches under `plugin_live_prefix` with no
    overwrites, and `LiveRelayReader` discovers roles and reads steps back."""
    from ge_core.live_relay import plugin_live_prefix

    analysis_id = uuid4()
    prefix = plugin_live_prefix(analysis_id)
    assert prefix == f"plugin-runs/{analysis_id}/live/"

    store = _CreateOnlyStore(tmp_path / "bucket")
    source_out = tmp_path / "vm" / "live"
    triage = _trial(source_out, "triage")
    _publish_step(triage, 1, message="step 1")
    push = LiveRelayPush(store, prefix=prefix, create_only=True)
    assert await push.sync(source_out) == 3  # batch 1 + initial meta.json + marker

    _publish_step(triage, 2, message="step 2")
    executor = _trial(source_out, "executor")
    _publish_step(executor, 1, message="exec 1")
    # Second sync writes new batches + executor meta + marker without overwrites.
    assert await push.sync(source_out) == 4

    reader = LiveRelayReader(store, prefix=prefix)
    assert await reader.trials() == ["executor", "triage"]
    triage_steps, seq = await reader.steps("triage", after_sequence=0, after_step=0)
    assert [s["step_id"] for s in triage_steps] == [1, 2] and seq == 2
    exec_steps, exec_seq = await reader.steps(
        "executor", after_sequence=0, after_step=0
    )
    assert [s["step_id"] for s in exec_steps] == [1] and exec_seq == 1
    assert await reader.meta("triage") is not None


async def test_create_only_channel_discovery_is_not_hidden_by_many_batches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Create-only discovery lists per-channel markers instead of batch objects, so a
    chatty channel past `MAX_DISCOVERY_NAMES` never hides other channels."""
    from ge_core import live_relay
    from ge_core.live_relay import plugin_live_prefix

    monkeypatch.setattr(live_relay, "MAX_DISCOVERY_NAMES", 4)
    prefix = plugin_live_prefix(uuid4())
    store = _CreateOnlyStore(tmp_path / "bucket")
    source_out = tmp_path / "vm" / "live"
    noisy = _trial(source_out, "a-stderr")
    quiet = _trial(source_out, "z-stdout")
    push = LiveRelayPush(store, prefix=prefix, create_only=True)
    for step in range(1, 7):
        _publish_step(noisy, step, message=f"err {step}")
        await push.sync(source_out)
    _publish_step(quiet, 1, message="stdout 1")
    await push.sync(source_out)

    reader = LiveRelayReader(store, prefix=prefix)
    assert await reader.trials() == ["a-stderr", "z-stdout"]


@pytest.mark.parametrize("owner", ["a/b", "..", ".", "auth0|42", "a%2Fb", "user_01J9"])
def test_a_workflow_owner_is_one_reversible_path_part(owner: str) -> None:
    """A sign-in provider picks the id, so it may hold a slash or be `..`."""
    workflow = uuid4()
    head, part, *rest = workflow_prefix(owner, workflow).split("/")

    assert (head, rest) == ("users", ["workflows", str(workflow), ""])
    assert part not in (".", "..") and unquote(part) == owner


@pytest.mark.parametrize("owner", ["user_01J9ZK3", "dev-contributor"])
def test_an_ordinary_workflow_owner_is_written_as_it_is(owner: str) -> None:
    """The ids this app has today keep the folder rex-agent-teams would give them."""
    assert workflow_prefix(owner, uuid4()).startswith(f"users/{owner}/workflows/")
