"""One-shot Search v2 publication and failure behavior."""

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.dialects import postgresql

from ge_api.services import search_v2_build as build
from ge_api.services.search_v2_projection import SearchV2Snapshot
from ge_api.services.search_v2_revisions import SearchV2Revisions
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.ports.storage import ObjectStorage
from ge_worker import search_v2_build_job as job


def test_job_announces_a_stored_pair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Run the entrypoint through CAS storage, publication and the ready notice."""
    sessions = MagicMock()
    monkeypatch.setattr(job, "get_sessionmaker", lambda: sessions)
    monkeypatch.setenv("GE_ENVIRONMENT_NAME", "local")
    monkeypatch.setenv("GE_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("GE_STORAGE__BACKEND", "local")
    monkeypatch.setenv("GE_STORAGE__ROOT", str(tmp_path / "cas"))

    async def snapshot(
        factory: object, storage: ObjectStorage, workspace: Path
    ) -> tuple[build.SearchV2Manifest, str]:
        """Substitute an empty catalog for the database read."""
        assert factory is sessions
        assert workspace == tmp_path / "search-v2-build"
        return await build.store_search_v2_snapshot(
            SearchV2Snapshot((), (), ()), SearchV2Revisions(7, 3), storage, workspace
        )

    monkeypatch.setattr(build, "publish_search_v2_index", snapshot)
    job.main([])
    session = sessions.begin.return_value.__aenter__.return_value
    statements = [call.args[0] for call in session.execute.await_args_list]
    assert len(statements) == 2
    insert, notify = statements
    assert insert.table.name == "search_v2_index_versions"
    row = insert.compile(dialect=postgresql.dialect()).params
    cas = LocalFileStorage(tmp_path / "cas")
    assert asyncio.run(cas.exists(row["manifest_digest"]))
    assert asyncio.run(cas.exists(row["artifact_digest"]))
    assert row["content_generation"] == 7
    notice = notify.selected_columns[0]
    assert notice.name == "pg_notify"
    assert [arg.value for arg in notice.clauses] == [
        "search_v2_index_ready",
        row["manifest_digest"],
    ]


def test_failure_escapes_and_closes_clients(monkeypatch: pytest.MonkeyPatch) -> None:
    """A failed build must fail the process and release both clients."""
    storage = AsyncMock()
    dispose = AsyncMock()
    monkeypatch.setattr(job, "build_object_storage", lambda settings: storage)
    monkeypatch.setattr(job, "get_sessionmaker", MagicMock())
    monkeypatch.setattr(job, "dispose_engine", dispose)
    monkeypatch.setattr(
        job, "publish_and_announce", AsyncMock(side_effect=OSError("upload"))
    )
    monkeypatch.setenv("GE_ENVIRONMENT_NAME", "local")
    with pytest.raises(OSError, match="upload"):
        job.main([])
    storage.close.assert_awaited_once()
    dispose.assert_awaited_once()
