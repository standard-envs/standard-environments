"""AGY terminal acknowledgement waits for fresh durable SQLite resume state."""

import asyncio
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from ge_core import plugin_session as runtime
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.agy_checkpoint import restore_database

NATIVE_SCHEMA = """
CREATE TABLE battle_mode_infos (idx integer, data blob, PRIMARY KEY (idx));
CREATE TABLE executor_metadata (idx integer, data blob, PRIMARY KEY (idx));
CREATE TABLE gen_metadata (idx integer, data blob,
    size integer NOT NULL DEFAULT 0, PRIMARY KEY (idx));
CREATE TABLE parent_references (idx integer, data blob, PRIMARY KEY (idx));
CREATE TABLE steps (idx integer, step_type integer NOT NULL DEFAULT 0,
    status integer NOT NULL DEFAULT 0,
    has_subtrajectory numeric NOT NULL DEFAULT false, metadata blob,
    error_details blob, permissions blob, task_details blob, render_info blob,
    step_payload blob, step_format integer NOT NULL DEFAULT 0, PRIMARY KEY (idx));
CREATE TABLE trajectory_meta (trajectory_id text, cascade_id text,
    trajectory_type integer, source integer, PRIMARY KEY (trajectory_id));
CREATE TABLE trajectory_metadata_blob (id text DEFAULT 'main', data blob,
    PRIMARY KEY (id));
"""


@pytest.fixture
def native_state(tmp_path, monkeypatch):
    """Keep a production-shaped SQLite writer open so new turns remain in WAL."""
    home = tmp_path / "home"
    native = home / ".gemini/antigravity-cli"
    database = native / "conversations/thread.db"
    database.parent.mkdir(parents=True)
    stream = native / "stream.jsonl"
    stream.write_text('{"answer":"old"}\n')
    monkeypatch.setattr(runtime, "_converter", lambda *args, **kwargs: None)
    with sqlite3.connect(database) as writer:
        writer.executescript(NATIVE_SCHEMA)
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("INSERT INTO steps (idx) VALUES (1)")
        writer.commit()
        yield home, database, stream, writer


def _order():
    """Build a synthetic generation order without a credential or provider call."""
    return runtime.SessionOrder(
        session_id=uuid4(),
        generation=1,
        api_url="https://example.invalid",
        cli="antigravity-cli",
        model="antigravity/gemini-4-argon",
        plugin_version="fixture",
        credential=runtime.CredentialKind.SIGNIN,
        secret_version="fixture",
        cas_bucket="fixture",
        cas_project="fixture",
    )


def test_freshness_ignores_stream_until_database_changes(native_state):
    """Only a new SQLite snapshot satisfies a CLI's declared resume-state contract."""
    home, _, stream, writer = native_state
    previous = runtime._native_digests(home, "antigravity-cli", ())
    assert len(previous) == 1
    stream.write_text('{"answer":"new"}\n')
    assert runtime._native_digests(home, "antigravity-cli", ()) == previous
    writer.execute("INSERT INTO steps (idx) VALUES (2)")
    writer.commit()
    assert runtime._native_digests(home, "antigravity-cli", ()) - previous


async def test_publication_waits_for_delayed_database_flush(
    native_state, tmp_path, monkeypatch
):
    """A fresh stream cannot publish completion before the delayed database write."""
    home, database, stream, writer = native_state
    previous = runtime._native_digests(home, "antigravity-cli", ())
    stream.write_text('{"answer":"new"}\n')
    waiting, release = asyncio.Event(), asyncio.Event()
    event = AsyncMock()
    storage = LocalFileStorage(tmp_path / "cas")

    async def pause(delay):
        """Pause persistence polling until the test commits the new native turn."""
        waiting.set()
        await release.wait()

    monkeypatch.setattr(runtime.asyncio, "sleep", pause)
    task = asyncio.create_task(
        runtime._publish_checkpoint(
            storage,
            home,
            tmp_path,
            _order(),
            SimpleNamespace(usage={}),
            SimpleNamespace(event=event),
            (),
            thread_id="thread",
            required=True,
            previous=previous,
        )
    )
    try:
        await asyncio.wait_for(waiting.wait(), timeout=2)
        assert not task.done()
        event.assert_not_awaited()
        writer.execute("INSERT INTO steps (idx) VALUES (2)")
        writer.commit()
        assert database.with_name(database.name + "-wal").is_file()
        release.set()
        await asyncio.wait_for(task, timeout=2)
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    event.assert_awaited_once()
    kind, payload = event.await_args.args
    assert kind == "checkpoint"
    retained = tmp_path / "retained"
    await storage.materialise_dir(payload["digest"], retained)
    restored = retained / database.relative_to(home)
    restore_database(restored)
    with sqlite3.connect(restored) as connection:
        assert connection.execute("SELECT idx FROM steps ORDER BY idx").fetchall() == [
            (1,),
            (2,),
        ]


@pytest.mark.parametrize(
    ("missing", "required"), [(False, True), (True, True), (True, False)]
)
async def test_publication_checks_retained_database_despite_fresh_stream(
    native_state, tmp_path, monkeypatch, missing, required
):
    """The retained artifact must contain fresh resume state even after polling."""
    home, database, stream, _ = native_state
    previous = runtime._native_digests(home, "antigravity-cli", ())
    stream.write_text('{"answer":"new"}\n')
    if missing:
        database.unlink()
    monkeypatch.setattr(runtime, "_wait_native_change", AsyncMock())
    event = AsyncMock()
    publish = runtime._publish_checkpoint(
        LocalFileStorage(tmp_path / "cas"),
        home,
        tmp_path,
        _order(),
        SimpleNamespace(usage={}),
        SimpleNamespace(event=event),
        (),
        thread_id="thread",
        required=required,
        previous=previous,
    )
    if required:
        with pytest.raises(RuntimeError, match="no fresh native transcript checkpoint"):
            await publish
    else:
        await publish
    event.assert_not_awaited()


def test_converted_atif_masks_credentials_from_event_stream(
    native_state, tmp_path, monkeypatch
):
    """Conversion cannot reintroduce a raw event credential into retained artifacts."""
    home, database, stream, writer = native_state
    secret = "synthetic-private-credential-12345"
    stream.write_text(json.dumps({"answer": secret}) + "\n")
    transcript = stream.parent / "brain/thread/transcript_full.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text('{"answer":"native transcript"}\n')
    writer.execute("INSERT INTO trajectory_meta (trajectory_id) VALUES (?)", (secret,))
    writer.commit()

    def converter(run, model, scratch, *, home):
        """Model a Harbor converter combining the masked trace with raw stream text."""

        def convert(path, identity):
            """Echo the provider's event text into a generated ATIF artifact."""
            output = scratch / "conversion/trajectory.json"
            output.parent.mkdir()
            output.write_text((home / run.event_trace).read_text())
            return output

        return convert

    monkeypatch.setattr(runtime, "_converter", converter)
    kept = tmp_path / "kept"
    artifacts = runtime._stage_checkpoint(
        kept, home, tmp_path, "antigravity-cli", "fixture", (secret,)
    )
    atif = next(item for item in artifacts if item["format"] == "atif")
    retained_atif = kept / atif["path"]
    expected = runtime._masked(secret, (secret,))
    assert json.loads(retained_atif.read_text()) == {"answer": expected}
    assert atif["digest"] == runtime.file_digest(retained_atif)
    assert all(secret not in (kept / item["path"]).read_text() for item in artifacts)
    assert writer.execute("SELECT trajectory_id FROM trajectory_meta").fetchone() == (
        secret,
    )
    restored = kept / database.relative_to(home)
    restore_database(restored)
    with sqlite3.connect(restored) as connection:
        assert connection.execute(
            "SELECT trajectory_id FROM trajectory_meta"
        ).fetchone() == (expected,)


def test_invalid_converted_atif_retains_only_native_checkpoint(
    native_state, tmp_path, monkeypatch
):
    """Malformed converter output cannot discard usable native resume artifacts."""
    home, _, stream, _ = native_state
    transcript = stream.parent / "brain/thread/transcript_full.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text('{"answer":"native transcript"}\n')
    atif = tmp_path / "conversion/trajectory.json"
    atif.parent.mkdir()
    atif.write_text('{"unfinished":')
    monkeypatch.setattr(
        runtime, "_converter", Mock(return_value=Mock(return_value=atif))
    )
    kept = tmp_path / "kept"
    artifacts = runtime._stage_checkpoint(
        kept, home, tmp_path, "antigravity-cli", "fixture", ()
    )
    assert all(item["format"] == "native" for item in artifacts)
    native = next(
        item for item in artifacts if item["path"] == str(transcript.relative_to(home))
    )
    assert native["atif_status"] == "failed"
    assert json.loads((kept / native["path"]).read_text()) == {
        "answer": "native transcript"
    }
    assert not list(kept.rglob("*.atif.json"))
