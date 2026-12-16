"""Source ingestion keeps untrusted parsing outside the API event loop."""

import hashlib
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import HarnessVersion, RepoSource
from ge_api.services import harness_versions
from ge_api.services.repo_sources import RepoSourceNotFound
from ge_core.github_app import Repository


async def test_ingest_manifest_validation_runs_off_the_event_loop(monkeypatch):
    """Invalid manifests are rejected in a worker before storage or indexing."""
    loop_thread = threading.get_ident()
    parsing_threads = []
    original_manifest = harness_versions.manifest
    session = AsyncMock()
    storage = AsyncMock()

    def validate(files):
        """Observe the real manifest parser without replacing its validation."""
        parsing_threads.append(threading.get_ident())
        return original_manifest(files)

    monkeypatch.setattr(harness_versions, "manifest", validate)
    with pytest.raises(ValueError, match="absent"):
        await harness_versions.ingest(
            session,
            storage,
            "owner",
            {"se.toml": b'[harness]\nname="invalid"\nentrypoint="missing:Harness"\n'},
        )
    assert len(parsing_threads) == 1
    assert parsing_threads[0] != loop_thread
    storage.put_bytes.assert_not_awaited()
    session.execute.assert_not_awaited()


async def test_ingest_refuses_configured_platform_credentials():
    """Server ingestion scans configured keys before any persistence."""
    session = AsyncMock()
    storage = AsyncMock()
    with pytest.raises(ValueError, match="credentials"):
        await harness_versions.ingest(
            session,
            storage,
            "owner",
            {
                "se.toml": b'[harness]\nname="keys"\n',
                "main.py": b'KEY="acme-key-012345abcdef.' + b"a" * 32 + b'"',
            },
            platform_key_prefix="acme-key-",
        )
    storage.put_bytes.assert_not_awaited()
    session.execute.assert_not_awaited()


def _saving_session(locked: RepoSource | None) -> tuple[AsyncMock, list[str]]:
    """A session that logs each statement of the save, with *locked* as the source
    row its lock finds."""
    calls: list[str] = []

    def execute(statement, *args, **kwargs):
        """Log the statement's verb and table, and whether it locks rows."""
        verb = type(statement).__name__.lower()
        table = getattr(statement, "table", None)
        name = table.name if table is not None else statement.get_final_froms()[0].name
        sql = str(statement.compile(dialect=postgresql.dialect()))
        calls.append(f"{verb} {name}" + (" for update" if "FOR UPDATE" in sql else ""))

    def get(entity, key, **kwargs):
        """Log a source lookup by the lock it takes."""
        assert (entity, kwargs) == (
            RepoSource,
            {"with_for_update": {"key_share": True}, "populate_existing": True},
        )
        calls.append(f"lock {entity.__tablename__}")
        return locked

    def scalar(statement):
        """Log the saved version's read-back and answer with a row."""
        calls.append("select version")
        return SimpleNamespace()

    session = AsyncMock()
    session.execute.side_effect = execute
    session.get.side_effect = get
    session.scalar.side_effect = scalar
    session.commit.side_effect = lambda: calls.append("commit")
    return session, calls


def _storage() -> AsyncMock:
    """A store that keeps any archive under its real digest."""

    async def put(data, **kwargs):
        """Answer with the digest and size of the bytes given."""
        digest = "sha256:" + hashlib.sha256(data).hexdigest()
        return SimpleNamespace(digest=digest, size_bytes=len(data))

    storage = AsyncMock()
    storage.put_bytes.side_effect = put
    return storage


def _source() -> RepoSource:
    """A connected source as the import loaded it, before GitHub renamed it."""
    return RepoSource(source_id=uuid4(), full_name="o/r", default_branch="main")


async def test_owned_maps_a_source_deleted_during_rename_to_not_found(monkeypatch):
    """Stop a private content read when its source vanishes during authorization."""
    source = RepoSource(
        source_id=uuid4(),
        owner_id="alice",
        installation_id=11,
        github_repo_id=1,
        github_user_id=33,
        full_name="o/r",
        default_branch="main",
        manifest_path="se.toml",
    )
    version = SimpleNamespace(owner_id="alice", source_id=source.source_id)
    session = AsyncMock()
    session.get.side_effect = [version, source, None]
    github = AsyncMock()
    github.repository.return_value = Repository(1, "o/renamed", "trunk", False)
    github.can_read.return_value = True
    monkeypatch.setattr(harness_versions, "github_app_config", lambda _: object())
    monkeypatch.setattr(harness_versions, "GithubApp", lambda *_: github)

    with pytest.raises(HTTPException) as caught:
        await harness_versions.owned(session, "alice", uuid4(), AsyncMock())
    assert caught.value.status_code == 404
    session.flush.assert_not_awaited()
    session.commit.assert_awaited_once()


async def test_ingest_refuses_a_source_removed_before_the_save(monkeypatch):
    """A source deleted while its archive arrived saves no version and keeps the
    reservation charged, since the archive is already in CAS."""
    monkeypatch.setattr(harness_versions, "reserve", AsyncMock(return_value=None))
    session, calls = _saving_session(None)
    source = _source()
    with pytest.raises(RepoSourceNotFound, match=str(source.source_id)):
        await harness_versions.ingest(
            session,
            _storage(),
            "alice",
            {"se.toml": b'[harness]\nname="gone"\n'},
            source=source,
            repository=Repository(1, "o/renamed", "trunk", False),
            revision="a" * 40,
        )
    assert calls == ["lock repo_sources", "commit"]


async def test_ingest_locks_the_source_then_the_owner_and_renames_in_the_save(
    monkeypatch,
):
    """The save locks the source row before the owner row, as `approve_proposal` does,
    and the authorized name lands on that row in the version's commit."""
    monkeypatch.setattr(harness_versions, "reserve", AsyncMock(return_value=None))
    locked = _source()
    session, calls = _saving_session(locked)
    source = _source()
    await harness_versions.ingest(
        session,
        _storage(),
        "alice",
        {"se.toml": b'[harness]\nname="kept"\n'},
        source=source,
        repository=Repository(1, "o/renamed", "trunk", False),
        revision="a" * 40,
    )
    assert calls == [
        "lock repo_sources",
        "select users for update",
        "insert harness_versions",
        "select version",
        "delete harness_reservations",
        "commit",
    ]
    assert (locked.full_name, locked.default_branch) == ("o/renamed", "trunk")
    [saved] = [
        call.args[0]
        for call in session.execute.await_args_list
        if getattr(call.args[0], "table", None) is not None
        and call.args[0].table.name == HarnessVersion.__tablename__
    ]
    values = saved.compile(dialect=postgresql.dialect()).params
    assert values["upstream_url"] == "https://github.com/o/renamed"


async def test_ingest_keeps_a_name_stored_after_the_import_read_it(monkeypatch):
    """A newer name another read stored while the archive arrived is not overwritten
    by the import's older one, and the version links to the newer name."""
    monkeypatch.setattr(harness_versions, "reserve", AsyncMock(return_value=None))
    locked = RepoSource(source_id=uuid4(), full_name="o/newer", default_branch="dev")
    session, calls = _saving_session(locked)
    await harness_versions.ingest(
        session,
        _storage(),
        "alice",
        {"se.toml": b'[harness]\nname="kept"\n'},
        source=_source(),
        repository=Repository(1, "o/renamed", "trunk", False),
        revision="a" * 40,
    )
    assert (locked.full_name, locked.default_branch) == ("o/newer", "dev")
    [saved] = [
        call.args[0]
        for call in session.execute.await_args_list
        if getattr(call.args[0], "table", None) is not None
        and call.args[0].table.name == HarnessVersion.__tablename__
    ]
    values = saved.compile(dialect=postgresql.dialect()).params
    assert values["upstream_url"] == "https://github.com/o/newer"


@pytest.mark.parametrize("connected", [True, False])
async def test_ingest_renames_the_source_when_the_commit_is_already_saved(
    monkeypatch, connected
):
    """A commit already saved still writes the authorized name to the locked source
    row in its own commit, and returns the saved version even once disconnected."""
    existing = SimpleNamespace()
    monkeypatch.setattr(harness_versions, "reserve", AsyncMock(return_value=existing))
    locked = _source() if connected else None
    session, calls = _saving_session(locked)
    storage = _storage()
    saved = await harness_versions.ingest(
        session,
        storage,
        "alice",
        {"se.toml": b'[harness]\nname="kept"\n'},
        source=_source(),
        repository=Repository(1, "o/renamed", "trunk", False),
        revision="a" * 40,
    )
    assert saved is existing
    assert calls == ["lock repo_sources", "commit"]
    if locked is not None:
        assert (locked.full_name, locked.default_branch) == ("o/renamed", "trunk")
    storage.put_bytes.assert_not_awaited()
