"""Source ingestion keeps untrusted parsing outside the API event loop."""

import threading
from unittest.mock import AsyncMock

import pytest

from ge_api.services import harness_versions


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
            {"ge.toml": b'[harness]\nname="invalid"\nentrypoint="missing:Harness"\n'},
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
                "ge.toml": b'[harness]\nname="keys"\n',
                "main.py": b'KEY="acme-key-012345abcdef.' + b"a" * 32 + b'"',
            },
            platform_key_prefix="acme-key-",
        )
    storage.put_bytes.assert_not_awaited()
    session.execute.assert_not_awaited()
