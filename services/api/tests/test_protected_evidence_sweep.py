"""Retained private snapshots are reclaimed only from their recorded namespace."""

import json
from datetime import UTC, datetime

import pytest

from ge_api.db.tables import JobSubmission
from ge_api.services.cli_evidence_policy import PROJECTION_KEY
from ge_api.services.cli_evidence_storage import private_storage_scope
from ge_api.services.content_store_sweep import (
    configured_content_stores,
    sweep_content_store,
)
from ge_api.settings import ApiSettings
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.config import Settings, StorageSettings
from ge_core.ports.runner import RunStatus


async def _snapshot(storage, tmp_path, name, *, redacted=False):
    """Store an actual CLI-shaped retained trial tree in the selected CAS namespace."""
    tree = tmp_path / name
    path = tree / "review__trial" / ("verifier" if redacted else "agent")
    path.mkdir(parents=True)
    (path / ("reward.json" if redacted else "trajectory.json")).write_text(
        json.dumps(
            {"reward": 1}
            if redacted
            else {
                "schema_version": "ATIF-v1.2",
                "agent": {"name": "codex"},
                "steps": [{"step_id": 1, "source": "agent", "message": name}],
            }
        )
    )
    (tree / "config.json").write_text(
        json.dumps({"task_name": name, "agents": [{"name": "codex"}]})
    )
    return await storage.put_dir_layered(tree)


async def _imported_job(session, root, public_root, *, scope=None, purged=True):
    """Retain private import metadata in the shape written by CLI import projection."""
    projection = {
        "policy": "numeric-grading-v1",
        "role": "grader",
        "private_snapshot_digest": root,
        "public_snapshot_digest": public_root,
    }
    if scope is not None:
        projection["private_storage_scope"] = scope
    session.add(
        JobSubmission(
            submitted_by="dev-contributor",
            kind="harbor_run",
            status=RunStatus.SUCCEEDED,
            environment="cli-import",
            harbor_job_config={PROJECTION_KEY: projection},
            purged_at=datetime.now(UTC) if purged else None,
        )
    )
    await session.flush()


async def test_configured_sweep_visits_actual_protected_evidence_store(
    session, users, tmp_path, monkeypatch
):
    """Configured private storage is visited and its purged original disappears."""
    default = LocalFileStorage(tmp_path / "default")
    protected = LocalFileStorage(tmp_path / "protected")
    root = await _snapshot(protected, tmp_path, "private-original")
    public = await _snapshot(default, tmp_path, "public-projection", redacted=True)
    scope = private_storage_scope(default, protected)
    await _imported_job(session, root.digest, public.digest, scope=scope)
    api = ApiSettings(
        _env_file=None,
        protected_evidence_storage=StorageSettings(
            backend="local", root=tmp_path / "protected"
        ),
    )
    monkeypatch.setattr("ge_api.settings.get_api_settings", lambda: api)
    stores = [
        (name, storage)
        async for name, storage in configured_content_stores(
            Settings(_env_file=None), default
        )
    ]
    assert len(stores) == 2
    for name, storage in stores:
        await sweep_content_store(
            session, storage, store=name, delete=True, writers_stopped=True
        )
    assert not await protected.exists(root.digest)


@pytest.mark.parametrize("namespace", ["default", "protected"])
async def test_private_root_sweep_respects_scope_and_live_references(
    session, users, tmp_path, namespace
):
    """Scope-matched roots reclaim; foreign, live and unattributed evidence remains."""
    default = LocalFileStorage(tmp_path / "default")
    protected = LocalFileStorage(tmp_path / "protected")
    foreign = LocalFileStorage(tmp_path / "foreign")
    scope = private_storage_scope(default, protected)
    public = await _snapshot(default, tmp_path, "public-projection", redacted=True)
    owner = await _snapshot(protected, tmp_path, "owned")
    await default.put_dir_layered(tmp_path / "owned")
    wrong = await _snapshot(protected, tmp_path, "wrong-scope")
    live = await _snapshot(protected, tmp_path, "live-shared")
    legacy = await _snapshot(default, tmp_path, "legacy-default")
    await protected.put_dir_layered(tmp_path / "legacy-default")
    unknown = await protected.put_bytes(b"unattributed evidence")
    await _imported_job(session, owner.digest, public.digest, scope=scope)
    await _imported_job(
        session,
        wrong.digest,
        public.digest,
        scope=private_storage_scope(default, foreign),
    )
    await _imported_job(session, live.digest, public.digest, scope=scope)
    await _imported_job(session, live.digest, public.digest, scope=scope, purged=False)
    await _imported_job(session, legacy.digest, public.digest)
    storage = default if namespace == "default" else protected
    label = "default" if namespace == "default" else "protected:" + scope
    report = await sweep_content_store(
        session, storage, store=label, delete=True, writers_stopped=True
    )
    if namespace == "default":
        assert await default.exists(owner.digest)
        assert not await default.exists(legacy.digest)
    else:
        assert not await protected.exists(owner.digest)
        for digest in (wrong.digest, live.digest, legacy.digest, unknown.digest):
            assert await protected.exists(digest)
            assert digest not in report.deleted
        assert report.unknown > 0
