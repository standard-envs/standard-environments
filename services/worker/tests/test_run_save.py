"""An ended run writes streamed ATIF per session and `run.json` last (STA-1144)."""

from __future__ import annotations

import contextlib
import hashlib
import json
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest
from harbor.models.trajectories.trajectory import Trajectory
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import OperationalError

from ge_api.db.tables import TraceFolder, TraceRun, TraceSession
from ge_api.db.tables.gateway_routes import GatewayCallWork
from ge_core.config import Settings, StorageSettings
from ge_core.gcp_batch.objects import LocalNamedObjectStore
from ge_core.live_relay import workflow_batch_name, workflow_run_prefix
from ge_core.live_trajectory import LiveStepBatch, LiveTailCursor
from ge_worker.call_record_deletion import settle_storage_work
from ge_worker.run_save import RunBusy, RunChanged

OWNER = "owner"
WORKFLOW = UUID(int=1)
RUN = UUID(int=2)
FOLDER = "2026-12-22-010000-lead0000"
PREFIX = workflow_run_prefix(OWNER, WORKFLOW, "mac", FOLDER)
T0 = datetime(2026, 12, 22, 1, tzinfo=UTC)
CURSOR = LiveTailCursor(
    source="", device=0, inode=0, offset=0, checkpoint_sha256="", event_count=0
)


def _step(
    number: int,
    *calls: str,
    source: str = "agent",
    prompt_tokens: int | None = None,
    completion_tokens: int | None = None,
    cached_tokens: int | None = None,
    cost_usd: float | None = None,
) -> dict[str, Any]:
    """One ATIF step in the shape every workflow projector emits."""
    step: dict[str, Any] = {
        "step_id": number,
        "timestamp": (T0 + timedelta(seconds=number)).isoformat(),
        "source": source,
        "message": f"step {number}",
    }
    if source == "agent":
        step["llm_call_count"] = 1
        step["model_name"] = "claude-opus-5-6"
    if calls:
        step["tool_calls"] = [
            {"tool_call_id": call, "function_name": "Bash", "arguments": {}}
            for call in calls
        ]
        step["observation"] = {
            "results": [{"source_call_id": call, "content": "ok"} for call in calls]
        }
    if prompt_tokens is not None or completion_tokens is not None:
        metrics: dict[str, Any] = {}
        if prompt_tokens is not None:
            metrics["prompt_tokens"] = prompt_tokens
        if completion_tokens is not None:
            metrics["completion_tokens"] = completion_tokens
        if cached_tokens is not None:
            metrics["cached_tokens"] = cached_tokens
        if cost_usd is not None:
            metrics["cost_usd"] = cost_usd
        step["metrics"] = metrics
    return step


class LockEngine:
    """Stand-in for the engine's own connection that holds the run's save lock."""

    def __init__(self, log: list[str]) -> None:
        """A free lock on a healthy connection."""
        self.log = log
        self.free = True
        self.lost: Exception | None = None
        self.isolation: str | None = None
        self.keys: list[str] = []

    def execution_options(self, *, isolation_level: str) -> LockEngine:
        """Note the isolation the lock's connection runs under."""
        self.isolation = isolation_level
        return self

    @contextlib.asynccontextmanager
    async def connect(self) -> AsyncIterator[LockEngine]:
        """Lend the connection and note when it goes back."""
        try:
            yield self
        finally:
            self.log.append("closed")

    async def scalar(self, statement: Any, params: dict[str, str]) -> bool:
        """Answer the try-lock."""
        assert "pg_try_advisory_lock(hashtextextended(:k, 0))" in str(statement)
        self.keys.append(params["k"])
        self.log.append("lock" if self.free else "busy")
        return self.free

    async def execute(
        self, statement: Any, params: dict[str, str] | None = None
    ) -> None:
        """Answer or release the lock, or fail as a dropped connection does."""
        if self.lost is not None:
            raise self.lost
        if params is None:
            assert str(statement) == "SELECT 1"
            return
        assert "pg_advisory_unlock(hashtextextended(:k, 0))" in str(statement)
        self.keys.append(params["k"])
        self.log.append("unlock")


class Database:
    """In-memory stand-in for `trace_folders`, `trace_runs`, `trace_sessions`."""

    def __init__(self) -> None:
        """One ended run in lane `mac`, with no sessions yet."""
        self.folder: Any = SimpleNamespace(
            folder_id=WORKFLOW, owner_id=OWNER, name="Release checks"
        )
        self.run: TraceRun | None = TraceRun(
            run_id=RUN,
            workflow_id=WORKFLOW,
            lane="mac",
            name="nightly",
            folder=FOLDER,
            started_at=T0,
            last_event_at=T0,
            ended_at=T0 + timedelta(hours=1),
        )
        self.sessions: list[TraceSession] = []
        self.work: list[GatewayCallWork] = []
        self.locks: list[tuple[str, str]] = []
        self.reads = 0
        self.log: list[str] = []
        self.bind = LockEngine(self.log)
        #: Callback fired before the Nth read of `trace_runs`, keyed by 1-based count.
        self.on_read: dict[int, Callable[[], Any]] = {}

    def add(self, row: Any) -> None:
        """Record a re-queued `GatewayCallWork` ask."""
        if isinstance(row, GatewayCallWork):
            self.work.append(row)

    def _note_lock(self, sql: str) -> None:
        """Record `(table, lock strength)` in acquisition order."""
        read, found, lock = " ".join(sql.split()).rpartition(" FOR ")
        if found:
            strength, _, table = lock.partition(" OF ")
            self.locks.append((table or read.split(" FROM ")[1].split()[0], strength))

    async def execute(self, statement: Any) -> Any:
        """Answer selects on `trace_runs` / `trace_sessions`."""
        compiled = statement.compile(dialect=postgresql.dialect())
        self._note_lock(str(compiled))
        columns = statement.column_descriptions
        entities = {column["entity"] for column in columns}
        names = [column["name"] for column in columns]
        if TraceRun in entities:
            self.reads += 1
            self.log.append("read")
            if (hook := self.on_read.get(self.reads)) is not None:
                hook()
            found: list[tuple[Any, ...]] = (
                [] if self.run is None else [(self.folder, self.run)]
            )
        else:
            ordered = sorted(self.sessions, key=lambda s: (s.started_at, s.session_id))
            found = [(row,) for row in ordered]
        rows = []
        for sources in found:
            by_type = {TraceFolder: sources[0], columns[-1]["entity"]: sources[-1]}
            by_type.setdefault(columns[0]["entity"], sources[0])
            keys = [getattr(c["expr"], "element", c["expr"]).key for c in columns]
            owners = [by_type[column["entity"]] for column in columns]
            values = [
                getattr(owner, key) for owner, key in zip(owners, keys, strict=True)
            ]
            rows.append(SimpleNamespace(**dict(zip(names, values, strict=True))))
        return SimpleNamespace(
            all=lambda: rows, one_or_none=lambda: rows[0] if rows else None
        )

    async def scalar(self, statement: Any) -> Any:
        """Return the workflow's id while it exists."""
        self._note_lock(str(statement.compile(dialect=postgresql.dialect())))
        return self.folder and self.folder.folder_id

    async def commit(self) -> None:
        """No-op transaction boundary."""

    rollback = commit


class World:
    """One workflow's rows and private run-folder store."""

    def __init__(self, root: Path) -> None:
        """Build local store matching `build_workflow_trace_store`."""
        self.db = Database()
        self.core = Settings(data_dir=root, storage=StorageSettings())
        self.store = LocalNamedObjectStore(root / "workflow-traces")

    async def session(
        self,
        name: str,
        *batches: list[dict[str, Any]],
        cli: str = "claude-code",
        seat: str | None = "lead",
        model_name: str | None = "claude-opus-5-6",
        agent_version: str | None = "2.1.0",
        **more: Any,
    ) -> TraceSession:
        """Add an ended session and write its live batches."""
        row = TraceSession(
            session_id=uuid4(),
            run_id=RUN,
            cli=cli,
            cli_session_id=name,
            seat=seat,
            model_name=model_name,
            last_batch=0,
            step_count=0,
            started_at=T0 + timedelta(seconds=len(self.db.sessions)),
            last_event_at=T0 + timedelta(minutes=30),
            ended_at=T0 + timedelta(minutes=31),
            **more,
        )
        self.db.sessions.append(row)
        for steps in batches:
            await self.batch(row, steps, agent_version=agent_version)
        return row

    async def batch(
        self,
        row: TraceSession,
        steps: list[dict[str, Any]],
        *,
        agent_version: str | None = "2.1.0",
    ) -> str:
        """Write the session's next live batch."""
        row.last_batch += 1
        row.step_count += len(steps)
        body = LiveStepBatch(
            cursor=CURSOR,
            steps=steps,
            last_step_id=row.step_count,
            model_name=row.model_name,
            agent_version=agent_version,
            estimated_cost_usd=row.estimated_cost_usd,
            total_tokens=row.total_tokens,
        )
        name = workflow_batch_name(
            OWNER, WORKFLOW, "mac", FOLDER, row.session_id, row.last_batch
        )
        await self.store.write(name, body.model_dump_json().encode() + b"\n")
        return name

    async def save(self) -> None:
        """Run one `workflow` run-save ask through `settle_storage_work`."""
        self.db.reads = 0
        subject = json.dumps([OWNER, str(WORKFLOW), str(RUN)])
        await settle_storage_work(
            self.db,  # type: ignore[arg-type]
            "workflow",
            subject,
            Mock(spec=[]),
            self.core,
        )

    async def names(self, prefix: str = PREFIX) -> list[str]:
        """All object names under *prefix*."""
        return [name async for name in self.store.names(prefix)]

    async def summary(self) -> dict[str, Any]:
        """Parse saved `run.json`."""
        return json.loads(await self.store.read(f"{PREFIX}run.json"))


@pytest.fixture
def world(tmp_path: Path) -> World:
    """An empty ended run."""
    return World(tmp_path)


async def test_all_five_clis_and_subagent_write_valid_atif_and_run_json_last(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every CLI uses the same code, `live/` stays, failed session is listed, and
    `run.json` lands last without naming nonexistent raw log files."""
    written: list[str] = []
    real_open = LocalNamedObjectStore.open_write
    real_write_v = LocalNamedObjectStore.write_versioned

    def track_open(
        self: Any,
        name: str,
        *,
        content_type: str = "text/plain",
        atomic: bool = False,
    ) -> Any:
        """Record streamed ATIF writes."""
        written.append(name)
        return real_open(self, name, content_type=content_type, atomic=atomic)

    async def track_versioned(
        self: Any, name: str, data: bytes, expected: str | None
    ) -> bool:
        """Record versioned `run.json` write."""
        written.append(name)
        return await real_write_v(self, name, data, expected)

    s_claude = await world.session(
        "c-lead",
        [],
        [_step(1, source="user")],
        [
            _step(
                2,
                "call-1",
                prompt_tokens=100,
                completion_tokens=40,
                cached_tokens=20,
                cost_usd=0.01,
            )
        ],
        cli="claude-code",
        seat="builder",
        estimated_cost_usd=0.01,
    )
    await world.session(
        "c-sub",
        [_step(1, "call-2")],
        cli="claude-code",
        seat=None,
        parent_cli_session_id="c-lead",
    )
    await world.session("x-1", [_step(1, source="user")], cli="codex", seat="codex")
    await world.session("a-1", [_step(1, source="user")], cli="antigravity", seat="agy")
    await world.session("g-1", [_step(1, "call-g")], cli="grok", seat="grok")
    await world.session("p-1", [_step(1, source="user")], cli="pi", seat="pi")
    empty = await world.session("empty-1", [], cli="claude-code", seat="empty")

    monkeypatch.setattr(LocalNamedObjectStore, "open_write", track_open)
    monkeypatch.setattr(LocalNamedObjectStore, "write_versioned", track_versioned)
    await world.save()

    expected_atifs = {
        f"{PREFIX}atif/claude-code/c-lead.json",
        f"{PREFIX}atif/claude-code/c-sub.json",
        f"{PREFIX}atif/codex/x-1.json",
        f"{PREFIX}atif/antigravity/a-1.json",
        f"{PREFIX}atif/grok/g-1.json",
        f"{PREFIX}atif/pi/p-1.json",
    }
    assert written[-1] == f"{PREFIX}run.json"
    assert set(written[:-1]) == expected_atifs

    for path in expected_atifs:
        raw = await world.store.read(path)
        trajectory = Trajectory.model_validate_json(raw)
        assert trajectory.steps

    claude_atif = Trajectory.model_validate_json(
        await world.store.read(f"{PREFIX}atif/claude-code/c-lead.json")
    )
    assert claude_atif.session_id == "c-lead"
    assert claude_atif.agent.name == "claude-code"
    assert claude_atif.agent.version == "2.1.0"
    assert claude_atif.final_metrics is not None
    assert claude_atif.final_metrics.total_steps == 2
    assert claude_atif.final_metrics.total_prompt_tokens == 100
    assert claude_atif.final_metrics.total_completion_tokens == 40
    assert claude_atif.final_metrics.total_cached_tokens == 20
    assert claude_atif.final_metrics.total_cost_usd == pytest.approx(0.01)

    # `live/` batches remain untouched.
    assert len(await world.names(f"{PREFIX}live/{s_claude.session_id}/")) == 3
    assert len(await world.names(f"{PREFIX}live/{empty.session_id}/")) == 1

    summary = await world.summary()
    datetime.fromisoformat(summary["saved_at"])
    assert summary["workflow"] == "Release checks"
    assert summary["workflow_id"] == str(WORKFLOW)
    assert summary["lane"] == "mac"
    assert summary["run"] == "nightly"
    assert summary["session"] == "c-lead"
    assert summary["session_batches"][str(s_claude.session_id)] == 3
    assert summary["session_batches"][str(empty.session_id)] == 1
    assert [w["session"] for w in summary["without_atif"]] == ["empty-1"]
    all_seat_sessions = [one for seat in summary["seats"] for one in seat["sessions"]]
    assert len(all_seat_sessions) == 6
    for entry in all_seat_sessions:
        assert "file" not in entry
        digest = hashlib.sha256(
            await world.store.read(f"{PREFIX}{entry['atif']}")
        ).hexdigest()
        assert entry["sha256"] == digest
    sub_entry = next(one for one in all_seat_sessions if one["id"] == "c-sub")
    assert sub_entry["parent"] == "c-lead"


async def test_an_open_run_writes_nothing(world: World) -> None:
    """Only an ended run gets `atif/` and `run.json`."""
    assert world.db.run is not None
    world.db.run.ended_at = None
    await world.session("s1", [_step(1, source="user")])
    before = await world.names()

    await world.save()

    assert await world.names() == before


async def test_late_batch_and_resume_rewrite_atif_and_run_json(world: World) -> None:
    """Late batches and a resumed run's second end replace both ATIF and `run.json`."""
    lead = await world.session("s1", [_step(1, source="user")])
    await world.save()
    first = await world.summary()
    assert first["session_batches"][str(lead.session_id)] == 1

    # Late batch while still ended.
    await world.batch(lead, [_step(2, "call-late")])
    await world.save()
    second = await world.summary()
    assert second["session_batches"][str(lead.session_id)] == 2
    traj = Trajectory.model_validate_json(
        await world.store.read(f"{PREFIX}atif/claude-code/s1.json")
    )
    assert [s.step_id for s in traj.steps] == [1, 2]

    # Resume (reopen) then end again with a third batch.
    assert world.db.run is not None
    world.db.run.ended_at = None
    await world.batch(lead, [_step(3, "call-resume")])
    await world.save()
    assert (await world.summary())["session_batches"][str(lead.session_id)] == 2

    world.db.run.ended_at = T0 + timedelta(hours=2)
    await world.save()
    third = await world.summary()
    assert third["session_batches"][str(lead.session_id)] == 3
    assert third["ended_at"] == (T0 + timedelta(hours=2)).isoformat()
    traj3 = Trajectory.model_validate_json(
        await world.store.read(f"{PREFIX}atif/claude-code/s1.json")
    )
    assert [s.step_id for s in traj3.steps] == [1, 2, 3]


async def test_late_batch_on_one_session_reuses_unchanged_session_and_opens_one_writer(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When only one of two sessions gets a late batch, only its ATIF is rewritten."""
    first = await world.session("s1", [_step(1, source="user")], seat="lead")
    second = await world.session("s2", [_step(1, source="user")], cli="codex", seat="c")
    await world.save()
    before = await world.summary()
    s1_before = next(
        e for seat in before["seats"] for e in seat["sessions"] if e["id"] == "s1"
    )

    await world.batch(second, [_step(2, "call-2")])
    opened: list[str] = []
    real_open = LocalNamedObjectStore.open_write

    def track(
        self: Any,
        name: str,
        *,
        content_type: str = "text/plain",
        atomic: bool = False,
    ) -> Any:
        """Record which ATIF writers open during the second save."""
        opened.append(name)
        return real_open(self, name, content_type=content_type, atomic=atomic)

    monkeypatch.setattr(LocalNamedObjectStore, "open_write", track)
    await world.save()

    assert opened == [f"{PREFIX}atif/codex/s2.json"]
    after = await world.summary()
    entries = {e["id"]: e for seat in after["seats"] for e in seat["sessions"]}
    assert entries["s1"] == s1_before
    assert entries["s2"]["batches"] == 2
    assert entries["s2"]["steps"] == 2
    assert after["session_batches"][str(first.session_id)] == 1
    assert after["session_batches"][str(second.session_id)] == 2


async def test_reuse_verifies_existing_atif_sha256_and_repairs_stale_overwrite(
    world: World,
) -> None:
    """If an overlapping older pass overwrites `s1.json` after `run.json` recorded
    batch 2, the retry pass sees the hash mismatch and rewrites batch 2."""
    lead = await world.session("s1", [_step(1, source="user")])
    await world.save()
    stale_atif = await world.store.read(f"{PREFIX}atif/claude-code/s1.json")

    await world.batch(lead, [_step(2, "call-2")])
    await world.save()
    newer_summary = await world.summary()
    expected_sha = newer_summary["seats"][0]["sessions"][0]["sha256"]

    # Overlapping older pass closes late, putting batch 1 back over s1.json.
    await world.store.write(f"{PREFIX}atif/claude-code/s1.json", stale_atif)

    # Retry pass sees batches==2 in run.json, checks sha256, detects mismatch and heals.
    await world.save()

    healed = await world.store.read(f"{PREFIX}atif/claude-code/s1.json")
    assert hashlib.sha256(healed).hexdigest() == expected_sha
    traj = Trajectory.model_validate_json(healed)
    assert [s.step_id for s in traj.steps] == [1, 2]
    assert (await world.summary())["seats"][0]["sessions"][0]["sha256"] == expected_sha


async def test_all_failed_run_with_steps_writes_run_json_and_zero_step_run_writes_none(
    world: World,
) -> None:
    """A run whose stepped sessions all failed still writes `run.json` with empty seat
    sessions and `without_atif`; a run with zero steps writes none."""
    empty = await world.session("empty", [], seat="empty")
    await world.save()
    assert not await world.store.exists(f"{PREFIX}run.json")

    world.db.sessions.clear()
    broken = await world.session(
        "broken", [_step(1, source="user"), _step(3, source="agent")], seat="builder"
    )
    await world.save()

    summary = await world.summary()
    assert summary["session"] == "broken"
    assert summary["seats"] == [
        {
            "seat": "builder",
            "cli": "claude-code",
            "model": "claude-opus-5-6",
            "sessions": [],
        }
    ]
    assert [w["session"] for w in summary["without_atif"]] == ["broken"]
    assert summary["session_batches"] == {str(broken.session_id): 1}
    assert empty.step_count == 0


async def test_stale_writer_skips_when_run_json_already_has_newer_batches(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A delayed save must not overwrite a newer ATIF or `run.json`."""
    lead = await world.session("s1", [_step(1, source="user")], [_step(2, "c2")])
    await world.save()
    newer_atif = await world.store.read(f"{PREFIX}atif/claude-code/s1.json")
    newer_summary = await world.store.read(f"{PREFIX}run.json")

    # Simulate a stale snapshot that only saw batch 1.
    lead.last_batch = 1
    lead.step_count = 1
    opened: list[str] = []
    monkeypatch.setattr(
        LocalNamedObjectStore,
        "open_write",
        lambda _self, name, **_kw: opened.append(name),
    )
    await world.save()

    assert opened == []
    assert await world.store.read(f"{PREFIX}atif/claude-code/s1.json") == newer_atif
    assert await world.store.read(f"{PREFIX}run.json") == newer_summary


async def test_concurrent_batch_during_stream_requeues_and_writes_no_stale_run_json(
    world: World,
) -> None:
    """If a batch lands mid-stream, `run.json` is not written and a retry is queued."""
    lead = await world.session("s1", [_step(1, source="user")])

    def land_batch() -> None:
        """Advance the DB session after the first read."""
        lead.last_batch = 2
        lead.step_count = 2

    world.db.on_read[2] = land_batch
    with pytest.raises(RunChanged):
        await world.save()

    assert not await world.store.exists(f"{PREFIX}run.json")
    assert [(w.kind, json.loads(w.subject)) for w in world.db.work] == [
        ("workflow", [OWNER, str(WORKFLOW), str(RUN)])
    ]


async def test_concurrent_run_json_replace_requeues_and_raises(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A version conflict on `run.json` re-queues a fresh save so ATIF stays whole."""
    await world.session("s1", [_step(1, source="user")])

    async def conflict(
        _self: Any, _name: str, _data: bytes, _expected: str | None
    ) -> bool:
        """Report a concurrent writer beat us to `run.json`."""
        return False

    monkeypatch.setattr(LocalNamedObjectStore, "write_versioned", conflict)
    with pytest.raises(RunChanged):
        await world.save()

    assert [(w.kind, json.loads(w.subject)) for w in world.db.work] == [
        ("workflow", [OWNER, str(WORKFLOW), str(RUN)])
    ]


async def test_reopen_during_stream_writes_no_run_json(world: World) -> None:
    """A run reopened mid-stream stops without publishing `run.json`."""
    await world.session("s1", [_step(1, source="user")])
    assert world.db.run is not None
    world.db.on_read[2] = lambda: setattr(world.db.run, "ended_at", None)

    await world.save()

    assert not await world.store.exists(f"{PREFIX}run.json")
    assert world.db.work == []


@pytest.mark.parametrize("workflow_exists", [True, False])
async def test_missing_run_at_start_sweeps_only_a_deleted_workflow(
    world: World, workflow_exists: bool
) -> None:
    """A retry after folder deletion clears leftover files; live workflows stay."""
    await world.store.write(f"{PREFIX}run.json", b"{}")
    sibling = workflow_run_prefix(OWNER, UUID(int=99), "mac", "other") + "run.json"
    await world.store.write(sibling, b"{}")
    world.db.run = None
    if not workflow_exists:
        world.db.folder = None

    await world.save()

    assert bool(await world.names()) == workflow_exists
    assert await world.store.exists(sibling)


@pytest.mark.parametrize("at_read", [2, 3])
async def test_workflow_deleted_mid_save_leaves_nothing_behind(
    world: World, at_read: int
) -> None:
    """Deleting a workflow during streaming or `run.json` write cleans the prefix."""
    await world.session("s1", [_step(1, source="user")])

    def delete_workflow() -> None:
        """Remove both run and workflow before read *at_read*."""
        world.db.run = None
        world.db.folder = None

    world.db.on_read[at_read] = delete_workflow
    await world.save()

    assert await world.names() == []


async def test_save_locks_folder_then_run_then_sessions(world: World) -> None:
    """Lock order matches `remove_trace_folder` so concurrent deletes never deadlock."""
    await world.session("s1", [_step(1, source="user")])

    await world.save()

    assert world.db.locks == [
        ("trace_folders", "KEY SHARE"),
        ("trace_runs", "NO KEY UPDATE"),
        ("trace_sessions", "KEY SHARE"),
    ]


@pytest.mark.parametrize(
    "fault",
    ["missing_batch", "bad_call_id", "step_gap", "extra_field"],
)
async def test_bad_session_aborts_without_partial_atif_and_keeps_siblings(
    world: World, fault: str
) -> None:
    """A corrupt or incomplete session never leaves a partial file or blocks others."""
    good = await world.session("good", [_step(1, source="user")])
    bad = await world.session("bad", [_step(1, source="user")])
    if fault == "missing_batch":
        bad.last_batch = 2
    else:
        if fault == "bad_call_id":
            bad_step: dict[str, Any] = {
                "step_id": 2,
                "source": "agent",
                "message": "m",
                "tool_calls": [
                    {"tool_call_id": "c1", "function_name": "Bash", "arguments": {}}
                ],
                "observation": {
                    "results": [{"source_call_id": "wrong", "content": "x"}]
                },
            }
        elif fault == "step_gap":
            bad_step = _step(5, source="agent")
        else:
            bad_step = {**_step(2, source="agent"), "bogus_key": "nope"}
        await world.batch(bad, [bad_step])

    await world.save()

    names = await world.names(f"{PREFIX}atif/")
    assert names == [f"{PREFIX}atif/claude-code/good.json"]
    summary = await world.summary()
    assert [w["session"] for w in summary["without_atif"]] == ["bad"]
    assert summary["without_atif"][0]["reason"]
    assert [one["id"] for seat in summary["seats"] for one in seat["sessions"]] == [
        good.cli_session_id
    ]


async def test_storage_error_propagates_and_aborts_open_writer(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An operational storage error must fail the pass so the queue retries it."""
    await world.session("s1", [_step(1, source="user")], [_step(2, "c2")])
    real_read = LocalNamedObjectStore.read_prefix

    async def fail_second(self: Any, name: str, max_bytes: int) -> bytes:
        """Fail on batch 2 after batch 1 already opened the ATIF writer."""
        if name.endswith("00000002.jsonl"):
            raise OSError("storage unreachable")
        return await real_read(self, name, max_bytes)

    monkeypatch.setattr(LocalNamedObjectStore, "read_prefix", fail_second)
    with pytest.raises(OSError, match="storage unreachable"):
        await world.save()

    assert await world.names(f"{PREFIX}atif/") == []
    assert not await world.store.exists(f"{PREFIX}run.json")


async def test_first_batch_step_failure_aborts_writer_and_leaves_no_partial_file(
    world: World,
) -> None:
    """If step 2 of batch 1 fails after opening the writer, abort leaves no file."""
    good = await world.session("good", [_step(1, source="user")])
    await world.session("bad-b1", [_step(1, source="user"), _step(3, source="agent")])

    await world.save()

    atif_dir = world.core.data_dir / "workflow-traces" / f"{PREFIX}atif/claude-code"
    assert [p.name for p in atif_dir.iterdir()] == ["good.json"]
    summary = await world.summary()
    assert [w["session"] for w in summary["without_atif"]] == ["bad-b1"]
    assert [one["id"] for seat in summary["seats"] for one in seat["sessions"]] == [
        good.cli_session_id
    ]


async def test_unlisted_cli_unsafe_session_id_and_session_level_metrics(
    world: World,
) -> None:
    """Unlisted CLIs and tricky session ids stay safely under `atif/`, and session
    totals populate `final_metrics` when steps carry no per-step metrics."""
    await world.session(
        "../weird/id",
        [_step(1, source="user")],
        cli="custom-cli",
        seat=None,
        estimated_cost_usd=0.25,
        total_tokens=900,
    )

    await world.save()

    rel = "atif/custom-cli/%2E%2E%2Fweird%2Fid.json"
    traj = Trajectory.model_validate_json(await world.store.read(PREFIX + rel))
    assert traj.session_id == "../weird/id"
    assert traj.final_metrics is not None
    assert traj.final_metrics.total_cost_usd == pytest.approx(0.25)
    assert traj.final_metrics.extra == {"total_tokens": 900}
    summary = await world.summary()
    assert summary["seats"][0]["seat"] == "custom-cli"
    assert summary["seats"][0]["sessions"][0]["atif"] == rel


async def test_saved_totals_name_the_sessions_own_token_total(world: World) -> None:
    """A reply sent with no usage leaves the steps' sum short of the page's total."""
    counted = _step(1, prompt_tokens=10, completion_tokens=5)
    await world.session("s1", [counted, _step(2)], total_tokens=99)

    await world.save()

    raw = await world.store.read(f"{PREFIX}atif/claude-code/s1.json")
    totals = Trajectory.model_validate_json(raw).final_metrics
    assert totals is not None
    assert (totals.total_prompt_tokens, totals.total_completion_tokens) == (10, 5)
    assert totals.extra == {"total_tokens": 99}


@pytest.mark.parametrize("shown", [None, 0.3])
async def test_saved_cost_is_the_sessions_figure_not_the_steps_sum(
    world: World, shown: float | None
) -> None:
    """The server prices steps by model, and one it cannot price blanks the page's
    cost. The file says the same, and each step keeps the cost it came with."""
    costs = [0.5, 0.25]
    steps = [_step(n, prompt_tokens=10, cost_usd=c) for n, c in enumerate(costs, 1)]
    await world.session("s1", steps, estimated_cost_usd=shown)

    await world.save()

    raw = await world.store.read(f"{PREFIX}atif/claude-code/s1.json")
    saved = Trajectory.model_validate_json(raw)
    assert saved.final_metrics is not None
    assert saved.final_metrics.total_cost_usd == shown
    assert [step.metrics and step.metrics.cost_usd for step in saved.steps] == costs


async def test_long_names_are_saved_under_their_hash_one_file_each(
    world: World,
) -> None:
    """A disk takes 255 bytes for one name. A long id or CLI is saved by its hash, a
    name no other id can spell, and `run.json` keeps the real one."""

    def hashed(name: str) -> str:
        """The short file or folder name expected for a long *name*."""
        return f"{hashlib.sha256(name.encode()).hexdigest()}.sha256"

    long, accents, tool = "s" * 251, "\u00e9" * 45, "t" * 300
    twin = hashed(long)
    expected = {
        ("claude-code", "s" * 195): f"claude-code/{'s' * 195}",
        ("claude-code", "s" * 196): f"claude-code/{hashed('s' * 196)}",
        ("claude-code", long): f"claude-code/{twin}",
        ("claude-code", accents): f"claude-code/{hashed(accents)}",
        ("claude-code", twin): f"claude-code/{twin.replace('.', '%2E')}",
        (tool, "s1"): f"{hashed(tool)}/s1",
    }
    for cli, sid in expected:
        await world.session(sid, [_step(1, source="user")], cli=cli)

    await world.save()

    summary = await world.summary()
    assert summary["without_atif"] == []
    named = {
        (seat["cli"], one["id"]): one["atif"]
        for seat in summary["seats"]
        for one in seat["sessions"]
    }
    assert named == {key: f"atif/{path}.json" for key, path in expected.items()}
    for (cli, sid), atif in named.items():
        traj = Trajectory.model_validate_json(await world.store.read(PREFIX + atif))
        assert (traj.agent.name, traj.session_id) == (cli, sid)


async def test_a_save_reads_and_writes_only_while_it_holds_the_runs_lock(
    world: World,
) -> None:
    """The lock is taken before the first read and given back after the last one, on a
    connection that keeps no transaction open."""
    await world.session("s1", [_step(1, source="user")])

    await world.save()

    log, engine = world.db.log, world.db.bind
    assert (log[0], log[-2:]) == ("lock", ["unlock", "closed"])
    assert log.count("read") == 3
    assert engine.isolation == "AUTOCOMMIT"
    assert len(engine.keys) == 2 and len(set(engine.keys)) == 1
    assert str(RUN) in engine.keys[0]


@pytest.mark.parametrize("deleted", [False, True])
async def test_a_run_another_worker_is_saving_is_left_alone(
    world: World, deleted: bool
) -> None:
    """A held lock raises, so the drain keeps the ask: nothing is read, written or
    swept, a deleted workflow's files included."""
    await world.session("s1", [_step(1, source="user")])
    before = await world.names()
    if deleted:
        world.db.run = world.db.folder = None
    world.db.bind.free = False

    with pytest.raises(RunBusy):
        await world.save()

    assert world.db.log == ["busy", "closed"]
    assert await world.names() == before


async def test_a_failed_save_gives_the_lock_back(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A storage error reaches the drain and the next try finds the lock free."""

    async def refuse(*_: Any) -> None:
        """Fail as an unreachable bucket does."""
        raise OSError("bucket unreachable")

    await world.session("s1", [_step(1, source="user")])
    monkeypatch.setattr(LocalNamedObjectStore, "read_versioned", refuse)

    with pytest.raises(OSError, match="bucket unreachable"):
        await world.save()

    assert world.db.log == ["lock", "read", "unlock", "closed"]


@pytest.mark.parametrize(
    "error",
    [
        OperationalError("unlock", {}, ConnectionError("dropped")),
        ConnectionResetError(),
    ],
)
async def test_a_save_that_lost_its_lock_asks_for_another(
    world: World, error: Exception
) -> None:
    """Postgres frees the lock with its connection, so another worker may have saved
    the run and deleted the shared ask. A new ask checks every file's hash again."""
    await world.session("s1", [_step(1, source="user")])
    world.db.bind.lost = error

    with pytest.raises(type(error)):
        await world.save()

    asked = [(one.kind, json.loads(one.subject)) for one in world.db.work]
    assert asked == [("workflow", [OWNER, str(WORKFLOW), str(RUN)])]


async def test_a_save_that_lost_its_lock_leaves_the_newer_files_alone(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The lock goes after the last batch is read and another worker saves a late
    batch. The first one drops its own older file instead of replacing the new one."""
    row = await world.session("s1", [_step(1, source="user")])
    other = World(tmp_path)
    other.db.sessions = world.db.sessions
    names = [f"{PREFIX}atif/claude-code/s1.json", f"{PREFIX}run.json"]
    newer: list[bytes] = []
    real_read = LocalNamedObjectStore.read_prefix

    async def read_then_lose(self: Any, name: str, max_bytes: int) -> bytes:
        """Let the other worker save once the first has read its last batch."""
        raw = await real_read(self, name, max_bytes)
        if world.db.bind.lost is None:
            world.db.bind.lost = ConnectionResetError()
            await world.batch(row, [_step(2, "call-2")])
            await other.save()
            newer.extend([await world.store.read(one) for one in names])
        return raw

    monkeypatch.setattr(LocalNamedObjectStore, "read_prefix", read_then_lose)
    with pytest.raises(ConnectionResetError):
        await world.save()

    assert (await world.summary())["session_batches"] == {str(row.session_id): 2}
    assert [await world.store.read(one) for one in names] == newer
    assert sorted(await world.names(f"{PREFIX}atif/")) == names[:1]
    assert len(world.db.work) == 1


async def test_a_save_that_lost_its_lock_writes_no_run_json(world: World) -> None:
    """The lock goes once the ATIF files are written, before `run.json` names them."""
    await world.session("s1", [_step(1, source="user")])
    lost = ConnectionResetError()
    world.db.on_read[2] = lambda: setattr(world.db.bind, "lost", lost)

    with pytest.raises(ConnectionResetError):
        await world.save()

    assert not await world.store.exists(f"{PREFIX}run.json")
    assert len(world.db.work) == 1
