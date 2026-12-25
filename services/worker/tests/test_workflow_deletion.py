"""Private workflow files and call records share a retry queue, with separate stores."""

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from google.api_core.exceptions import Forbidden

from ge_api import deps
from ge_core.config import Settings, StorageSettings
from ge_worker.call_record_deletion import (
    drain_record_work,
    settle_record_work,
    settle_storage_work,
)


async def test_workflow_cleanup_deletes_its_whole_private_prefix(
    tmp_path: Path,
) -> None:
    """A second pass finds an empty folder and leaves sibling workflows alone."""
    workflow = "00000000-0000-0000-0000-000000000001"
    owner, folder = 'one:"ü/.', "one%3A%22%C3%BC%2F%2E"
    subject = json.dumps([owner, workflow])
    core = Settings(data_dir=tmp_path, storage=StorageSettings())
    root = tmp_path / "workflow-traces"
    target = root / f"users/{folder}/workflows/{workflow}"
    removed = [
        target / "mac/run/live/s/batches/00000001.jsonl",
        target / "lane/run/run.json",
    ]
    kept = [
        target.with_name("00000000-0000-0000-0000-000000000002") / "other",
        root / f"users/other/workflows/{workflow}/other",
        tmp_path / target.relative_to(root) / "other",
    ]
    for file in removed + kept:
        file.parent.mkdir(parents=True)
        file.write_bytes(b"data")

    for _ in range(2):
        await settle_storage_work(Mock(), "workflow", subject, Mock(spec=[]), core)
        assert not any(file.exists() for file in removed)
        assert all(file.read_bytes() == b"data" for file in kept)


@pytest.mark.parametrize("error", [Forbidden("denied"), None])
async def test_private_store_closes_and_propagates_delete_failure(
    monkeypatch: pytest.MonkeyPatch, error: Exception | None
) -> None:
    """The drain must see a failed delete so it keeps the request for a retry."""
    workflow = "00000000-0000-0000-0000-000000000001"
    subject = json.dumps(["a", workflow])
    store = Mock(delete_prefix=AsyncMock(side_effect=error), close=AsyncMock())
    monkeypatch.setattr(deps, "build_workflow_trace_store", lambda _: store)
    work = settle_storage_work(Mock(), "workflow", subject, Mock(spec=[]), Mock())
    if error is None:
        await work
    else:
        with pytest.raises(Forbidden):
            await work
    store.delete_prefix.assert_awaited_once_with(f"users/a/workflows/{workflow}/")
    store.close.assert_awaited_once_with()


async def test_older_gateway_worker_leaves_workflow_queued_during_rollout() -> None:
    """The gateway-only handler must fail before the shared drain acknowledges."""
    subject = json.dumps(["owner", "00000000-0000-0000-0000-000000000001"])
    read = MagicMock()
    read.__aenter__.return_value.execute = AsyncMock(
        return_value=Mock(all=lambda: [("workflow", subject, [1])])
    )
    write = MagicMock()
    session = write.__aenter__.return_value
    session.execute = AsyncMock()
    session.commit = AsyncMock()
    sessions = Mock(side_effect=[read, write])
    bucket = Mock()

    async def old_worker(db, kind, name):
        """An older worker passes every kind to the gateway handler."""
        await settle_record_work(db, kind, name, bucket, None)

    assert await drain_record_work(sessions, old_worker) == (True, True)
    bucket.client.close.assert_called_once_with()
    session.execute.assert_not_awaited()
    session.commit.assert_not_awaited()


async def test_three_element_workflow_subject_routes_to_run_save_without_deleting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 3-element `workflow` subject saves one ended run, leaving the folder intact."""
    from ge_worker import run_save

    workflow = "00000000-0000-0000-0000-000000000001"
    run = "00000000-0000-0000-0000-000000000002"
    subject = json.dumps(["owner", workflow, run])
    store = Mock(delete_prefix=AsyncMock(), close=AsyncMock())
    monkeypatch.setattr(deps, "build_workflow_trace_store", lambda _: store)
    called = AsyncMock()
    monkeypatch.setattr(run_save, "settle_run_save", called)
    db = Mock()

    await settle_storage_work(db, "workflow", subject, Mock(spec=[]), Mock())

    called.assert_awaited_once_with(db, subject, store)
    store.delete_prefix.assert_not_awaited()
    store.close.assert_awaited_once_with()


async def test_a_run_kept_from_a_removed_workflow_takes_only_its_own_folder(
    tmp_path: Path,
) -> None:
    """The workflow that kept it stays, with its other runs and lanes."""
    workflow = "00000000-0000-0000-0000-000000000001"
    subject = json.dumps(["admin", workflow, "api 1a2b3c4d", "2026-12-24-run"])
    root = tmp_path / f"workflow-traces/users/admin/workflows/{workflow}"
    removed = root / "api 1a2b3c4d/2026-12-24-run/live/s/batches/00000001.jsonl"
    kept = [
        root / "api 1a2b3c4d/2026-12-24-run-2/run.json",
        root / "api 1a2b3c4d evals/2026-12-24-run/run.json",
    ]
    for file in [removed, *kept]:
        file.parent.mkdir(parents=True)
        file.write_bytes(b"data")

    core = Settings(data_dir=tmp_path, storage=StorageSettings())
    await settle_storage_work(Mock(), "workflow", subject, Mock(spec=[]), core)

    assert not removed.exists() and all(file.exists() for file in kept)


class _FakeWorkQueue:
    """In-memory `gateway_call_work` table for `drain_record_work` ordering tests."""

    def __init__(self, initial: list[tuple[str, str]]) -> None:
        """Seed rows in insertion order with monotonic work ids."""
        self._next_id = 1
        self.rows: list[tuple[int, str, str]] = []
        for kind, subject in initial:
            self.add(kind, subject)

    def add(self, kind: str, subject: str) -> int:
        """Append one pending work ask and return its id."""
        wid = self._next_id
        self._next_id += 1
        self.rows.append((wid, kind, subject))
        return wid

    def grouped(self) -> list[tuple[str, str, list[int]]]:
        """Group pending asks by `(kind, subject)` in first-seen order."""
        by_key: dict[tuple[str, str], list[int]] = {}
        for wid, kind, subject in self.rows:
            by_key.setdefault((kind, subject), []).append(wid)
        return [(kind, subject, ids) for (kind, subject), ids in by_key.items()]

    def session_factory(self):
        """Return an async session context factory backed by `self.rows`."""
        from contextlib import asynccontextmanager

        from sqlalchemy.dialects import postgresql

        queue = self

        class _Session:
            """Stand-in supporting grouped reads, array-id deletes, and commits."""

            def __init__(self) -> None:
                """Track ids staged for deletion until commit."""
                self._staged_delete: set[int] = set()

            async def execute(self, stmt):
                """Handle SELECT (grouped asks) and DELETE (by work_id array)."""
                compiled = stmt.compile(dialect=postgresql.dialect())
                sql = str(compiled).lstrip()
                if sql.startswith("SELECT"):
                    rows = queue.grouped()
                    return Mock(all=lambda: rows)
                assert sql.startswith("DELETE FROM gateway_call_work")
                for val in compiled.params.values():
                    if isinstance(val, list):
                        self._staged_delete.update(val)
                return Mock()

            async def commit(self) -> None:
                """Apply staged deletions to the queue."""
                if self._staged_delete:
                    queue.rows = [
                        row for row in queue.rows if row[0] not in self._staged_delete
                    ]
                    self._staged_delete.clear()

        @asynccontextmanager
        async def _open():
            """Yield a fresh fake session."""
            yield _Session()

        return _open


async def test_drain_record_work_settles_arriving_deletion_before_second_save() -> None:
    """With three saves queued and a deletion arriving during the first save, the
    deletion settles before the second save so it waits for at most one save."""
    s1 = json.dumps(["owner", "00000000-0000-0000-0000-000000000001", "r1"])
    s2 = json.dumps(["owner", "00000000-0000-0000-0000-000000000001", "r2"])
    s3 = json.dumps(["owner", "00000000-0000-0000-0000-000000000001", "r3"])
    queue = _FakeWorkQueue([("workflow", s1), ("workflow", s2), ("workflow", s3)])
    settled: list[tuple[str, str]] = []

    async def handle(_db, kind: str, subject: str) -> None:
        """Record settlement order and enqueue a deletion during the first save."""
        settled.append((kind, subject))
        if subject == s1:
            queue.add("delete", "victim")

    assert await drain_record_work(queue.session_factory(), handle) == (True, False)
    assert settled == [
        ("workflow", s1),
        ("delete", "victim"),
        ("workflow", s2),
        ("workflow", s3),
    ]
    assert queue.rows == []


async def test_drain_record_work_prioritizes_deletions_past_failures() -> None:
    """Non-saves run first, failed asks neither repeat nor stop later saves, and a
    deletion arriving during the last failing save settles before backoff."""
    wf_bad = json.dumps(["owner", "00000000-0000-0000-0000-000000000009"])
    wf_new = json.dumps(["owner", "00000000-0000-0000-0000-000000000010"])
    s1 = json.dumps(["owner", "00000000-0000-0000-0000-000000000001", "r1"])
    s2 = json.dumps(["owner", "00000000-0000-0000-0000-000000000001", "r2"])
    s3 = json.dumps(["owner", "00000000-0000-0000-0000-000000000001", "r3"])
    queue = _FakeWorkQueue(
        [
            ("workflow", s1),
            ("delete", "initial-del"),
            ("workflow", s2),
            ("workflow", wf_bad),
            ("workflow", s3),
        ]
    )
    settled: list[tuple[str, str]] = []

    async def handle(_db, kind: str, subject: str) -> None:
        """Simulate failing asks and deletions arriving mid-save."""
        settled.append((kind, subject))
        if subject == wf_bad:
            raise Forbidden("denied")
        if subject == s1:
            queue.add("workflow", wf_new)
            raise RuntimeError("save1 failed")
        if subject == s3:
            queue.add("delete", "late-del")

    assert await drain_record_work(queue.session_factory(), handle) == (True, True)
    assert settled == [
        ("delete", "initial-del"),
        ("workflow", wf_bad),
        ("workflow", s1),
        ("workflow", wf_new),
        ("workflow", s2),
        ("workflow", s3),
        ("delete", "late-del"),
    ]
    assert [(k, s) for _, k, s in queue.rows] == [
        ("workflow", s1),
        ("workflow", wf_bad),
    ]
