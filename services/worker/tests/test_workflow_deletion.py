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


def test_older_two_element_workflow_worker_rejects_run_save_subject_safely() -> None:
    """During rollout an older worker unpacking `[owner, workflow]` fails safely."""
    subject = json.dumps(["owner", "wf", "run"])
    with pytest.raises(ValueError, match="too many values to unpack"):
        _owner, _workflow = json.loads(subject)
