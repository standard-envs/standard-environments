"""The live relay: a VM pushes its `.ge-live/` files to a lane's object prefix, the
worker pulls them into the same file contract the API already reads (414)."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from pathlib import Path
from uuid import uuid4

from ge_core.gcp_batch.objects import LocalNamedObjectStore
from ge_core.live_relay import (
    LOG_TAIL_BYTES,
    LOG_TAIL_NAME,
    MAX_BATCHES_PER_PULL,
    MAX_DISCOVERY_NAMES,
    MAX_PULL_BYTES,
    MAX_TRIALS_PER_PULL,
    TRIAL_INDEX_NAME,
    LiveRelayPull,
    LiveRelayPush,
    LiveRelayReader,
    live_prefix,
    stash_live_state,
)
from ge_core.live_trajectory import (
    LiveStepBatch,
    LiveStreamMeta,
    LiveStreamState,
    LiveTailCursor,
    append_step_batch,
    make_stream_ref,
    read_latest_step_batch,
    read_meta,
    read_relay_cursor,
    read_steps,
    write_meta,
    write_relay_cursor,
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


async def test_push_then_pull_reproduces_the_live_directory(tmp_path: Path) -> None:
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

    worker_out = tmp_path / "worker" / "grader" / "jobs" / str(JOB_ID)
    worker_out.mkdir(parents=True)
    pull = LiveRelayPull(store, job_id=JOB_ID, phase=PHASE)
    report = await pull.pull(worker_out)
    assert report.trials == ["task__trial"]
    assert report.batches_applied == 2
    mirrored = worker_out / "task__trial"
    assert read_steps(mirrored) == read_steps(trial)
    assert read_meta(mirrored) == read_meta(trial)
    assert read_latest_step_batch(mirrored) == read_latest_step_batch(trial)

    # Pull is idempotent, with or without its cursor file.
    assert (await pull.pull(worker_out)).batches_applied == 0
    (mirrored / ".ge-live" / "relay-cursor.json").unlink()
    assert (
        await LiveRelayPull(store, job_id=JOB_ID, phase=PHASE).pull(worker_out)
    ).batches_applied == 0
    assert len(read_steps(mirrored)) == 2

    # A third step on the VM lands as one more object and one more step.
    _publish_step(trial, 3)
    assert await push.sync(source_out) == 2  # the batch and the changed meta
    assert (await pull.pull(worker_out)).batches_applied == 1
    assert [s["step_id"] for s in read_steps(mirrored)] == [1, 2, 3]
    assert read_meta(mirrored).last_step_id == 3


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
    report = await LiveRelayPull(store, job_id=JOB_ID, phase=PHASE).pull(source_out)
    assert report.log_tail is not None and report.log_tail.endswith(b"END\nmore\n")


async def test_pull_never_regresses_a_sealed_stream(tmp_path: Path) -> None:
    source_out = tmp_path / "vm" / "jobs" / str(JOB_ID)
    trial = _trial(source_out)
    _publish_step(trial, 1)
    store = LocalNamedObjectStore(tmp_path / "bucket")
    await LiveRelayPush(store, job_id=JOB_ID, phase=PHASE).sync(source_out)

    worker_out = tmp_path / "worker"
    mirrored = _trial(worker_out)
    _publish_step(mirrored, 1, state=LiveStreamState.COMPLETE)

    await LiveRelayPull(store, job_id=JOB_ID, phase=PHASE).pull(worker_out)
    assert read_meta(mirrored).state is LiveStreamState.COMPLETE


async def test_push_skips_trials_without_live_files_and_foreign_names(
    tmp_path: Path,
) -> None:
    source_out = tmp_path / "vm" / "jobs" / str(JOB_ID)
    _trial(source_out, "no-live-yet")
    (source_out / "not a trial name!").mkdir(parents=True)
    store = _CountingStore(tmp_path / "bucket")
    assert await LiveRelayPush(store, job_id=JOB_ID, phase=PHASE).sync(source_out) == 0
    assert store.writes == []


async def test_pull_ignores_objects_that_are_not_valid_batches(tmp_path: Path) -> None:
    store = LocalNamedObjectStore(tmp_path / "bucket")
    prefix = live_prefix(JOB_ID, PHASE)
    await store.write(f"{prefix}task__trial/batches/00000001.jsonl", b"not json\n")
    await store.write(
        f"{prefix}task__trial/meta.json", json.dumps({"bogus": 1}).encode()
    )
    worker_out = tmp_path / "worker"
    worker_out.mkdir()
    report = await LiveRelayPull(store, job_id=JOB_ID, phase=PHASE).pull(worker_out)
    assert report.batches_applied == 0
    assert read_meta(worker_out / "task__trial") is None


async def test_pull_stops_at_an_unreadable_batch_and_retries_it_next_time(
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

    worker_out = tmp_path / "worker"
    worker_out.mkdir()
    pull = LiveRelayPull(store, job_id=JOB_ID, phase=PHASE)
    with caplog.at_level("WARNING", logger="ge_core.live_relay"):
        report = await pull.pull(worker_out)
    assert report.batches_applied == 0
    assert read_steps(worker_out / "task__trial") == []
    assert any("00000001.jsonl unreadable" in r.message for r in caplog.records)

    # The object is readable on the next poll: both batches land, in order.
    await store.write(first, good)
    assert (await pull.pull(worker_out)).batches_applied == 2
    assert [s["step_id"] for s in read_steps(worker_out / "task__trial")] == [1, 2]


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
    worker_out = tmp_path / "worker"
    worker_out.mkdir()
    pull = LiveRelayPull(store, job_id=JOB_ID, phase=PHASE)
    assert (await pull.pull(worker_out)).batches_applied == 2

    # The file is rewritten shorter, holding only a newer record.
    _publish_step(trial, 3)
    steps_file = trial / ".ge-live" / "steps.jsonl"
    steps_file.write_bytes(steps_file.read_bytes().splitlines(keepends=True)[-1])
    await push.sync(source_out)
    prefix = live_prefix(JOB_ID, PHASE)
    names = [n async for n in store.names(f"{prefix}task__trial/batches/")]
    assert names[-1] == f"{prefix}task__trial/batches/00000003.jsonl"
    assert (await pull.pull(worker_out)).batches_applied == 1
    assert [s["step_id"] for s in read_steps(worker_out / "task__trial")] == [1, 2, 3]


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
    assert names[-1] == f"{prefix}task__trial/batches/00000003.jsonl"
    assert await store.read(f"{prefix}task__trial/batches/00000001.jsonl") == first
    assert await store.read(f"{prefix}task__trial/batches/00000002.jsonl") == second


async def test_pull_defers_meta_until_every_earlier_batch_applied(
    tmp_path: Path,
) -> None:
    """Meta advertising last_step_id=2 must not land while step 1 is unreadable."""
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

    worker_out = tmp_path / "worker"
    worker_out.mkdir()
    pull = LiveRelayPull(store, job_id=JOB_ID, phase=PHASE)
    await pull.pull(worker_out)
    assert read_meta(worker_out / "task__trial") is None

    await store.write(first, good)
    await pull.pull(worker_out)
    mirrored = read_meta(worker_out / "task__trial")
    assert mirrored is not None and mirrored.last_step_id == 2


async def test_pull_writes_the_log_tail_beside_the_trials(tmp_path: Path) -> None:
    """The worker serves the relayed `harbor.log` tail from the job's output
    dir while the VM runs (layer 3), so the pull must land it there."""
    source_out = tmp_path / "vm" / "jobs" / str(JOB_ID)
    trial = _trial(source_out)
    _publish_step(trial, 1)
    harbor_log = tmp_path / "vm" / "harbor.log"
    harbor_log.write_text("harbor started\ntrial task__trial running\n")
    store = LocalNamedObjectStore(tmp_path / "bucket")
    await LiveRelayPush(store, job_id=JOB_ID, phase=PHASE).sync(
        source_out, harbor_log=harbor_log
    )

    worker_out = tmp_path / "worker"
    worker_out.mkdir()
    report = await LiveRelayPull(store, job_id=JOB_ID, phase=PHASE).pull(worker_out)

    assert report.log_tail == harbor_log.read_bytes()
    assert (worker_out / LOG_TAIL_NAME).read_bytes() == harbor_log.read_bytes()


def test_stash_moves_live_state_aside_and_restores_it_over_the_archived_copy(
    tmp_path: Path,
) -> None:
    """`_materialise` extracts the phase archive into a tree the pull already
    wrote `.ge-live/` into: the pulled state steps aside, the archive lands,
    and the pulled state (which has the relay cursor) replaces the archive's."""
    tree = tmp_path / "grader"
    out = tree / "jobs" / str(JOB_ID)
    trial = _trial(out)
    _publish_step(trial, 1)
    (out / LOG_TAIL_NAME).write_bytes(b"tail")

    stash = stash_live_state(tree, into=tmp_path / "stash")

    assert not any(p.is_file() for p in tree.rglob("*"))
    assert sorted(stash.relative) == [
        f"jobs/{JOB_ID}/{LOG_TAIL_NAME}",
        f"jobs/{JOB_ID}/task__trial/.ge-live",
    ]
    # The archive carries the VM's own (older, cursorless) copy plus results.
    (out / "result.json").parent.mkdir(parents=True, exist_ok=True)
    (out / "result.json").write_text("{}")
    archived = out / "task__trial" / ".ge-live"
    archived.mkdir(parents=True)
    (archived / "meta.json").write_text("stale")

    stash.restore()

    assert (out / "result.json").read_text() == "{}"
    assert (out / LOG_TAIL_NAME).read_bytes() == b"tail"
    assert read_meta(trial) is not None  # the pulled copy, not "stale"
    assert not (tmp_path / "stash").exists() or not any((tmp_path / "stash").rglob("*"))


async def test_stash_leaves_nothing_a_real_pull_wrote(tmp_path: Path) -> None:
    """`_materialise` refuses a tree with files left in it, so every file
    `LiveRelayPull.pull` writes must step aside (six runs failed on 2026-09-18)."""
    source_out = tmp_path / "vm" / "jobs" / str(JOB_ID)
    _publish_step(_trial(source_out), 1)
    harbor_log = tmp_path / "vm" / "harbor.log"
    harbor_log.write_text("harbor started\n")
    store = LocalNamedObjectStore(tmp_path / "bucket")
    await LiveRelayPush(store, job_id=JOB_ID, phase=PHASE).sync(
        source_out, harbor_log=harbor_log
    )
    tree = tmp_path / "grader"
    out = tree / "jobs" / str(JOB_ID)
    out.mkdir(parents=True)
    await LiveRelayPull(store, job_id=JOB_ID, phase=PHASE).pull(out)
    (out / f".{LOG_TAIL_NAME}.partial").write_bytes(b"cut")  # a killed write

    stash = stash_live_state(tree, into=tmp_path / "stash")

    assert [p for p in tree.rglob("*") if p.is_file()] == []
    stash.restore()
    assert (out / LOG_TAIL_NAME).read_bytes() == b"harbor started\n"


async def test_push_scrubs_the_log_tail_and_drops_partial_lines(tmp_path: Path) -> None:
    """The relay prefix must hold no credential material (414 acceptance): the
    tail is scrubbed with the VM's scrubber, and a line cut by the tail window
    or still being written (a half-written key) is not pushed at all."""
    from ge_core.live_relay import LOG_TAIL_BYTES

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
    """Records every listing and bounded read the pull asks for."""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.listings: list[tuple[str, str]] = []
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


async def test_pull_refuses_an_oversized_log_tail_without_downloading_it(
    tmp_path: Path,
) -> None:
    """A VM that puts a huge object at the tail's key must not make the shared
    worker read it whole on every poll (Codex P1, 418 r2)."""
    store = _ListingStore(tmp_path / "bucket")
    prefix = live_prefix(JOB_ID, PHASE)
    await store.write(f"{prefix}{LOG_TAIL_NAME}", b"x" * (LOG_TAIL_BYTES * 4))
    worker_out = tmp_path / "worker"
    worker_out.mkdir()

    report = await LiveRelayPull(store, job_id=JOB_ID, phase=PHASE).pull(worker_out)

    assert report.log_tail is None
    assert not (worker_out / LOG_TAIL_NAME).exists()
    assert f"{prefix}{LOG_TAIL_NAME}" not in store.reads
    assert (f"{prefix}{LOG_TAIL_NAME}", LOG_TAIL_BYTES + 1) in store.bounded_reads
    assert all(size <= LOG_TAIL_BYTES + 1 for _, size in store.bounded_reads)


async def test_pull_lists_only_the_objects_after_its_cursor(tmp_path: Path) -> None:
    """Work per poll must follow what is new, not the whole history: the push
    keeps a trial index and the pull lists each trial's batches past its
    cursor (Codex security, 418 r2)."""
    source_out = tmp_path / "vm" / "jobs" / str(JOB_ID)
    trial = _trial(source_out)
    _publish_step(trial, 1)
    _publish_step(trial, 2)
    store = _ListingStore(tmp_path / "bucket")
    push = LiveRelayPush(store, job_id=JOB_ID, phase=PHASE)
    await push.sync(source_out)
    worker_out = tmp_path / "worker"
    worker_out.mkdir()
    pull = LiveRelayPull(store, job_id=JOB_ID, phase=PHASE)
    assert (await pull.pull(worker_out)).batches_applied == 2
    _publish_step(trial, 3)
    await push.sync(source_out)
    store.listings.clear()

    assert (await pull.pull(worker_out)).batches_applied == 1

    prefix = live_prefix(JOB_ID, PHASE)
    assert store.listings == [
        (
            f"{prefix}task__trial/batches/",
            f"{prefix}task__trial/batches/00000002.jsonl",
            MAX_BATCHES_PER_PULL,
        )
    ]
    assert [s["step_id"] for s in read_steps(worker_out / "task__trial")] == [1, 2, 3]


async def test_pull_starts_the_stream_over_when_a_retried_vm_pushes_from_step_one(
    tmp_path: Path,
) -> None:
    """A Spot retry reruns the phase from scratch: its steps restart at 1 while
    the push continues the object sequence; the mirror must restart with it,
    never splice two executions (Codex, 418 r2)."""
    first_out = tmp_path / "vm1" / "jobs" / str(JOB_ID)
    trial = _trial(first_out)
    _publish_step(trial, 1)
    _publish_step(trial, 2)
    _publish_step(trial, 3)
    store = LocalNamedObjectStore(tmp_path / "bucket")
    await LiveRelayPush(store, job_id=JOB_ID, phase=PHASE).sync(first_out)
    worker_out = tmp_path / "worker"
    worker_out.mkdir()
    pull = LiveRelayPull(store, job_id=JOB_ID, phase=PHASE)
    await pull.pull(worker_out)
    assert [s["step_id"] for s in read_steps(worker_out / "task__trial")] == [1, 2, 3]

    retry_out = tmp_path / "vm2" / "jobs" / str(JOB_ID)
    retried = _trial(retry_out)
    _publish_step(retried, 1, message="retry step 1")  # a different execution
    retry_push = LiveRelayPush(store, job_id=JOB_ID, phase=PHASE)
    await retry_push.sync(retry_out)
    await pull.pull(worker_out)
    assert [s["step_id"] for s in read_steps(worker_out / "task__trial")] == [1]

    _publish_step(retried, 2, message="retry step 2")
    await retry_push.sync(retry_out)
    await pull.pull(worker_out)
    assert [s["step_id"] for s in read_steps(worker_out / "task__trial")] == [1, 2]
    meta = read_meta(worker_out / "task__trial")
    assert meta is not None and meta.last_step_id == 2


def test_restore_keeps_the_archives_newer_live_state(tmp_path: Path) -> None:
    """The VM finishes its stream before archiving, so the archive can hold
    final batches the worker never pulled; a failed last pull must not let the
    older stash erase them (Codex, 418 r2)."""
    tree = tmp_path / "agent"
    out = tree / "jobs" / str(JOB_ID)
    trial = _trial(out)
    _publish_step(trial, 1)
    _publish_step(trial, 2)
    write_relay_cursor(trial, 2)
    stash = stash_live_state(tree, into=tmp_path / "stash")
    # The archive lands: the VM's own, fuller copy of the same trial.
    _publish_step(trial, 1)
    _publish_step(trial, 2)
    _publish_step(trial, 3, state=LiveStreamState.COMPLETE)

    stash.restore()

    assert [s["step_id"] for s in read_steps(trial)] == [1, 2, 3]
    meta = read_meta(trial)
    assert meta is not None and meta.state is LiveStreamState.COMPLETE
    assert read_relay_cursor(trial) == 2  # the stash's cursor survives


async def test_pull_takes_a_capped_page_of_unseen_batches_and_keeps_its_place(
    tmp_path: Path,
) -> None:
    """A VM that mints keys without end must not make the worker buffer them
    all: one pull lists and applies a bounded page, persists the cursor, and
    the next pull continues from there (Codex P1, 418 r3)."""
    source_out = tmp_path / "vm" / "jobs" / str(JOB_ID)
    trial = _trial(source_out)
    total = MAX_BATCHES_PER_PULL + 5
    for step in range(1, total + 1):
        _publish_step(trial, step)
    store = _ListingStore(tmp_path / "bucket")
    await LiveRelayPush(store, job_id=JOB_ID, phase=PHASE).sync(source_out)
    worker_out = tmp_path / "worker"
    worker_out.mkdir()
    pull = LiveRelayPull(store, job_id=JOB_ID, phase=PHASE)
    store.listings.clear()

    first = await pull.pull(worker_out)

    assert first.batches_applied == MAX_BATCHES_PER_PULL
    assert all(limit == MAX_BATCHES_PER_PULL for _, _, limit in store.listings)
    mirrored = worker_out / "task__trial"
    assert read_relay_cursor(mirrored) == MAX_BATCHES_PER_PULL
    assert read_meta(mirrored) is None  # meta waits until the page is drained

    second = await pull.pull(worker_out)

    assert second.batches_applied == 5
    assert [s["step_id"] for s in read_steps(mirrored)] == list(range(1, total + 1))
    meta = read_meta(mirrored)
    assert meta is not None and meta.last_step_id == total


async def test_pull_shares_one_batch_budget_across_trials_and_rotates(
    tmp_path: Path,
) -> None:
    """The batch budget is per pull, not per trial, and the next pull picks up
    where the last one stopped, so no trial starves (Codex P1, 418 r4)."""
    source_out = tmp_path / "vm" / "jobs" / str(JOB_ID)
    each = 40
    for name in ("task__a", "task__b", "task__c"):
        trial = _trial(source_out, name)
        for step in range(1, each + 1):
            _publish_step(trial, step)
    store = _ListingStore(tmp_path / "bucket")
    await LiveRelayPush(store, job_id=JOB_ID, phase=PHASE).sync(source_out)
    worker_out = tmp_path / "worker"
    worker_out.mkdir()
    pull = LiveRelayPull(store, job_id=JOB_ID, phase=PHASE)
    store.listings.clear()

    first = await pull.pull(worker_out)

    assert first.batches_applied == MAX_BATCHES_PER_PULL
    assert first.trials == ["task__a", "task__b"]
    limits = [limit for prefix, _, limit in store.listings if "/batches/" in prefix]
    assert limits == [MAX_BATCHES_PER_PULL, MAX_BATCHES_PER_PULL - each]
    assert read_relay_cursor(worker_out / "task__b") == MAX_BATCHES_PER_PULL - each
    assert read_meta(worker_out / "task__a") is not None
    assert read_meta(worker_out / "task__b") is None

    second = await pull.pull(worker_out)

    assert second.trials == ["task__c", "task__a", "task__b"]  # b, cut off, waits a lap
    assert second.batches_applied == 3 * each - MAX_BATCHES_PER_PULL
    for name in ("task__a", "task__b", "task__c"):
        assert [s["step_id"] for s in read_steps(worker_out / name)] == list(
            range(1, each + 1)
        )
        meta = read_meta(worker_out / name)
        assert meta is not None and meta.last_step_id == each

    assert (await pull.pull(worker_out)).batches_applied == 0


async def test_pull_visits_a_bounded_number_of_trials_and_serves_the_rest_later(
    tmp_path: Path,
) -> None:
    """An index naming thousands of trials costs one pull a fixed number of
    listings; the trials it did not reach come up on later pulls (Codex P1,
    418 r4)."""
    source_out = tmp_path / "vm" / "jobs" / str(JOB_ID)
    _publish_step(_trial(source_out, "task__zz"), 1)
    store = _ListingStore(tmp_path / "bucket")
    await LiveRelayPush(store, job_id=JOB_ID, phase=PHASE).sync(source_out)
    prefix = live_prefix(JOB_ID, PHASE)
    named = [f"task__{i:04d}" for i in range(6 * MAX_TRIALS_PER_PULL)] + ["task__zz"]
    await store.write(f"{prefix}{TRIAL_INDEX_NAME}", json.dumps(named).encode())
    worker_out = tmp_path / "worker"
    worker_out.mkdir()
    pull = LiveRelayPull(store, job_id=JOB_ID, phase=PHASE)
    store.listings.clear()

    first = await pull.pull(worker_out)

    assert first.batches_applied == 0
    assert len(first.trials) == MAX_TRIALS_PER_PULL
    batch_listings = [p for p, _, _ in store.listings if "/batches/" in p]
    assert len(batch_listings) == MAX_TRIALS_PER_PULL
    assert not any(f"{prefix}task__zz/" in name for name, _ in store.bounded_reads)
    assert not (worker_out / "task__0000").exists()  # nothing pushed, nothing made

    applied = 0
    for _ in range(6):
        applied += (await pull.pull(worker_out)).batches_applied
    assert applied == 1
    assert [s["step_id"] for s in read_steps(worker_out / "task__zz")] == [1]


async def test_pull_stops_at_its_byte_budget_and_resumes_next_time(
    tmp_path: Path, monkeypatch
) -> None:
    """Sixty-four batches of eight megabytes is still half a gigabyte: a pull
    also stops at a byte budget and the cursor keeps its place (Codex P1,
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
    monkeypatch.setattr(relay, "MAX_PULL_BYTES", one * 2 - 1)
    worker_out = tmp_path / "worker"
    worker_out.mkdir()
    pull = LiveRelayPull(store, job_id=JOB_ID, phase=PHASE)

    first = await pull.pull(worker_out)

    assert first.batches_applied == 2
    mirrored = worker_out / "task__trial"
    assert read_relay_cursor(mirrored) == 2
    assert read_meta(mirrored) is None

    assert (await pull.pull(worker_out)).batches_applied == 2
    assert (await pull.pull(worker_out)).batches_applied == 1
    assert [s["step_id"] for s in read_steps(mirrored)] == [1, 2, 3, 4, 5]
    meta = read_meta(mirrored)
    assert meta is not None and meta.last_step_id == 5
    assert MAX_PULL_BYTES >= MAX_BATCHES_PER_PULL * 64 * 1024


async def test_pull_bounds_the_discovery_listing_when_the_index_is_missing(
    tmp_path: Path,
) -> None:
    """Without an index the pull still never lists a prefix without end
    (Codex P1, 418 r4)."""
    source_out = tmp_path / "vm" / "jobs" / str(JOB_ID)
    _publish_step(_trial(source_out), 1)
    store = _ListingStore(tmp_path / "bucket")
    await LiveRelayPush(store, job_id=JOB_ID, phase=PHASE).sync(source_out)
    prefix = live_prefix(JOB_ID, PHASE)
    (tmp_path / "bucket" / prefix / TRIAL_INDEX_NAME).unlink()
    worker_out = tmp_path / "worker"
    worker_out.mkdir()
    store.listings.clear()

    report = await LiveRelayPull(store, job_id=JOB_ID, phase=PHASE).pull(worker_out)

    assert report.batches_applied == 1
    assert (prefix, "", MAX_DISCOVERY_NAMES) in store.listings
    assert all(limit is not None for _, _, limit in store.listings)


async def test_a_trial_that_never_drains_does_not_starve_the_others(
    tmp_path: Path,
) -> None:
    """A VM minting more batches than one budget every poll must not keep the
    other trials off the screen: the rotation moves past a cut-off trial and
    serves it again next lap (self-review, 418 r4)."""
    source_out = tmp_path / "vm" / "jobs" / str(JOB_ID)
    busy = _trial(source_out, "task__a")
    for step in range(1, MAX_BATCHES_PER_PULL + 37):
        _publish_step(busy, step)
    _publish_step(_trial(source_out, "task__b"), 1)
    store = _ListingStore(tmp_path / "bucket")
    await LiveRelayPush(store, job_id=JOB_ID, phase=PHASE).sync(source_out)
    worker_out = tmp_path / "worker"
    worker_out.mkdir()
    pull = LiveRelayPull(store, job_id=JOB_ID, phase=PHASE)

    first = await pull.pull(worker_out)
    second = await pull.pull(worker_out)

    assert first.trials == ["task__a"]
    assert second.trials == ["task__b", "task__a"]
    assert second.batches_applied == 37
    assert [s["step_id"] for s in read_steps(worker_out / "task__b")] == [1]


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
